# -*- coding: utf-8 -*-
"""第 2 轮功能边界自测（一）：专属协议与超额累进抽成、联合券三方分摊与活动预算。"""
from __future__ import annotations

from decimal import Decimal

from selftests.fixtures import T0, World, food
from selftests.harness import ServerTestCase, explain

ONE_TIER = [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}]


def splits(merchant: str, platform: str, agent: str, tax: str, *, customer: str, rider: str = "6.50") -> dict:
    return {"customer_paid": customer, "merchant_net": merchant, "platform_net": platform,
            "agent_net": agent, "rider_net": rider, "tax_amount": tax}


class ProgressiveCommissionTest(ServerTestCase):
    def test_task_example_9000_then_3000(self):
        # TASK_ROUND2 原例：[0,10000) 收 18%+4%、[10000,∞) 收 14%+3%；此前累计 9000，本单 3000 → 前 1000 一档、后 2000 二档
        tiers = [{"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                 {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}]
        w = World(self.c, suffix="_PG", tiers=tiers)
        self.expect(200, *w.create("PG_1", lines=[food("9630.00")]))            # 不含税 9000
        first = self.expect(200, *w.complete("PG_1"))
        self.assertEqual((first["splits"]["platform_net"], first["splits"]["agent_net"]), ("1618.50", "360.00"))
        self.expect(200, *w.create("PG_2", lines=[food("3210.00")]))            # 不含税 3000
        second = self.expect(200, *w.complete("PG_2"))
        self.assertEqual(second["splits"], splits("2440.00", "458.50", "100.00", "210.00", customer="3215.00"))

    def test_single_order_straddling_bracket(self):
        tiers = [{"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                 {"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}]
        w = World(self.c, suffix="_SB", tiers=tiers)
        self.expect(200, *w.create("S1", lines=[food("267.50")]))               # 不含税 250：100×18%+4%，150×14%+3%
        first = self.expect(200, *w.complete("S1"))
        self.assertEqual(first["splits"], splits("202.50", "37.50", "8.50", "17.50", customer="272.50"))
        self.expect(200, *w.create("S2", lines=[food("53.50")]))                # 起点 250，整单落在二档
        second = self.expect(200, *w.complete("S2"))
        self.assertEqual(second["splits"], splits("41.50", "5.50", "1.50", "3.50", customer="58.50"))
        # 跨月重新累计
        self.expect(200, *w.create("S3", lines=[food("53.50")], ordered_at="2026-02-01T12:00:00Z", recorded_at="2026-02-01T12:00:02Z"))
        third = self.expect(200, *w.complete("S3", at="2026-02-01T13:00:00Z", recorded_at="2026-02-01T13:00:02Z"))
        self.assertEqual(third["splits"], splits("39.00", "7.50", "2.00", "3.50", customer="58.50"))

    def test_contract_priority_and_versioning(self):
        w = World(self.c, suffix="_CT", tiers=ONE_TIER)
        merchant_tiers = [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.01"}]
        body = self.expect(200, *w.contract(w.merchant, "MERCHANT", merchant_tiers, delay_days=5))
        self.assertEqual(body, {"ok": True, "contract_id": body["contract_id"], "target_id": w.merchant, "duplicate": False})
        self.assertTrue(self.expect(200, *w.contract(w.merchant, "MERCHANT", merchant_tiers, delay_days=5))["duplicate"])
        self.expect(409, *w.contract(w.merchant, "MERCHANT", ONE_TIER, delay_days=5))            # 同一登记时间内容不同
        self.expect(400, *w.contract(w.merchant, "REGION", ONE_TIER))                            # 非法目标类型

        self.expect(200, *w.create("C_M"))
        cmp = self.expect(200, *w.complete("C_M"))
        self.assertEqual(cmp["splits"], splits("99.68", "9.70", "1.12", "8.90", customer="125.90"))
        self.assertEqual(explain(self.c, "C_M")["ledger_entries"][0]["due_at"], "2026-01-10T12:35:00Z")   # 担保 5 天

        # 门店协议优先于商家协议
        self.expect(200, *w.contract(w.store, "STORE", [
            {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.05", "agent_rate": "0.00"},
        ], delay_days=1))
        self.expect(200, *w.create("C_S"))
        cmp = self.expect(200, *w.complete("C_S"))
        self.assertEqual(cmp["splits"], splits("106.40", "4.10", "0.00", "8.90", customer="125.90"))
        self.assertEqual(explain(self.c, "C_S")["ledger_entries"][0]["due_at"], "2026-01-06T12:35:00Z")

        # 又登记一份门店协议（8% / 2%，担保 2 天，1 月 5 日 11:00 到期）：后登记者优先
        status, _ = self.c.post("/api/v1/contracts/override", {
            "contract_id": "CTR_STORE_B", "target_id": w.store, "target_type": "STORE", "commission_tiers": [
                {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.08", "agent_rate": "0.02"},
            ], "settlement_delay_days": 2, "effective_from": T0, "effective_to": "2026-01-05T11:00:00Z",
            "recorded_at": "2026-01-02T00:00:00Z",
        })
        self.expect(200, status, {})
        self.expect(200, *w.create("C_B", ordered_at="2026-01-05T10:00:00Z", recorded_at="2026-01-05T10:00:02Z"))
        cmp = self.expect(200, *w.complete("C_B", at="2026-01-05T10:30:00Z", recorded_at="2026-01-05T10:30:02Z"))
        self.assertEqual(cmp["splits"], splits("100.80", "7.46", "2.24", "8.90", customer="125.90"))
        self.assertEqual(explain(self.c, "C_B")["ledger_entries"][0]["due_at"], "2026-01-07T10:30:00Z")
        # B 到期后（右端点不含）回落到仍然生效的那份门店协议，而不是商家协议
        self.expect(200, *w.create("C_A"))
        cmp = self.expect(200, *w.complete("C_A"))
        self.assertEqual(cmp["splits"]["merchant_net"], "106.40")


class CouponTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_CP", tiers=ONE_TIER)

    def campaign_state(self, campaign_id: str, **query) -> dict:
        path = f"/api/v1/campaigns/{campaign_id}" + ("?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else "")
        return self.expect(200, *self.c.get(path))

    def test_bound_coupon_three_way_split_and_tax_base(self):
        w = self.w
        up = self.expect(200, *w.campaign("CAMP_A", platform="0.60", agent="0.10", merchant="0.30", allowed=["FOOD"]))
        self.assertEqual({k: up[k] for k in ("ok", "campaign_id", "budget_cap")}, {"ok": True, "campaign_id": "CAMP_A", "budget_cap": "1000.00"})
        bind = self.expect(200, *w.bind("CPN_A", "10.00", "CAMP_A"))
        self.assertEqual({k: bind[k] for k in ("ok", "coupon_id", "campaign_id", "status")},
                         {"ok": True, "coupon_id": "CPN_A", "campaign_id": "CAMP_A", "status": "ISSUED"})
        self.assertTrue(self.expect(200, *w.bind("CPN_A", "10.00", "CAMP_A"))["duplicate"])
        self.expect(409, *w.bind("CPN_A", "12.00", "CAMP_A"))

        self.expect(200, *w.create("O_CP", coupons=[{"coupon_id": "CPN_A"}], discount="10.00"))
        cmp = self.expect(200, *w.complete("O_CP"))
        # 商家自担 3.00 冲减 FOOD 计税对价（税 7.00 → 6.80），平台 / 代理各补贴 6.00 / 1.00；佣金按扣商家自担后的净额 109.20 计
        self.assertEqual(cmp["splits"], splits("85.17", "12.16", "3.37", "8.70", customer="115.90"))
        self.assertEqual(explain(self.c, "O_CP")["tax_breakdown"], {"FOOD": "6.80", "BEVERAGE": "1.90", "PACKAGING": "0.00"})
        state = self.campaign_state("CAMP_A")
        self.assertEqual({k: state[k] for k in ("budget_cap", "budget_used", "budget_remaining", "orders_count")},
                         {"budget_cap": "1000.00", "budget_used": "7.00", "budget_remaining": "993.00", "orders_count": 1})
        self.assertEqual({k: self.campaign_state("CAMP_A", as_of="2026-01-04T00:00:00Z")[k] for k in ("budget_used", "orders_count")},
                         {"budget_used": "0.00", "orders_count": 0})
        self.expect(404, *self.c.get("/api/v1/campaigns/NOPE"))
        # 已核销的券不能再用
        self.expect(409, *w.create("O_CP2", coupons=[{"coupon_id": "CPN_A"}], discount="10.00"))

    def test_inline_coupon_spreads_over_lines_with_closure(self):
        w = self.w
        inline = {"coupon_id": "CPN_INLINE", "discount_amount": "36.27", "platform_ratio": "0.50", "merchant_ratio": "0.50"}
        self.expect(200, *w.create("O_IN", coupons=[inline], discount="36.27"))
        cmp = self.expect(200, *w.complete("O_IN"))
        self.assertEqual(cmp["splits"], splits("74.25", "-2.49", "3.81", "7.56", customer="89.63"))
        self.assertEqual(explain(self.c, "O_IN")["tax_breakdown"], {"FOOD": "5.95", "BEVERAGE": "1.61", "PACKAGING": "0.00"})
        status, body = w.create("O_IN2", coupons=[inline], discount="36.27")
        self.assertEqual((status, body["error"]), (409, "COUPON_ALREADY_USED"))
        # 未预绑定又没给面额 → 400
        self.expect(400, *w.create("O_IN3", coupons=[{"coupon_id": "CPN_NAKED"}], discount="0"))

    def test_commission_base_mode_gross_ex_tax(self):
        w = World(self.c, suffix="_GX", tiers=ONE_TIER, ext_config={"commission_base_mode": "GROSS_EX_TAX"})
        self.expect(200, *w.campaign("CAMP_GX", platform="0.60", agent="0.10", merchant="0.30", allowed=["FOOD"]))
        self.expect(200, *w.bind("CPN_GX", "10.00", "CAMP_GX"))
        self.expect(200, *w.create("O_GX", coupons=[{"coupon_id": "CPN_GX"}], discount="10.00"))
        # 切换后佣金按券前原价的不含税净额 112.00 计
        cmp = self.expect(200, *w.complete("O_GX"))
        self.assertEqual(cmp["splits"], splits("84.56", "12.66", "3.48", "8.70", customer="115.90"))

    def test_budget_reserved_at_order_time_and_never_overdrawn(self):
        w = self.w
        self.expect(200, *w.campaign("CAMP_B", budget_cap="14.00", platform="0.60", agent="0.10", merchant="0.30"))
        for coupon in ("CPN_B1", "CPN_B2", "CPN_B3"):
            self.expect(200, *w.bind(coupon, "10.00", "CAMP_B"))
        self.expect(200, *w.create("O_B1", coupons=[{"coupon_id": "CPN_B1"}], discount="10.00"))
        self.expect(200, *w.create("O_B2", coupons=[{"coupon_id": "CPN_B2"}], discount="10.00"))
        self.assertEqual({k: self.campaign_state("CAMP_B")[k] for k in ("budget_used", "budget_remaining", "orders_count")},
                         {"budget_used": "14.00", "budget_remaining": "0.00", "orders_count": 2})
        status, body = w.create("O_B3", coupons=[{"coupon_id": "CPN_B3"}], discount="10.00")
        self.assertEqual((status, body["error"]), (409, "CAMPAIGN_BUDGET_EXHAUSTED"))
        self.expect(404, *self.c.get("/api/v1/orders/O_B3/explain"))                        # 拒单后整单不留痕
        self.assertEqual(self.campaign_state("CAMP_B")["orders_count"], 2)                  # 券也没被核销
        # 全额无责取消把预算还回来
        self.expect(200, *w.cancel("O_B1", "BEFORE_ACCEPT", "CUSTOMER"))
        self.assertEqual({k: self.campaign_state("CAMP_B")[k] for k in ("budget_used", "budget_remaining", "orders_count")},
                         {"budget_used": "7.00", "budget_remaining": "7.00", "orders_count": 1})
        created = self.expect(200, *w.create("O_B3", coupons=[{"coupon_id": "CPN_B3"}], discount="10.00"))
        self.assertFalse(created["duplicate"])
        self.expect(409, *w.create("O_B4", coupons=[{"coupon_id": "CPN_B3"}], discount="10.00"))  # 同一券不能两单并用

    def test_coupon_rejections(self):
        w = self.w
        self.expect(200, *w.campaign("CAMP_F", allowed=["FOOD"]))
        self.expect(200, *w.bind("CPN_EXP", "10.00", "CAMP_F", expires_at="2026-01-03T00:00:00Z"))
        status, body = w.create("O_EXP", coupons=[{"coupon_id": "CPN_EXP"}], discount="10.00")
        self.assertEqual((status, body["error"]), (409, "COUPON_EXPIRED"))

        self.expect(200, *w.campaign("CAMP_MIN", min_order="200.00"))
        self.expect(200, *w.bind("CPN_MIN", "10.00", "CAMP_MIN"))
        status, body = w.create("O_MIN", coupons=[{"coupon_id": "CPN_MIN"}], discount="10.00")
        self.assertEqual((status, body["error"]), (409, "CAMPAIGN_MIN_ORDER_NOT_MET"))

        self.expect(200, *w.bind("CPN_F", "10.00", "CAMP_F"))
        lines = [{"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1}]
        status, body = w.create("O_CAT", lines=lines, coupons=[{"coupon_id": "CPN_F"}], discount="10.00")
        self.assertEqual((status, body["error"]), (409, "COUPON_NOT_APPLICABLE"))
        self.assertEqual(self.campaign_state("CAMP_F")["orders_count"], 0)

        too_big = {"coupon_id": "CPN_BIG", "discount_amount": "2.50", "platform_ratio": "0.5", "merchant_ratio": "0.5",
                   "allowed_categories": ["PACKAGING"]}                         # 只能摊在 2.00 的餐盒行上 → 超过可分摊金额
        status, body = w.create("O_BIG", coupons=[too_big], discount="2.50")
        self.assertEqual((status, body["error"]), (409, "COUPON_EXCEEDS_ORDER"))
        self.expect(404, *self.c.get("/api/v1/orders/O_BIG/explain"))

        # 带券但 customer_paid 没扣折扣 / 三方比例不为 1 / 活动币种不符
        self.expect(200, *w.bind("CPN_V", "10.00", "CAMP_F"))
        self.expect(400, *w.create("O_PAID", coupons=[{"coupon_id": "CPN_V"}], customer_paid="125.90"))
        self.expect(400, *w.create("O_RATIO", coupons=[{"coupon_id": "CPN_R", "discount_amount": "5.00",
                                                        "platform_ratio": "0.5", "merchant_ratio": "0.4"}], discount="5.00"))
        # 活动币种在创建时不限制（可能先于国家规则创建），用到币种不符的订单上才拒绝
        self.expect(200, *w.campaign("CAMP_USD", currency="USD"))
        self.expect(200, *w.bind("CPN_USD", "10.00", "CAMP_USD"))
        status, body = w.create("O_USD", coupons=[{"coupon_id": "CPN_USD"}], discount="10.00")
        self.assertEqual((status, body["error"]), (400, "INVALID_REQUEST"))
        self.expect(400, *w.campaign("CAMP_SUM", platform="0.70", agent="0.10", merchant="0.30"))

    def test_inline_coupon_bound_to_campaign_inherits_ratios_and_categories(self):
        # 临时联合券直接挂活动：比例与限定品类都继承活动，并同样占用活动预算
        w = self.w
        self.expect(200, *w.campaign("CAMP_A", platform="0.60", agent="0.10", merchant="0.30", allowed=["FOOD"]))
        inline = {"coupon_id": "CPN_INLINE_A", "campaign_id": "CAMP_A", "discount_amount": "10.00"}
        self.expect(200, *w.create("O_IA", coupons=[inline], discount="10.00"))
        cmp = self.expect(200, *w.complete("O_IA"))
        self.assertEqual(cmp["splits"], splits("85.17", "12.16", "3.37", "8.70", customer="115.90"))
        self.assertEqual(self.campaign_state("CAMP_A")["budget_used"], "7.00")
        only_lines = [{"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1}]
        status, body = w.create("O_IA2", lines=only_lines, coupons=[{"coupon_id": "CPN_INLINE_B", "campaign_id": "CAMP_A",
                                                                    "discount_amount": "1.00", "agent_ratio": "0.10"}], discount="1.00")
        self.assertEqual((status, body["error"]), (409, "COUPON_NOT_APPLICABLE"))          # 沿用了活动“仅 FOOD”的限定

    def test_inline_coupon_with_only_merchant_ratio(self):
        # 只给商家出资比例：代理缺省 0，平台缺省“1 − 商家 − 代理”
        w = self.w
        inline = {"coupon_id": "CPN_M_ONLY", "discount_amount": "10.00", "merchant_ratio": "0.40"}
        self.expect(200, *w.create("O_MO", coupons=[inline], discount="10.00"))
        cmp = self.expect(200, *w.complete("O_MO"))
        self.assertEqual(cmp["splits"], splits("84.47", "11.99", "4.33", "8.61", customer="115.90"))
        status, body = w.create("O_BAD2", coupons=[{"coupon_id": "CPN_OVER", "discount_amount": "1.00", "merchant_ratio": "0.90",
                                                    "agent_ratio": "0.20"}], discount="1.00")
        self.assertEqual(status, 400)

    def test_zero_decimal_currency_campaign(self):
        w = World(self.c, suffix="_JP0", currency="JPY", decimals=0, default_tax_rate="0.08", category_tax_rates={"FOOD": "0.08"})
        up = self.expect(200, *w.campaign("CAMP_JP0", budget_cap="500", platform="0.60", agent="0.10", merchant="0.30"))
        self.assertEqual(up["budget_cap"], "500")
        self.expect(200, *w.bind("CPN_JP0", "100", "CAMP_JP0"))
        self.expect(200, *w.create("O_JP0", lines=[food("1080")], fee="0", base="0", distance="0",
                                   coupons=[{"coupon_id": "CPN_JP0"}], discount="100"))
        state = self.expect(200, *self.c.get("/api/v1/campaigns/CAMP_JP0"))
        self.assertEqual((state["currency"], state["budget_cap"], state["budget_used"], state["budget_remaining"]),
                         ("JPY", "500", "70", "430"))
        self.expect(200, *w.complete("O_JP0"))
        # 临时券挂到活动上才占用活动预算：800 × 60% = 480 > 剩余 430 → 当场拒单
        status, body = w.create("O_JP0B", lines=[food("1080")], fee="0", base="0", distance="0",
                                coupons=[{"coupon_id": "CPN_JP0C", "campaign_id": "CAMP_JP0", "discount_amount": "800",
                                          "platform_ratio": "0.6", "merchant_ratio": "0.4"}], discount="800")
        self.assertEqual((status, body["error"]), (409, "CAMPAIGN_BUDGET_EXHAUSTED"))

    def test_only_full_no_fault_cancel_restores_coupon(self):
        w = self.w
        self.expect(200, *w.campaign("CAMP_R"))
        cases = [("BEFORE_ACCEPT", "CUSTOMER", True), ("RIDER_PICKED_UP", "PLATFORM", True),
                 ("PREPARING", "MERCHANT", False), ("PREPARING", "CUSTOMER", False)]
        for index, (stage, fault, restored) in enumerate(cases):
            coupon = f"CPN_R{index}"
            self.expect(200, *w.bind(coupon, "10.00", "CAMP_R"))
            self.expect(200, *w.create(f"O_R{index}", coupons=[{"coupon_id": coupon}], discount="10.00"))
            before = self.campaign_state("CAMP_R")
            self.expect(200, *w.cancel(f"O_R{index}", stage, fault))
            after = self.campaign_state("CAMP_R")
            self.assertEqual(Decimal(after["budget_used"]) - Decimal(before["budget_used"]),
                             Decimal("-6.00") if restored else Decimal("0.00"), f"{stage}/{fault}")   # 平台 50% + 代理 10%
        # 顾客违约备餐中取消：留存 30% 同样按券后口径拆分（商家自担部分与补贴都按比例留存）
        # 10 元不限品类券摊到三行 8.85 / 0.99 / 0.16，商家自担 4.00、平台 5.00、代理 1.00
        exp = explain(self.c, "O_R3")
        self.assertEqual(exp["net_splits"], splits("25.34", "4.35", "0.99", "2.58", customer="33.26", rider="0.00"))
