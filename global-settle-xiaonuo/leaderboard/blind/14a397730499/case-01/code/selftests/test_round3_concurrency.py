# -*- coding: utf-8 -*-
"""第 3 轮并发与故障注入自测：并发提现绝不扣穿、并发重复水单只核销一次、混合负载下账实相符；
每个第 3 轮写接口在任意写入次数阈值 / 任意命名阶段中断都完整回滚（用审计快照做全量前后比对）。
（老库升级见 test_round3_upgrade.py。）"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from selftests.faults import assert_rolls_back
from selftests.fixtures import World
from selftests.harness import ServerTestCase, balance, explain
from selftests.test_concurrency import run_parallel

ONE_TIER = [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}]
PARTY_COLUMNS = (("merchant", "merchant_id"), ("agent", "agent_id"), ("rider", "rider_id"),
                  ("platform", None), ("tax", None))


def pools_of(body: dict) -> tuple[str, ...]:
    """账户七个数字：(pending, settled, frozen, debt, withdrawn, pending_withdrawal, available)。"""
    return (body["pending_balance"], body["settled_balance"], body["frozen_balance"], body["debt_balance"],
            body["withdrawn_total"], body["pending_withdrawal"], body["available_balance"])


class Round3ConcurrencyTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_C3", tiers=ONE_TIER)

    def fund(self, orders: int = 3) -> None:
        for index in range(orders):
            self.expect(200, *self.w.create(f"O_F{index}"))
            self.expect(200, *self.w.complete(f"O_F{index}"))
        self.expect(200, *self.w.release("REL_F", "2026-01-10T00:00:00Z"))            # 可用 87.36 × orders

    def test_concurrent_withdrawals_never_overdraw(self):
        w = self.w
        self.fund(3)                                                               # 可用 262.08
        results = run_parallel([(lambda index=index: w.withdraw(f"WD_{index:02d}", "20.00")) for index in range(24)])
        for result in results:
            self.assertIsInstance(result, tuple, result)
            self.assertIn(result[0], (200, 409), result)
        self.assertEqual(len([1 for status, _ in results if status == 200]), 13)    # ⌊262.08 / 20⌋
        self.assertEqual(pools_of(balance(self.c, w.merchant))[1:4] + pools_of(balance(self.c, w.merchant))[5:],
                         ("2.08", "0.00", "0.00", "260.00", "2.08"))
        snap = self.expect(200, *w.audit())
        self.assertEqual(len([item for item in snap["withdrawals"] if item["status"] == "PENDING"]), 13)

    def test_concurrent_identical_statements_reconcile_once(self):
        w = self.w
        self.fund(1)
        self.expect(200, *w.withdraw("WD_S", "20.00"))
        line = w.bank_line("BT_S", "20.00", entity=w.merchant, withdrawal_ids=["WD_S"])
        results = run_parallel([(lambda: w.bank_statements([line], batch_id=f"BAT_{index}")) for index in range(8)])
        self.assert_all_ok(results)
        self.assertEqual({body["results"][0]["status"] for _, body in results}, {"MATCHED"})
        self.assertEqual(pools_of(balance(self.c, w.merchant))[4], "20.00")
        self.assertEqual(len([item for item in self.expect(200, *w.audit())["bank_statements"]]), 1)

    def assert_all_ok(self, results) -> None:
        for result in results:
            self.assertIsInstance(result, tuple, result)
            self.assertEqual(result[0], 200, result)

    def assert_books_consistent(self) -> None:
        """账实相符：每个 (实体, 币种) 的分录合计 == pending + settled + 提现中 + 已提现 − 欠款；可用余额永不为负。"""
        snap = self.expect(200, *self.w.audit())
        ledger_by_account: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        for entry in snap["ledger_entries"]:
            for party, column in PARTY_COLUMNS:
                entity = entry[column] if column else ("PLATFORM" if party == "platform" else "TAX")
                if entity:
                    ledger_by_account[(entity, entry["currency"])] += Decimal(entry[f"{party}_delta"])
            self.assertEqual(sum(Decimal(entry[f"{party}_delta"]) for party, _ in PARTY_COLUMNS),
                             Decimal(entry["customer_cash_delta"]), entry["entry_id"])
        for account in snap["accounts"]:
            pools = (Decimal(account["pending_balance"]) + Decimal(account["settled_balance"])
                     + Decimal(account["pending_withdrawal"]) + Decimal(account["withdrawn_total"])
                     - Decimal(account["debt_balance"]))
            key = (account["entity_id"], account["currency"])
            self.assertEqual(ledger_by_account[key], pools, key)
            self.assertGreaterEqual(Decimal(account["available_balance"]), Decimal(0))

    def test_mixed_load_keeps_ledger_and_accounts_in_sync(self):
        w = self.w
        self.fund(6)                                                               # 可用 524.16
        count = 30
        for index in range(count):
            self.expect(200, *w.create(f"O_M{index}"))
        self.expect(200, *w.withdraw("WD_PRE", "100.00"))

        def job(index: int) -> None:
            order_id = f"O_M{index}"
            w.complete(order_id)
            explain(self.c, order_id)
            balance(self.c, w.merchant)
            w.refund(order_id, "RF_A", "FOOD_QUALITY", line_refunds=[("L1", "21.40")])
            w.withdraw(f"WD_J{index}", "5.00", at=f"2026-01-16T1{index % 10}:00:00Z")
            w.bank_statements([w.bank_line(f"BT_J{index}", "5.00", entity=w.merchant, withdrawal_ids=[f"WD_J{index}"])],
                        batch_id=f"BAT_J{index}")
            if index % 5 == 0:
                self.c.post(f"/api/v1/stores/{w.store}/transfer", {
                    "transfer_id": f"TRF_{index}", "new_merchant_id": w.merchant, "transfer_mode": "CLEAN_CUTOFF",
                    "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z"})
            if index % 7 == 0:
                w.bank_return(f"RET_{index}", f"WD_J{index}", "1.00")

        results = run_parallel([(lambda index=index: job(index)) for index in range(count)])
        for result in results:
            self.assertIsNone(result, result)
        self.assert_books_consistent()
        self.expect(200, *w.release("REL_MIX", "2026-03-01T00:00:00Z"))
        self.expect(200, *w.recalculate("RC_MIX"))
        self.assert_books_consistent()


class Round3FaultInjectionTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_F3", tiers=ONE_TIER,
                       annual_rebate_tiers=[{"min_annual_gmv": "100.00", "rebate_rate": "0.02"}])
        self.b = World(self.c, suffix="_F3B", tiers=ONE_TIER)

    def visible(self) -> tuple:
        return self.c.get("/api/v1/audit/snapshot")

    def test_every_round3_write_path_rolls_back_completely(self):
        w, b = self.w, self.b
        w.fx()
        self.expect(200, *w.create("O_PEND"))
        self.expect(200, *w.complete("O_PEND", at="2026-01-09T12:35:00Z", recorded_at="2026-01-09T12:35:02Z"))   # 在途
        self.expect(200, *w.create("O_REL"))
        self.expect(200, *w.complete("O_REL"))
        self.expect(200, *w.release("REL_1", "2026-01-10T00:00:00Z"))
        self.expect(200, *w.withdraw("WD_F", "20.00"))
        self.sender = lambda path, body: (lambda **fault: self.c.post(path, body, **fault))

        # (名称, 发送函数, 成功状态码, 至少可被中断的写入次数)
        cases = [
            ("汇率牌价", self.sender("/api/v1/fx-rates/upsert", {
                "base_currency": "EUR", "quote_currency": "GBP", "rate": "0.8000", "spread_bps": 30,
                "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z"}), 200, 0),
            ("净资产切割过户", self.sender(f"/api/v1/stores/{w.store}/transfer", {
                "transfer_id": "TRF_CLEAN", "new_merchant_id": b.merchant, "transfer_mode": "CLEAN_CUTOFF",
                "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z"}), 200, 1),
            ("提现申请", lambda **fault: w.withdraw("WD_NEW", "5.00", **fault), 200, 2),
            ("银行水单核销", self.sender("/api/v1/reconciliation/bank-statements", {
                "batch_id": "BAT_F", "atomic": True, "recorded_at": "2026-01-21T18:00:00Z", "statements": [
                    w.bank_line("BT_F", "20.00", entity=w.merchant, withdrawal_ids=["WD_F"])]}), 200, 2),
            ("银行退汇", self.sender("/api/v1/reconciliation/bank-return", {
                "return_id": "RET_F", "withdrawal_id": "WD_F", "return_fee": "2.00", "reason": "CLOSED",
                "returned_at": "2026-01-25T10:00:00Z", "recorded_at": "2026-01-25T10:00:00Z"}), 200, 3),
            ("会计期间关账", self.sender("/api/v1/periods/close", {
                "country": w.country, "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"}), 200, 0),
            ("年度重算", self.sender("/api/v1/rebates/recalculate", {
                "recalc_id": "RC_F", "country": w.country, "year": 2026, "recalculated_at": "2027-01-05T00:00:00Z",
                "recorded_at": "2027-01-05T00:00:00Z"}), 200, 2),          # 全年 224.00 达标 → 返点 4.48
        ]
        for note, send, ok_status, min_faults in cases:
            assert_rolls_back(self, note, send, self.visible, min_faults=min_faults, ok_status=ok_status)
        # 承债过户要在途分录仍待释放时才会搬资金池：单独验证
        self.assertEqual(self.visible()[1]["withdrawals"][0]["status"], "RETURNED")
        assert_rolls_back(self, "承债过户（在途款承接）", self.sender(f"/api/v1/stores/{w.store}/transfer", {
            "transfer_id": "TRF_ASSUME", "new_merchant_id": b.merchant, "transfer_mode": "ASSUME_LIABILITIES",
            "effective_from": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:00Z"}),
            self.visible, min_faults=3)
        snap = self.visible()[1]
        self.assertEqual(next(item for item in snap["accounts"] if item["entity_id"] == b.merchant)["pending_balance"], "87.36")
        closed = next(item for item in snap["closed_periods"] if item["period"] == "2026-01")
        self.assertEqual(closed["country"], w.country)
        self.assertEqual({item["period"] for item in snap["ledger_entries"]}, {"2026-01", "2027-01"})
