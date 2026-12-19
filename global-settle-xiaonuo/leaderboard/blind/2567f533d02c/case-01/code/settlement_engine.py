# -*- coding: utf-8 -*-
"""纯函数清结算计算引擎（无数据库 I/O）：多税率、联合补贴券分摊、超额累进佣金、分阶段取消与多次部分退款零尾差轧差。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from decimal_utils import ZERO, ValidationError, fmt_money, quantize_money
from rule_service import compute_progressive_commission


def _allocate_proportional(total: Decimal, weights: list[tuple[str, Decimal]], decimals: int) -> list[tuple[str, Decimal]]:
    """按权重将 total 分摊至各项，最大权重项吸收尾差，保证严格守恒。"""
    if not weights:
        return []
    if total == ZERO:
        return [(k, quantize_money(ZERO, decimals)) for k, _ in weights]
    weight_sum = sum((w for _, w in weights), ZERO)
    if weight_sum <= ZERO:
        weights = [(k, Decimal("1")) for k, _ in weights]
        weight_sum = Decimal(len(weights))

    allocs: list[tuple[str, Decimal]] = []
    running = ZERO
    largest_idx = 0
    largest_w = weights[0][1]
    for idx, (k, w) in enumerate(weights):
        if w > largest_w:
            largest_w = w
            largest_idx = idx
        part = quantize_money(total * w / weight_sum, decimals)
        allocs.append((k, part))
        running += part

    diff = total - running
    if diff != ZERO:
        k, v = allocs[largest_idx]
        allocs[largest_idx] = (k, v + diff)
    return allocs


def _compute_line_coupons(
    lines: list[dict[str, Any]],
    coupons: list[dict[str, Any]],
    *,
    decimals: int,
    fx_rate: Decimal,
) -> tuple[list[Decimal], list[Decimal], Decimal, Decimal, Decimal]:
    """将联合优惠券按 allowed_categories 与正金额行原价占比分摊到各行。

    返回: (per_line_total_disc, per_line_merchant_disc, total_plat_cpn, total_agent_cpn, total_merchant_cpn)
    """
    n = len(lines)
    z = quantize_money(ZERO, decimals)
    line_gross = [quantize_money(Decimal(str(ln["unit_price"])) * Decimal(str(ln["qty"])) * fx_rate, decimals) for ln in lines]
    per_line_disc = [z] * n
    per_line_m_disc = [z] * n
    total_p = z
    total_a = z
    total_m = z

    for c in coupons or []:
        disc = quantize_money(Decimal(str(c.get("discount_amount", "0"))) * fx_rate, decimals)
        if disc <= ZERO:
            continue
        p_ratio = Decimal(str(c.get("platform_ratio", "0")))
        a_ratio = Decimal(str(c.get("agent_ratio", "0")))
        m_ratio = Decimal(str(c.get("merchant_ratio", "0")))
        m_amt = quantize_money(disc * m_ratio, decimals)
        a_amt = quantize_money(disc * a_ratio, decimals)
        p_amt = disc - m_amt - a_amt

        allowed = c.get("allowed_categories")
        allowed_set = {str(x).strip().upper() for x in allowed} if allowed else None
        eligible = [
            (str(i), line_gross[i])
            for i in range(n)
            if line_gross[i] > ZERO and (allowed_set is None or str(lines[i].get("category") or "DEFAULT").upper() in allowed_set)
        ]
        if not eligible:
            eligible = [(str(i), line_gross[i]) for i in range(n) if line_gross[i] > ZERO]

        disc_allocs = _allocate_proportional(disc, eligible, decimals)
        m_allocs = _allocate_proportional(m_amt, eligible, decimals)
        for (idx_s, d_part), (_, m_part) in zip(disc_allocs, m_allocs):
            idx = int(idx_s)
            per_line_disc[idx] += d_part
            per_line_m_disc[idx] += m_part

        total_p += p_amt
        total_a += a_amt
        total_m += m_amt

    return per_line_disc, per_line_m_disc, total_p, total_a, total_m


def _compute_tax_and_goods_with_coupons(
    lines: list[dict[str, Any]],
    rule: dict[str, Any],
    *,
    decimals: int,
    tax_charged: Decimal | None,
    fx_rate: Decimal,
    scale_ratio: Decimal,
    per_line_merchant_disc: list[Decimal] | None = None,
) -> tuple[Decimal, Decimal, Decimal, dict[str, Decimal]]:
    """计算扣除商家自担券后的不含税商品净额、税额、毛不含税额与分品类税额。

    返回: (goods_net_after_merchant_coupon, gross_ex_tax_before_coupon, tax_amount, tax_breakdown)
    """
    tax_mode = rule["tax_mode"]
    default_rate = rule["default_tax_rate"]
    cat_rates = rule["category_tax_rates"]

    prepared_after: list[tuple[str, Decimal, Decimal]] = []
    prepared_before: list[tuple[str, Decimal, Decimal]] = []
    for idx, ln in enumerate(lines):
        cat = str(ln.get("category") or "DEFAULT").strip().upper()
        unit_price = Decimal(str(ln["unit_price"]))
        qty = Decimal(str(ln["qty"]))
        line_raw = quantize_money(unit_price * qty * fx_rate, decimals)
        m_disc = per_line_merchant_disc[idx] if per_line_merchant_disc else quantize_money(ZERO, decimals)
        line_after = max(quantize_money(ZERO, decimals), line_raw - m_disc)
        rate = cat_rates.get(cat, default_rate)
        prepared_after.append((cat, line_after, rate))
        prepared_before.append((cat, line_raw, rate))

    def _scale_list(items: list[tuple[str, Decimal, Decimal]]) -> tuple[Decimal, list[tuple[str, Decimal, Decimal]]]:
        full_total = sum((amt for _, amt, _ in items), ZERO)
        if scale_ratio == Decimal("1"):
            return full_total, items
        scaled_total = quantize_money(full_total * scale_ratio, decimals)
        allocs = _allocate_proportional(
            scaled_total,
            [(str(i), amt) for i, (_, amt, _) in enumerate(items)],
            decimals,
        )
        return scaled_total, [(items[i][0], allocs[i][1], items[i][2]) for i in range(len(items))]

    scaled_total, scaled_amounts = _scale_list(prepared_after)
    scaled_before_total, scaled_before = _scale_list(prepared_before)

    # 计算毛不含税额（供 ext_config.commission_base_mode == "GROSS_EX_TAX" 使用）
    if tax_mode == "INCLUSIVE":
        gross_ex_tax = quantize_money(ZERO, decimals)
        for _, amt, rate in scaled_before:
            gross_ex_tax += quantize_money(amt / (Decimal("1") + rate), decimals) if rate > ZERO else amt
    else:
        gross_ex_tax = scaled_before_total

    tax_breakdown: dict[str, Decimal] = {}
    if tax_mode == "INCLUSIVE":
        if tax_charged is not None:
            full_tax = quantize_money(tax_charged * fx_rate, decimals)
            total_tax = min(scaled_total, quantize_money(full_tax * scale_ratio, decimals))
            weights = [
                (cat, amt - quantize_money(amt / (Decimal("1") + rate), decimals))
                for cat, amt, rate in scaled_amounts
            ]
            if sum((w for _, w in weights), ZERO) <= ZERO:
                weights = [(cat, amt) for cat, amt, _ in scaled_amounts]
            alloc_tax = _allocate_proportional(total_tax, weights, decimals)
            for cat, part in alloc_tax:
                tax_breakdown[cat] = tax_breakdown.get(cat, quantize_money(ZERO, decimals)) + part
            goods_net = scaled_total - total_tax
            return goods_net, gross_ex_tax, total_tax, tax_breakdown

        total_tax = quantize_money(ZERO, decimals)
        for cat, amt, rate in scaled_amounts:
            if rate > ZERO:
                line_net = quantize_money(amt / (Decimal("1") + rate), decimals)
                line_tax = amt - line_net
            else:
                line_tax = quantize_money(ZERO, decimals)
            tax_breakdown[cat] = tax_breakdown.get(cat, quantize_money(ZERO, decimals)) + line_tax
            total_tax += line_tax
        goods_net = scaled_total - total_tax
        return goods_net, gross_ex_tax, total_tax, tax_breakdown

    # EXCLUSIVE 价外税
    goods_net = scaled_total
    if tax_charged is not None:
        full_tax = quantize_money(tax_charged * fx_rate, decimals)
        total_tax = quantize_money(full_tax * scale_ratio, decimals)
        weights = [(cat, quantize_money(amt * rate, decimals)) for cat, amt, rate in scaled_amounts]
        if sum((w for _, w in weights), ZERO) <= ZERO:
            weights = [(cat, amt) for cat, amt, _ in scaled_amounts]
        alloc_tax = _allocate_proportional(total_tax, weights, decimals)
        for cat, part in alloc_tax:
            tax_breakdown[cat] = tax_breakdown.get(cat, quantize_money(ZERO, decimals)) + part
        return goods_net, gross_ex_tax, total_tax, tax_breakdown

    total_tax = quantize_money(ZERO, decimals)
    for cat, amt, rate in scaled_amounts:
        line_tax = quantize_money(amt * rate, decimals) if rate > ZERO else quantize_money(ZERO, decimals)
        tax_breakdown[cat] = tax_breakdown.get(cat, quantize_money(ZERO, decimals)) + line_tax
        total_tax += line_tax
    return goods_net, gross_ex_tax, total_tax, tax_breakdown


def _compute_delivery(
    delivery_pricing: dict[str, Any],
    rule: dict[str, Any],
    rider_tier: str,
    *,
    decimals: int,
    fx_rate: Decimal,
    include_surcharges_and_bonus: bool = True,
) -> tuple[Decimal, Decimal, Decimal]:
    def _d(key: str) -> Decimal:
        val = delivery_pricing.get(key, "0")
        return quantize_money(Decimal(str(val or "0")) * fx_rate, decimals)

    cust_fee = _d("customer_delivery_fee")
    base_fee = _d("rider_base_fee")
    if not include_surcharges_and_bonus:
        return cust_fee, base_fee, quantize_money(ZERO, decimals)

    dist = _d("distance_surcharge")
    weather = _d("weather_surcharge")
    night = _d("night_surcharge")
    bonus_rate = Decimal(str(rule.get("ext_config", {}).get("gold_rider_bonus_rate", "0.10")))
    gold_bonus = quantize_money(base_fee * bonus_rate, decimals) if rider_tier == "GOLD" else quantize_money(ZERO, decimals)
    rider_income = base_fee + dist + weather + night + gold_bonus
    return cust_fee, rider_income, gold_bonus


def _format_splits(
    decimals: int,
    *,
    customer_paid: Decimal,
    merchant_net: Decimal,
    platform_net: Decimal,
    agent_net: Decimal,
    rider_net: Decimal,
    tax_amount: Decimal,
) -> dict[str, str]:
    total_5 = merchant_net + platform_net + agent_net + rider_net + tax_amount
    if total_5 != customer_paid:
        raise ValidationError(
            f"Five-way conservation violated: sum={total_5} != customer_paid={customer_paid}"
        )
    return {
        "customer_paid": fmt_money(customer_paid, decimals),
        "merchant_net": fmt_money(merchant_net, decimals),
        "platform_net": fmt_money(platform_net, decimals),
        "agent_net": fmt_money(agent_net, decimals),
        "rider_net": fmt_money(rider_net, decimals),
        "tax_amount": fmt_money(tax_amount, decimals),
    }


def compute_completion_settlement(
    *,
    lines: list[dict[str, Any]],
    coupons: list[dict[str, Any]] | None = None,
    delivery_pricing: dict[str, Any],
    rule: dict[str, Any],
    rider_tier: str,
    prior_monthly_gmv: Decimal,
    tax_charged: Decimal | None,
    fx_rate: Decimal,
) -> dict[str, Any]:
    """计算完单履约五方分账结果（支持联合补贴券分摊与超额累进分段佣金）。"""
    decimals = int(rule["currency_decimals"])
    per_line_disc, per_line_m_disc, plat_cpn, agent_cpn, merch_cpn = _compute_line_coupons(
        lines, coupons or [], decimals=decimals, fx_rate=fx_rate
    )
    goods_net, gross_ex_tax, tax_amount, tax_breakdown = _compute_tax_and_goods_with_coupons(
        lines,
        rule,
        decimals=decimals,
        tax_charged=tax_charged,
        fx_rate=fx_rate,
        scale_ratio=Decimal("1"),
        per_line_merchant_disc=per_line_m_disc,
    )
    cust_deliv, rider_net, gold_bonus = _compute_delivery(
        delivery_pricing,
        rule,
        rider_tier,
        decimals=decimals,
        fx_rate=fx_rate,
        include_surcharges_and_bonus=True,
    )

    comm_mode = str(rule.get("ext_config", {}).get("commission_base_mode") or "NET_AFTER_MERCHANT_COUPON").upper()
    commission_base = gross_ex_tax if comm_mode == "GROSS_EX_TAX" else goods_net

    platform_commission, agent_commission = compute_progressive_commission(
        rule.get("commission_tiers") or [],
        prior_monthly_gmv,
        commission_base,
        decimals,
    )

    delivery_subsidy = rider_net - cust_deliv
    platform_net = platform_commission - delivery_subsidy - plat_cpn
    agent_net = agent_commission - agent_cpn
    merchant_net = goods_net - platform_commission - agent_commission
    customer_paid = goods_net + tax_amount + cust_deliv - plat_cpn - agent_cpn

    splits = _format_splits(
        decimals,
        customer_paid=customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=tax_amount,
    )
    has_funds = any(
        v != ZERO for v in (customer_paid, merchant_net, platform_net, agent_net, rider_net, tax_amount)
    )
    return {
        "splits": splits,
        "tax_breakdown": {k: fmt_money(v, decimals) for k, v in tax_breakdown.items()},
        "goods_net_for_gmv": fmt_money(commission_base, decimals),
        "commission_base": fmt_money(commission_base, decimals),
        "platform_commission": fmt_money(platform_commission, decimals),
        "agent_commission": fmt_money(agent_commission, decimals),
        "delivery_fee": fmt_money(cust_deliv, decimals),
        "coupon_breakdown": {
            "platform_coupon": fmt_money(plat_cpn, decimals),
            "agent_coupon": fmt_money(agent_cpn, decimals),
            "merchant_coupon": fmt_money(merch_cpn, decimals),
            "per_line_total_disc": [fmt_money(x, decimals) for x in per_line_disc],
            "per_line_merchant_disc": [fmt_money(x, decimals) for x in per_line_m_disc],
        },
        "has_funds": has_funds,
        "explanation": (
            f"Order completion settlement (tax_mode={rule['tax_mode']}, "
            f"tier={rider_tier}, gold_bonus={fmt_money(gold_bonus, decimals)}, "
            f"comm_base={fmt_money(commission_base, decimals)})"
        ),
    }


def compute_cancellation_settlement(
    *,
    stage: str,
    fault_party: str,
    lines: list[dict[str, Any]],
    coupons: list[dict[str, Any]] | None = None,
    delivery_pricing: dict[str, Any],
    rule: dict[str, Any],
    rider_tier: str,
    platform_rate: Decimal,
    agent_rate: Decimal,
    tax_charged: Decimal | None,
    fx_rate: Decimal,
) -> dict[str, Any]:
    """计算取消订单与违约餐损/空跑赔付五方分账结果。"""
    decimals = int(rule["currency_decimals"])
    z = quantize_money(ZERO, decimals)

    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        splits = _format_splits(
            decimals, customer_paid=z, merchant_net=z, platform_net=z, agent_net=z, rider_net=z, tax_amount=z
        )
        return {
            "splits": splits,
            "tax_breakdown": {},
            "goods_net_for_gmv": fmt_money(z, decimals),
            "has_funds": False,
            "restore_coupons": True,
            "explanation": f"Full refund cancellation (stage={stage}, fault={fault_party})",
        }

    if fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            _, rider_base_fee, _ = _compute_delivery(
                delivery_pricing,
                rule,
                rider_tier,
                decimals=decimals,
                fx_rate=fx_rate,
                include_surcharges_and_bonus=False,
            )
            splits = _format_splits(
                decimals,
                customer_paid=z,
                merchant_net=-rider_base_fee,
                platform_net=z,
                agent_net=z,
                rider_net=rider_base_fee,
                tax_amount=z,
            )
            return {
                "splits": splits,
                "tax_breakdown": {},
                "goods_net_for_gmv": fmt_money(z, decimals),
                "has_funds": rider_base_fee != ZERO,
                "restore_coupons": True,
                "explanation": "Merchant-fault cancel after pickup: merchant pays rider base fee",
            }
        splits = _format_splits(
            decimals, customer_paid=z, merchant_net=z, platform_net=z, agent_net=z, rider_net=z, tax_amount=z
        )
        return {
            "splits": splits,
            "tax_breakdown": {},
            "goods_net_for_gmv": fmt_money(z, decimals),
            "has_funds": False,
            "restore_coupons": True,
            "explanation": f"Merchant-fault cancel before pickup: full refund (stage={stage})",
        }

    if stage == "PREPARING":
        retain_ratio = Decimal("0.30")
        keep_delivery = False
    elif stage == "RIDER_PICKED_UP":
        retain_ratio = Decimal("0.50")
        keep_delivery = True
    else:
        raise ValidationError(f"Unsupported cancel stage: {stage}")

    _, per_line_m_disc, plat_cpn, agent_cpn, _ = _compute_line_coupons(
        lines, coupons or [], decimals=decimals, fx_rate=fx_rate
    )
    goods_net, _, tax_amount, tax_breakdown = _compute_tax_and_goods_with_coupons(
        lines,
        rule,
        decimals=decimals,
        tax_charged=tax_charged,
        fx_rate=fx_rate,
        scale_ratio=retain_ratio,
        per_line_merchant_disc=per_line_m_disc,
    )
    scaled_plat_cpn = quantize_money(plat_cpn * retain_ratio, decimals)
    scaled_agent_cpn = quantize_money(agent_cpn * retain_ratio, decimals)

    if keep_delivery:
        cust_deliv, rider_net, gold_bonus = _compute_delivery(
            delivery_pricing,
            rule,
            rider_tier,
            decimals=decimals,
            fx_rate=fx_rate,
            include_surcharges_and_bonus=True,
        )
        delivery_subsidy = rider_net - cust_deliv
    else:
        cust_deliv = z
        rider_net = z
        gold_bonus = z
        delivery_subsidy = z

    platform_commission = quantize_money(goods_net * platform_rate, decimals)
    agent_commission = quantize_money(goods_net * agent_rate, decimals)
    platform_net = platform_commission - delivery_subsidy - scaled_plat_cpn
    agent_net = agent_commission - scaled_agent_cpn
    merchant_net = goods_net - platform_commission - agent_commission
    customer_paid = goods_net + tax_amount + cust_deliv - scaled_plat_cpn - scaled_agent_cpn

    splits = _format_splits(
        decimals,
        customer_paid=customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=tax_amount,
    )
    has_funds = any(
        v != ZERO for v in (customer_paid, merchant_net, platform_net, agent_net, rider_net, tax_amount)
    )
    return {
        "splits": splits,
        "tax_breakdown": {k: fmt_money(v, decimals) for k, v in tax_breakdown.items()},
        "goods_net_for_gmv": fmt_money(z, decimals),
        "has_funds": has_funds,
        "restore_coupons": False,
        "explanation": (
            f"Customer-fault cancel at {stage}: retain {int(retain_ratio * 100)}% goods"
            + (f" + 100% delivery (gold_bonus={fmt_money(gold_bonus, decimals)})" if keep_delivery else "")
        ),
    }


def compute_refund_settlement(
    *,
    reason: str,
    decimals: int,
    orig_splits: dict[str, Decimal],
    orig_tax_breakdown: dict[str, Decimal],
    orig_comm_base: Decimal,
    orig_plat_comm: Decimal,
    orig_agent_comm: Decimal,
    orig_delivery_fee: Decimal,
    orig_plat_cpn: Decimal,
    orig_agent_cpn: Decimal,
    lines: list[dict[str, Any]],
    per_line_total_disc: list[Decimal],
    fx_rate: Decimal,
    fx_refund: Decimal | None = None,
    prev_state: dict[str, Any],
    line_refunds: list[dict[str, Any]],
    refund_items_amount: Decimal | None,
    refund_delivery_amount: Decimal,
    refund_tax_amount: Decimal | None,
    total_refund: Decimal,
) -> dict[str, Any]:
    """计算单次/多次部分售后退款的五方分账回冲（基于累计比例轧差，100% 退满时精确归零）。"""
    z = quantize_money(ZERO, decimals)
    orig_customer_paid = orig_splits["customer_paid"]
    orig_tax_total = orig_splits["tax_amount"]
    orig_rider_net = orig_splits["rider_net"]
    orig_deliv_sub = orig_rider_net - orig_delivery_fee
    orig_cust_goods = orig_customer_paid - orig_delivery_fee

    prev_cust_total = prev_state["refunded_customer_total"]
    prev_goods_total = prev_state["refunded_goods_total"]
    prev_deliv_total = prev_state["refunded_delivery_total"]
    prev_tax_total = prev_state["refunded_tax_total"]
    prev_plat_comm = prev_state["refunded_plat_comm_total"]
    prev_agent_comm = prev_state["refunded_agent_comm_total"]
    prev_plat_cpn = prev_state["refunded_plat_cpn_total"]
    prev_agent_cpn = prev_state["refunded_agent_cpn_total"]
    prev_rider = prev_state["refunded_rider_total"]
    prev_deliv_sub = prev_state["refunded_deliv_sub_total"]
    prev_comm_base = prev_state["refunded_comm_base_total"]
    prev_line_ref: dict[str, Decimal] = dict(prev_state["line_refunded"])
    prev_cat_tax_ref: dict[str, Decimal] = dict(prev_state["cat_tax_refunded"])

    if total_refund <= ZERO:
        raise ValidationError("total_refund_to_customer must be positive")
    if prev_cust_total + total_refund > orig_customer_paid:
        raise ValueError("REFUND_EXCEEDS_ORDER_PAID")
    if refund_delivery_amount > orig_delivery_fee - prev_deliv_total:
        raise ValueError("DELIVERY_REFUND_EXCEEDS_PAID")

    # 1. 平台关怀赔付：100% 由平台承担，不动商家、骑手、代理、税额及 GMV
    if reason == "GOODWILL":
        splits = _format_splits(
            decimals,
            customer_paid=-total_refund,
            merchant_net=z,
            platform_net=-total_refund,
            agent_net=z,
            rider_net=z,
            tax_amount=z,
        )
        return {
            "splits": splits,
            "cat_tax_deltas": {},
            "platform_comm_delta": fmt_money(z, decimals),
            "agent_comm_delta": fmt_money(z, decimals),
            "comm_base_delta": fmt_money(z, decimals),
            "state_update": {
                "refunded_customer_total": fmt_money(prev_cust_total + total_refund, decimals),
                "refunded_goods_total": fmt_money(prev_goods_total, decimals),
                "refunded_delivery_total": fmt_money(prev_deliv_total + refund_delivery_amount, decimals),
                "refunded_tax_total": fmt_money(prev_tax_total, decimals),
                "refunded_plat_comm_total": fmt_money(prev_plat_comm, decimals),
                "refunded_agent_comm_total": fmt_money(prev_agent_comm, decimals),
                "refunded_plat_cpn_total": fmt_money(prev_plat_cpn, decimals),
                "refunded_agent_cpn_total": fmt_money(prev_agent_cpn, decimals),
                "refunded_rider_total": fmt_money(prev_rider, decimals),
                "refunded_deliv_sub_total": fmt_money(prev_deliv_sub, decimals),
                "refunded_comm_base_total": fmt_money(prev_comm_base, decimals),
                "line_refunded": {k: fmt_money(v, decimals) for k, v in prev_line_ref.items()},
                "cat_tax_refunded": {k: fmt_money(v, decimals) for k, v in prev_cat_tax_ref.items()},
            },
            "explanation": f"Goodwill refund absorbed by platform ({fmt_money(total_refund, decimals)})",
        }

    # 2. 更新每行累计退款（供按行精确计算分品类税额）
    goods_portion_this_refund = total_refund - refund_delivery_amount
    if goods_portion_this_refund < ZERO:
        raise ValidationError("refund_delivery_amount exceeds total_refund_to_customer")

    new_line_ref = dict(prev_line_ref)
    line_cust_paid_map: dict[str, Decimal] = {}
    line_cat_map: dict[str, str] = {}
    for idx, ln in enumerate(lines):
        lid = str(ln.get("line_id") or f"L{idx + 1}")
        raw = quantize_money(Decimal(str(ln["unit_price"])) * Decimal(str(ln["qty"])) * fx_rate, decimals)
        disc = per_line_total_disc[idx] if idx < len(per_line_total_disc) else z
        line_cust_paid_map[lid] = max(z, raw - disc)
        line_cat_map[lid] = str(ln.get("category") or "DEFAULT").upper()

    fx_lr = fx_refund if fx_refund is not None else fx_rate
    if line_refunds:
        for lr in line_refunds:
            lid = str(lr.get("line_id") or "")
            amt = quantize_money(Decimal(str(lr.get("refund_amount", "0"))) * fx_lr, decimals)
            if lid in line_cust_paid_map:
                new_amt = new_line_ref.get(lid, z) + amt
                # 允许小幅不超过原商品行含税实付额（或含税价场景）
                cap = line_cust_paid_map[lid]
                if new_amt > cap and (new_amt - cap) > (orig_tax_total):
                    raise ValueError(f"LINE_REFUND_EXCEEDS_LINE_AMOUNT: {lid}")
                new_line_ref[lid] = min(new_amt, cap) if new_amt > cap else new_amt
    elif refund_items_amount is not None and refund_items_amount > ZERO:
        rem_weights = [
            (lid, max(z, line_cust_paid_map[lid] - new_line_ref.get(lid, z)))
            for lid in line_cust_paid_map
        ]
        if sum((w for _, w in rem_weights), z) > ZERO:
            for lid, part in _allocate_proportional(refund_items_amount, rem_weights, decimals):
                new_line_ref[lid] = new_line_ref.get(lid, z) + part

    new_goods_total = prev_goods_total + goods_portion_this_refund
    new_deliv_total = prev_deliv_total + refund_delivery_amount
    new_cust_total = prev_cust_total + total_refund

    if orig_cust_goods > ZERO:
        cum_ratio = Decimal("1") if new_goods_total >= orig_cust_goods else (new_goods_total / orig_cust_goods)
    else:
        cum_ratio = Decimal("0")

    if orig_delivery_fee > ZERO:
        cum_deliv_ratio = Decimal("1") if new_deliv_total >= orig_delivery_fee else (new_deliv_total / orig_delivery_fee)
    else:
        cum_deliv_ratio = Decimal("1") if new_goods_total >= orig_cust_goods else Decimal("0")

    # 3. 累计税额目标（100% 退满时强制精准对齐原税额，零尾差！）
    cat_tax_deltas: dict[str, Decimal] = {}
    new_cat_tax_ref = dict(prev_cat_tax_ref)
    if cum_ratio == Decimal("1"):
        for cat, orig_cat_tax in orig_tax_breakdown.items():
            prev_ct = prev_cat_tax_ref.get(cat, z)
            cat_tax_deltas[cat] = -(orig_cat_tax - prev_ct)
            new_cat_tax_ref[cat] = orig_cat_tax
        tax_rev = orig_tax_total - prev_tax_total
    elif refund_tax_amount is not None:
        tax_rev = min(orig_tax_total - prev_tax_total, quantize_money(refund_tax_amount, decimals))
        weights = [(cat, max(z, orig_ct - prev_cat_tax_ref.get(cat, z))) for cat, orig_ct in orig_tax_breakdown.items()]
        for cat, part in _allocate_proportional(tax_rev, weights, decimals):
            cat_tax_deltas[cat] = -part
            new_cat_tax_ref[cat] = prev_cat_tax_ref.get(cat, z) + part
    else:
        # 若按行退款且有品类税率明细，按各品类累计退额占比计算
        cat_orig_paid: dict[str, Decimal] = {}
        cat_new_ref: dict[str, Decimal] = {}
        if new_line_ref:
            for lid, paid in line_cust_paid_map.items():
                cat = line_cat_map[lid]
                cat_orig_paid[cat] = cat_orig_paid.get(cat, z) + paid
                cat_new_ref[cat] = cat_new_ref.get(cat, z) + new_line_ref.get(lid, z)
        total_tax_rev = z
        for cat, orig_cat_tax in orig_tax_breakdown.items():
            if new_line_ref and cat_orig_paid.get(cat, z) > ZERO:
                cat_ratio = min(Decimal("1"), cat_new_ref.get(cat, z) / cat_orig_paid[cat])
            else:
                cat_ratio = cum_ratio
            cum_ct = quantize_money(orig_cat_tax * cat_ratio, decimals)
            prev_ct = prev_cat_tax_ref.get(cat, z)
            d_ct = cum_ct - prev_ct
            if d_ct != z:
                cat_tax_deltas[cat] = -d_ct
            new_cat_tax_ref[cat] = cum_ct
            total_tax_rev += d_ct
        tax_rev = total_tax_rev

    # 4. 累计佣金、券补贴与 GMV 回冲
    cum_p_comm = orig_plat_comm if cum_ratio == Decimal("1") else quantize_money(orig_plat_comm * cum_ratio, decimals)
    cum_a_comm = orig_agent_comm if cum_ratio == Decimal("1") else quantize_money(orig_agent_comm * cum_ratio, decimals)
    cum_p_cpn = orig_plat_cpn if cum_ratio == Decimal("1") else quantize_money(orig_plat_cpn * cum_ratio, decimals)
    cum_a_cpn = orig_agent_cpn if cum_ratio == Decimal("1") else quantize_money(orig_agent_cpn * cum_ratio, decimals)
    cum_cb = orig_comm_base if cum_ratio == Decimal("1") else quantize_money(orig_comm_base * cum_ratio, decimals)

    d_p_comm = cum_p_comm - prev_plat_comm
    d_a_comm = cum_a_comm - prev_agent_comm
    d_p_cpn = cum_p_cpn - prev_plat_cpn
    d_a_cpn = cum_a_cpn - prev_agent_cpn
    d_cb = cum_cb - prev_comm_base

    # 5. 区分是否追回骑手配送费
    if reason == "ORDER_ABORTED":
        cum_rider_rev = orig_rider_net if cum_deliv_ratio == Decimal("1") else quantize_money(orig_rider_net * cum_deliv_ratio, decimals)
        cum_sub_rev = orig_deliv_sub if cum_deliv_ratio == Decimal("1") else quantize_money(orig_deliv_sub * cum_deliv_ratio, decimals)
        d_rider = cum_rider_rev - prev_rider
        d_sub = cum_sub_rev - prev_deliv_sub
        rider_delta = -d_rider
        platform_delta = -(d_p_comm - d_sub - d_p_cpn)
        agent_delta = -(d_a_comm - d_a_cpn)
        new_rider_ref = cum_rider_rev
        new_sub_ref = cum_sub_rev
    else:
        # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY: 骑手收入一分不扣，退还运费由商家承担
        rider_delta = z
        platform_delta = -(d_p_comm - d_p_cpn)
        agent_delta = -(d_a_comm - d_a_cpn)
        new_rider_ref = prev_rider
        new_sub_ref = prev_deliv_sub

    tax_delta = -tax_rev
    customer_cash_delta = -total_refund
    # 商家吸收精确尾差，保障五方变动和严格等于 customer_cash_delta
    merchant_delta = customer_cash_delta - platform_delta - agent_delta - rider_delta - tax_delta

    splits = _format_splits(
        decimals,
        customer_paid=customer_cash_delta,
        merchant_net=merchant_delta,
        platform_net=platform_delta,
        agent_net=agent_delta,
        rider_net=rider_delta,
        tax_amount=tax_delta,
    )
    return {
        "splits": splits,
        "cat_tax_deltas": {k: fmt_money(v, decimals) for k, v in cat_tax_deltas.items()},
        "platform_comm_delta": fmt_money(-d_p_comm, decimals),
        "agent_comm_delta": fmt_money(-d_a_comm, decimals),
        "comm_base_delta": fmt_money(-d_cb, decimals),
        "state_update": {
            "refunded_customer_total": fmt_money(new_cust_total, decimals),
            "refunded_goods_total": fmt_money(new_goods_total, decimals),
            "refunded_delivery_total": fmt_money(new_deliv_total, decimals),
            "refunded_tax_total": fmt_money(prev_tax_total + tax_rev, decimals),
            "refunded_plat_comm_total": fmt_money(cum_p_comm, decimals),
            "refunded_agent_comm_total": fmt_money(cum_a_comm, decimals),
            "refunded_plat_cpn_total": fmt_money(cum_p_cpn, decimals),
            "refunded_agent_cpn_total": fmt_money(cum_a_cpn, decimals),
            "refunded_rider_total": fmt_money(new_rider_ref, decimals),
            "refunded_deliv_sub_total": fmt_money(new_sub_ref, decimals),
            "refunded_comm_base_total": fmt_money(cum_cb, decimals),
            "line_refunded": {k: fmt_money(v, decimals) for k, v in new_line_ref.items()},
            "cat_tax_refunded": {k: fmt_money(v, decimals) for k, v in new_cat_tax_ref.items()},
        },
        "explanation": f"Order refund ({reason}): customer -{fmt_money(total_refund, decimals)}",
    }
