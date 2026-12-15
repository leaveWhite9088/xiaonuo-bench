# -*- coding: utf-8 -*-
"""第 1 轮功能边界自测（一）：完单定价与取消责任裁定。"""
from __future__ import annotations

import random
from decimal import Decimal

from selftests.fixtures import (
    CANCEL_PREPARING_SPLITS, CANCELLED, COMPLETED, COMPLETED_REC, CONTRACT_SPLITS, T0, ZERO_SPLITS, SPLIT_KEYS, World,
    food, money,
)
from selftests.harness import ServerTestCase, balance, explain


def five_party_sum(splits: dict) -> Decimal:
    return sum((Decimal(splits[key]) for key in SPLIT_KEYS[1:]), Decimal(0))


class PricingTestCase(ServerTestCase):
    def assert_conserved(self, splits: dict, note: str = "") -> None:
        self.assertEqual(five_party_sum(splits), Decimal(splits["customer_paid"]), f"{note} 五方不守恒: {splits}")

    def assertLedgerConserved(self, order_id: str) -> None:
        for entry in explain(self.c, order_id)["ledger_entries"]:
            total = sum((Decimal(entry[f"{party}_delta"]) for party in ("merchant", "platform", "agent", "rider", "tax")), Decimal(0))
            self.assertEqual(total, Decimal(entry["customer_cash_delta"]), f"{order_id} 分录 {entry['entry_id']} 不守恒")


def beverage(price="10.00"):
    return {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": str(price), "qty": 1}


def packaging(price="2.00"):
    return {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": str(price), "qty": 1}


class CompletionPricingTest(PricingTestCase):
    def test_contract_completion_example(self):
        w = World(self.c)
        body = self.expect(200, *w.create("ORD_1001", event_id="EVT_ORD_1001"))
        self.assertEqual({k: body[k] for k in ("ok", "order_id", "duplicate", "status")},
                         {"ok": True, "order_id": "ORD_1001", "duplicate": False, "status": "CREATED"})

        cmp = self.expect(200, *w.complete("ORD_1001", event_id="EVT_CMP_1001"))
        self.assertEqual(cmp["splits"], CONTRACT_SPLITS)
        self.assertEqual((cmp["status"], cmp["duplicate"], cmp["settlement_currency"]), ("COMPLETED", False, "EUR"))
        self.assert_conserved(cmp["splits"])

        exp = explain(self.c, "ORD_1001")
        self.assertEqual((exp["status"], exp["funds_stage"], exp["as_of"]), ("COMPLETED", "PENDING", None))
        self.assertEqual((exp["settlement_currency"], exp["fx_rate_used"], exp["rule_id_used"]),
                         ("EUR", "1.0000", "RULE_DE_V1"))
        self.assertEqual(exp["attribution"], {
            "store_id": "STORE_DE", "merchant_id_at_occurrence": "MERCH_DE", "agent_id_at_occurrence": "AGENT_DE",
            "current_merchant_id": "MERCH_DE", "current_agent_id": "AGENT_DE",
        })
        self.assertEqual(exp["tax_breakdown"], {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"})
        self.assertEqual(exp["net_splits"], CONTRACT_SPLITS)

        self.assertEqual(len(exp["ledger_entries"]), 1)
        entry = exp["ledger_entries"][0]
        self.assertEqual({k: entry[k] for k in (
            "entry_id", "order_id", "entry_type", "period", "currency", "merchant_id", "agent_id", "rider_id",
            "merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta",
            "occurred_at", "recorded_at", "explanation",
        )}, {
            "entry_id": "LE_0001", "order_id": "ORD_1001", "entry_type": "SETTLEMENT", "period": "2026-01",
            "currency": "EUR", "merchant_id": "MERCH_DE", "agent_id": "AGENT_DE", "rider_id": "RIDER_DE",
            "merchant_delta": "87.36", "platform_delta": "18.66", "agent_delta": "4.48", "rider_delta": "6.50",
            "tax_delta": "8.90", "customer_cash_delta": "125.90", "occurred_at": COMPLETED,
            "recorded_at": COMPLETED_REC, "explanation": "Order completion settlement",
        })
        self.assertEqual((entry["funds_stage"], entry["due_at"]), ("PENDING", "2026-01-08T12:35:00Z"))

        # 完单后进入担保池：pending 有钱、available 不含 pending
        self.assertEqual(balance(self.c, "MERCH_DE"), {
            "ok": True, "entity_id": "MERCH_DE", "currency": "EUR", "as_of": None,
            "pending_balance": "87.36", "settled_balance": "0.00", "frozen_balance": "0.00", "debt_balance": "0.00",
            "withdrawn_total": "0.00", "pending_withdrawal": "0.00", "available_balance": "0.00",
        })
        self.assertEqual(balance(self.c, "RIDER_DE")["pending_balance"], "6.50")
        self.assertEqual(balance(self.c, "AGENT_DE")["pending_balance"], "4.48")

        rel = self.expect(200, *w.release("REL_20260110", "2026-01-10T00:00:00Z"))
        self.assertEqual({k: rel[k] for k in ("ok", "release_id", "released_orders_count")},
                         {"ok": True, "release_id": "REL_20260110", "released_orders_count": 1})
        exp = explain(self.c, "ORD_1001")
        self.assertEqual(exp["funds_stage"], "RELEASED")
        self.assertEqual((exp["ledger_entries"][0]["funds_stage"], exp["ledger_entries"][0]["release_id"]),
                         ("RELEASED", "REL_20260110"))
        merch = balance(self.c, "MERCH_DE")
        self.assertEqual((merch["pending_balance"], merch["settled_balance"], merch["available_balance"]),
                         ("0.00", "87.36", "87.36"))

    def test_contract_cancellation_example(self):
        w = World(self.c)
        self.expect(200, *w.create("ORD_1002"))
        body = self.expect(200, *w.cancel("ORD_1002", "PREPARING", "CUSTOMER", event_id="EVT_CAN_1002"))
        self.assertEqual(body["status"], "CANCELLED")
        self.assertEqual(body["splits"], CANCEL_PREPARING_SPLITS)
        self.assert_conserved(body["splits"])
        exp = explain(self.c, "ORD_1002")
        self.assertEqual((exp["status"], exp["funds_stage"]), ("CANCELLED", "PENDING"))
        self.assertEqual(exp["net_splits"], CANCEL_PREPARING_SPLITS)
        self.assertEqual(balance(self.c, "MERCH_DE")["pending_balance"], "26.21")
        self.assertEqual(balance(self.c, "RIDER_DE")["pending_balance"], "0.00")

    def test_exclusive_tax_computed_per_line_when_not_charged(self):
        w = World(self.c, tax_mode="EXCLUSIVE")
        lines = [food("100.00"), beverage(), packaging()]
        self.expect(200, *w.create("O_EX", lines=lines))
        cmp = self.expect(200, *w.complete("O_EX"))
        # 商品 112.00 + 价外税 7.00/1.90/0.00 + 配送 5.00：计佣基数同为 112.00，五方结果与含税口径完全一致
        self.assertEqual(cmp["splits"], CONTRACT_SPLITS)
        self.assertEqual(explain(self.c, "O_EX")["tax_breakdown"], {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"})

    def test_exclusive_tax_uses_explicit_tax_charged(self):
        w = World(self.c, tax_mode="EXCLUSIVE")
        lines = [food("100.00")]
        self.expect(200, *w.create("O_TX", lines=lines, tax_charged="6.50"))
        cmp = self.expect(200, *w.complete("O_TX"))
        self.assertEqual(cmp["splits"], {
            "customer_paid": "111.50", "merchant_net": "78.00", "platform_net": "16.50",
            "agent_net": "4.00", "rider_net": "6.50", "tax_amount": "6.50",
        })
        self.assert_conserved(cmp["splits"])
        # customer_paid 与「商品 + 实收税 + 配送费」不一致 → 400
        self.expect(400, *w.create("O_BAD", lines=lines, tax_charged="6.50", customer_paid="112.49"))
        self.expect(404, *self.c.get("/api/v1/orders/O_BAD/explain"))

    def test_zero_decimal_currency_outputs_integers(self):
        w = World(self.c, suffix="_JP", currency="JPY", decimals=0, default_tax_rate="0.10",
                  category_tax_rates={"FOOD": "0.08", "BEVERAGE": "0.10"}, platform_rate="0.15", agent_rate="0.05")
        lines = [food("3750"), {"line_id": "L2", "sku": "TEA", "category": "BEVERAGE", "unit_price": "1005", "qty": 1}]
        self.expect(200, *w.create("O_JP", lines=lines, fee="500", base="400", distance="100"))
        cmp = self.expect(200, *w.complete("O_JP"))
        # 含税剥离：3750/1.08=3472(税 278)，1005/1.10=914(税 91)；金牌激励 40；全部 0 位小数
        self.assertEqual(cmp["splits"], {
            "customer_paid": "5255", "merchant_net": "3509", "platform_net": "618",
            "agent_net": "219", "rider_net": "540", "tax_amount": "369",
        })
        self.assertEqual(cmp["settlement_currency"], "JPY")
        self.assertEqual(balance(self.c, "MERCH_JP", currency="JPY")["pending_balance"], "3509")
        self.assertEqual(balance(self.c, "MERCH_JP", currency="JPY")["available_balance"], "0")

    def test_rounding_is_half_up(self):
        w = World(self.c, category_tax_rates={}, default_tax_rate="0.00", platform_rate="0.5", agent_rate="0.00")
        self.expect(200, *w.create("O_R", lines=[food("0.125")], fee="0.00", base="0.00", distance="0.00", rider=""))
        cmp = self.expect(200, *w.complete("O_R", rider=""))
        # 0.125 → 0.13；0.13×0.5=0.065 → 0.07（银行家舍入会得到 0.06）
        self.assertEqual(cmp["splits"], {
            "customer_paid": "0.13", "merchant_net": "0.06", "platform_net": "0.07",
            "agent_net": "0.00", "rider_net": "0.00", "tax_amount": "0.00",
        })

    def test_gold_bonus_rate_override(self):
        w = World(self.c, ext_config={"gold_rider_bonus_rate": "0.15"})
        self.expect(200, *w.create("O_G"))
        cmp = self.expect(200, *w.complete("O_G"))
        self.assertEqual(cmp["splits"], {
            "customer_paid": "125.90", "merchant_net": "87.36", "platform_net": "18.41",
            "agent_net": "4.48", "rider_net": "6.75", "tax_amount": "8.90",
        })

    def test_rider_tier_variants(self):
        w = World(self.c)
        for rider_id, tier in (("R_STD", "STANDARD"), ("R_NEW", "NEWBIE")):
            self.expect(200, *self.c.post("/api/v1/riders/upsert", {
                "rider_id": rider_id, "agent_id": w.agent, "country": "DE", "tier": tier,
                "effective_from": T0, "recorded_at": T0,
            }))
        for index, rider_id in enumerate(("R_STD", "R_NEW", "NEVER_REGISTERED")):
            self.expect(200, *w.create(f"O_T{index}", rider=rider_id))
            cmp = self.expect(200, *w.complete(f"O_T{index}", rider=rider_id))
            # 非金牌：基础 5.00 + 距离 1.00，无激励
            self.assertEqual((cmp["splits"]["rider_net"], cmp["splits"]["platform_net"]), ("6.00", "19.16"))

    def test_platform_absorbs_subsidy_and_keeps_delivery_margin(self):
        w = World(self.c)
        # 骑手应得 8.50 > 顾客实付配送费 2.00：差额 6.50 由平台补贴吸收
        self.expect(200, *w.create("O_SUB", fee="2.00", distance="3.00"))
        cmp = self.expect(200, *w.complete("O_SUB"))
        self.assertEqual(cmp["splits"], {
            "customer_paid": "122.90", "merchant_net": "87.36", "platform_net": "13.66",
            "agent_net": "4.48", "rider_net": "8.50", "tax_amount": "8.90",
        })
        # 骑手应得 3.00 < 顾客实付配送费 8.00：配送费差 5.00 归平台
        self.expect(200, *w.create("O_MRG", fee="8.00", base="3.00", distance="0.00", rider="R_PLAIN"))
        cmp = self.expect(200, *w.complete("O_MRG", rider="R_PLAIN"))
        self.assertEqual(cmp["splits"], {
            "customer_paid": "128.90", "merchant_net": "87.36", "platform_net": "25.16",
            "agent_net": "4.48", "rider_net": "3.00", "tax_amount": "8.90",
        })

    def test_completing_rider_in_request_overrides_order_rider(self):
        w = World(self.c)
        self.expect(200, *w.create("O_SW", rider="R_PLAIN"))
        cmp = self.expect(200, *w.complete("O_SW", rider=w.rider))      # 实际由金牌骑手送达
        self.assertEqual(cmp["splits"]["rider_net"], "6.50")
        self.assertEqual(explain(self.c, "O_SW")["ledger_entries"][0]["rider_id"], w.rider)
        self.assertEqual(balance(self.c, "R_PLAIN")["pending_balance"], "0.00")
        self.assertEqual(balance(self.c, w.rider)["pending_balance"], "6.50")

    def test_fx_converted_order_settles_in_rule_currency(self):
        w = World(self.c)                                               # 结算币种 EUR
        usd_lines = [food("100.00")]
        expected = w.expected_completion(usd_lines, fx="0.90", fee="10.00", base="10.00", distance="0.00")
        # 订单币种 USD：含税 100.00 + 配送 10.00；按 fx 0.90 折算到 EUR 后守恒
        self.expect(200, *w.create("O_FX", lines=usd_lines, fee="10.00", base="10.00", distance="0.00",
                                   order_currency="USD", fx_rate="0.90"))
        cmp = self.expect(200, *w.complete("O_FX"))
        self.assertEqual(cmp["splits"], money(expected))
        self.assert_conserved(cmp["splits"])
        self.assertEqual(explain(self.c, "O_FX")["fx_rate_used"], "0.9000")
        # 币种不同却没给汇率 → 400
        self.expect(400, *w.create("O_FX2", lines=usd_lines, fee="10.00", base="10.00", distance="0.00",
                                   order_currency="USD"))

    def test_oracle_matches_random_orders(self):
        rng = random.Random(20260123)
        checked = 0
        for mode in ("INCLUSIVE", "EXCLUSIVE"):
            w = World(self.c, suffix=f"_{mode[:2]}", tax_mode=mode)
            for index in range(20):
                lines = []
                for line_no in range(rng.randint(1, 4)):
                    lines.append({
                        "line_id": f"L{line_no}", "sku": "X",
                        "category": rng.choice(["FOOD", "BEVERAGE", "PACKAGING", "OTHER"]),
                        "unit_price": f"{rng.randint(1, 9999) / 100:.2f}", "qty": rng.randint(1, 5),
                    })
                fee, base, dist = (f"{rng.randint(0, 900) / 100:.2f}" for _ in range(3))
                tier = rng.choice(["GOLD", "STANDARD", "NEWBIE"])
                rider = w.rider if tier == "GOLD" else f"R_{mode[:2]}_{tier}"
                if tier != "GOLD":
                    status, body = self.c.post("/api/v1/riders/upsert", {
                        "rider_id": rider, "agent_id": w.agent, "country": w.country, "tier": tier,
                        "effective_from": T0, "recorded_at": T0,
                    })
                    self.expect(200, status, body)                # 同一骑手重复注册是幂等的
                tax_charged = rng.choice([None, "0.00", "3.33"]) if mode == "EXCLUSIVE" else None
                order_id = f"O_{mode[:2]}_{index}"
                self.expect(200, *w.create(order_id, lines=lines, fee=fee, base=base, distance=dist, rider=rider,
                                           tax_charged=tax_charged))
                cmp = self.expect(200, *w.complete(order_id, rider=rider))
                expected = w.expected_completion(lines, tier=tier, fee=fee, base=base, distance=dist, tax_charged=tax_charged)
                self.assertEqual(cmp["splits"], money(expected), f"{mode} 用例 {lines} fee={fee} base={base}")
                self.assert_conserved(cmp["splits"], mode)
                self.assertEqual(explain(self.c, order_id)["net_splits"], cmp["splits"])
                self.assertLedgerConserved(order_id)
                checked += 1
        self.assertEqual(checked, 40)


class CancellationPolicyTest(PricingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.world = World(self.c)

    def settle_cancel(self, order_id: str, stage: str, fault: str, at=CANCELLED) -> dict:
        self.expect(200, *self.world.create(order_id))
        body = self.expect(200, *self.world.cancel(order_id, stage, fault, at=at))
        self.assertEqual(body["status"], "CANCELLED")
        self.assert_conserved(body["splits"], f"{stage}/{fault}")
        self.assertLedgerConserved(order_id)
        return body

    def test_full_refund_matrix(self):
        cases = [("BEFORE_ACCEPT", "CUSTOMER"), ("BEFORE_ACCEPT", "MERCHANT"), ("BEFORE_ACCEPT", "PLATFORM"),
                 ("PREPARING", "PLATFORM"), ("RIDER_PICKED_UP", "PLATFORM"), ("PREPARING", "MERCHANT")]
        for index, (stage, fault) in enumerate(cases):
            with self.subTest(stage=stage, fault=fault):
                order_id = f"O_ZERO_{index}"
                body = self.settle_cancel(order_id, stage, fault)
                self.assertEqual(body["splits"], ZERO_SPLITS)
                exp = explain(self.c, order_id)
                self.assertEqual((exp["status"], exp["net_splits"]), ("CANCELLED", ZERO_SPLITS))
                self.assertEqual({key: exp["ledger_entries"][0][key] for key in
                                  ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")},
                                 {key: "0.00" for key in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")})
        self.assertEqual(balance(self.c, self.world.merchant)["pending_balance"], "0.00")
        self.assertEqual(balance(self.c, self.world.rider)["pending_balance"], "0.00")

    def test_merchant_fault_after_pickup_pays_rider_trip_fee(self):
        body = self.settle_cancel("O_MF", "RIDER_PICKED_UP", "MERCHANT")
        # 顾客全额退款；金牌骑手空跑只拿基础费 5.00（不含激励与附加费），由商家赔付 → 商家记负、骑手记正
        self.assertEqual(body["splits"], {
            "customer_paid": "0.00", "merchant_net": "-5.00", "platform_net": "0.00",
            "agent_net": "0.00", "rider_net": "5.00", "tax_amount": "0.00",
        })
        self.assertEqual(balance(self.c, self.world.merchant)["pending_balance"], "-5.00")
        self.assertEqual(balance(self.c, self.world.rider)["pending_balance"], "5.00")
        self.expect(200, *self.world.release("REL_MF", "2026-01-10T00:00:00Z"))
        merch = balance(self.c, self.world.merchant)
        # 第 2 轮起扣穿的部分转入欠款池：已入账与可用都不为负
        self.assertEqual((merch["pending_balance"], merch["settled_balance"], merch["debt_balance"], merch["available_balance"]),
                         ("0.00", "0.00", "5.00", "0.00"))
        self.assertEqual(balance(self.c, self.world.rider)["available_balance"], "5.00")

    def test_customer_fault_preparing_withholds_30_percent(self):
        body = self.settle_cancel("O_CP", "PREPARING", "CUSTOMER")
        self.assertEqual(body["splits"], CANCEL_PREPARING_SPLITS)
        self.assertEqual(explain(self.c, "O_CP")["tax_breakdown"], {"FOOD": "2.10", "BEVERAGE": "0.57", "PACKAGING": "0.00"})

    def test_customer_fault_picked_up_withholds_half_and_delivery(self):
        body = self.settle_cancel("O_CU", "RIDER_PICKED_UP", "CUSTOMER")
        # 留存 50%：商品含税 60.45（净 56.00 + 税 4.45）+ 配送费 5.00 全额不退；骑手照拿 6.50
        self.assertEqual(body["splits"], {
            "customer_paid": "65.45", "merchant_net": "43.68", "platform_net": "8.58",
            "agent_net": "2.24", "rider_net": "6.50", "tax_amount": "4.45",
        })
        self.assertEqual(explain(self.c, "O_CU")["tax_breakdown"], {"FOOD": "3.50", "BEVERAGE": "0.95", "PACKAGING": "0.00"})
        self.assertEqual(balance(self.c, self.world.rider)["pending_balance"], "6.50")

    def test_customer_fault_exclusive_tax_retained_proportionally(self):
        w = World(self.c, suffix="_EX", tax_mode="EXCLUSIVE")
        self.expect(200, *w.create("O_EXC", lines=[food("100.00"), beverage(), packaging()]))
        body = self.expect(200, *w.cancel("O_EXC", "PREPARING", "CUSTOMER"))
        # 价外税同比例留存：净 33.60 + 税 2.67
        self.assertEqual(body["splits"], CANCEL_PREPARING_SPLITS)
        self.assertEqual(explain(self.c, "O_EXC")["tax_breakdown"], {"FOOD": "2.10", "BEVERAGE": "0.57", "PACKAGING": "0.00"})

    def test_terminal_events_are_mutually_exclusive(self):
        w = self.world
        self.expect(200, *w.create("O_DONE"))
        self.expect(200, *w.complete("O_DONE"))
        self.expect(409, *w.cancel("O_DONE", "PREPARING", "CUSTOMER"))
        self.expect(200, *w.create("O_GONE"))
        self.expect(200, *w.cancel("O_GONE", "PREPARING", "CUSTOMER"))
        self.expect(409, *w.complete("O_GONE"))
        # 被拒的终态事件不留下任何账务痕迹
        self.assertEqual(len(explain(self.c, "O_GONE")["ledger_entries"]), 1)
        self.assertEqual(len(explain(self.c, "O_DONE")["ledger_entries"]), 1)

    def test_cancelled_order_does_not_count_toward_merchant_gmv(self):
        w = World(self.c, suffix="_TIER", tiers=[
            {"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
        ])
        # 完单 100.00 命中首档；取消单留存 30.00 不计入“已完成订单”累计
        self.expect(200, *w.create("O_A", lines=[food("107.00")]))
        self.expect(200, *w.complete("O_A"))
        self.expect(200, *w.create("O_B", lines=[food("107.00")]))
        self.expect(200, *w.cancel("O_B", "PREPARING", "CUSTOMER"))
        self.expect(200, *w.create("O_C", lines=[food("107.00")]))
        cmp = self.expect(200, *w.complete("O_C"))
        # O_C 之前累计 100.00 → 二档：佣金 14% / 3%；platform_net 还要叠加配送费差 5.00 − 6.50
        self.assertEqual((cmp["splits"]["platform_net"], cmp["splits"]["agent_net"], cmp["splits"]["merchant_net"]),
                         ("12.50", "3.00", "83.00"))
