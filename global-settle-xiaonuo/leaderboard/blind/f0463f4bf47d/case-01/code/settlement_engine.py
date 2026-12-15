# -*- coding: utf-8 -*-
"""五方清结算分账引擎：多品类含税/价外税剥离、三方联合补贴券分摊、超额累进阶梯佣金与取消餐损裁定。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from utils import fmt_amt, fmt_rate, quantize_amt, to_dec


def compute_progressive_commission(
    start_gmv: Decimal,
    delta_gmv: Decimal,
    commission_tiers: list[dict[str, Any]],
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段计费：对 [start_gmv, start_gmv + delta_gmv] 跨档区间逐段切片计佣。"""
    zero = quantize_amt(Decimal("0"), decimals)
    if not commission_tiers or delta_gmv <= Decimal("0"):
        return zero, zero

    eff_start = max(Decimal("0"), start_gmv)
    eff_end = eff_start + delta_gmv

    parsed_tiers = []
    for t in commission_tiers:
        min_g = to_dec(t.get("min_gmv", "0")) or Decimal("0")
        max_raw = t.get("max_gmv")
        max_g = to_dec(max_raw, allow_none=True) if max_raw is not None else None
        p_rate = to_dec(t.get("platform_rate", "0")) or Decimal("0")
        a_rate = to_dec(t.get("agent_rate", "0")) or Decimal("0")
        parsed_tiers.append((min_g, max_g, p_rate, a_rate))

    parsed_tiers.sort(key=lambda x: x[0])

    raw_p_comm = Decimal("0")
    raw_a_comm = Decimal("0")
    covered = Decimal("0")

    for min_g, max_g, p_rate, a_rate in parsed_tiers:
        seg_low = max(eff_start, min_g)
        seg_high = eff_end if max_g is None else min(eff_end, max_g)
        if seg_high > seg_low:
            slice_amt = seg_high - seg_low
            raw_p_comm += slice_amt * p_rate
            raw_a_comm += slice_amt * a_rate
            covered += slice_amt

    # 若超出所有有上界档位，剩余未覆盖部分按最高档计费
    if covered < delta_gmv and parsed_tiers:
        rem_slice = delta_gmv - covered
        _, _, last_p_rate, last_a_rate = parsed_tiers[-1]
        raw_p_comm += rem_slice * last_p_rate
        raw_a_comm += rem_slice * last_a_rate

    return quantize_amt(raw_p_comm, decimals), quantize_amt(raw_a_comm, decimals)


def calculate_order_settlement(
    order: dict[str, Any],
    rule: dict[str, Any],
    rider_tier: str,
    prior_month_gmv: Decimal,
    mode: str = "COMPLETE",
    cancel_stage: str | None = None,
    fault_party: str | None = None,
) -> dict[str, Any]:
    """计算单笔订单完单或取消时的五方分账、税率拆解、联合补贴分摊与有效抽成基数。"""
    decimals = int(rule.get("currency_decimals", 2))
    zero_dec = quantize_amt(Decimal("0"), decimals)
    zero_str = fmt_amt(zero_dec, decimals)

    fx_raw = order.get("fx_rate")
    fx = to_dec(fx_raw) if (fx_raw is not None and str(fx_raw).strip() != "") else Decimal("1")
    assert fx is not None
    fx_rate_used = fmt_rate(fx, 4)

    dp = order.get("delivery_pricing") or {}
    customer_delivery_fee = quantize_amt((to_dec(dp.get("customer_delivery_fee", "0")) or Decimal("0")) * fx, decimals)
    rider_base_fee = quantize_amt((to_dec(dp.get("rider_base_fee", "0")) or Decimal("0")) * fx, decimals)
    distance_surcharge = quantize_amt((to_dec(dp.get("distance_surcharge", "0")) or Decimal("0")) * fx, decimals)
    weather_surcharge = quantize_amt((to_dec(dp.get("weather_surcharge", "0")) or Decimal("0")) * fx, decimals)
    night_surcharge = quantize_amt((to_dec(dp.get("night_surcharge", "0")) or Decimal("0")) * fx, decimals)

    ext_cfg = rule.get("ext_config") or {}
    gold_rate = to_dec(ext_cfg.get("gold_rider_bonus_rate", "0.10")) or Decimal("0.10")
    if (rider_tier or "STANDARD").upper() == "GOLD":
        gold_bonus = quantize_amt(rider_base_fee * gold_rate, decimals)
    else:
        gold_bonus = zero_dec

    full_rider_fee = quantize_amt(
        rider_base_fee + distance_surcharge + weather_surcharge + night_surcharge + gold_bonus,
        decimals,
    )

    lines = order.get("lines") or []
    cat_raw_subtotals: dict[str, Decimal] = {}
    for line in lines:
        cat = str(line.get("category") or "DEFAULT").strip()
        up = to_dec(line.get("unit_price", "0")) or Decimal("0")
        qty = Decimal(int(line.get("qty", 1)))
        line_total = quantize_amt(up * qty * fx, decimals)
        cat_raw_subtotals[cat] = quantize_amt(cat_raw_subtotals.get(cat, zero_dec) + line_total, decimals)

    # 取消订单特殊责任判定
    if mode == "CANCEL":
        st = (cancel_stage or "BEFORE_ACCEPT").upper()
        fp = (fault_party or "PLATFORM").upper()

        if st == "BEFORE_ACCEPT" or fp == "PLATFORM" or (fp == "MERCHANT" and st != "RIDER_PICKED_UP"):
            tax_breakdown = {cat: zero_str for cat in cat_raw_subtotals}
            return {
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": decimals,
                "fx_rate_used": fx_rate_used,
                "rule_id_used": rule["rule_id"],
                "net_items_amount": zero_str,
                "commission_base_amount": zero_str,
                "gross_items_amount": zero_str,
                "orig_platform_comm": zero_str,
                "orig_agent_comm": zero_str,
                "platform_subsidy": zero_str,
                "agent_subsidy": zero_str,
                "merchant_discount": zero_str,
                "tax_breakdown": tax_breakdown,
                "splits": {
                    "customer_paid": zero_str,
                    "merchant_net": zero_str,
                    "platform_net": zero_str,
                    "agent_net": zero_str,
                    "rider_net": zero_str,
                    "tax_amount": zero_str,
                },
            }

        if fp == "MERCHANT" and st == "RIDER_PICKED_UP":
            tax_breakdown = {cat: zero_str for cat in cat_raw_subtotals}
            return {
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": decimals,
                "fx_rate_used": fx_rate_used,
                "rule_id_used": rule["rule_id"],
                "net_items_amount": zero_str,
                "commission_base_amount": zero_str,
                "gross_items_amount": zero_str,
                "orig_platform_comm": zero_str,
                "orig_agent_comm": zero_str,
                "platform_subsidy": zero_str,
                "agent_subsidy": zero_str,
                "merchant_discount": zero_str,
                "tax_breakdown": tax_breakdown,
                "splits": {
                    "customer_paid": zero_str,
                    "merchant_net": fmt_amt(-rider_base_fee, decimals),
                    "platform_net": zero_str,
                    "agent_net": zero_str,
                    "rider_net": fmt_amt(rider_base_fee, decimals),
                    "tax_amount": zero_str,
                },
            }

        alpha = Decimal("0.30") if st == "PREPARING" else Decimal("0.50")
        has_delivery = (st == "RIDER_PICKED_UP")
    else:
        alpha = Decimal("1.00")
        has_delivery = True

    # 处理三方联合优惠券分摊
    coupons = order.get("coupons") or []
    cat_total_disc: dict[str, Decimal] = {cat: zero_dec for cat in cat_raw_subtotals}
    cat_merch_disc: dict[str, Decimal] = {cat: zero_dec for cat in cat_raw_subtotals}
    total_platform_subsidy = zero_dec
    total_agent_subsidy = zero_dec
    total_merchant_discount = zero_dec
    total_coupon_discount = zero_dec

    for cpn in coupons:
        disc_raw = to_dec(cpn.get("discount_amount", "0")) or Decimal("0")
        disc = quantize_amt(disc_raw * fx, decimals)
        if disc <= zero_dec:
            continue
        p_ratio = to_dec(cpn.get("platform_ratio", "0")) or Decimal("0")
        a_ratio = to_dec(cpn.get("agent_ratio", "0")) or Decimal("0")
        p_sub = quantize_amt(disc * p_ratio, decimals)
        a_sub = quantize_amt(disc * a_ratio, decimals)
        m_disc = quantize_amt(disc - p_sub - a_sub, decimals)

        total_platform_subsidy = quantize_amt(total_platform_subsidy + p_sub, decimals)
        total_agent_subsidy = quantize_amt(total_agent_subsidy + a_sub, decimals)
        total_merchant_discount = quantize_amt(total_merchant_discount + m_disc, decimals)
        total_coupon_discount = quantize_amt(total_coupon_discount + disc, decimals)

        allowed_cats = set(cpn.get("allowed_categories") or [])
        if allowed_cats:
            elig_cats = [c for c in cat_raw_subtotals if c in allowed_cats and cat_raw_subtotals[c] > zero_dec]
        else:
            elig_cats = [c for c in cat_raw_subtotals if cat_raw_subtotals[c] > zero_dec]
        if not elig_cats:
            elig_cats = [c for c in cat_raw_subtotals if cat_raw_subtotals[c] > zero_dec]

        if elig_cats:
            elig_sum = sum((cat_raw_subtotals[c] for c in elig_cats), zero_dec)
            if elig_sum > zero_dec:
                alloc_d: dict[str, Decimal] = {}
                alloc_m: dict[str, Decimal] = {}
                for c in elig_cats:
                    alloc_d[c] = quantize_amt(disc * cat_raw_subtotals[c] / elig_sum, decimals)
                    alloc_m[c] = quantize_amt(m_disc * cat_raw_subtotals[c] / elig_sum, decimals)
                largest_c = max(elig_cats, key=lambda k: cat_raw_subtotals[k])
                diff_d = quantize_amt(disc - sum(alloc_d.values(), zero_dec), decimals)
                if diff_d != zero_dec:
                    alloc_d[largest_c] = quantize_amt(alloc_d[largest_c] + diff_d, decimals)
                diff_m = quantize_amt(m_disc - sum(alloc_m.values(), zero_dec), decimals)
                if diff_m != zero_dec:
                    alloc_m[largest_c] = quantize_amt(alloc_m[largest_c] + diff_m, decimals)

                for c in elig_cats:
                    cat_total_disc[c] = quantize_amt(cat_total_disc[c] + alloc_d[c], decimals)
                    cat_merch_disc[c] = quantize_amt(cat_merch_disc[c] + alloc_m[c], decimals)

    # 扣除商家自担折扣后的各品类有效对价（税基）
    cat_eff_subtotals: dict[str, Decimal] = {}
    for cat, raw_sub in cat_raw_subtotals.items():
        cat_eff_subtotals[cat] = max(zero_dec, quantize_amt(raw_sub - cat_merch_disc.get(cat, zero_dec), decimals))

    tax_mode = (rule.get("tax_mode") or "INCLUSIVE").upper()
    cat_rates = rule.get("category_tax_rates") or {}
    def_tax_rate = to_dec(rule.get("default_tax_rate", "0")) or Decimal("0")
    comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_AFTER_MERCHANT_DISCOUNT").upper()

    tax_breakdown_dec: dict[str, Decimal] = {}
    tax_charged_raw = order.get("tax_charged")
    has_explicit_tax = tax_charged_raw is not None and str(tax_charged_raw).strip() != ""

    if tax_mode == "INCLUSIVE":
        total_eff_gross = sum(cat_eff_subtotals.values(), zero_dec)
        retained_eff_gross = quantize_amt(total_eff_gross * alpha, decimals)

        cat_retained_gross: dict[str, Decimal] = {}
        for cat, sub in cat_eff_subtotals.items():
            cat_retained_gross[cat] = quantize_amt(sub * alpha, decimals)

        if cat_retained_gross:
            diff_g = retained_eff_gross - sum(cat_retained_gross.values(), zero_dec)
            if diff_g != zero_dec:
                largest_cat = max(cat_eff_subtotals.keys(), key=lambda k: cat_eff_subtotals[k])
                cat_retained_gross[largest_cat] = quantize_amt(cat_retained_gross[largest_cat] + diff_g, decimals)

        for cat, rg in cat_retained_gross.items():
            r = to_dec(cat_rates.get(cat, def_tax_rate)) or Decimal("0")
            cat_net = quantize_amt(rg / (Decimal("1") + r), decimals)
            cat_tax = quantize_amt(rg - cat_net, decimals)
            tax_breakdown_dec[cat] = cat_tax

        if has_explicit_tax:
            explicit_full_tax = quantize_amt((to_dec(tax_charged_raw) or Decimal("0")) * fx, decimals)
            tax_amount_dec = quantize_amt(explicit_full_tax * alpha, decimals)
            if tax_breakdown_dec:
                diff_t = tax_amount_dec - sum(tax_breakdown_dec.values(), zero_dec)
                if diff_t != zero_dec:
                    largest_cat = max(cat_eff_subtotals.keys(), key=lambda k: cat_eff_subtotals[k])
                    tax_breakdown_dec[largest_cat] = quantize_amt(tax_breakdown_dec[largest_cat] + diff_t, decimals)
        else:
            tax_amount_dec = quantize_amt(sum(tax_breakdown_dec.values(), zero_dec), decimals)

        retained_items_net = quantize_amt(retained_eff_gross - tax_amount_dec, decimals)
        retained_items_gross = retained_eff_gross

        if comm_base_mode == "GROSS_EX_TAX":
            raw_net_sum = zero_dec
            for cat, raw_sub in cat_raw_subtotals.items():
                r = to_dec(cat_rates.get(cat, def_tax_rate)) or Decimal("0")
                rg_raw = quantize_amt(raw_sub * alpha, decimals)
                raw_net_sum = quantize_amt(raw_net_sum + quantize_amt(rg_raw / (Decimal("1") + r), decimals), decimals)
            commission_base = raw_net_sum
        else:
            commission_base = retained_items_net

        p_sub_ret = quantize_amt(total_platform_subsidy * alpha, decimals)
        a_sub_ret = quantize_amt(total_agent_subsidy * alpha, decimals)

        if mode == "COMPLETE" and order.get("customer_paid") is not None:
            customer_paid_dec = quantize_amt((to_dec(order["customer_paid"]) or Decimal("0")) * fx, decimals)
        else:
            customer_paid_dec = quantize_amt(
                retained_eff_gross - p_sub_ret - a_sub_ret + (customer_delivery_fee if has_delivery else zero_dec),
                decimals,
            )
    else:
        # EXCLUSIVE 价外税模式
        total_eff_net = sum(cat_eff_subtotals.values(), zero_dec)
        retained_items_net = quantize_amt(total_eff_net * alpha, decimals)

        full_cat_tax: dict[str, Decimal] = {}
        for cat, sub in cat_eff_subtotals.items():
            r = to_dec(cat_rates.get(cat, def_tax_rate)) or Decimal("0")
            full_cat_tax[cat] = quantize_amt(sub * r, decimals)

        if has_explicit_tax:
            full_total_tax = quantize_amt((to_dec(tax_charged_raw) or Decimal("0")) * fx, decimals)
            if full_cat_tax:
                diff_t = full_total_tax - sum(full_cat_tax.values(), zero_dec)
                if diff_t != zero_dec:
                    largest_cat = max(cat_eff_subtotals.keys(), key=lambda k: cat_eff_subtotals[k])
                    full_cat_tax[largest_cat] = quantize_amt(full_cat_tax[largest_cat] + diff_t, decimals)
        else:
            full_total_tax = quantize_amt(sum(full_cat_tax.values(), zero_dec), decimals)

        tax_amount_dec = quantize_amt(full_total_tax * alpha, decimals)
        for cat, ft in full_cat_tax.items():
            tax_breakdown_dec[cat] = quantize_amt(ft * alpha, decimals)

        if tax_breakdown_dec:
            diff_ret_t = tax_amount_dec - sum(tax_breakdown_dec.values(), zero_dec)
            if diff_ret_t != zero_dec:
                largest_cat = max(cat_eff_subtotals.keys(), key=lambda k: cat_eff_subtotals[k])
                tax_breakdown_dec[largest_cat] = quantize_amt(tax_breakdown_dec[largest_cat] + diff_ret_t, decimals)

        retained_items_gross = quantize_amt(retained_items_net + tax_amount_dec, decimals)
        if comm_base_mode == "GROSS_EX_TAX":
            commission_base = quantize_amt(sum(cat_raw_subtotals.values(), zero_dec) * alpha, decimals)
        else:
            commission_base = retained_items_net

        p_sub_ret = quantize_amt(total_platform_subsidy * alpha, decimals)
        a_sub_ret = quantize_amt(total_agent_subsidy * alpha, decimals)

        if mode == "COMPLETE" and order.get("customer_paid") is not None:
            customer_paid_dec = quantize_amt((to_dec(order["customer_paid"]) or Decimal("0")) * fx, decimals)
        else:
            customer_paid_dec = quantize_amt(
                retained_items_net + tax_amount_dec - p_sub_ret - a_sub_ret
                + (customer_delivery_fee if has_delivery else zero_dec),
                decimals,
            )

    platform_commission, agent_commission = compute_progressive_commission(
        start_gmv=prior_month_gmv,
        delta_gmv=commission_base,
        commission_tiers=rule.get("commission_tiers") or [],
        decimals=decimals,
    )

    rider_net_dec = full_rider_fee if has_delivery else zero_dec
    delivery_diff = quantize_amt(customer_delivery_fee - rider_net_dec, decimals) if has_delivery else zero_dec
    platform_net_dec = quantize_amt(platform_commission + delivery_diff - p_sub_ret, decimals)
    agent_net_dec = quantize_amt(agent_commission - a_sub_ret, decimals)
    merchant_net_dec = quantize_amt(
        customer_paid_dec - tax_amount_dec - platform_net_dec - agent_net_dec - rider_net_dec,
        decimals,
    )

    tax_breakdown_str = {cat: fmt_amt(val, decimals) for cat, val in tax_breakdown_dec.items()}
    return {
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": decimals,
        "fx_rate_used": fx_rate_used,
        "rule_id_used": rule["rule_id"],
        "net_items_amount": fmt_amt(retained_items_net, decimals),
        "commission_base_amount": fmt_amt(commission_base, decimals),
        "gross_items_amount": fmt_amt(retained_items_gross, decimals),
        "orig_platform_comm": fmt_amt(platform_commission, decimals),
        "orig_agent_comm": fmt_amt(agent_commission, decimals),
        "platform_subsidy": fmt_amt(p_sub_ret, decimals),
        "agent_subsidy": fmt_amt(a_sub_ret, decimals),
        "merchant_discount": fmt_amt(quantize_amt(total_merchant_discount * alpha, decimals), decimals),
        "tax_breakdown": tax_breakdown_str,
        "splits": {
            "customer_paid": fmt_amt(customer_paid_dec, decimals),
            "merchant_net": fmt_amt(merchant_net_dec, decimals),
            "platform_net": fmt_amt(platform_net_dec, decimals),
            "agent_net": fmt_amt(agent_net_dec, decimals),
            "rider_net": fmt_amt(rider_net_dec, decimals),
            "tax_amount": fmt_amt(tax_amount_dec, decimals),
        },
    }
