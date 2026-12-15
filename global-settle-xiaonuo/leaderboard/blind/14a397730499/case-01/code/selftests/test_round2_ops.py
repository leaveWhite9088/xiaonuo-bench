# -*- coding: utf-8 -*-
"""第 2 轮功能边界自测（二）：售后退款与零尾差、争议仲裁、增值费与骑手补贴、穿仓追偿、阶梯清算、审计报表。"""
from __future__ import annotations

import random
from decimal import Decimal

from selftests.fixtures import D, ZERO_SPLITS, World, food
from selftests.harness import Sandbox, ServerTestCase, balance, explain

ONE_TIER = [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}]
PARTIES = ("merchant", "platform", "agent", "rider", "tax")


def pools_of(body: dict) -> tuple[str, ...]:
    """账户五个资金池：(pending, settled, frozen, debt, available)。"""
    return (body["pending_balance"], body["settled_balance"], body["frozen_balance"], body["debt_balance"],
            body["available_balance"])


def org_ledger_in_mode(client: Sandbox, org_id: str, mode: str) -> tuple[int, dict]:
    return client.get(f"/api/v1/orgs/{org_id}/ledger?attribution_mode={mode}")


class OpsTestCase(ServerTestCase):
    def assert_conserved(self, order_id: str) -> dict:
        exp = explain(self.c, order_id)
        splits = exp["net_splits"]
        total = sum(Decimal(splits[key]) for key in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
        self.assertEqual(total, Decimal(splits["customer_paid"]), f"{order_id} 五方不守恒: {splits}")
        for entry in exp["ledger_entries"]:
            deltas = sum(Decimal(entry[f"{party}_delta"]) for party in PARTIES)
            self.assertEqual(deltas, Decimal(entry["customer_cash_delta"]), f"{order_id} 分录 {entry['entry_id']} 不守恒")
        return exp

    def settle_and_release(self, w: World, order_id: str, release_id: str) -> dict:
        self.expect(200, *w.create(order_id))
        self.expect(200, *w.complete(order_id))
        self.expect(200, *w.release(release_id, "2026-01-10T00:00:00Z"))
        return balance(self.c, w.merchant)


class RefundTest(OpsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_RF", tiers=ONE_TIER)

    def test_merchant_fault_refund_reverses_goods_tax_commission_only(self):
        w = self.w
        self.expect(200, *w.create("O_R1"))
        self.expect(200, *w.complete("O_R1"))
        body = self.expect(200, *w.refund("O_R1", "RF_1", "FOOD_QUALITY", line_refunds=[("L1", "53.50")]))
        self.assertEqual(body, {"ok": True, "refund_id": "RF_1", "order_id": "O_R1", "duplicate": False, "status": "APPLIED"})
        exp = self.assert_conserved("O_R1")
        # 退掉 FOOD 行的一半：净额回冲 50.00，佣金按 50/112 的比例回冲 9.00 / 2.00；骑手配送收入一分不扣
        self.assertEqual(exp["net_splits"], {
            "customer_paid": "72.40", "merchant_net": "48.36", "platform_net": "9.66",
            "agent_net": "2.48", "rider_net": "6.50", "tax_amount": "5.40",
        })
        self.assertEqual(exp["tax_breakdown"], {"FOOD": "3.50", "BEVERAGE": "1.90", "PACKAGING": "0.00"})
        entry = exp["ledger_entries"][1]
        self.assertEqual({key: entry[key] for key in (
            "entry_type", "merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta",
            "customer_cash_delta", "funds_stage", "store_id", "occurred_at",
        )}, {
            "entry_type": "REFUND", "merchant_delta": "-39.00", "platform_delta": "-9.00", "agent_delta": "-2.00",
            "rider_delta": "0.00", "tax_delta": "-3.50", "customer_cash_delta": "-53.50", "funds_stage": "PENDING",
            "store_id": w.store, "occurred_at": "2026-01-12T10:00:00Z",
        })
        # 原单还在担保池里：退款直接冲减 pending
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("48.36", "0.00", "0.00", "0.00", "0.00"))
        self.assertEqual(pools_of(balance(self.c, "PLATFORM")), ("9.66", "0.00", "0.00", "0.00", "0.00"))
        self.assertEqual(pools_of(balance(self.c, w.rider)), ("6.50", "0.00", "0.00", "0.00", "0.00"))
        self.assertTrue(self.expect(200, *w.refund("O_R1", "RF_1", "FOOD_QUALITY", line_refunds=[("L1", "53.50")]))["duplicate"])
        self.assertEqual(len(explain(self.c, "O_R1")["ledger_entries"]), 2)
        # 退还配送费：骑手不扣，窟窿由责任商家承担
        self.expect(200, *w.refund("O_R1", "RF_2", "FOOD_QUALITY", delivery="5.00"))
        exp = self.assert_conserved("O_R1")
        self.assertEqual((exp["net_splits"]["merchant_net"], exp["net_splits"]["rider_net"], exp["net_splits"]["customer_paid"]),
                         ("43.36", "6.50", "67.40"))
        listing = self.expect(200, *self.c.get("/api/v1/orders/O_R1/refunds"))
        self.assertEqual((listing["refund_count"], listing["refunded_total"]), (2, "58.50"))
        self.assertEqual([(item["refund_id"], item["status"]) for item in listing["refunds"]], [("RF_1", "APPLIED"), ("RF_2", "APPLIED")])
        before = self.expect(200, *self.c.get("/api/v1/orders/O_R1/refunds?as_of=2026-01-11T00:00:00Z"))
        self.assertEqual((before["refund_count"], before["refunded_total"]), (0, "0.00"))

    def test_aborted_refund_claws_back_rider_and_ends_exactly_at_zero(self):
        w = self.w
        self.settle_and_release(w, "O_R2", "REL_2")
        self.expect(200, *w.refund("O_R2", "RF_D", "ORDER_ABORTED", delivery="5.00"))
        exp = self.assert_conserved("O_R2")
        # 顾客拿回 5.00 运费：骑手被扣回 6.50，平台收回此前补贴的 1.50，商家不动
        self.assertEqual((exp["net_splits"]["merchant_net"], exp["net_splits"]["platform_net"], exp["net_splits"]["rider_net"]),
                         ("87.36", "20.16", "0.00"))
        self.expect(200, *w.refund("O_R2", "RF_I", "ORDER_ABORTED", items="120.90"))
        exp = self.assert_conserved("O_R2")
        self.assertEqual(exp["net_splits"], ZERO_SPLITS)
        self.assertEqual(exp["tax_breakdown"], {"FOOD": "0.00", "BEVERAGE": "0.00", "PACKAGING": "0.00"})
        for entity in (w.merchant, w.agent, w.rider, "PLATFORM", "TAX"):
            body = balance(self.c, entity)
            self.assertEqual((body["pending_balance"], body["settled_balance"], body["debt_balance"]), ("0.00", "0.00", "0.00"), entity)

    def test_random_slices_through_http_always_end_at_zero(self):
        w = self.w
        for index in range(6):
            order_id = f"O_Z{index}"
            self.expect(200, *w.create(order_id))
            self.expect(200, *w.complete(order_id))
            if index % 2:
                self.expect(200, *w.release(f"REL_Z{index}", "2026-01-10T00:00:00Z"))
            rng = random.Random(100 + index)
            items_left, delivery_left, count = D("120.90"), D("5.00"), 0
            while items_left > 0 or delivery_left > 0:
                items = D(rng.randint(0, int(items_left * 100))) / 100 if items_left > 0 else D(0)
                delivery = D(rng.randint(0, int(delivery_left * 100))) / 100 if delivery_left > 0 else D(0)
                if items == 0 and delivery == 0:
                    continue
                count += 1
                self.expect(200, *w.refund(order_id, f"R{index}_{count}", "ORDER_ABORTED", items=str(items), delivery=str(delivery)))
                items_left -= items
                delivery_left -= delivery
                self.assert_conserved(order_id)
            self.assertGreaterEqual(count, 2)
            self.assertEqual(explain(self.c, order_id)["net_splits"], ZERO_SPLITS, order_id)

    def test_goodwill_refund_is_borne_entirely_by_platform(self):
        w = self.w
        self.expect(200, *w.create("O_R5"))
        self.expect(200, *w.complete("O_R5"))
        self.expect(200, *w.refund("O_R5", "RF_G", "GOODWILL", items="20.00"))
        exp = self.assert_conserved("O_R5")
        self.assertEqual(exp["net_splits"], {
            "customer_paid": "105.90", "merchant_net": "87.36", "platform_net": "-1.34",
            "agent_net": "4.48", "rider_net": "6.50", "tax_amount": "8.90",
        })
        self.assertEqual(exp["tax_breakdown"], {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"})
        self.expect(409, *w.refund("O_R5", "RF_G2", "GOODWILL", items="101.00"))          # 累计超过顾客实付商品额

    def test_released_order_refund_debited_from_settled_then_debt(self):
        w = self.w
        self.settle_and_release(w, "O_R6", "REL_6")
        self.expect(200, *w.refund("O_R6", "RF_F", "FOOD_QUALITY", items="120.90", delivery="5.00"))
        exp = self.assert_conserved("O_R6")
        self.assertEqual(exp["net_splits"], {
            "customer_paid": "0.00", "merchant_net": "-5.00", "platform_net": "-1.50",
            "agent_net": "0.00", "rider_net": "6.50", "tax_amount": "0.00",
        })
        # 商家已入账 87.36 被扣 92.36：可用扣到 0，缺口 5.00 转入欠款池
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "0.00", "0.00", "5.00", "0.00"))
        self.assertEqual(pools_of(balance(self.c, "PLATFORM")), ("0.00", "-1.50", "0.00", "0.00", "0.00"))
        self.assertEqual(pools_of(balance(self.c, w.rider)), ("0.00", "6.50", "0.00", "0.00", "6.50"))
        # 之后结算入账优先冲抵欠款
        self.expect(200, *w.create("O_R7"))
        self.expect(200, *w.complete("O_R7"))
        early = self.expect(200, *w.clawback("CLW_EARLY", recorded_at="2026-01-06T00:00:00Z"))
        self.assertEqual((early["recovered_amount"], early["remaining_debt"]), ("0.00", "5.00"))
        self.assertEqual(explain(self.c, "O_R7")["funds_stage"], "PENDING")                # 未满担保期不提前结转
        claw = self.expect(200, *w.clawback("CLW_1", recorded_at="2026-01-09T00:00:00Z"))
        self.assertEqual({k: claw[k] for k in ("ok", "clawback_id", "merchant_id", "recovered_amount", "remaining_debt")},
                         {"ok": True, "clawback_id": "CLW_1", "merchant_id": w.merchant, "recovered_amount": "5.00", "remaining_debt": "0.00"})
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "82.36", "0.00", "0.00", "82.36"))
        self.assertEqual(explain(self.c, "O_R7")["ledger_entries"][0]["release_id"], "CLW_1")
        self.assertEqual(explain(self.c, "O_R7")["funds_stage"], "RELEASED")
        self.assertTrue(self.expect(200, *w.clawback("CLW_1", recorded_at="2026-01-09T00:00:00Z"))["duplicate"])

    def test_batch_release_auto_offsets_debt(self):
        w = self.w
        self.settle_and_release(w, "O_R8", "REL_8")
        charge = self.expect(200, *w.vas("V_BIG", amount="200.00"))
        self.assertEqual((charge["total_charged"], charge["debt_incurred"]), ("238.00", "150.64"))  # 238.00 − 已入账 87.36
        self.expect(200, *w.create("O_R9"))
        self.expect(200, *w.complete("O_R9"))
        self.expect(200, *w.release("REL_9", "2026-01-10T00:00:00Z"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "0.00", "0.00", "63.28", "0.00"))

    def test_out_of_order_refunds_are_staged_and_merged(self):
        w = self.w
        staged = self.expect(202, *w.refund("O_RO", "RF_S1", "FOOD_QUALITY", line_refunds=[("L1", "53.50")]))
        self.assertEqual(staged, {"ok": True, "refund_id": "RF_S1", "order_id": "O_RO", "duplicate": False, "status": "PENDING_ORDER"})
        self.assertTrue(self.expect(202, *w.refund("O_RO", "RF_S1", "FOOD_QUALITY", line_refunds=[("L1", "53.50")]))["duplicate"])
        self.expect(202, *w.refund("O_RO", "RF_S2", "ORDER_ABORTED", items="107.00"))        # 建单前累计已超退 → 完单时被拒
        self.expect(404, *self.c.get("/api/v1/orders/O_RO/refunds"))                          # 订单本身还没到
        self.expect(200, *w.create("O_RO"))
        listing = self.expect(200, *self.c.get("/api/v1/orders/O_RO/refunds"))
        self.assertEqual([item["status"] for item in listing["refunds"]], ["PENDING_ORDER", "PENDING_ORDER"])
        self.assertEqual(len(explain(self.c, "O_RO")["ledger_entries"]), 0)                    # 未完单不冲回
        self.expect(200, *w.complete("O_RO"))
        listing = self.expect(200, *self.c.get("/api/v1/orders/O_RO/refunds"))
        self.assertEqual([(item["refund_id"], item["status"]) for item in listing["refunds"]], [("RF_S1", "APPLIED"), ("RF_S2", "REJECTED")])
        exp = self.assert_conserved("O_RO")
        self.assertEqual(len(exp["ledger_entries"]), 2)
        self.assertEqual(exp["net_splits"]["customer_paid"], "72.40")

    def test_refund_arriving_before_completion_is_staged(self):
        w = self.w
        self.expect(200, *w.create("O_RC"))                                                  # 已建单、未完单
        staged = self.expect(202, *w.refund("O_RC", "RF_RC", "FOOD_QUALITY", line_refunds=[("L1", "53.50")]))
        self.assertEqual((staged["status"], staged["duplicate"]), ("PENDING_ORDER", False))
        self.assertEqual(explain(self.c, "O_RC")["status"], "CREATED")
        self.assertEqual(len(explain(self.c, "O_RC")["ledger_entries"]), 0)
        # 若订单最终被取消，暂存的退款不会执行（已取消订单不可退款）
        self.expect(200, *w.create("O_RC2"))
        self.expect(202, *w.refund("O_RC2", "RF_RC2", "FOOD_QUALITY", items="10.00"))
        self.expect(200, *w.cancel("O_RC2", "PREPARING", "CUSTOMER"))
        self.assertEqual([item["status"] for item in self.expect(200, *self.c.get("/api/v1/orders/O_RC2/refunds"))["refunds"]],
                         ["PENDING_ORDER"])
        self.expect(200, *w.complete("O_RC"))                                                 # 完单落账 → 自动依序回冲
        listing = self.expect(200, *self.c.get("/api/v1/orders/O_RC/refunds"))
        self.assertEqual([(item["refund_id"], item["status"]) for item in listing["refunds"]], [("RF_RC", "APPLIED")])
        exp = self.assert_conserved("O_RC")
        self.assertEqual((len(exp["ledger_entries"]), exp["net_splits"]["customer_paid"]), (2, "72.40"))

    def test_refund_validation_and_access(self):
        w = self.w
        other = World(self.c, suffix="_RF2", tiers=ONE_TIER)
        self.expect(200, *w.create("O_V"))
        self.expect(200, *w.complete("O_V"))
        self.expect(409, *w.refund("O_V", "RV1", "ORDER_ABORTED", line_refunds=[("L1", "107.01")]))
        self.expect(400, *w.refund("O_V", "RV2", "ORDER_ABORTED", line_refunds=[("L1", "10.00")], total="12.00"))
        self.expect(400, *w.refund("O_V", "RV3", "ORDER_ABORTED", line_refunds=[("NOPE", "1.00")]))
        self.expect(400, *w.refund("O_V", "RV4", "WAITING", items="1.00"))
        self.expect(400, *w.refund("O_V", "RV5", "ORDER_ABORTED", items="0.00"))
        self.expect(200, *w.refund("O_V", "RV6", "ORDER_ABORTED", items="119.00"))
        self.expect(409, *w.refund("O_V", "RV7", "ORDER_ABORTED", items="2.00"))            # 累计超退：只剩 1.90 可退
        self.expect(200, *w.create("O_C"))
        self.expect(200, *w.cancel("O_C", "PREPARING", "CUSTOMER"))
        status, body = w.refund("O_C", "RV8", "ORDER_ABORTED", items="10.00")
        self.assertEqual((status, body["error"]), (409, "REFUND_NOT_ALLOWED"))
        self.assertEqual(w.refund("O_UNKNOWN", "RV9", "ORDER_ABORTED", items="10.00")[0], 202)
        for actor in (w.store, w.merchant, w.agent, w.rider, "HQ"):
            self.expect(200, *self.c.get("/api/v1/orders/O_V/refunds", actor=actor), note=str(actor))
        self.expect(403, *self.c.get("/api/v1/orders/O_V/refunds", actor=other.merchant))
        self.expect(404, *self.c.get("/api/v1/orders/NOPE/refunds"))


class DisputeTest(OpsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_DS", tiers=ONE_TIER)

    def test_freeze_resolve_variants_and_ledger_closure(self):
        w = self.w
        self.settle_and_release(w, "O_D", "REL_D")
        opened = self.expect(200, *w.dispute_open("D1", "O_D", "40.00"))
        self.assertEqual({k: opened[k] for k in ("ok", "dispute_id", "status", "frozen_amount")},
                         {"ok": True, "dispute_id": "D1", "status": "OPEN", "frozen_amount": "40.00"})
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "87.36", "40.00", "0.00", "47.36"))
        self.assertTrue(self.expect(200, *w.dispute_open("D1", "O_D", "40.00"))["duplicate"])
        self.expect(409, *w.dispute_open("D1", "O_D", "50.00"))
        # 超额挂冻：锁定后续入账，可用不为负
        self.expect(200, *w.dispute_open("D2", "O_D", "100.00"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "87.36", "140.00", "0.00", "0.00"))
        self.expect(200, *w.create("O_D2"))
        self.expect(200, *w.complete("O_D2"))
        self.expect(200, *w.release("REL_D2", "2026-01-10T00:00:00Z"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "174.72", "140.00", "0.00", "34.72"))
        before = self.expect(200, *self.c.get("/api/v1/disputes/D2?as_of=2026-01-14T00:00:00Z"))
        self.assertEqual((before["status"], before["verdict"], before["frozen_amount"], before["penalty_total"]),
                         ("OPEN", None, "100.00", "0.00"))

        dismissed = self.expect(200, *w.dispute_resolve("D1", "DISMISS"))
        self.assertEqual({k: dismissed[k] for k in ("ok", "dispute_id", "status", "verdict")},
                         {"ok": True, "dispute_id": "D1", "status": "RESOLVED", "verdict": "DISMISS"})
        self.assertEqual(pools_of(balance(self.c, w.merchant))[2], "100.00")
        self.assertTrue(self.expect(200, *w.dispute_resolve("D1", "DISMISS"))["duplicate"])
        self.expect(409, *w.dispute_resolve("D1", "MERCHANT_PENALTY", "10.00", event_id="OTHER"))

        platform_before = Decimal(balance(self.c, "PLATFORM")["settled_balance"])
        self.expect(200, *w.dispute_resolve("D2", "MERCHANT_PENALTY", "30.00"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "144.72", "0.00", "0.00", "144.72"))
        self.assertEqual(Decimal(balance(self.c, "PLATFORM")["settled_balance"]) - platform_before, Decimal("30.00"))
        detail = self.expect(200, *self.c.get("/api/v1/disputes/D2"))
        self.assertEqual(tuple(detail[k] for k in ("status", "verdict", "frozen_amount", "penalty_total")),
                         ("RESOLVED", "MERCHANT_PENALTY", "0.00", "30.00"))

        self.expect(200, *w.dispute_open("D3", "O_D2", "20.00"))
        self.expect(200, *w.dispute_resolve("D3", "SPLIT_LIABILITY", "20.00", "0.80"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "128.72", "0.00", "0.00", "128.72"))
        self.assertEqual(pools_of(balance(self.c, w.agent)), ("0.00", "4.96", "0.00", "0.00", "4.96"))   # 8.96 − 4.00
        ledger = self.expect(200, *w.org_ledger("HQ"))
        penalties = [entry for entry in ledger["entries"] if entry["entry_type"] == "DISPUTE_PENALTY"]
        self.assertEqual([(entry["merchant_delta"], entry["platform_delta"], entry["agent_delta"]) for entry in penalties],
                         [("-30.00", "30.00", "0.00"), ("-16.00", "20.00", "-4.00")])
        totals = ledger["totals_by_currency"]["EUR"]
        self.assertEqual(sum(Decimal(totals[key]) for key in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta")),
                         Decimal(totals["customer_cash_delta"]))

    def test_penalty_shortfall_becomes_debt_and_access_control(self):
        w = self.w
        other = World(self.c, suffix="_DS2", tiers=ONE_TIER)
        self.expect(404, *w.dispute_open("DX", "O_NOPE", "10.00"))
        self.expect(200, *w.create("O_P"))
        self.expect(200, *w.complete("O_P"))                                               # 资金仍在担保池
        self.expect(200, *w.dispute_open("D_P", "O_P", "50.00"))
        self.expect(200, *w.dispute_resolve("D_P", "MERCHANT_PENALTY", "80.00"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("87.36", "0.00", "0.00", "80.00", "0.00"))
        self.expect(400, *w.dispute_resolve("D_P", "EXILE", "10.00"))
        self.expect(404, *w.dispute_resolve("D_NOPE", "DISMISS"))
        self.expect(404, *self.c.get("/api/v1/disputes/D_NOPE"))
        for actor in (w.store, w.merchant, w.agent, "HQ"):
            self.expect(200, *self.c.get("/api/v1/disputes/D_P", actor=actor), note=str(actor))
        self.expect(403, *self.c.get("/api/v1/disputes/D_P", actor=other.merchant))
        self.assertEqual(self.expect(200, *w.release("REL_P", "2026-01-10T00:00:00Z"))["released_orders_count"], 1)
        # 担保款 87.36 入账先还 80.00 欠款，余下 7.36 才可用
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "7.36", "0.00", "0.00", "7.36"))


class ChargeTest(OpsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_CH", tiers=ONE_TIER)

    def test_delivery_adjustment_shared_by_platform_and_agent(self):
        w = self.w
        self.expect(200, *w.create("O_A"))
        status, body = w.adjust_delivery("O_A", "4.00")
        self.assertEqual((status, body["error"]), (409, "ORDER_NOT_COMPLETED"))
        self.expect(404, *w.adjust_delivery("O_NOPE", "4.00"))
        self.expect(200, *w.complete("O_A"))
        body = self.expect(200, *w.adjust_delivery("O_A", "4.00", platform="0.75", agent="0.25"))
        self.assertEqual(body, {"ok": True, "adjustment_id": "ADJ_O_A", "order_id": "O_A", "duplicate": False})
        self.assertTrue(self.expect(200, *w.adjust_delivery("O_A", "4.00", platform="0.75", agent="0.25"))["duplicate"])
        self.expect(400, *w.adjust_delivery("O_A", "4.00", platform="0.80", agent="0.25", adjustment_id="ADJ_BAD"))
        exp = self.assert_conserved("O_A")
        entry = exp["ledger_entries"][1]
        self.assertEqual((entry["entry_type"], entry["merchant_delta"], entry["platform_delta"], entry["agent_delta"],
                          entry["rider_delta"], entry["tax_delta"], entry["funds_stage"]),
                         ("DELIVERY_ADJUSTMENT", "0.00", "-3.00", "-1.00", "4.00", "0.00", "RELEASED"))
        self.assertEqual(pools_of(balance(self.c, w.rider)), ("6.50", "4.00", "0.00", "0.00", "4.00"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("87.36", "0.00", "0.00", "0.00", "0.00"))
        self.assertEqual((exp["net_splits"]["customer_paid"], exp["net_splits"]["merchant_net"]), ("125.90", "87.36"))

    def test_value_added_charge_with_tax_and_debt(self):
        w = self.w
        self.expect(400, *w.vas("V0", merchant="MERCH_NOPE"))
        charge = self.expect(200, *w.vas("V1"))
        self.assertEqual(charge, {"ok": True, "charge_id": "V1", "total_charged": "119.00", "debt_incurred": "119.00", "duplicate": False})
        self.assertTrue(self.expect(200, *w.vas("V1"))["duplicate"])
        self.expect(409, *w.vas("V1", amount="10.00"))
        self.assertEqual(pools_of(balance(self.c, w.merchant)), ("0.00", "0.00", "0.00", "119.00", "0.00"))
        self.assertEqual(pools_of(balance(self.c, "PLATFORM")), ("0.00", "100.00", "0.00", "0.00", "100.00"))
        self.assertEqual(pools_of(balance(self.c, "TAX")), ("0.00", "19.00", "0.00", "0.00", "19.00"))
        ledger = self.expect(200, *w.org_ledger(w.merchant))
        entry = ledger["entries"][0]
        self.assertEqual((entry["entry_type"], entry["order_id"], entry["merchant_delta"], entry["platform_delta"], entry["tax_delta"]),
                         ("VALUE_ADDED_FEE", None, "-119.00", "100.00", "19.00"))


class BracketSettlementTest(OpsTestCase):
    TIERS = [{"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"},
             {"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}]

    def test_refund_dropping_below_threshold_triggers_clawback_adjustment(self):
        w = World(self.c, suffix="_BK", tiers=self.TIERS)
        self.expect(200, *w.create("A", lines=[food("107.00")]))                              # 不含税 100：跨过阶梯线
        self.expect(200, *w.complete("A"))
        for name in ("B", "C"):
            self.expect(200, *w.create(name, lines=[food("53.50")]))                          # 不含税 50：享受了二档
            cmp = self.expect(200, *w.complete(name))
            self.assertEqual(cmp["splits"]["platform_net"], "5.50")
        self.expect(200, *w.release("REL_BK", "2026-01-10T00:00:00Z"))
        self.expect(200, *w.refund("A", "R_A", "ORDER_ABORTED", items="107.00", delivery="5.00"))   # 月初大单整单退掉
        self.assertEqual(Decimal(balance(self.c, w.merchant)["settled_balance"]), Decimal("83.00"))  # 161.00 − 78.00
        parties = (w.merchant, "PLATFORM", w.agent)
        before = {party: Decimal(balance(self.c, party)["settled_balance"]) for party in parties}

        settled = self.expect(200, *w.settle_brackets("BRK_1"))
        self.assertEqual(settled, {
            "ok": True, "settlement_id": "BRK_1", "period": "2026-01", "adjusted_merchants_count": 1,
            "adjustments": [{"merchant_id": w.merchant, "currency": "EUR", "delta_merchant_net": "-5.00",
                             "delta_platform_net": "4.00", "delta_agent_net": "1.00"}],
        })
        # B、C 回到一档：各补 2.00 + 0.50，三方之和为 0
        after = {party: Decimal(balance(self.c, party)["settled_balance"]) for party in parties}
        self.assertEqual({party: str(after[party] - before[party]) for party in parties},
                         {w.merchant: "-5.00", "PLATFORM": "4.00", w.agent: "1.00"})
        ledger = self.expect(200, *w.org_ledger(w.merchant))
        adjustment = [entry for entry in ledger["entries"] if entry["entry_type"] == "ADJUSTMENT"]
        self.assertEqual([(entry["merchant_delta"], entry["platform_delta"], entry["agent_delta"], entry["period"], entry["funds_stage"])
                          for entry in adjustment], [("-5.00", "4.00", "1.00", "2026-01", "RELEASED")])
        # 幂等重放；再来一次也没有新的差额
        self.assertTrue(self.expect(200, *w.settle_brackets("BRK_1"))["duplicate"])
        again = self.expect(200, *w.settle_brackets("BRK_2"))
        self.assertEqual((again["adjusted_merchants_count"], again["adjustments"]), (0, []))
        self.expect(409, *w.settle_brackets("BRK_1", period="2026-02"))
        self.expect(400, *w.settle_brackets("BRK_BAD", period="2026-1"))

    def test_task_narrative_big_order_refund_pulls_followers_back_to_tier_one(self):
        # TASK_ROUND2 原叙述：月初一笔 10000 大单跨过阶梯线，之后几十单都按二档实时结算；
        # 月底大单被全额退款 → 全月真实有效净成交额跌回 10000 以下，后续订单应回到一档，少收的佣金补回。
        tiers = [{"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                 {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}]
        w = World(self.c, suffix="_NV", tiers=tiers)
        self.expect(200, *w.create("BIG", lines=[food("10700.00")]))                            # 不含税 10000
        big = self.expect(200, *w.complete("BIG"))
        self.assertEqual((big["splits"]["platform_net"], big["splits"]["agent_net"]), ("1798.50", "400.00"))
        for index in range(20):
            day = f"2026-01-{6 + index // 4:02d}T10:00:00Z"
            self.expect(200, *w.create(f"F{index:02d}", lines=[food("107.00")]))                # 不含税 100，全部落在二档
            follower = self.expect(200, *w.complete(f"F{index:02d}", at=day, recorded_at=day.replace(":00Z", ":02Z")))
            self.assertEqual((follower["splits"]["platform_net"], follower["splits"]["agent_net"]), ("12.50", "3.00"))
        self.expect(200, *w.release("REL_NV", "2026-03-01T00:00:00Z"))
        self.assertEqual(balance(self.c, w.merchant)["settled_balance"], "9460.00")              # 7800 + 20 × 83
        self.expect(200, *w.refund("BIG", "R_BIG", "ORDER_ABORTED", items="10700.00", delivery="5.00"))
        self.assertEqual(explain(self.c, "BIG")["net_splits"], ZERO_SPLITS)
        settled = self.expect(200, *w.settle_brackets("BRK_NV"))
        # 20 单 × 100 回到一档：每单补 (18 − 14) + (4 − 3)，平台与代理按 18 : 4 分摊，商家合计多付 100.00
        self.assertEqual(settled["adjustments"], [{"merchant_id": w.merchant, "currency": "EUR", "delta_merchant_net": "-100.00",
                                                   "delta_platform_net": "80.00", "delta_agent_net": "20.00"}])
        self.assertEqual((settled["adjusted_merchants_count"], settled["period"]), (1, "2026-01"))
        # 9460.00 − 7800.00（大单退款）− 100.00（阶梯回补）
        self.assertEqual(balance(self.c, w.merchant)["settled_balance"], "1560.00")
        self.assertEqual(self.expect(200, *w.settle_brackets("BRK_NV2"))["adjustments"], [])

    def test_merchants_without_refunds_get_no_adjustment(self):
        w = World(self.c, suffix="_BN", tiers=self.TIERS)
        for index, price in enumerate(("107.00", "53.50", "53.50", "80.35", "21.40")):
            day = f"2026-01-{6 + index:02d}T10:00:00Z"
            self.expect(200, *w.create(f"N{index}", lines=[food(price)]))
            self.expect(200, *w.complete(f"N{index}", at=day, recorded_at=day.replace(":00Z", ":02Z")))
        settled = self.expect(200, *w.settle_brackets("BRK_N"))
        self.assertEqual((settled["adjusted_merchants_count"], settled["adjustments"]), (0, []))


class ReportTest(OpsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_RP", tiers=ONE_TIER)

    def test_org_ledger_totals_filters_and_access(self):
        w = self.w
        other = World(self.c, suffix="_RP2", tiers=ONE_TIER)
        self.expect(200, *w.create("O_1"))
        self.expect(200, *w.complete("O_1"))
        ledger = self.expect(200, *w.org_ledger(w.merchant))
        self.assertEqual((ledger["org_id"], ledger["attribution_mode"], ledger["entry_count"], ledger["period"], ledger["as_of"]),
                         (w.merchant, "OCCURRENCE", 1, None, None))
        self.assertEqual(ledger["totals_by_currency"], {"EUR": {
            "merchant_delta": "87.36", "platform_delta": "18.66", "agent_delta": "4.48", "rider_delta": "6.50",
            "tax_delta": "8.90", "customer_cash_delta": "125.90",
        }})
        self.assertEqual(ledger["entries"][0]["entry_id"], "LE_0001")
        self.expect(200, *w.org_ledger(w.merchant, period="2026-01"))
        empty = self.expect(200, *w.org_ledger(w.merchant, period="2026-02"))
        self.assertEqual((empty["entry_count"], empty["totals_by_currency"], empty["entries"]), (0, {}, []))
        self.expect(200, *w.org_ledger(w.merchant, **{"as_of": "2026-01-06T00:00:00Z"}))
        self.assertEqual(self.expect(200, *w.org_ledger(w.merchant, **{"as_of": "2026-01-04T00:00:00Z"}))["entry_count"], 0)
        self.assertEqual(self.expect(200, *w.org_ledger(w.agent))["totals_by_currency"]["EUR"]["agent_delta"], "4.48")
        self.assertEqual(self.expect(200, *w.org_ledger(w.store))["entry_count"], 1)
        self.expect(400, *w.org_ledger(w.merchant, attribution_mode="WHATEVER"))
        self.expect(404, *w.org_ledger("ORG_NOPE"))
        for actor in (w.merchant, w.agent, "HQ"):
            self.expect(200, *w.org_ledger(w.merchant, actor=actor), note=str(actor))
        for actor in (w.store, other.merchant, other.agent, w.rider):
            self.expect(403, *w.org_ledger(w.merchant, actor=actor), note=str(actor))

    def test_attribution_modes_after_store_transfer(self):
        a, b = self.w, World(self.c, suffix="_RT", tiers=ONE_TIER)
        self.expect(200, *a.create("O_T"))
        self.expect(200, *a.complete("O_T"))
        self.expect(200, *self.c.post("/api/v1/orgs/upsert", {
            "change_id": "MOVE_RP", "node_id": a.store, "node_type": "STORE", "parent_id": b.merchant, "country": a.country,
            "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z", "metadata": {},
        }))
        self.assertEqual(self.expect(200, *org_ledger_in_mode(self.c, a.merchant, "OCCURRENCE"))["entry_count"], 1)
        self.assertEqual(self.expect(200, *org_ledger_in_mode(self.c, b.merchant, "OCCURRENCE"))["entry_count"], 0)
        self.assertEqual(self.expect(200, *org_ledger_in_mode(self.c, b.merchant, "CURRENT"))["entry_count"], 1)   # 门店现归 B
        self.assertEqual(self.expect(200, *org_ledger_in_mode(self.c, a.merchant, "CURRENT"))["entry_count"], 0)
        self.assertEqual(self.expect(200, *org_ledger_in_mode(self.c, a.agent, "CURRENT"))["entry_count"], 0)
        self.assertEqual(self.expect(200, *org_ledger_in_mode(self.c, b.agent, "CURRENT"))["entry_count"], 1)
        self.assertEqual(self.expect(200, *org_ledger_in_mode(self.c, a.store, "CURRENT"))["entry_count"], 1)

    def test_rider_statement(self):
        w = self.w
        self.expect(200, *w.create("O_S1"))
        self.expect(200, *w.complete("O_S1"))
        self.expect(200, *w.create("O_S2"))
        self.expect(200, *w.cancel("O_S2", "RIDER_PICKED_UP", "MERCHANT"))                   # 空跑补偿 5.00
        self.expect(200, *w.create("O_S3"))
        self.expect(200, *w.cancel("O_S3", "BEFORE_ACCEPT", "CUSTOMER"))                     # 无补偿
        statement = self.expect(200, *w.statement())
        self.assertEqual(statement, {
            "ok": True, "rider_id": w.rider, "currency": "EUR", "period": None, "as_of": None,
            "pending_balance": "11.50", "settled_balance": "0.00", "total_earned": "11.50",
            "completed_orders_count": 1, "cancelled_comp_count": 1,
        })
        self.expect(200, *w.release("REL_S", "2026-01-10T00:00:00Z"))
        statement = self.expect(200, *w.statement())
        self.assertEqual((statement["pending_balance"], statement["settled_balance"], statement["total_earned"]), ("0.00", "11.50", "11.50"))
        self.assertEqual(self.expect(200, *w.statement(**{"as_of": "2026-01-05T12:20:00Z"}))["total_earned"], "5.00")
        self.assertEqual(self.expect(200, *w.statement(period="2026-02"))["total_earned"], "0.00")
        for actor in (w.rider, w.agent, "HQ"):
            self.expect(200, *w.statement(actor=actor), note=str(actor))
        self.expect(403, *w.statement(actor=w.merchant))
        self.expect(403, *w.statement(actor=w.store))
        self.expect(404, *w.statement("RIDER_NOPE"))

    def test_invoice_preview(self):
        w = self.w
        self.expect(200, *w.create("O_I"))
        self.expect(200, *w.complete("O_I"))
        invoice = self.expect(200, *w.invoice())
        self.assertEqual(invoice, {
            "ok": True, "merchant_id": w.merchant, "period": "2026-01", "currency": "EUR", "as_of": None,
            "gross_customer_paid": "125.90", "total_tax": "8.90",
            "tax_by_category": {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"},
            "value_added_fees_ex_tax": "0.00", "value_added_tax": "0.00", "net_merchant_revenue": "87.36",
        })
        self.expect(200, *w.vas("V_I"))
        self.expect(200, *w.refund("O_I", "R_I", "FOOD_QUALITY", line_refunds=[("L1", "53.50")]))
        invoice = self.expect(200, *w.invoice())
        self.assertEqual({key: invoice[key] for key in (
            "gross_customer_paid", "total_tax", "tax_by_category", "value_added_fees_ex_tax", "value_added_tax", "net_merchant_revenue",
        )}, {
            "gross_customer_paid": "72.40", "total_tax": "5.40", "tax_by_category": {"FOOD": "3.50", "BEVERAGE": "1.90", "PACKAGING": "0.00"},
            "value_added_fees_ex_tax": "100.00", "value_added_tax": "19.00", "net_merchant_revenue": "48.36",
        })
        self.assertEqual(self.expect(200, *w.invoice(**{"as_of": "2026-01-11T00:00:00Z"}))["net_merchant_revenue"], "87.36")
        for actor in (w.merchant, w.agent, "HQ"):
            self.expect(200, *w.invoice(actor=actor), note=str(actor))
        self.expect(403, *w.invoice(actor=w.store))
        self.expect(400, *self.c.get(f"/api/v1/merchants/{w.merchant}/invoices/preview?currency=EUR"))
        self.expect(404, *self.c.get("/api/v1/merchants/MERCH_NOPE/invoices/preview?period=2026-01&currency=EUR"))

