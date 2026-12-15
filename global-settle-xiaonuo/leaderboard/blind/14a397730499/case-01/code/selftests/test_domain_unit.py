# -*- coding: utf-8 -*-
"""领域层单元测试（不起服务）：定点金额、双时间线、规则 / 协议模型、超额累进、联合券分摊、
取消裁定、五方守恒，以及“任意多次退款退满 100% 后五方剩余净额精确归零”的随机性质测试。"""
from __future__ import annotations

import random
import unittest
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core.errors import ApiError
from domain.commission import progressive_commission
from domain.contracts import parse_contract
from domain.coupons import CouponAllocation, CouponSpec, allocate_amount, split_coupon
from domain.order import FAULT_CUSTOMER, FAULT_MERCHANT, FAULT_PLATFORM, STAGES, parse_cancel_payload, parse_create_payload
from domain.pricing import (
    RiderPay, build_goods, cancellation_policy, expected_customer_paid, line_discounts, price_cancellation,
    price_completion, to_settlement_money,
)
from domain.refunds import (
    REASON_FOOD_QUALITY, REASON_GOODWILL, REASON_ORDER_ABORTED, RefundBasis, RefundState, parse_refund_payload, plan_refund,
)
from domain.rules import COMMISSION_BASE_MODES, EXCLUSIVE, INCLUSIVE, parse_rule
from domain.splits import OUTPUT_KEYS, ConservationError, FiveWaySplit

D = Decimal
CATEGORIES = ("FOOD", "BEVERAGE", "PACKAGING", "OTHER", None)
PARTY_KEYS = ("merchant", "platform", "agent", "rider", "tax", "customer_paid")

CONTRACT_LINES = [
    {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
    {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
    {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
]


def rule_payload(**overrides) -> dict:
    payload = {
        "rule_id": "R", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
        "settlement_delay_days": 3,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
        ],
        "annual_rebate_tiers": [{"min_annual_gmv": "50000.00", "rebate_rate": "0.02"}], "ext_config": {},
    }
    payload.update(overrides)
    return payload


def order_payload(lines, fee="5.00", base="5.00", distance="1.00", tax_charged=None, paid="0") -> dict:
    return {
        "event_id": "E", "channel": "APP", "order_id": "O", "country": "DE", "store_id": "S", "rider_id": "R",
        "order_currency": "EUR", "lines": lines, "tax_charged": tax_charged, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": fee, "rider_base_fee": base, "distance_surcharge": distance,
                             "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": paid, "fx_rate": None, "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z",
    }


def priced(rule, payload: dict, coupons: list[CouponSpec] | None = None, start=D(0), tier="GOLD"):
    """补齐 customer_paid 后返回 (money, goods, 完单定价结果)。"""
    money = to_settlement_money(parse_create_payload(payload), rule, m.ONE)
    gross = {line.line_id: line.gross for line in money.lines}
    category = {line.line_id: line.category for line in money.lines}
    discounts = line_discounts([split_coupon(spec, gross, category, money.decimals) for spec in (coupons or [])])
    payload = dict(payload, customer_paid=str(expected_customer_paid(money, rule, discounts)))
    money = to_settlement_money(parse_create_payload(payload), rule, m.ONE)
    goods = build_goods(money, rule, discounts)
    charge = progressive_commission(goods.base, start, rule.commission_tiers, money.decimals)
    return money, goods, price_completion(money, rule, goods, charge, tier)


def basis_of(plan) -> RefundBasis:
    return RefundBasis(
        goods=plan.full, customer_delivery_fee=plan.customer_delivery_fee, rider_total=plan.rider.total,
        customer_paid=plan.splits.customer_paid, platform_commission=plan.charge.platform,
        agent_commission=plan.charge.agent, decimals=plan.decimals,
    )


def refund(**fields):
    body = {"event_id": "x", "refund_id": "x", "reason": REASON_ORDER_ABORTED, "line_refunds": [],
            "refund_items_amount": "0.00", "refund_delivery_amount": "0.00", "refund_tax_amount": None,
            "total_refund_to_customer": "0.00", "fx_rate": "1", "refunded_at": "2026-01-12T10:00:00Z",
            "recorded_at": "2026-01-12T10:00:02Z"}
    body.update(fields)
    return parse_refund_payload(body)


class MoneyTest(unittest.TestCase):
    def test_parse_amount_accepts_decimal_strings_and_rejects_garbage(self):
        self.assertEqual(m.parse_amount("125.90", "x"), D("125.90"))
        self.assertEqual(m.parse_amount(5, "x"), D("5"))
        self.assertEqual(m.parse_amount(0.1, "x"), D("0.1"))
        for bad in ("-1", "1e5", "abc", "", None, True, "1,000.00"):
            with self.subTest(bad=bad), self.assertRaises(ApiError) as caught:
                m.parse_amount(bad, "x")
            self.assertEqual((caught.exception.status, caught.exception.code), (400, "INVALID_AMOUNT"))

    def test_quantize_fmt_and_rates(self):
        self.assertEqual(m.quantize(D("0.125"), 2), D("0.13"))
        self.assertEqual(m.quantize(D("-0.125"), 2), D("-0.13"))
        self.assertEqual(str(m.quantize(D("-0.001"), 2)), "0.00")
        self.assertEqual(m.fmt_money(D("3750"), 0), "3750")
        self.assertEqual(m.fmt_rate(D("1")), "1.0000")
        self.assertEqual(m.fmt_rate(D("7.123456")), "7.123456")
        with self.assertRaises(ApiError):
            m.parse_rate("1.01", "r")


class TimeutilTest(unittest.TestCase):
    def test_parse_and_keys(self):
        self.assertEqual(tu.fmt(tu.parse("2026-01-05T20:00:00+08:00")), "2026-01-05T12:00:00Z")
        self.assertEqual(tu.fmt(tu.parse("2026-01-05T12:00:00.123400Z")), "2026-01-05T12:00:00.1234Z")
        keys = [tu.key(tu.parse(stamp)) for stamp in (
            "2026-01-05T12:00:01Z", "2025-12-31T23:59:59Z", "2026-01-05T12:00:00.5Z", "2026-01-05T12:00:00Z")]
        self.assertEqual(sorted(keys), [keys[1], keys[3], keys[2], keys[0]])
        self.assertEqual(tu.fmt(tu.add_days(tu.parse("2026-01-30T12:35:00Z"), 3)), "2026-02-02T12:35:00Z")


class ModelTest(unittest.TestCase):
    def test_rule_lookups_and_overrides(self):
        rule = parse_rule(rule_payload())
        self.assertEqual((rule.tax_rate_for("FOOD"), rule.tax_rate_for("UNKNOWN"), rule.tax_rate_for(None)),
                         (D("0.07"), D("0.19"), D("0.19")))
        self.assertEqual(rule.commission_base_mode, COMMISSION_BASE_MODES[0])
        self.assertEqual(parse_rule(rule_payload(ext_config={"commission_base_mode": "GROSS_EX_TAX"})).commission_base_mode,
                         "GROSS_EX_TAX")
        only_rate = parse_rule({**rule_payload(), "default_tax_rate": None, "tax_rate": "0.07"})
        self.assertEqual(only_rate.default_tax_rate, D("0.07"))
        self.assertEqual(parse_rule(rule_payload(ext_config={"gold_rider_bonus_rate": "0.15"})).gold_rider_bonus_rate, D("0.15"))
        for overrides in ({"tax_mode": "BOTH"}, {"commission_tiers": []}, {"ext_config": {"commission_base_mode": "X"}}):
            with self.subTest(overrides=overrides), self.assertRaises(ApiError):
                parse_rule(rule_payload(**overrides))

    def test_contract_model(self):
        contract = parse_contract({
            "contract_id": "C1", "target_id": "M1", "target_type": "MERCHANT",
            "commission_tiers": [{"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.1", "agent_rate": "0.02"},
                                 {"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.15", "agent_rate": "0.03"}],
            "settlement_delay_days": 2, "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
        })
        self.assertEqual([tier.min_gmv for tier in contract.commission_tiers], [D("0.00"), D("100.00")])
        self.assertEqual(contract.settlement_delay_days, 2)
        with self.assertRaises(ApiError):
            parse_contract({"contract_id": "C2", "target_id": "X", "target_type": "REGION", "commission_tiers": [],
                            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})


class CommissionTest(unittest.TestCase):
    def test_progressive_segments(self):
        tiers = parse_rule(rule_payload()).commission_tiers
        charge = progressive_commission(D("3000"), D("9000"), tiers, 2)
        # 1000 按一档 18%/4%，2000 按二档 14%/3%：180+280 / 40+60
        self.assertEqual((charge.platform, charge.agent), (D("460.00"), D("100.00")))
        self.assertEqual([(seg["from"], seg["to"]) for seg in charge.segments],
                         [(D("9000"), D("10000")), (D("10000"), D("12000"))])
        self.assertEqual(progressive_commission(D("500"), D("0"), tiers, 2).platform, D("90.00"))
        self.assertEqual(progressive_commission(D("0"), D("5"), tiers, 2).segments, ())
        single = parse_rule(rule_payload(commission_tiers=[
            {"min_gmv": "0", "max_gmv": None, "platform_rate": "0.15", "agent_rate": "0.03"},
        ])).commission_tiers
        self.assertEqual(progressive_commission(D("333.33"), D("777"), single, 2).platform, D("50.00"))   # 49.9995 → 50.00


class CouponTest(unittest.TestCase):
    def test_allocate_amount_closes_exactly(self):
        parts = allocate_amount(D("36.27"), {"a": D("107.00"), "b": D("11.90"), "c": D("2.00")}, 2)
        self.assertEqual(parts, {"a": D("32.10"), "b": D("3.57"), "c": D("0.60")})
        self.assertEqual(sum(parts.values()), D("36.27"))

    def test_three_way_split_is_closed_and_non_negative(self):
        spec = CouponSpec("CPN", None, D("36.27"), D("0.50"), D("0.00"), D("0.50"), None)
        alloc = split_coupon(spec, {"L1": D("107.00"), "L2": D("11.90"), "L3": D("2.00")},
                             {"L1": "FOOD", "L2": "BEVERAGE", "L3": "PACKAGING"}, 2)
        self.assertEqual((alloc.merchant_share, alloc.agent_share, alloc.platform_share), (D("18.14"), D("0.00"), D("18.13")))
        self.assertEqual(alloc.lines, {"L1": (D("16.05"), D("16.05"), D("0.00")), "L2": (D("1.79"), D("1.78"), D("0.00")),
                                       "L3": (D("0.30"), D("0.30"), D("0.00"))})
        self.assertEqual(alloc, CouponAllocation.from_json(alloc.to_json()))

    def test_random_splits_conserve_and_never_go_negative(self):
        rng = random.Random(7)
        for _ in range(2000):
            merchant = D(rng.choice(["0", "0.00", "0.10", "0.3333", "0.5", "0.495", "0.505", "1"]))
            agent = D(rng.choice(["0", "0.005", "0.1", "0.495", "0.3333"]))
            platform = m.ONE - merchant - agent
            if platform < 0:
                continue
            discount = D(rng.randint(1, 500000)) / 1000
            gross = {f"L{i}": D(rng.randint(1, 200000)) / 100 for i in range(rng.randint(1, 6))}
            if discount > sum(gross.values()):
                continue
            allowed = rng.choice([None, ("FOOD",)])
            categories = {line: rng.choice(["FOOD", "BEVERAGE"]) for line in gross}
            if allowed:
                categories[next(iter(categories))] = "FOOD"
            try:
                alloc = split_coupon(CouponSpec("C", None, discount, platform, agent, merchant, allowed), gross, categories, 2)
            except ApiError as exc:                      # 折扣超过可分摊行的金额之和：必须拒绝而不是摊出负税基
                self.assertEqual((exc.status, exc.code), (409, "COUPON_EXCEEDS_ORDER"))
                continue
            # 券面额先量化到币种精度，三方份额之和严格等于量化后的面额
            self.assertEqual(alloc.merchant_share + alloc.agent_share + alloc.platform_share, m.quantize(discount, 2))
            for index, share in enumerate((alloc.merchant_share, alloc.platform_share, alloc.agent_share)):
                self.assertEqual(sum((parts[index] for parts in alloc.lines.values()), m.ZERO), share)
                self.assertTrue(all(parts[index] >= 0 for parts in alloc.lines.values()))
            for line_id, parts in alloc.lines.items():
                self.assertLessEqual(sum(parts), gross[line_id])

    def test_inapplicable_coupon_rejected(self):
        with self.assertRaises(ApiError) as caught:
            split_coupon(CouponSpec("C", None, D("5"), D("0.5"), D("0"), D("0.5"), ("FOOD",)),
                         {"L1": D("10")}, {"L1": "BEVERAGE"}, 2)
        self.assertEqual(caught.exception.status, 409)


class PolicyAndSplitTest(unittest.TestCase):
    def test_cancellation_policy(self):
        table = cancellation_policy
        for fault in (FAULT_CUSTOMER, FAULT_MERCHANT, FAULT_PLATFORM):
            self.assertTrue(table("BEFORE_ACCEPT", fault).restores_coupons)
        for stage in ("PREPARING", "RIDER_PICKED_UP"):
            self.assertTrue(table(stage, FAULT_PLATFORM).restores_coupons)
        self.assertFalse(table("RIDER_PICKED_UP", FAULT_MERCHANT).restores_coupons)
        self.assertEqual(table("RIDER_PICKED_UP", FAULT_MERCHANT).rider_pay, RiderPay.BASE_ONLY)
        self.assertEqual(table("PREPARING", FAULT_CUSTOMER).goods_retention_ratio, D("0.30"))
        self.assertEqual(table("RIDER_PICKED_UP", FAULT_CUSTOMER).rider_pay, RiderPay.FULL)

    def test_split_balance_rejects_non_conserving_inputs(self):
        with self.assertRaises(ConservationError):
            FiveWaySplit.balance(merchant=D("87.36"), platform=D("18.67"), agent=D("4.48"), rider=D("6.50"),
                                 tax=D("8.90"), customer_paid=D("125.90"))
        self.assertEqual(list(FiveWaySplit.zero_json(2)), [key for key, _ in OUTPUT_KEYS])
        with self.assertRaises(ApiError):
            parse_cancel_payload({"event_id": "x", "stage": "COOKING", "fault_party": "CUSTOMER",
                                  "cancelled_at": "2026-01-05T12:15:00Z"})


class PricingTest(unittest.TestCase):
    def test_contract_numbers_without_and_with_coupon(self):
        rule = parse_rule(rule_payload())
        money, goods, plan = priced(rule, order_payload(CONTRACT_LINES))
        self.assertEqual(plan.splits.to_json(2), {
            "customer_paid": "125.90", "merchant_net": "87.36", "platform_net": "18.66",
            "agent_net": "4.48", "rider_net": "6.50", "tax_amount": "8.90",
        })
        retained = goods.retained(D("0.30"), money.decimals)
        charge = progressive_commission(retained.base, plan.charge.start, rule.commission_tiers, money.decimals)
        cancel = price_cancellation(money, rule, goods, charge, "GOLD", "PREPARING", FAULT_CUSTOMER)
        self.assertEqual(cancel.splits.to_json(2), {
            "customer_paid": "36.27", "merchant_net": "26.21", "platform_net": "6.05",
            "agent_net": "1.34", "rider_net": "0.00", "tax_amount": "2.67",
        })
        # 平台 60% / 代理 10% / 商家 30% 的 10 元 FOOD 券：商家自担 3 元冲减计税对价，平台代理补贴 7 元
        coupon = CouponSpec("CPN", "CAMP", D("10.00"), D("0.60"), D("0.10"), D("0.30"), ("FOOD",))
        _, goods, plan = priced(rule, order_payload(CONTRACT_LINES), [coupon])
        self.assertEqual((goods.net, goods.tax, goods.subsidy_platform, goods.subsidy_agent),
                         (D("109.20"), D("8.70"), D("6.00"), D("1.00")))
        self.assertEqual(plan.splits.to_json(2), {
            "customer_paid": "115.90", "merchant_net": "85.17", "platform_net": "12.16",
            "agent_net": "3.37", "rider_net": "6.50", "tax_amount": "8.70",
        })
        gross_rule = parse_rule(rule_payload(ext_config={"commission_base_mode": "GROSS_EX_TAX"}))
        _, gross_goods, gross_plan = priced(gross_rule, order_payload(CONTRACT_LINES), [coupon])
        self.assertEqual((gross_goods.net, gross_goods.base), (D("109.20"), D("112.00")))
        self.assertEqual(gross_plan.splits.to_json(2)["merchant_net"], "84.56")
        # 价外税下商家自担折扣同样冲减税基：FOOD 税基 107.00 → 104.00，税额 7.49 → 7.28
        excl = parse_rule(rule_payload(tax_mode="EXCLUSIVE"))
        _, plain_goods, _ = priced(excl, order_payload(CONTRACT_LINES))
        _, excl_goods, _ = priced(excl, order_payload(CONTRACT_LINES), [coupon])
        self.assertEqual((plain_goods.net, plain_goods.tax), (D("120.90"), D("9.75")))
        self.assertEqual((excl_goods.net, excl_goods.tax, excl_goods.charged), (D("117.90"), D("9.54"), D("127.44")))

    def test_random_completions_and_cancellations_conserve(self):
        rng = random.Random(20260123)
        for _ in range(600):
            mode = rng.choice([INCLUSIVE, EXCLUSIVE])
            rule = parse_rule(rule_payload(
                tax_mode=mode, currency_decimals=rng.choice([0, 2, 3]), default_tax_rate=rng.choice(["0.00", "0.05", "0.19"]),
                category_tax_rates={category: rng.choice(["0.00", "0.07", "0.19"]) for category in CATEGORIES if category},
                commission_tiers=[
                    {"min_gmv": "0", "max_gmv": rng.choice([None, "500.00"]),
                     "platform_rate": rng.choice(["0.1", "0.18"]), "agent_rate": "0.04"},
                    {"min_gmv": "500.00", "max_gmv": None, "platform_rate": "0.1", "agent_rate": "0.01"},
                ],
            ))
            lines = [{"line_id": f"L{i}", "sku": "X", "category": rng.choice(CATEGORIES),
                      "unit_price": f"{rng.randint(1, 99999) / 10 ** rule.currency_decimals:.{rule.currency_decimals}f}",
                      "qty": rng.randint(1, 9)} for i in range(rng.randint(1, 5))]
            fee, base, dist = (f"{rng.randint(0, 5000) / 100:.2f}" for _ in range(3))
            coupons = None
            if rng.random() < 0.6 and rule.currency_decimals == 2:
                gross_total = sum(D(line["unit_price"]) * line["qty"] for line in lines)
                merchant = D(rng.choice(["0", "0.25", "0.5", "0.75", "1"]))
                agent = D(rng.choice(["0", "0.1", "0.25"]))
                coupons = [CouponSpec("C", None, D(rng.randint(1, int(gross_total * 100))) / 100, m.ONE - merchant - agent,
                                      agent, merchant, rng.choice([None, ("FOOD",)]))]
            payload = order_payload(lines, fee, base, dist,
                                    tax_charged=rng.choice([None, "3.33"]) if mode == EXCLUSIVE else None)
            try:
                money, goods, plan = priced(rule, payload, coupons, start=D(rng.randint(0, 900) * 10),
                                            tier=rng.choice(["GOLD", "STANDARD"]))
            except ApiError:
                continue
            self.assertTrue(plan.splits.is_balanced())
            self.assertEqual(plan.splits.customer_paid, money.customer_paid)
            self.assertEqual(plan.splits.merchant, goods.net - plan.charge.platform - plan.charge.agent)
            for stage in STAGES:
                for fault in (FAULT_CUSTOMER, FAULT_MERCHANT, FAULT_PLATFORM):
                    terms = cancellation_policy(stage, fault)
                    retained = goods.retained(terms.goods_retention_ratio, money.decimals)
                    charge = progressive_commission(retained.base, plan.charge.start, rule.commission_tiers, money.decimals)
                    splits = price_cancellation(money, rule, goods, charge, "GOLD", stage, fault).splits
                    self.assertTrue(splits.is_balanced(), (mode, lines, stage, fault))
                    self.assertLessEqual(splits.customer_paid, money.customer_paid)
                    if terms.rider_pay == RiderPay.BASE_ONLY:
                        self.assertEqual((splits.customer_paid, splits.merchant, splits.rider),
                                         (m.ZERO, -money.rider_base_fee, money.rider_base_fee))
                    elif terms.goods_retention_ratio == 0:
                        self.assertEqual((splits.customer_paid, splits.merchant, splits.platform, splits.rider, splits.tax),
                                         (m.ZERO,) * 5)


class RefundMathTest(unittest.TestCase):
    """任意切分的多次退款：累计退满 100% 后，五方剩余净额按责任归属精确落位。"""

    def test_partial_refund_numbers(self):
        rule = parse_rule(rule_payload())
        _, _, plan = priced(rule, order_payload(CONTRACT_LINES))
        basis = basis_of(plan)
        first = plan_refund(basis, RefundState(), refund(reason=REASON_FOOD_QUALITY,
                                                          line_refunds=[{"line_id": "L1", "refund_amount": "53.50"}],
                                                          total_refund_to_customer="53.50"))
        # 佣金按“退掉的基数占订单总基数的比例”回冲（50/112）：剩余 62 的佣金恰为 11.16，与累进重算自洽
        self.assertEqual(first.splits.to_json(2), {
            "customer_paid": "-53.50", "merchant_net": "-39.00", "platform_net": "-9.00",
            "agent_net": "-2.00", "rider_net": "0.00", "tax_amount": "-3.50",
        })
        # 商家责任：退还的配送费由商家承担，骑手一分不扣
        second = plan_refund(basis, first.state, refund(reason=REASON_FOOD_QUALITY, refund_delivery_amount="5.00",
                                                         total_refund_to_customer="5.00"))
        self.assertEqual((second.splits.merchant, second.splits.rider, second.splits.platform), (D("-5.00"), m.ZERO, m.ZERO))
        # 平台关怀：全额由平台承担，商家与税不动
        third = plan_refund(basis, second.state, refund(reason=REASON_GOODWILL, refund_items_amount="20.00",
                                                         total_refund_to_customer="20.00"))
        self.assertEqual((third.splits.merchant, third.splits.platform, third.splits.tax), (m.ZERO, D("-20.00"), m.ZERO))
        # 履约中止：退配送费时骑手同步被扣回，平台收回自己补贴的那 1.50
        aborted = plan_refund(basis, RefundState(), refund(reason=REASON_ORDER_ABORTED, refund_delivery_amount="5.00",
                                                           total_refund_to_customer="5.00"))
        self.assertEqual((aborted.splits.rider, aborted.splits.platform, aborted.splits.merchant), (D("-6.50"), D("1.50"), m.ZERO))

    def test_random_slices_end_exactly_at_zero(self):
        rng = random.Random(99)
        cases = 0
        for _ in range(400):
            mode = rng.choice([INCLUSIVE, EXCLUSIVE])
            rule = parse_rule(rule_payload(tax_mode=mode))
            lines = [{"line_id": f"L{i}", "sku": "X", "category": rng.choice(["FOOD", "BEVERAGE", "PACKAGING"]),
                      "unit_price": f"{rng.randint(1, 9999) / 100:.2f}", "qty": rng.randint(1, 4)}
                     for i in range(rng.randint(1, 4))]
            coupons = ([CouponSpec("C", None, D(rng.randint(1, 300)) / 100, D("0.6"), D("0.1"), D("0.3"), None)]
                       if rng.random() < 0.5 else None)
            try:
                _, _, plan = priced(rule, order_payload(lines, fee=rng.choice(["0.00", "5.00", "3.33"])), coupons)
            except ApiError:
                continue
            basis = basis_of(plan)
            for reason in (REASON_ORDER_ABORTED, REASON_FOOD_QUALITY, REASON_GOODWILL):
                state = RefundState()
                cumulative = dict.fromkeys(PARTY_KEYS, m.ZERO)
                for _ in range(rng.randint(1, 7)):
                    items_left = basis.goods.paid - sum(line.refunded for line in state.lines.values())
                    delivery_left = basis.customer_delivery_fee - state.delivery_refunded
                    amount = D(rng.randint(0, int(items_left * 100))) / 100
                    delivery = D(rng.randint(0, int(delivery_left * 100))) / 100
                    if amount == 0 and delivery == 0:
                        continue
                    step = plan_refund(basis, state, refund(reason=reason, refund_items_amount=str(amount),
                                                            refund_delivery_amount=str(delivery),
                                                            total_refund_to_customer=str(amount + delivery)))
                    self.assertTrue(step.splits.is_balanced())
                    for key in PARTY_KEYS:
                        cumulative[key] += getattr(step.splits, key)
                    state = step.state
                # 最后一次把剩余的全部退满
                items_left = basis.goods.paid - sum(line.refunded for line in state.lines.values())
                delivery_left = basis.customer_delivery_fee - state.delivery_refunded
                if items_left != 0 or delivery_left != 0:           # 随机切分可能恰好已经退满
                    step = plan_refund(basis, state, refund(reason=reason, refund_items_amount=str(items_left),
                                                            refund_delivery_amount=str(delivery_left),
                                                            total_refund_to_customer=str(items_left + delivery_left)))
                    for key in PARTY_KEYS:
                        cumulative[key] += getattr(step.splits, key)
                left = {key: getattr(plan.splits, key) + cumulative[key] for key in PARTY_KEYS}
                self.assertEqual(sum(left[key] for key in PARTY_KEYS[:-1]), left["customer_paid"])
                self.assertEqual(left["customer_paid"], m.ZERO)                    # 顾客的钱全部退回
                if reason == REASON_ORDER_ABORTED:
                    self.assertEqual(left, dict.fromkeys(PARTY_KEYS, m.ZERO), (mode, lines, left))
                elif reason == REASON_FOOD_QUALITY:
                    self.assertEqual(left["rider"], plan.splits.rider)              # 骑手一分不扣
                    self.assertEqual((left["tax"], left["agent"]), (m.ZERO, m.ZERO))
                    # 佣金与补贴按比例回冲后，平台只剩配送费差（商家替顾客承担了退还的配送费）
                    self.assertEqual(left["platform"], plan.customer_delivery_fee - plan.rider.total)
                    self.assertEqual(left["merchant"], -plan.customer_delivery_fee)
                else:
                    self.assertEqual(left["merchant"], plan.splits.merchant)         # 关怀赔付全部由平台承担
                    for key in ("rider", "tax", "agent"):
                        self.assertEqual(left[key], getattr(plan.splits, key))
                cases += 1
        self.assertGreater(cases, 300)

    def test_over_refund_and_total_mismatch_rejected(self):
        rule = parse_rule(rule_payload())
        _, _, plan = priced(rule, order_payload(CONTRACT_LINES))
        basis = basis_of(plan)
        with self.assertRaises(ApiError) as caught:
            plan_refund(basis, RefundState(), refund(line_refunds=[{"line_id": "L1", "refund_amount": "107.01"}],
                                                     total_refund_to_customer="107.01"))
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(ApiError):
            plan_refund(basis, RefundState(), refund(line_refunds=[{"line_id": "L1", "refund_amount": "10.00"}],
                                                     total_refund_to_customer="12.00"))
        with self.assertRaises(ApiError):
            plan_refund(basis, RefundState(), refund(line_refunds=[{"line_id": "NOPE", "refund_amount": "1.00"}],
                                                     total_refund_to_customer="1.00"))
