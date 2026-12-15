# -*- coding: utf-8 -*-
"""清结算定价引擎：多税率、含税/价外税、联合券分摊、超额累进佣金与分阶段取消。

关键不变量：
- 所有金额 Decimal 计算，按币种小数位 quantize；
- 五方（商家/平台/代理/骑手/税款）变动之和严格等于顾客实付现金变动；
- 优惠券商家自担部分冲减税基与抽成基数，平台/代理补贴不冲减默认抽成基数。
"""
from __future__ import annotations

from typing import Any

from common import ApiError
from money import AmountError, ZERO, allocate_proportional, dec, fmt, quant

DEFAULT_GOLD_BONUS_RATE = "0.10"


def _line_rows(lines: Any, decimals: int) -> list[dict]:
    if not isinstance(lines, list) or not lines:
        raise ApiError(400, "INVALID_LINES", "lines 不能为空")
    out = []
    for idx, line in enumerate(lines):
        if not isinstance(line, dict):
            raise ApiError(400, "INVALID_LINES", f"lines[{idx}] 必须是对象")
        try:
            unit_price = dec(line.get("unit_price"), f"lines[{idx}].unit_price")
            qty_raw = line.get("qty", 1)
            if isinstance(qty_raw, bool):
                raise AmountError("qty 非法")
            qty_dec = dec(qty_raw, f"lines[{idx}].qty")
            if qty_dec != qty_dec.to_integral_value() or qty_dec <= 0:
                raise AmountError("qty 必须是正整数")
            qty = int(qty_dec)
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if unit_price < 0:
            raise ApiError(400, "INVALID_AMOUNT", f"lines[{idx}].unit_price 不能为负")
        gross = quant(unit_price * qty, decimals)
        out.append({
            "line_id": line.get("line_id"),
            "sku": line.get("sku"),
            "category": str(line.get("category") or "").upper(),
            "unit_price": unit_price,
            "qty": qty,
            "gross": gross,
            "raw": line,
        })
    return out


def category_rate(rule: dict, category: str):
    rates = rule.get("category_tax_rates") or {}
    raw = rates.get(category)
    if raw is None:
        raw = rates.get(str(category).upper())
    if raw is None:
        raw = rule.get("default_tax_rate", "0")
    return dec(raw, "tax_rate")


def _compute_original_tax(rule: dict, rows: list[dict]) -> dict:
    decimals = int(rule["currency_decimals"])
    tax_mode = rule.get("tax_mode", "EXCLUSIVE")
    line_data = []
    goods_gross = ZERO
    goods_net = ZERO
    tax_total = ZERO
    category_tax: dict[str, Any] = {}
    for row in rows:
        rate = category_rate(rule, row["category"])
        gross = row["gross"]
        goods_gross += gross
        if tax_mode == "INCLUSIVE":
            net = quant(gross / (1 + rate), decimals) if rate >= 0 else gross
            tax = gross - net
        else:
            net = gross
            tax = quant(gross * rate, decimals)
        goods_net += net
        tax_total += tax
        cat = row["category"] or "UNCATEGORIZED"
        category_tax[cat] = category_tax.get(cat, ZERO) + tax
        line_data.append({"rate": rate, "net": net, "tax": tax})
    return {
        "line_data": line_data,
        "goods_gross": quant(goods_gross, decimals),
        "goods_net": quant(goods_net, decimals),
        "tax_total": quant(tax_total, decimals),
        "category_tax": {k: quant(v, decimals) for k, v in category_tax.items()},
    }


def _split_coupon_amount(amount, ratios: dict, decimals: int) -> tuple:
    """把券面折扣严格拆成 platform/agent/merchant 三份（尾差归商家承担）。"""
    p = quant(amount * dec(ratios.get("platform_ratio", "0")), decimals)
    a = quant(amount * dec(ratios.get("agent_ratio", "0")), decimals)
    m = quant(amount - p - a, decimals)
    return p, a, m


def quote_order(rule: dict, lines: Any, tax_charged, delivery: dict,
                coupon_specs: list[dict] | None = None) -> dict:
    """计算商品/税/券分摊/应收；返回逐行明细与有效抽成基数。"""
    decimals = int(rule["currency_decimals"])
    rows = _line_rows(lines, decimals)
    tax_mode = rule.get("tax_mode", "EXCLUSIVE")
    original = _compute_original_tax(rule, rows)

    n = len(rows)
    line_discounts = [ZERO for _ in range(n)]
    line_merchant_discounts = [ZERO for _ in range(n)]
    coupon_lines: list[dict] = []
    total_discount = ZERO
    platform_subsidy = ZERO
    agent_subsidy = ZERO
    merchant_discount = ZERO

    for spec in coupon_specs or []:
        try:
            amount = quant(dec(spec.get("discount_amount"), "discount_amount"), decimals)
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if amount <= 0:
            continue
        allowed = [str(c).upper() for c in (spec.get("allowed_categories") or [])]
        eligible = [i for i in range(n)
                    if rows[i]["gross"] > 0 and (not allowed or rows[i]["category"] in allowed)]
        if not eligible:
            raise ApiError(400, "COUPON_NOT_APPLICABLE",
                           f"券 {spec.get('coupon_id')} 在命中品类内无可分摊商品行")
        weights = [rows[i]["gross"] for i in eligible]
        ratios = {
            "platform_ratio": spec.get("platform_ratio", "0"),
            "agent_ratio": spec.get("agent_ratio", "0"),
            "merchant_ratio": spec.get("merchant_ratio", "0"),
        }
        # 先按券面总折扣拆三方出资，再分别按原价占比分摊到行，保证预算消耗与分账严格一致
        p_total, a_total, m_total = _split_coupon_amount(amount, ratios, decimals)
        p_allocs = allocate_proportional(p_total, weights, decimals)
        a_allocs = allocate_proportional(a_total, weights, decimals)
        m_allocs = allocate_proportional(m_total, weights, decimals)
        allocated = []
        for idx, i in enumerate(eligible):
            line_amt = quant(p_allocs[idx] + a_allocs[idx] + m_allocs[idx], decimals)
            if line_amt > row_gross_check(rows[i]):
                raise ApiError(409, "COUPON_EXCEEDS_GOODS",
                               f"券 {spec.get('coupon_id')} 在行 {rows[i]['line_id']} 折后为负")
            line_discounts[i] += line_amt
            line_merchant_discounts[i] += m_allocs[idx]
            allocated.append(line_amt)
        total_discount += amount
        platform_subsidy += p_total
        agent_subsidy += a_total
        merchant_discount += m_total
        coupon_lines.append({
            "coupon_id": spec.get("coupon_id"),
            "campaign_id": spec.get("campaign_id"),
            "discount_amount": fmt(amount, decimals),
            "platform_subsidy": fmt(p_total, decimals),
            "agent_subsidy": fmt(a_total, decimals),
            "merchant_discount": fmt(m_total, decimals),
            "allocations": [
                {"line_id": rows[i]["line_id"], "discount": fmt(x, decimals)}
                for i, x in zip(eligible, allocated)
            ],
        })
        if total_discount > sum((r["gross"] + original["line_data"][i]["tax"]
                                 if tax_mode == "EXCLUSIVE" else r["gross"]
                                 for i, r in enumerate(rows)), ZERO):
            raise ApiError(400, "COUPON_EXCEEDS_GOODS", "券面折扣超过商品金额")

    explicit_tax = tax_charged is not None and str(tax_charged).strip() != ""
    line_details = []
    goods_gross = ZERO
    goods_net = ZERO
    tax_total = ZERO
    category_tax: dict[str, Any] = {}
    taxable_total = ZERO
    provisional_taxes = []
    for i, row in enumerate(rows):
        rate = original["line_data"][i]["rate"]
        gross = row["gross"]
        md = quant(line_merchant_discounts[i], decimals)
        taxable = quant(gross - md, decimals)
        taxable_total += taxable
        if tax_mode == "INCLUSIVE":
            provisional_net = quant(taxable / (1 + rate), decimals) if rate >= 0 else taxable
            provisional_tax = taxable - provisional_net
        else:
            provisional_net = taxable
            provisional_tax = quant(taxable * rate, decimals)
        provisional_taxes.append(provisional_tax)
        line_disc = quant(line_discounts[i], decimals)
        customer_line = quant(gross - line_disc + (provisional_tax if tax_mode == "EXCLUSIVE" else ZERO), decimals)
        line_details.append({
            "line_id": row["line_id"], "sku": row["sku"], "category": row["category"],
            "unit_price": fmt(row["unit_price"], decimals), "qty": row["qty"],
            "gross": fmt(gross, decimals), "discount": fmt(line_disc, decimals),
            "customer_amount": fmt(customer_line, decimals),
            "merchant_discount": fmt(md, decimals),
            "taxable_gross": fmt(taxable, decimals),
            "net": fmt(provisional_net, decimals), "tax": fmt(provisional_tax, decimals),
            "rate": str(rate),
        })
        goods_gross += gross
        goods_net += provisional_net
        tax_total += provisional_tax
        cat = row["category"] or "UNCATEGORIZED"
        category_tax[cat] = category_tax.get(cat, ZERO) + provisional_tax

    if explicit_tax:
        try:
            tax_total = quant(dec(tax_charged, "tax_charged"), decimals)
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if tax_total < 0:
            raise ApiError(400, "INVALID_AMOUNT", "tax_charged 不能为负")
        cats = list(category_tax.keys())
        if cats:
            weights = [category_tax[c] for c in cats]
            scaled = allocate_proportional(tax_total, weights, decimals)
            category_tax = dict(zip(cats, scaled))
        else:
            category_tax = {"UNCATEGORIZED": tax_total}
        if tax_mode == "INCLUSIVE":
            goods_net = quant(taxable_total - tax_total, decimals)
        else:
            goods_net = quant(taxable_total, decimals)
        nets = allocate_proportional(goods_net, [dec(ld["taxable_gross"]) for ld in line_details], decimals)
        for ld, net in zip(line_details, nets):
            ld["net"] = fmt(net, decimals)

    goods_gross = quant(goods_gross, decimals)
    goods_net = quant(goods_net, decimals)
    tax_total = quant(tax_total, decimals)
    platform_subsidy = quant(platform_subsidy, decimals)
    agent_subsidy = quant(agent_subsidy, decimals)
    merchant_discount = quant(merchant_discount, decimals)
    total_discount = quant(total_discount, decimals)
    if tax_mode == "INCLUSIVE":
        goods_customer_total = quant(taxable_total - platform_subsidy - agent_subsidy, decimals)
    else:
        goods_customer_total = quant(taxable_total + tax_total - platform_subsidy - agent_subsidy, decimals)

    base_mode = str((rule.get("ext_config") or {}).get("commission_base_mode", "")).upper()
    commission_base = original["goods_net"] if base_mode == "GROSS_EX_TAX" else goods_net
    return {
        "rows": rows,
        "line_details": line_details,
        "goods_gross": goods_gross,
        "goods_net": goods_net,
        "original_goods_net": original["goods_net"],
        "tax_total": tax_total,
        "tax_breakdown": {k: quant(v, decimals) for k, v in category_tax.items()},
        "tax_mode": tax_mode,
        "goods_customer_total": goods_customer_total,
        "total_discount": total_discount,
        "platform_subsidy": platform_subsidy,
        "agent_subsidy": agent_subsidy,
        "merchant_discount": merchant_discount,
        "coupon_lines": coupon_lines,
        "commission_base": commission_base,
    }


def row_gross_check(row: dict):
    return row["gross"]


def select_commission_tier(rule: dict, cumulative_net) -> dict:
    """兼容旧调用：返回累计额所在档位。新结算统一走 progressive_commission。"""
    tiers = rule.get("commission_tiers") or []
    if not tiers:
        return {"platform_rate": "0", "agent_rate": "0"}
    chosen = None
    ordered = sorted(tiers, key=lambda t: dec(t.get("min_gmv", "0")))
    for tier in ordered:
        try:
            lo = dec(tier.get("min_gmv", "0"))
            hi_raw = tier.get("max_gmv")
            hi = dec(hi_raw) if hi_raw is not None else None
        except AmountError:
            continue
        if cumulative_net >= lo and (hi is None or cumulative_net < hi):
            chosen = tier
            break
    return chosen or (ordered[-1] if cumulative_net >= dec(ordered[-1].get("min_gmv", "0")) else ordered[0])


def progressive_commission(rule: dict, cumulative_before, amount) -> tuple:
    """超额累进分段佣金：返回 (platform_commission, agent_commission, segments)。"""
    decimals = int(rule["currency_decimals"])
    tiers = sorted(rule.get("commission_tiers") or [], key=lambda t: dec(t.get("min_gmv", "0")))
    amount = dec(amount)
    if amount <= 0 or not tiers:
        return ZERO, ZERO, []
    cursor = dec(cumulative_before)
    end = cursor + amount
    total_p = ZERO
    total_a = ZERO
    segments = []
    for tier in tiers:
        lo = dec(tier.get("min_gmv", "0"))
        hi_raw = tier.get("max_gmv")
        hi = dec(hi_raw) if hi_raw is not None else None
        seg_start = max(cursor, lo)
        seg_end = min(end, hi) if hi is not None else end
        if seg_end > seg_start:
            seg = seg_end - seg_start
            p = quant(seg * dec(tier.get("platform_rate", "0")), decimals)
            a = quant(seg * dec(tier.get("agent_rate", "0")), decimals)
            total_p += p
            total_a += a
            segments.append({
                "from": fmt(seg_start, decimals), "to": fmt(seg_end, decimals),
                "amount": fmt(seg, decimals),
                "platform_rate": str(tier.get("platform_rate", "0")),
                "agent_rate": str(tier.get("agent_rate", "0")),
                "platform_commission": fmt(p, decimals),
                "agent_commission": fmt(a, decimals),
            })
    return quant(total_p, decimals), quant(total_a, decimals), segments


def gold_bonus_rate(rule: dict):
    ext = rule.get("ext_config") or {}
    raw = ext.get("gold_rider_bonus_rate", DEFAULT_GOLD_BONUS_RATE)
    try:
        if isinstance(raw, str) and raw.strip().endswith("%"):
            return dec(raw.strip()[:-1], "gold_rider_bonus_rate") / dec("100")
        return dec(raw, "gold_rider_bonus_rate")
    except AmountError:
        return dec(DEFAULT_GOLD_BONUS_RATE)


def rider_income(rule: dict, delivery: dict, rider_tier: str) -> tuple:
    decimals = int(rule["currency_decimals"])
    try:
        base = dec(delivery.get("rider_base_fee", "0"), "rider_base_fee")
        distance = dec(delivery.get("distance_surcharge", "0"), "distance_surcharge")
        weather = dec(delivery.get("weather_surcharge", "0"), "weather_surcharge")
        night = dec(delivery.get("night_surcharge", "0"), "night_surcharge")
    except AmountError as e:
        raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
    for name, val in (("rider_base_fee", base), ("distance_surcharge", distance),
                      ("weather_surcharge", weather), ("night_surcharge", night)):
        if val < 0:
            raise ApiError(400, "INVALID_AMOUNT", f"{name} 不能为负")
    bonus = ZERO
    if str(rider_tier or "").upper() == "GOLD":
        bonus = quant(base * gold_bonus_rate(rule), decimals)
    total = quant(base + distance + weather + night + bonus, decimals)
    return total, {
        "rider_base_fee": quant(base, decimals),
        "distance_surcharge": quant(distance, decimals),
        "weather_surcharge": quant(weather, decimals),
        "night_surcharge": quant(night, decimals),
        "gold_bonus": bonus,
    }


def _delivery_fee(delivery: dict, decimals: int):
    try:
        fee = dec(delivery.get("customer_delivery_fee", "0"), "customer_delivery_fee")
    except AmountError as e:
        raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
    if fee < 0:
        raise ApiError(400, "INVALID_AMOUNT", "customer_delivery_fee 不能为负")
    return quant(fee, decimals)


def expected_customer_paid(rule: dict, lines: Any, tax_charged, delivery: dict,
                           coupon_specs: list[dict] | None = None):
    quote = quote_order(rule, lines, tax_charged, delivery, coupon_specs)
    decimals = int(rule["currency_decimals"])
    fee = _delivery_fee(delivery, decimals)
    return quant(quote["goods_customer_total"] + fee, decimals)


def compute_completion(rule: dict, lines: Any, tax_charged, delivery: dict,
                       customer_paid, cumulative_before, rider_tier: str,
                       coupon_specs: list[dict] | None = None) -> dict:
    """完单分账：商家、平台、代理、骑手、税款五方之和严格等于顾客实付。"""
    decimals = int(rule["currency_decimals"])
    quote = quote_order(rule, lines, tax_charged, delivery, coupon_specs)
    try:
        paid = quant(dec(customer_paid, "customer_paid"), decimals)
    except AmountError as e:
        raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
    if paid < 0:
        raise ApiError(400, "INVALID_AMOUNT", "customer_paid 不能为负")
    fee = _delivery_fee(delivery, decimals)
    rider_total, rider_parts = rider_income(rule, delivery, rider_tier)
    platform_commission, agent_net, segments = progressive_commission(
        rule, cumulative_before, quote["commission_base"])
    platform_delivery = quant(fee - rider_total, decimals)
    platform_net = quant(platform_commission - quote["platform_subsidy"] + platform_delivery, decimals)
    agent_net = quant(agent_net - quote["agent_subsidy"], decimals)
    merchant_net = quant(paid - platform_net - agent_net - rider_total - quote["tax_total"], decimals)
    splits = {
        "customer_paid": fmt(paid, decimals),
        "merchant_net": fmt(merchant_net, decimals),
        "platform_net": fmt(platform_net, decimals),
        "agent_net": fmt(agent_net, decimals),
        "rider_net": fmt(rider_total, decimals),
        "tax_amount": fmt(quote["tax_total"], decimals),
    }
    _assert_conservation(splits, decimals)
    return {
        "splits": splits,
        "tax_breakdown": {k: fmt(v, decimals) for k, v in quote["tax_breakdown"].items()},
        "goods_net": quote["goods_net"],
        "goods_gross": quote["goods_gross"],
        "tax_total": quote["tax_total"],
        "rider_parts": rider_parts,
        "quote": quote,
        "platform_commission": platform_commission,
        "agent_commission": quant(agent_net + quote["agent_subsidy"], decimals),
        "agent_commission_gross": quant(dec(agent_net) + quote["agent_subsidy"], decimals),
        "platform_delivery": platform_delivery,
        "commission_segments": segments,
        "commission_base": quote["commission_base"],
    }


def compute_cancellation(rule: dict, lines: Any, tax_charged, delivery: dict,
                         stage: str, fault_party: str, cumulative_before,
                         rider_tier: str, coupon_specs: list[dict] | None = None) -> dict:
    """取消结清：按责任方与阶段计算餐损/空跑赔付。"""
    decimals = int(rule["currency_decimals"])
    stage = str(stage or "").upper()
    fault = str(fault_party or "").upper()
    zero_splits = {
        "customer_paid": fmt(ZERO, decimals),
        "merchant_net": fmt(ZERO, decimals),
        "platform_net": fmt(ZERO, decimals),
        "agent_net": fmt(ZERO, decimals),
        "rider_net": fmt(ZERO, decimals),
        "tax_amount": fmt(ZERO, decimals),
    }
    quote = quote_order(rule, lines, tax_charged, delivery, coupon_specs)
    fee = _delivery_fee(delivery, decimals)
    rider_total, _parts = rider_income(rule, delivery, rider_tier)

    if fault == "PLATFORM" or stage == "BEFORE_ACCEPT":
        return {"splits": zero_splits, "tax_breakdown": {}, "retained_goods": ZERO,
                "goods_net": quote["goods_net"], "quote": quote}

    if fault == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            try:
                base = quant(dec(delivery.get("rider_base_fee", "0"), "rider_base_fee"), decimals)
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            splits = dict(zero_splits)
            splits["merchant_net"] = fmt(-base, decimals)
            splits["rider_net"] = fmt(base, decimals)
            _assert_conservation(splits, decimals)
            return {"splits": splits, "tax_breakdown": {}, "retained_goods": ZERO,
                    "goods_net": quote["goods_net"], "quote": quote}
        return {"splits": zero_splits, "tax_breakdown": {}, "retained_goods": ZERO,
                "goods_net": quote["goods_net"], "quote": quote}

    if fault != "CUSTOMER":
        raise ApiError(400, "INVALID_FAULT_PARTY", f"非法 fault_party: {fault_party}")

    if stage == "PREPARING":
        retained_goods = quant(quote["goods_customer_total"] * dec("0.30"), decimals)
        tax_retained = quant(quote["tax_total"] * dec("0.30"), decimals)
    elif stage == "RIDER_PICKED_UP":
        retained_goods = quant(quote["goods_customer_total"] * dec("0.50"), decimals)
        tax_retained = quant(quote["tax_total"] * dec("0.50"), decimals)
    else:
        return {"splits": zero_splits, "tax_breakdown": {}, "retained_goods": ZERO,
                "goods_net": quote["goods_net"], "quote": quote}

    retained_net = quant(retained_goods - tax_retained, decimals)
    platform_commission, agent_commission, _seg = progressive_commission(
        rule, cumulative_before, retained_net)
    agent_net = quant(agent_commission - quote["agent_subsidy"], decimals)
    if stage == "PREPARING":
        rider_net = ZERO
        platform_delivery = ZERO
        customer_paid = retained_goods
    else:
        rider_net = rider_total
        platform_delivery = quant(fee - rider_total, decimals)
        customer_paid = quant(retained_goods + fee, decimals)
    platform_net = quant(platform_commission - quote["platform_subsidy"] + platform_delivery, decimals)
    merchant_net = quant(customer_paid - platform_net - agent_net - rider_net - tax_retained, decimals)
    splits = {
        "customer_paid": fmt(customer_paid, decimals),
        "merchant_net": fmt(merchant_net, decimals),
        "platform_net": fmt(platform_net, decimals),
        "agent_net": fmt(agent_net, decimals),
        "rider_net": fmt(rider_net, decimals),
        "tax_amount": fmt(tax_retained, decimals),
    }
    _assert_conservation(splits, decimals)
    cats = list(quote["tax_breakdown"].keys())
    weights = [quote["tax_breakdown"][c] for c in cats]
    scaled = allocate_proportional(tax_retained, weights, decimals) if cats else []
    breakdown = {c: fmt(v, decimals) for c, v in zip(cats, scaled)}
    return {"splits": splits, "tax_breakdown": breakdown, "retained_goods": retained_goods,
            "goods_net": quote["goods_net"], "quote": quote}


def _assert_conservation(splits: dict, decimals: int) -> None:
    total = sum((dec(splits[k]) for k in
                 ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")), ZERO)
    if quant(total, decimals) != dec(splits["customer_paid"]):
        raise ApiError(500, "CONSERVATION_BROKEN", f"五方分账不守恒: {splits}")
