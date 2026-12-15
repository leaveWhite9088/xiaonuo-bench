# -*- coding: utf-8 -*-
"""第 2 轮并发与故障注入自测：活动预算抢单绝不扣穿、并发退款绝不超退、仲裁只结案一次、
混合负载下“分录合计 == 账户净头寸”恒成立；每个新写接口在任意写入次数阈值 / 任意命名阶段中断都完整回滚。"""
from __future__ import annotations

from decimal import Decimal

from selftests.fixtures import World
from selftests.harness import ServerTestCase, balance, explain
from selftests.test_concurrency import run_parallel

ONE_TIER = [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}]
PARTIES = ("merchant", "platform", "agent", "rider", "tax")


class Round2ConcurrencyTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_C2", tiers=ONE_TIER)

    def entities(self) -> dict[str, str]:
        w = self.w
        return {"merchant": w.merchant, "platform": "PLATFORM", "agent": w.agent, "rider": w.rider, "tax": "TAX"}

    def assert_books_consistent(self) -> None:
        """总账与账户对账：每个实体的分录合计 == pending + settled − debt（欠款是尚未扣到的负头寸）。"""
        ledger = self.expect(200, *self.c.get("/api/v1/orgs/HQ/ledger"))
        for party, entity in self.entities().items():
            expected = sum((Decimal(entry[f"{party}_delta"]) for entry in ledger["entries"]), Decimal(0))
            body = balance(self.c, entity)
            actual = (Decimal(body["pending_balance"]) + Decimal(body["settled_balance"]) - Decimal(body["debt_balance"]))
            self.assertEqual(actual, expected, entity)
            self.assertGreaterEqual(Decimal(body["available_balance"]), Decimal(0), entity)
        for entry in ledger["entries"]:
            self.assertEqual(sum(Decimal(entry[f"{party}_delta"]) for party in PARTIES),
                             Decimal(entry["customer_cash_delta"]), entry["entry_id"])

    def test_budget_race_never_overdraws(self):
        w = self.w
        self.expect(200, *w.campaign("CAMP_RACE", budget_cap="70.00", platform="0.60", agent="0.10", merchant="0.30"))
        workers = 24
        for index in range(workers):
            self.expect(200, *w.bind(f"CPN_{index}", "10.00", "CAMP_RACE"))
        results = run_parallel([
            (lambda index=index: w.create(f"O_RACE{index}", coupons=[{"coupon_id": f"CPN_{index}"}], discount="10.00"))
            for index in range(workers)
        ])
        for result in results:
            self.assertIsInstance(result, tuple, result)
            self.assertIn(result[0], (200, 409), result)
        winners = [index for index, (status, _) in enumerate(results) if status == 200]
        self.assertEqual(len(winners), 10)                                        # 70.00 预算只够 10 张券
        state = self.expect(200, *self.c.get("/api/v1/campaigns/CAMP_RACE"))
        self.assertEqual((state["budget_used"], state["budget_remaining"], state["orders_count"]), ("70.00", "0.00", 10))
        for index, (status, _) in enumerate(results):
            self.assertEqual(self.c.get(f"/api/v1/orders/O_RACE{index}/explain")[0], 200 if status == 200 else 404)

    def test_concurrent_identical_refunds_apply_once(self):
        w = self.w
        self.expect(200, *w.create("O_CR"))
        self.expect(200, *w.complete("O_CR"))
        results = run_parallel([lambda: w.refund("O_CR", "RF_SAME", "FOOD_QUALITY", line_refunds=[("L1", "53.50")])
                               for _ in range(16)])
        self.assertEqual([status for status, _ in results], [200] * 16)
        self.assertEqual(len([body for _, body in results if not body["duplicate"]]), 1)
        self.assertEqual(len({str(body) for _, body in results if not body["duplicate"]}), 1)
        exp = explain(self.c, "O_CR")
        self.assertEqual((len(exp["ledger_entries"]), exp["net_splits"]["customer_paid"]), (2, "72.40"))
        self.assert_books_consistent()

    def test_concurrent_distinct_refunds_never_over_refund(self):
        w = self.w
        self.expect(200, *w.create("O_OR"))
        self.expect(200, *w.complete("O_OR"))
        results = run_parallel([(lambda index=index: w.refund("O_OR", f"RF_{index}", "FOOD_QUALITY", items="10.00"))
                                for index in range(16)])
        applied = [index for index, (status, _) in enumerate(results) if status == 200]
        self.assertEqual(len(applied), 12)                                        # 120.90 只够退 12 次 10.00
        for index, (status, body) in enumerate(results):
            self.assertEqual(status, 200 if index in applied else 409, body)
        exp = explain(self.c, "O_OR")
        self.assertEqual(Decimal(exp["net_splits"]["customer_paid"]), Decimal("125.90") - Decimal("10.00") * 12)
        self.assertEqual(len(exp["ledger_entries"]), 13)
        self.assert_books_consistent()

    def test_dispute_resolves_exactly_once(self):
        w = self.w
        self.expect(200, *w.create("O_CD"))
        self.expect(200, *w.complete("O_CD"))
        self.expect(200, *w.dispute_open("D_CD", "O_CD", "20.00"))
        verdicts = [("MERCHANT_PENALTY", "10.00"), ("DISMISS", "0.00"), ("SPLIT_LIABILITY", "30.00")] * 6
        results = run_parallel([(lambda index=index, verdict=verdicts[index]: w.dispute_resolve(
            "D_CD", verdict[0], verdict[1], "0.50", event_id=f"EVT_{index}")) for index in range(18)])
        statuses = sorted(status for status, _ in results)
        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(409), 17)
        detail = self.expect(200, *self.c.get("/api/v1/disputes/D_CD"))
        self.assertEqual((detail["status"], detail["frozen_amount"]), ("RESOLVED", "0.00"))
        penalties = [entry for entry in explain(self.c, "O_CD")["ledger_entries"] if entry["entry_type"] == "DISPUTE_PENALTY"]
        self.assertLessEqual(len(penalties), 1)
        self.assert_books_consistent()

    def test_mixed_load_keeps_ledger_and_accounts_in_sync(self):
        w = self.w
        self.expect(200, *w.campaign("CAMP_MIX"))
        count = 48
        for index in range(count):
            self.expect(200, *w.bind(f"CPX_{index}", "5.00", "CAMP_MIX"))
            self.expect(200, *w.create(f"O_MX{index}", coupons=[{"coupon_id": f"CPX_{index}"}], discount="5.00"))

        def job(index: int) -> None:
            order_id = f"O_MX{index}"
            w.complete(order_id)
            explain(self.c, order_id)
            balance(self.c, w.merchant)
            if index % 4 == 0:
                w.refund(order_id, "RF_A", "FOOD_QUALITY", line_refunds=[("L1", "21.40")])
            elif index % 4 == 1:
                w.refund(order_id, "RF_B", "ORDER_ABORTED", delivery="5.00")
            elif index % 4 == 2:
                w.adjust_delivery(order_id, "1.00")
            else:
                w.refund(order_id, "RF_C", "GOODWILL", items="8.00")
            if index % 6 == 0:
                self.c.post("/api/v1/settlements/release", {"release_id": f"REL_MX{index}", "country": w.country,
                                                            "release_until": "2026-02-01T00:00:00Z",
                                                            "recorded_at": "2026-02-01T00:00:00Z"})
            if index % 8 == 0:
                self.c.post("/api/v1/disputes/open", {"dispute_id": f"D_MX{index}", "order_id": order_id,
                                                      "merchant_id": w.merchant, "freeze_amount": "5.00",
                                                      "currency": "EUR", "opened_at": "2026-01-13T09:00:00Z",
                                                      "recorded_at": "2026-01-13T09:00:02Z"})
                self.c.post(f"/api/v1/disputes/D_MX{index}/resolve", {"event_id": f"EVT_D{index}", "verdict": "SPLIT_LIABILITY",
                                                                       "penalty_total": "6.00", "merchant_penalty_ratio": "0.50",
                                                                       "occurred_at": "2026-01-15T10:00:00Z",
                                                                       "recorded_at": "2026-01-15T10:00:02Z"})
            w.refund(order_id, "RF_A", "FOOD_QUALITY", line_refunds=[("L1", "21.40")])     # 重放幂等

        results = run_parallel([(lambda index=index: job(index)) for index in range(count)])
        for result in results:
            self.assertIsNone(result, result)
        for index in range(count):
            self.assertEqual(explain(self.c, f"O_MX{index}")["status"], "COMPLETED")
        self.assert_books_consistent()
        self.expect(200, *w.release("REL_MIX_FINAL", "2026-03-01T00:00:00Z"))
        self.expect(200, *w.settle_brackets("BRK_MIX"))
        self.assert_books_consistent()
        state = self.expect(200, *self.c.get("/api/v1/campaigns/CAMP_MIX"))
        self.assertEqual((state["budget_used"], state["orders_count"]), ("144.00", 48))     # 48 × 5.00 ×（50% + 10%）


class Round2FaultInjectionTest(ServerTestCase):
    """每个第 2 轮写接口：任意命名阶段、任意写入次数阈值的中途中止都必须完整回滚，成功后重放幂等。"""

    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_F2", tiers=ONE_TIER)
        self.orders = ("O_F1", "O_F2", "O_F3", "O_FC")

    def visible(self) -> dict:
        """经由接口可见的全部状态：订单拆解、退款列表、五方账户、活动与争议。"""
        c, w = self.c, self.w
        entities = (w.merchant, w.agent, w.rider, "PLATFORM", "TAX")
        return {
            "orders": {oid: c.get(f"/api/v1/orders/{oid}/explain") for oid in self.orders},
            "refunds": {oid: c.get(f"/api/v1/orders/{oid}/refunds") for oid in self.orders},
            "accounts": {e: c.get(f"/api/v1/accounts/{e}/balance?currency=EUR") for e in entities},
            "campaign": c.get("/api/v1/campaigns/CAMP_F"),
            "dispute": c.get("/api/v1/disputes/D_F"),
        }

    def post(self, path: str, body: dict):
        return lambda **fault: self.c.post(path, body, **fault)

    def assert_rolls_back(self, note: str, send, *, min_faults: int, ok_status: int = 200) -> None:
        """ok_status：该接口成功时的状态码（暂存类接口是 202）。"""
        before = self.visible()
        for stage in ("FAIL_MID_SETTLEMENT", "unheard-of-stage"):
            status, body = send(fault_stage=stage)
            self.assertEqual((status, body.get("error")), (500, "FAULT_INJECTED"), f"{note} / {stage}")
            self.assertEqual(self.visible(), before, f"{note}: {stage} 中止后状态被改动")
        faults = 0
        for limit in range(1, 201):
            status, body = send(fault_after=limit)
            if status == 500:
                self.assertEqual(body["error"], "FAULT_INJECTED", note)
                self.assertEqual(self.visible(), before, f"{note}: 第 {limit} 次写入前中止后状态被改动")
                faults += 1
            else:
                self.assertEqual(status, ok_status, f"{note}: 阈值 {limit}: {body}")
                break
        else:
            self.fail(f"{note}: 写入次数超出预期")
        self.assertGreaterEqual(faults, min_faults, f"{note}: 中途故障次数不足")
        status, replay = send(fault_after=100_000)                                      # 成功之后重放必须幂等
        self.assertEqual((status, replay.get("duplicate")), (ok_status, True), f"{note}: 重放 {replay}")

    def test_every_round2_write_path_rolls_back_completely(self):
        w = self.w
        self.expect(200, *w.create("O_F1"))
        self.expect(200, *w.complete("O_F1"))
        self.expect(200, *w.release("REL_F1", "2026-01-10T00:00:00Z"))
        self.expect(200, *w.create("O_F2"))
        self.expect(200, *w.complete("O_F2"))                                           # 仍在担保池
        self.expect(200, *w.create("O_F3"))
        self.expect(200, *w.complete("O_F3"))
        self.expect(200, *w.vas("V_DEBT", amount="300.00"))                            # 让商家穿仓欠款 119.00
        base = {"country": w.country, "currency": "EUR"}

        # (名称, 发送函数, 成功状态码, 至少可被中断的写入次数)
        cases = [
            ("活动创建", self.post("/api/v1/campaigns/upsert", {
                **base, "campaign_id": "CAMP_F", "budget_cap": "100.00", "platform_ratio": "0.60", "agent_ratio": "0.10",
                "merchant_ratio": "0.30", "min_order_amount": "0.00", "allowed_categories": None,
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"}), 200, 0),
            ("绑券", self.post("/api/v1/coupons/bind", {
                "coupon_id": "CPN_F", "campaign_id": "CAMP_F", "discount_amount": "10.00", "user_id": "U",
                "expires_at": None, "recorded_at": "2026-01-02T00:00:00Z"}), 200, 0),
            ("专属协议", self.post("/api/v1/contracts/override", {
                "contract_id": "CTR_F", "target_id": w.merchant, "target_type": "MERCHANT", "commission_tiers": ONE_TIER,
                "settlement_delay_days": 2, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
                "recorded_at": "2026-01-01T00:00:00Z"}), 200, 0),
            ("带券下单（占用预算）", lambda **fault: w.create("O_FC", coupons=[{"coupon_id": "CPN_F"}], discount="10.00", **fault), 200, 3),
            ("已释放订单退款", lambda **fault: w.refund("O_F1", "RF_F1", "FOOD_QUALITY", items="20.00", **fault), 200, 3),
            ("在途订单退款", lambda **fault: w.refund("O_F2", "RF_F2", "ORDER_ABORTED", items="20.00", **fault), 200, 3),
            ("乱序退款暂存", lambda **fault: w.refund("O_FC", "RF_FC", "FOOD_QUALITY", items="20.00", **fault), 202, 0),
            ("骑手补贴调整", self.post("/api/v1/orders/O_F1/adjust-delivery", {
                "adjustment_id": "ADJ_F", "extra_rider_payout": "3.00", "platform_share_ratio": "0.75",
                "agent_share_ratio": "0.25", "reason": "snow", "occurred_at": "2026-01-06T12:00:00Z",
                "recorded_at": "2026-01-06T12:00:02Z"}), 200, 2),
            ("争议立案（挂冻）", self.post("/api/v1/disputes/open", {
                "dispute_id": "D_F", "order_id": "O_F1", "merchant_id": w.merchant, "freeze_amount": "25.00",
                "currency": "EUR", "reason": "claim", "opened_at": "2026-01-13T09:00:00Z", "recorded_at": "2026-01-13T09:00:02Z"}), 200, 1),
            ("仲裁结案（罚没）", self.post("/api/v1/disputes/D_F/resolve", {
                "event_id": "EVT_DF", "verdict": "SPLIT_LIABILITY", "penalty_total": "12.00", "merchant_penalty_ratio": "0.50",
                "occurred_at": "2026-01-15T10:00:00Z", "recorded_at": "2026-01-15T10:00:02Z"}), 200, 2),
            ("增值服务费", self.post("/api/v1/value-added/charge", {
                **base, "charge_id": "V_F", "merchant_id": w.merchant, "service_type": "AD_BOOST", "amount_ex_tax": "40.00",
                "tax_rate": "0.19", "occurred_at": "2026-01-18T00:00:00Z", "recorded_at": "2026-01-18T00:00:02Z"}), 200, 2),
            ("穿仓追偿", self.post("/api/v1/debt/clawback", {
                "clawback_id": "CLW_F", "merchant_id": w.merchant, "currency": "EUR", "recorded_at": "2026-01-20T00:00:00Z"}), 200, 1),
            ("阶梯清算", self.post("/api/v1/periods/settle-brackets", {
                "settlement_id": "BRK_F", "country": w.country, "period": "2026-01", "settled_at": "2026-01-31T23:00:00Z",
                "recorded_at": "2026-01-31T23:00:01Z"}), 200, 0),
            # 走到这里时到期的在途款已被上面的追偿提前结转：本次无款可放，只剩 1 次写入（释放路径的中途回滚由追偿用例覆盖）
            ("担保释放", self.post("/api/v1/settlements/release", {
                "release_id": "REL_F2", "country": w.country, "release_until": "2026-02-01T00:00:00Z",
                "recorded_at": "2026-02-01T00:00:00Z"}), 200, 0),
        ]
        for note, send, ok_status, min_faults in cases:
            self.assert_rolls_back(note, send, min_faults=min_faults, ok_status=ok_status)
        ledger = self.expect(200, *self.c.get("/api/v1/orgs/HQ/ledger"))
        for entry in ledger["entries"]:
            self.assertEqual(sum(Decimal(entry[f"{party}_delta"]) for party in PARTIES), Decimal(entry["customer_cash_delta"]))
        state = self.expect(200, *self.c.get("/api/v1/campaigns/CAMP_F"))
        self.assertEqual((state["budget_used"], state["orders_count"]), ("7.00", 1))
        self.assertEqual(explain(self.c, "O_FC")["status"], "CREATED")                 # 暂存的退款尚未冲回
        self.expect(200, *w.complete("O_FC"))
        self.assertEqual(len(explain(self.c, "O_FC")["ledger_entries"]), 2)            # 完单时自动回冲
        self.assertEqual(explain(self.c, "O_F2")["funds_stage"], "RELEASED")
