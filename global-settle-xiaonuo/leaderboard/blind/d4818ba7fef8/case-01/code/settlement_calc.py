# -*- coding: utf-8 -*-
"""纯 Decimal 清结算计算引擎（税费拆解、联合补贴分摊、超额累进阶梯、取消餐损与零尾差多次部分退款）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from money import ONE, ValidationError, ZERO, allocate_proportional, fmt_dec, q, to_dec

DEFAULT_GOLD_RIDER_BONUS_RATE = Decimal("0.10")
CUSTOMER_PREPARING_RETAIN_RATIO = Decimal("0.30")
CUSTOMER_PICKED_UP_RETAIN_RATIO = Decimal("0.50")


@dataclass(frozen=True)
class LineCalcSnapshot:
    line_id: str
    category: str
    orig_amount: Decimal
    merchant_discount: Decimal
    adjusted_net: Decimal
    adjusted_tax: Decimal
    adjusted_gross: Decimal
    tax_rate: Decimal


@dataclass(frozen=True)
class GoodsTaxResult:
    goods_gross: Decimal
    goods_net: Decimal
    goods_tax: Decimal
    orig_goods_net_ex_tax: Decimal
    tax_breakdown: dict[str, Decimal]
    line_snapshots: list[LineCalcSnapshot] = field(default_factory=list)


@dataclass(frozen=True)
class SplitResult:
    customer_paid: Decimal
    merchant_net: Decimal
    platform_net: Decimal
    agent_net: Decimal
    rider_net: Decimal
    tax_amount: Decimal
    goods_gross: Decimal
    goods_net: Decimal
    tax_breakdown: dict[str, Decimal]
    explanation: str
    commission_base: Decimal = ZERO
    platform_comm: Decimal = ZERO
    agent_comm: Decimal = ZERO
    platform_subsidy: Decimal = ZERO
    agent_subsidy: Decimal = ZERO
    merchant_discount: Decimal = ZERO
    delivery_subsidy: Decimal = ZERO
    line_snapshots: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class RefundCalcResult:
    merchant_delta: Decimal
    platform_delta: Decimal
    agent_delta: Decimal
    rider_delta: Decimal
    tax_delta: Decimal
    customer_cash_delta: Decimal
    goods_net_delta: Decimal
    commission_base_delta: Decimal
    platform_comm_delta: Decimal
    agent_comm_delta: Decimal
    platform_sub_back: Decimal
    agent_sub_back: Decimal
    items_refund_gross: Decimal
    delivery_refund: Decimal
    tax_refund: Decimal
    tax_breakdown_delta: dict[str, Decimal]
    updated_line_refunds_map: dict[str, Decimal]
    explanation: str


def _tax_rate_for_category(category: str, default_rate: Decimal, category_rates: dict[str, Decimal]) -> Decimal:
    if category in category_rates:
        return category_rates[category]
    return default_rate


def _allocate_coupon_merchant_discounts(
    line_orig_amounts: list[Decimal],
    line_categories: list[str],
    coupons: list[dict[str, Any]],
    decimals: int,
) -> list[Decimal]:
    """将每张优惠券的商家自担折扣按 allowed_categories 与剩余正金额商品行占比精确分摊。"""
    n = len(line_orig_amounts)
    remaining = list(line_orig_amounts)
    merchant_discs = [q(ZERO, decimals) for _ in range(n)]

    for cpn in coupons:
        m_disc = q(to_dec(cpn.get("merchant_discount", "0"), "coupon.merchant_discount"), decimals)
        if m_disc <= ZERO:
            continue
        allowed_raw = cpn.get("allowed_categories") or []
        allowed = {str(c).strip() for c in allowed_raw if str(c).strip()}
        eligible_idxs = [
            i for i in range(n) if remaining[i] > ZERO and (not allowed or line_categories[i] in allowed)
        ]
        if not eligible_idxs:
            eligible_idxs = [i for i in range(n) if remaining[i] > ZERO]
        if not eligible_idxs:
            continue
        weights = [remaining[i] for i in eligible_idxs]
        avail_sum = sum(weights, ZERO)
        alloc_total = min(m_disc, avail_sum)
        parts = allocate_proportional(alloc_total, weights, decimals)
        for idx, part in zip(eligible_idxs, parts):
            merchant_discs[idx] += part
            remaining[idx] = max(ZERO, remaining[idx] - part)
    return merchant_discs


def compute_goods_and_tax(
    lines: list[dict[str, Any]],
    *,
    tax_mode: str,
    default_tax_rate: Decimal,
    category_tax_rates: dict[str, Decimal],
    tax_charged: Decimal | None,
    decimals: int,
    coupons: list[dict[str, Any]] | None = None,
) -> GoodsTaxResult:
    """按订单行品类税率、含税/价外税模式与商家自担券折扣拆分商品净额、税额与明细。"""
    if not lines:
        raise ValidationError("订单商品行 lines 不能为空")

    line_ids: list[str] = []
    line_categories: list[str] = []
    line_rates: list[Decimal] = []
    line_orig_amounts: list[Decimal] = []
    line_orig_nets: list[Decimal] = []

    for idx, line in enumerate(lines):
        if not isinstance(line, dict):
            raise ValidationError(f"商品行[{idx}]格式非法")
        lid = str(line.get("line_id") or f"L{idx + 1}")
        category = str(line.get("category") or "DEFAULT").strip() or "DEFAULT"
        unit_price = to_dec(line.get("unit_price"), f"lines[{idx}].unit_price")
        qty = to_dec(line.get("qty"), f"lines[{idx}].qty")
        if unit_price < ZERO:
            raise ValidationError(f"商品行[{idx}].unit_price 不能为负")
        if qty <= ZERO:
            raise ValidationError(f"商品行[{idx}].qty 必须大于 0")
        rate = _tax_rate_for_category(category, default_tax_rate, category_tax_rates)
        if rate < ZERO:
            raise ValidationError(f"品类 {category} 税率不能为负")

        amt = q(unit_price * qty, decimals)
        if tax_mode == "INCLUSIVE":
            orig_net = q(amt / (ONE + rate), decimals)
        elif tax_mode == "EXCLUSIVE":
            orig_net = amt
        else:
            raise ValidationError(f"不支持的税制模式: {tax_mode}")

        line_ids.append(lid)
        line_categories.append(category)
        line_rates.append(rate)
        line_orig_amounts.append(amt)
        line_orig_nets.append(orig_net)

    merchant_discs = _allocate_coupon_merchant_discounts(
        line_orig_amounts, line_categories, coupons or [], decimals
    )

    raw_breakdown: dict[str, Decimal] = {}
    line_grosses: list[Decimal] = []
    line_nets: list[Decimal] = []
    line_taxes: list[Decimal] = []

    for amt, m_disc, rate, cat in zip(line_orig_amounts, merchant_discs, line_rates, line_categories):
        adj_base = max(ZERO, amt - m_disc)
        if tax_mode == "INCLUSIVE":
            l_gross = adj_base
            l_net = q(l_gross / (ONE + rate), decimals)
            l_tax = l_gross - l_net
        else:
            l_net = adj_base
            l_tax = q(l_net * rate, decimals)
            l_gross = l_net + l_tax
        line_grosses.append(l_gross)
        line_nets.append(l_net)
        line_taxes.append(l_tax)
        raw_breakdown[cat] = raw_breakdown.get(cat, ZERO) + l_tax

    orig_goods_net_ex_tax = sum(line_orig_nets, ZERO)
    total_net = sum(line_nets, ZERO)

    if tax_mode == "EXCLUSIVE" and tax_charged is not None:
        override_tax = q(tax_charged, decimals)
        if override_tax < ZERO:
            raise ValidationError("tax_charged 不能为负")
        weights = list(line_taxes)
        if sum(weights, ZERO) <= ZERO:
            weights = list(line_nets)
        allocated = allocate_proportional(override_tax, weights, decimals)
        line_taxes = allocated
        line_grosses = [n + t for n, t in zip(line_nets, line_taxes)]
        breakdown: dict[str, Decimal] = {}
        for cat, tax_part in zip(line_categories, allocated):
            breakdown[cat] = breakdown.get(cat, ZERO) + tax_part
        total_tax = override_tax
        total_gross = total_net + override_tax
    else:
        breakdown = raw_breakdown
        total_tax = sum(line_taxes, ZERO)
        total_gross = sum(line_grosses, ZERO)

    snapshots = [
        LineCalcSnapshot(
            line_id=lid,
            category=cat,
            orig_amount=amt,
            merchant_discount=m_disc,
            adjusted_net=ln,
            adjusted_tax=lt,
            adjusted_gross=lg,
            tax_rate=rate,
        )
        for lid, cat, amt, m_disc, ln, lt, lg, rate in zip(
            line_ids, line_categories, line_orig_amounts, merchant_discs, line_nets, line_taxes, line_grosses, line_rates
        )
    ]

    return GoodsTaxResult(
        goods_gross=total_gross,
        goods_net=total_net,
        goods_tax=total_tax,
        orig_goods_net_ex_tax=orig_goods_net_ex_tax,
        tax_breakdown=breakdown,
        line_snapshots=snapshots,
    )


def serialize_line_snapshots(snaps: list[LineCalcSnapshot]) -> list[dict[str, str]]:
    return [
        {
            "line_id": s.line_id,
            "category": s.category,
            "orig_amount": fmt_dec(s.orig_amount),
            "merchant_discount": fmt_dec(s.merchant_discount),
            "adjusted_net": fmt_dec(s.adjusted_net),
            "adjusted_tax": fmt_dec(s.adjusted_tax),
            "adjusted_gross": fmt_dec(s.adjusted_gross),
            "tax_rate": fmt_dec(s.tax_rate),
        }
        for s in snaps
    ]


def scale_tax_breakdown(
    breakdown: dict[str, Decimal],
    target_tax: Decimal,
    decimals: int,
) -> dict[str, Decimal]:
    """按原品类税额权重缩放税额明细，确保明细之和严格等于 target_tax。"""
    if not breakdown:
        return {}
    cats = list(breakdown.keys())
    weights = [abs(breakdown[c]) for c in cats]
    if sum(weights, ZERO) <= ZERO:
        return {c: q(ZERO, decimals) for c in cats}
    parts = allocate_proportional(target_tax, weights, decimals)
    return {c: p for c, p in zip(cats, parts)}


def parse_delivery_pricing(delivery_pricing: dict[str, Any] | None, decimals: int) -> dict[str, Decimal]:
    dp = delivery_pricing or {}
    out: dict[str, Decimal] = {}
    for key in (
        "customer_delivery_fee",
        "rider_base_fee",
        "distance_surcharge",
        "weather_surcharge",
        "night_surcharge",
    ):
        val = to_dec(dp.get(key, "0"), f"delivery_pricing.{key}")
        if val < ZERO:
            raise ValidationError(f"delivery_pricing.{key} 不能为负")
        out[key] = q(val, decimals)
    return out


def compute_rider_full_pay(
    dp: dict[str, Decimal],
    rider_tier: str,
    ext_config: dict[str, Any],
    decimals: int,
) -> Decimal:
    base_fee = dp["rider_base_fee"]
    surcharges = dp["distance_surcharge"] + dp["weather_surcharge"] + dp["night_surcharge"]
    gold_bonus = ZERO
    if rider_tier == "GOLD":
        rate_raw = ext_config.get("gold_rider_bonus_rate") if ext_config else None
        bonus_rate = (
            DEFAULT_GOLD_RIDER_BONUS_RATE
            if rate_raw is None
            else to_dec(rate_raw, "ext_config.gold_rider_bonus_rate")
        )
        if bonus_rate < ZERO:
            raise ValidationError("ext_config.gold_rider_bonus_rate 不能为负")
        gold_bonus = q(base_fee * bonus_rate, decimals)
    return base_fee + surcharges + gold_bonus


def _parse_sorted_tiers(tiers: list[dict[str, Any]]) -> list[tuple[Decimal, Decimal | None, Decimal, Decimal]]:
    parsed = []
    for t in tiers:
        min_gmv = to_dec(t.get("min_gmv", "0"), "commission_tiers.min_gmv")
        max_raw = t.get("max_gmv")
        max_gmv = None if max_raw is None else to_dec(max_raw, "commission_tiers.max_gmv")
        p_rate = to_dec(t.get("platform_rate", "0"), "commission_tiers.platform_rate")
        a_rate = to_dec(t.get("agent_rate", "0"), "commission_tiers.agent_rate")
        parsed.append((min_gmv, max_gmv, p_rate, a_rate))
    parsed.sort(key=lambda item: item[0])
    return parsed


def compute_marginal_commission(
    start_gmv: Decimal,
    end_gmv: Decimal,
    tiers: list[dict[str, Any]],
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段佣金计费：计算成交额区间 [start_gmv, end_gmv) 的平台与代理应计佣金。"""
    z = q(ZERO, decimals)
    if not tiers or end_gmv <= start_gmv:
        return z, z
    start = max(ZERO, start_gmv)
    end = max(start, end_gmv)
    parsed = _parse_sorted_tiers(tiers)
    plat_total = ZERO
    agent_total = ZERO
    for min_gmv, max_gmv, p_rate, a_rate in parsed:
        lo = max(start, min_gmv)
        hi = end if max_gmv is None else min(end, max_gmv)
        if hi > lo:
            seg = hi - lo
            plat_total += seg * p_rate
            agent_total += seg * a_rate
    # 若最高档存在封闭上限且超出上限，按最高档费率计
    last_min, last_max, last_p, last_a = parsed[-1]
    if last_max is not None and end > last_max:
        seg = end - max(start, last_max)
        if seg > ZERO:
            plat_total += seg * last_p
            agent_total += seg * last_a
    return q(plat_total, decimals), q(agent_total, decimals)


def calculate_completion_splits(
    *,
    lines: list[dict[str, Any]],
    tax_mode: str,
    default_tax_rate: Decimal,
    category_tax_rates: dict[str, Decimal],
    tax_charged: Decimal | None,
    delivery_pricing: dict[str, Any],
    customer_paid_raw: Decimal,
    rider_tier: str,
    ext_config: dict[str, Any],
    commission_tiers: list[dict[str, Any]],
    prior_monthly_gmv: Decimal,
    decimals: int,
    applied_coupons: list[dict[str, Any]] | None = None,
) -> SplitResult:
    """计算完单五方分账（支持联合补贴券、多税率与超额累进阶梯），严格五方守恒。"""
    cpn_list = applied_coupons or []
    plat_sub = sum((q(to_dec(c.get("platform_subsidy", "0"), "platform_subsidy"), decimals) for c in cpn_list), ZERO)
    agent_sub = sum((q(to_dec(c.get("agent_subsidy", "0"), "agent_subsidy"), decimals) for c in cpn_list), ZERO)
    merch_disc = sum((q(to_dec(c.get("merchant_discount", "0"), "merchant_discount"), decimals) for c in cpn_list), ZERO)

    gt = compute_goods_and_tax(
        lines,
        tax_mode=tax_mode,
        default_tax_rate=default_tax_rate,
        category_tax_rates=category_tax_rates,
        tax_charged=tax_charged,
        decimals=decimals,
        coupons=cpn_list,
    )
    dp = parse_delivery_pricing(delivery_pricing, decimals)
    cust_deliv = dp["customer_delivery_fee"]
    expected_paid = gt.goods_gross - plat_sub - agent_sub + cust_deliv
    customer_paid = q(customer_paid_raw, decimals) if customer_paid_raw is not None else expected_paid

    rider_net = compute_rider_full_pay(dp, rider_tier, ext_config, decimals)
    delivery_subsidy = rider_net - cust_deliv

    comm_mode = str((ext_config or {}).get("commission_base_mode") or "").strip().upper()
    if comm_mode == "GROSS_EX_TAX":
        commission_base = gt.orig_goods_net_ex_tax
    else:
        commission_base = gt.goods_net

    platform_comm, agent_comm = compute_marginal_commission(
        prior_monthly_gmv, prior_monthly_gmv + commission_base, commission_tiers, decimals
    )
    platform_net = platform_comm - plat_sub - delivery_subsidy
    agent_net = agent_comm - agent_sub
    tax_amount = gt.goods_tax
    merchant_net = customer_paid - tax_amount - platform_net - agent_net - rider_net

    return SplitResult(
        customer_paid=customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=tax_amount,
        goods_gross=gt.goods_gross,
        goods_net=gt.goods_net,
        tax_breakdown=gt.tax_breakdown,
        explanation="Order completion settlement",
        commission_base=commission_base,
        platform_comm=platform_comm,
        agent_comm=agent_comm,
        platform_subsidy=plat_sub,
        agent_subsidy=agent_sub,
        merchant_discount=merch_disc,
        delivery_subsidy=delivery_subsidy,
        line_snapshots=serialize_line_snapshots(gt.line_snapshots),
    )


def calculate_cancel_splits(
    *,
    stage: str,
    fault_party: str,
    lines: list[dict[str, Any]],
    tax_mode: str,
    default_tax_rate: Decimal,
    category_tax_rates: dict[str, Decimal],
    tax_charged: Decimal | None,
    delivery_pricing: dict[str, Any],
    rider_tier: str,
    ext_config: dict[str, Any],
    commission_tiers: list[dict[str, Any]],
    prior_monthly_gmv: Decimal,
    decimals: int,
    applied_coupons: list[dict[str, Any]] | None = None,
) -> SplitResult:
    """按取消阶段与责任方计算取消餐损/空跑赔付五方分账（采用超额累进阶梯）。"""
    z = q(ZERO, decimals)
    gt = compute_goods_and_tax(
        lines,
        tax_mode=tax_mode,
        default_tax_rate=default_tax_rate,
        category_tax_rates=category_tax_rates,
        tax_charged=tax_charged,
        decimals=decimals,
        coupons=applied_coupons or [],
    )
    dp = parse_delivery_pricing(delivery_pricing, decimals)
    zero_breakdown = {cat: z for cat in gt.tax_breakdown}

    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        return SplitResult(
            customer_paid=z,
            merchant_net=z,
            platform_net=z,
            agent_net=z,
            rider_net=z,
            tax_amount=z,
            goods_gross=gt.goods_gross,
            goods_net=gt.goods_net,
            tax_breakdown=zero_breakdown,
            explanation=f"Order cancelled ({stage}, fault={fault_party}): full refund",
        )

    if fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            empty_run_fee = dp["rider_base_fee"]
            return SplitResult(
                customer_paid=z,
                merchant_net=-empty_run_fee,
                platform_net=z,
                agent_net=z,
                rider_net=empty_run_fee,
                tax_amount=z,
                goods_gross=gt.goods_gross,
                goods_net=gt.goods_net,
                tax_breakdown=zero_breakdown,
                explanation="Order cancelled by merchant after pickup: rider base fee paid by merchant",
            )
        return SplitResult(
            customer_paid=z,
            merchant_net=z,
            platform_net=z,
            agent_net=z,
            rider_net=z,
            tax_amount=z,
            goods_gross=gt.goods_gross,
            goods_net=gt.goods_net,
            tax_breakdown=zero_breakdown,
            explanation=f"Order cancelled by merchant ({stage}): full refund",
        )

    if fault_party == "CUSTOMER":
        if stage == "PREPARING":
            ratio = CUSTOMER_PREPARING_RETAIN_RATIO
            if tax_mode == "INCLUSIVE":
                retained_gross = q(gt.goods_gross * ratio, decimals)
                retained_tax = q(gt.goods_tax * ratio, decimals)
                retained_net = retained_gross - retained_tax
            else:
                retained_net = q(gt.goods_net * ratio, decimals)
                retained_tax = q(gt.goods_tax * ratio, decimals)
                retained_gross = retained_net + retained_tax

            retained_delivery = z
            rider_net = z
            customer_paid = retained_gross + retained_delivery
            platform_comm, agent_comm = compute_marginal_commission(
                prior_monthly_gmv, prior_monthly_gmv + retained_net, commission_tiers, decimals
            )
            platform_net = platform_comm
            agent_net = agent_comm
            merchant_net = customer_paid - retained_tax - platform_net - agent_net - rider_net
            return SplitResult(
                customer_paid=customer_paid,
                merchant_net=merchant_net,
                platform_net=platform_net,
                agent_net=agent_net,
                rider_net=rider_net,
                tax_amount=retained_tax,
                goods_gross=gt.goods_gross,
                goods_net=gt.goods_net,
                tax_breakdown=scale_tax_breakdown(gt.tax_breakdown, retained_tax, decimals),
                explanation="Order cancelled by customer during preparing: 30% goods retained",
                platform_comm=platform_comm,
                agent_comm=agent_comm,
            )

        if stage == "RIDER_PICKED_UP":
            ratio = CUSTOMER_PICKED_UP_RETAIN_RATIO
            if tax_mode == "INCLUSIVE":
                retained_gross = q(gt.goods_gross * ratio, decimals)
                retained_tax = q(gt.goods_tax * ratio, decimals)
                retained_net = retained_gross - retained_tax
            else:
                retained_net = q(gt.goods_net * ratio, decimals)
                retained_tax = q(gt.goods_tax * ratio, decimals)
                retained_gross = retained_net + retained_tax

            retained_delivery = dp["customer_delivery_fee"]
            rider_net = compute_rider_full_pay(dp, rider_tier, ext_config, decimals)
            delivery_subsidy = rider_net - retained_delivery
            customer_paid = retained_gross + retained_delivery
            platform_comm, agent_comm = compute_marginal_commission(
                prior_monthly_gmv, prior_monthly_gmv + retained_net, commission_tiers, decimals
            )
            platform_net = platform_comm - delivery_subsidy
            agent_net = agent_comm
            merchant_net = customer_paid - retained_tax - platform_net - agent_net - rider_net
            return SplitResult(
                customer_paid=customer_paid,
                merchant_net=merchant_net,
                platform_net=platform_net,
                agent_net=agent_net,
                rider_net=rider_net,
                tax_amount=retained_tax,
                goods_gross=gt.goods_gross,
                goods_net=gt.goods_net,
                tax_breakdown=scale_tax_breakdown(gt.tax_breakdown, retained_tax, decimals),
                explanation="Order cancelled by customer after pickup: 50% goods and 100% delivery fee retained",
                platform_comm=platform_comm,
                agent_comm=agent_comm,
                delivery_subsidy=delivery_subsidy,
            )

    raise ValidationError(f"非法的取消参数组合: stage={stage}, fault_party={fault_party}")


def calculate_refund_splits(
    *,
    reason: str,
    decimals: int,
    orig_cust_paid: Decimal,
    orig_deliv: Decimal,
    orig_goods_net: Decimal,
    orig_tax: Decimal,
    orig_tax_breakdown: dict[str, Decimal],
    orig_comm_base: Decimal,
    orig_plat_comm: Decimal,
    orig_agent_comm: Decimal,
    orig_plat_sub: Decimal,
    orig_agent_sub: Decimal,
    orig_deliv_sub: Decimal,
    orig_merchant_net: Decimal,
    orig_platform_net: Decimal,
    orig_agent_net: Decimal,
    orig_rider_net: Decimal,
    prev_refunded_total: Decimal,
    prev_refunded_deliv: Decimal,
    prev_refunded_goods_net: Decimal,
    prev_refunded_tax: Decimal,
    prev_refunded_comm_base: Decimal,
    prev_refunded_plat_comm: Decimal,
    prev_refunded_agent_comm: Decimal,
    prev_refunded_plat_sub: Decimal,
    prev_refunded_agent_sub: Decimal,
    prev_refunded_merchant_abs: Decimal,
    prev_refunded_platform_abs: Decimal,
    prev_refunded_agent_abs: Decimal,
    prev_refunded_rider_abs: Decimal,
    prev_refunded_tax_abs: Decimal,
    line_snapshots: list[dict[str, str]],
    prev_line_refunds_map: dict[str, Decimal],
    line_refunds_req: list[dict[str, Any]],
    refund_delivery: Decimal,
    refund_tax_override: Decimal | None,
    total_refund: Decimal,
) -> RefundCalcResult:
    """计算多次部分/全额售后退款分录变动，保证累计 100% 退满时零尾差归零。"""
    z = q(ZERO, decimals)
    new_cum_total = prev_refunded_total + total_refund
    is_full = new_cum_total == orig_cust_paid
    new_cum_deliv = prev_refunded_deliv + refund_delivery
    items_refund_gross = total_refund - refund_delivery
    updated_line_map = dict(prev_line_refunds_map)

    if reason == "GOODWILL":
        return RefundCalcResult(
            merchant_delta=z,
            platform_delta=-total_refund,
            agent_delta=z,
            rider_delta=z,
            tax_delta=z,
            customer_cash_delta=-total_refund,
            goods_net_delta=z,
            commission_base_delta=z,
            platform_comm_delta=z,
            agent_comm_delta=z,
            platform_sub_back=z,
            agent_sub_back=z,
            items_refund_gross=items_refund_gross,
            delivery_refund=refund_delivery,
            tax_refund=z,
            tax_breakdown_delta={},
            updated_line_refunds_map=updated_line_map,
            explanation="Goodwill refund borne 100% by platform",
        )

    orig_goods_cust = orig_cust_paid - orig_deliv
    new_cum_goods_cust = new_cum_total - new_cum_deliv
    if is_full:
        goods_ratio = ONE
    elif orig_goods_cust > ZERO:
        goods_ratio = min(ONE, max(ZERO, new_cum_goods_cust / orig_goods_cust))
    else:
        goods_ratio = ZERO

    if is_full:
        deliv_ratio = ONE
    elif orig_deliv > ZERO:
        deliv_ratio = min(ONE, max(ZERO, new_cum_deliv / orig_deliv))
    else:
        deliv_ratio = ZERO

    # 若传入明细行退款且有快照，按明细行税率精确累加税额变动
    tax_breakdown_delta: dict[str, Decimal] = {}
    if line_refunds_req and line_snapshots and not is_full and refund_tax_override is None:
        snap_by_id = {str(s["line_id"]): s for s in line_snapshots}
        tax_ref_est = ZERO
        for lr in line_refunds_req:
            lid = str(lr.get("line_id") or "")
            l_amt = q(to_dec(lr.get("refund_amount", "0"), "line_refunds.refund_amount"), decimals)
            updated_line_map[lid] = updated_line_map.get(lid, ZERO) + l_amt
            snap = snap_by_id.get(lid)
            if snap is not None:
                l_gross = to_dec(snap["adjusted_gross"], "adjusted_gross")
                l_tax = to_dec(snap["adjusted_tax"], "adjusted_tax")
                cat = str(snap["category"])
                if l_gross > ZERO:
                    lt_part = q(l_tax * min(ONE, l_amt / l_gross), decimals)
                    tax_ref_est += lt_part
                    tax_breakdown_delta[cat] = tax_breakdown_delta.get(cat, ZERO) - lt_part
        # 防止多行估算超出订单剩余可退税额
        max_tax_rem = max(ZERO, orig_tax - prev_refunded_tax_abs)
        tax_ref = min(q(tax_ref_est, decimals), max_tax_rem)
        if tax_ref != q(tax_ref_est, decimals):
            tax_breakdown_delta = scale_tax_breakdown(orig_tax_breakdown, -tax_ref, decimals)
        target_cum_tax = prev_refunded_tax_abs + tax_ref
    else:
        if line_refunds_req:
            for lr in line_refunds_req:
                lid = str(lr.get("line_id") or "")
                l_amt = q(to_dec(lr.get("refund_amount", "0"), "line_refunds.refund_amount"), decimals)
                updated_line_map[lid] = updated_line_map.get(lid, ZERO) + l_amt
        if is_full:
            target_cum_tax = orig_tax
        elif refund_tax_override is not None:
            target_cum_tax = min(orig_tax, prev_refunded_tax_abs + q(refund_tax_override, decimals))
        else:
            target_cum_tax = q(orig_tax * goods_ratio, decimals)
        tax_ref = target_cum_tax - prev_refunded_tax_abs
        tax_breakdown_delta = scale_tax_breakdown(orig_tax_breakdown, -tax_ref, decimals) if orig_tax_breakdown else {}

    target_cum_goods_net = orig_goods_net if is_full else q(orig_goods_net * goods_ratio, decimals)
    target_cum_comm_base = orig_comm_base if is_full else q(orig_comm_base * goods_ratio, decimals)
    target_cum_plat_comm = orig_plat_comm if is_full else q(orig_plat_comm * goods_ratio, decimals)
    target_cum_agent_comm = orig_agent_comm if is_full else q(orig_agent_comm * goods_ratio, decimals)
    target_cum_plat_sub = orig_plat_sub if is_full else q(orig_plat_sub * goods_ratio, decimals)
    target_cum_agent_sub = orig_agent_sub if is_full else q(orig_agent_sub * goods_ratio, decimals)

    goods_net_delta = -(target_cum_goods_net - prev_refunded_goods_net)
    comm_base_delta = -(target_cum_comm_base - prev_refunded_comm_base)
    plat_comm_delta = -(target_cum_plat_comm - prev_refunded_plat_comm)
    agent_comm_delta = -(target_cum_agent_comm - prev_refunded_agent_comm)
    plat_sub_back = target_cum_plat_sub - prev_refunded_plat_sub
    agent_sub_back = target_cum_agent_sub - prev_refunded_agent_sub
    tax_delta = -tax_ref

    if reason == "ORDER_ABORTED":
        if is_full:
            rider_delta = -(orig_rider_net - prev_refunded_rider_abs)
            platform_delta = -(orig_platform_net - prev_refunded_platform_abs)
            agent_delta = -(orig_agent_net - prev_refunded_agent_abs)
            tax_delta = -(orig_tax - prev_refunded_tax_abs)
            tax_ref = -tax_delta
            if orig_tax_breakdown:
                tax_breakdown_delta = scale_tax_breakdown(orig_tax_breakdown, tax_delta, decimals)
            merchant_delta = -(orig_merchant_net - prev_refunded_merchant_abs)
        else:
            target_cum_rider = orig_rider_net if deliv_ratio == ONE else q(orig_rider_net * deliv_ratio, decimals)
            target_cum_deliv_sub = orig_deliv_sub if deliv_ratio == ONE else q(orig_deliv_sub * deliv_ratio, decimals)
            target_cum_plat_net = target_cum_plat_comm - target_cum_plat_sub - target_cum_deliv_sub
            target_cum_agent_net = target_cum_agent_comm - target_cum_agent_sub
            rider_delta = -(target_cum_rider - prev_refunded_rider_abs)
            platform_delta = -(target_cum_plat_net - prev_refunded_platform_abs)
            agent_delta = -(target_cum_agent_net - prev_refunded_agent_abs)
            merchant_delta = -total_refund - platform_delta - agent_delta - rider_delta - tax_delta
    else:
        # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手已完单，一分不扣；配送费退款由责任商家承担
        rider_delta = z
        platform_delta = plat_comm_delta + plat_sub_back
        agent_delta = agent_comm_delta + agent_sub_back
        merchant_delta = -total_refund - platform_delta - agent_delta - rider_delta - tax_delta

    return RefundCalcResult(
        merchant_delta=merchant_delta,
        platform_delta=platform_delta,
        agent_delta=agent_delta,
        rider_delta=rider_delta,
        tax_delta=tax_delta,
        customer_cash_delta=-total_refund,
        goods_net_delta=goods_net_delta,
        commission_base_delta=comm_base_delta,
        platform_comm_delta=plat_comm_delta,
        agent_comm_delta=agent_comm_delta,
        platform_sub_back=plat_sub_back,
        agent_sub_back=agent_sub_back,
        items_refund_gross=items_refund_gross,
        delivery_refund=refund_delivery,
        tax_refund=tax_ref,
        tax_breakdown_delta=tax_breakdown_delta,
        updated_line_refunds_map=updated_line_map,
        explanation=f"Refund ({reason})" + (" [full zero-residual]" if is_full else ""),
    )
