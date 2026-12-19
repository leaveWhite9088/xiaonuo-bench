# -*- coding: utf-8 -*-
"""纯计算层：多税率拆税、联合券分摊、超额累进佣金、骑手收入、五方分账（无数据库写入）。"""
from __future__ import annotations

from decimal import Decimal

from money import ONE, ZERO, ApiError, dec, quant


def parse_lines(payload: dict) -> list[dict]:
    lines = payload.get("lines")
    if not isinstance(lines, list) or not lines:
        raise ApiError(400, "INVALID_LINES", "lines 必须为非空数组")
    out = []
    for i, ln in enumerate(lines):
        if not isinstance(ln, dict):
            raise ApiError(400, "INVALID_LINES", f"lines[{i}] 非法")
        price = dec(ln.get("unit_price"), f"lines[{i}].unit_price")
        qty = ln.get("qty", 1)
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ApiError(400, "INVALID_QTY", f"lines[{i}].qty 必须为正整数")
        out.append({"line_id": ln.get("line_id") or f"L{i + 1}", "category": ln.get("category") or "DEFAULT",
                    "unit_price": price, "qty": qty})
    return out


def parse_delivery(payload: dict) -> dict[str, Decimal]:
    dp = payload.get("delivery_pricing") or {}
    if not isinstance(dp, dict):
        raise ApiError(400, "INVALID_DELIVERY", "delivery_pricing 非法")
    keys = ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge")
    return {k: dec(dp.get(k, "0"), f"delivery_pricing.{k}") for k in keys}


def validate_order_payload(payload: dict) -> None:
    parse_lines(payload)
    parse_delivery(payload)
    dec(payload.get("customer_paid"), "customer_paid", allow_none=True)
    dec(payload.get("tax_charged"), "tax_charged", allow_none=True)
    dec(payload.get("fx_rate"), "fx_rate", allow_none=True)
    coupons = payload.get("coupons") or []
    if not isinstance(coupons, list):
        raise ApiError(400, "INVALID_COUPONS", "coupons 必须为数组")
    for c in coupons:
        if not isinstance(c, dict):
            raise ApiError(400, "INVALID_COUPONS", "coupon 非法")
        dec(c.get("discount_amount"), "discount_amount", allow_none=True)
        for k in ("platform_ratio", "agent_ratio", "merchant_ratio"):
            dec(c.get(k), k, allow_none=True)


def spread(total: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """按权重比例分摊并在最后一项闭合尾差，保证 sum == total。"""
    n = len(weights)
    if n == 0:
        return []
    wsum = sum(weights, ZERO)
    out: list[Decimal] = []
    acc = ZERO
    for i, w in enumerate(weights):
        if i == n - 1:
            out.append(total - acc)
        else:
            part = quant(total * w / wsum, decimals) if wsum > 0 else ZERO
            out.append(part)
            acc += part
    return out


def price_order(payload: dict, rule: dict, coupons: list[dict] | None = None) -> dict:
    """返回结算币种下的商品/税/配送/券定价事实。coupons 为已解析的券（discount 与比例均已确定）。"""
    decimals = rule["decimals"]
    fx = dec(payload.get("fx_rate"), "fx_rate", allow_none=True)
    if fx is None or fx == 0 or payload.get("order_currency") in (None, rule["settlement_currency"]):
        fx = ONE
    lines = parse_lines(payload)
    delivery = {k: quant(v * fx, decimals) for k, v in parse_delivery(payload).items()}
    raw = [ln["unit_price"] * ln["qty"] * fx for ln in lines]
    by_cat: dict[str, Decimal] = {}
    for ln, g in zip(lines, raw):
        by_cat[ln["category"]] = by_cat.get(ln["category"], ZERO) + g
    gross_by_cat = {c: quant(v, decimals) for c, v in by_cat.items()}
    goods_gross = sum(gross_by_cat.values(), ZERO)

    # ---- 联合券：折扣按行原价占比分摊，商家自担部分冲减税基
    m_disc_cat: dict[str, Decimal] = {}
    effects = []
    p_sub = a_sub = m_sub = ZERO
    for cp in coupons or []:
        allowed = cp.get("allowed")
        idx = [i for i, ln in enumerate(lines) if raw[i] > 0 and (not allowed or ln["category"] in allowed)]
        weights = [raw[i] for i in idx]
        eligible = sum(weights, ZERO)
        disc = min(quant(cp["discount"] * fx, decimals), quant(eligible, decimals))
        m_part = quant(disc * cp["m_ratio"], decimals)
        a_part = quant(disc * cp["a_ratio"], decimals)
        p_part = disc - m_part - a_part
        line_m = spread(m_part, weights, decimals)
        for i, v in zip(idx, line_m):
            c = lines[i]["category"]
            m_disc_cat[c] = m_disc_cat.get(c, ZERO) + v
        p_sub += p_part
        a_sub += a_part
        m_sub += m_part
        effects.append({"coupon_id": cp.get("coupon_id"), "campaign_id": cp.get("campaign_id"), "discount": disc,
                        "platform_sub": p_part, "agent_sub": a_part, "merchant_sub": m_part})

    inclusive = rule["tax_mode"] == "INCLUSIVE"

    def tax_of(base: Decimal, cat: str) -> Decimal:
        rate = rule["category_tax_rates"].get(cat, rule["default_tax_rate"])
        return quant(base * rate / (ONE + rate) if inclusive else base * rate, decimals)

    base_by_cat = {c: g - m_disc_cat.get(c, ZERO) for c, g in gross_by_cat.items()}
    tax_by_cat = {c: tax_of(b, c) for c, b in base_by_cat.items()}
    tax_total = sum(tax_by_cat.values(), ZERO)
    explicit = dec(payload.get("tax_charged"), "tax_charged", allow_none=True)
    if explicit is not None and not inclusive:
        tax_total = quant(explicit * fx, decimals)
    base_sum = sum(base_by_cat.values(), ZERO)
    if inclusive:
        goods_net = base_sum - tax_total
        goods_with_tax = base_sum
        net_pre = goods_gross - sum((tax_of(g, c) for c, g in gross_by_cat.items()), ZERO)
    else:
        goods_net = base_sum
        goods_with_tax = base_sum + tax_total
        net_pre = goods_gross
    mode = str(rule["ext"].get("commission_base_mode", "NET_AFTER_MERCHANT_COUPON")).upper()
    commission_base = net_pre if mode == "GROSS_EX_TAX" else goods_net
    paid = dec(payload.get("customer_paid"), "customer_paid", allow_none=True)
    if paid is not None:
        cash_full = quant(paid * fx, decimals)
    else:
        cash_full = goods_with_tax - p_sub - a_sub + delivery["customer_delivery_fee"]
    return {"fx": fx, "delivery": delivery, "goods_gross": goods_gross, "goods_net": goods_net,
            "tax_total": tax_total, "tax_by_cat": tax_by_cat, "goods_with_tax": goods_with_tax,
            "cash_full": cash_full, "inclusive": inclusive, "commission_base": commission_base,
            "platform_sub": p_sub, "agent_sub": a_sub, "merchant_sub": m_sub, "coupon_effects": effects}


# ------------------------------------------------------------------ 佣金（超额累进）
def progressive_rates(tiers: list[dict], prior: Decimal, base: Decimal, decimals: int) -> tuple[Decimal, Decimal]:
    """超额累进分段计费：前序有效 GMV=prior，本单有效基数=base，逐档计费。返回 (平台佣金, 代理佣金)。"""
    plat = agent = ZERO
    top = prior + base
    for t in sorted(tiers, key=lambda x: Decimal(x["min_gmv"])):
        lo = Decimal(t["min_gmv"])
        hi = None if t["max_gmv"] is None else Decimal(t["max_gmv"])
        seg_hi = top if hi is None else min(top, hi)
        seg_lo = max(prior, lo)
        seg = seg_hi - seg_lo
        if seg > 0:
            plat += seg * Decimal(t["platform_rate"])
            agent += seg * Decimal(t["agent_rate"])
    return quant(plat, decimals), quant(agent, decimals)


def rider_income(delivery: dict, tier: str, rule: dict, decimals: int) -> tuple[Decimal, Decimal]:
    """返回 (骑手应得总额, 其中金牌激励)。"""
    base = delivery["rider_base_fee"]
    bonus = ZERO
    if tier == "GOLD":
        rate = Decimal(str(rule["ext"].get("gold_rider_bonus_rate", "0.10")))
        bonus = quant(base * rate, decimals)
    total = base + delivery["distance_surcharge"] + delivery["weather_surcharge"] + delivery["night_surcharge"] + bonus
    return total, bonus


def zero_splits() -> dict[str, Decimal]:
    return {"customer": ZERO, "merchant": ZERO, "platform": ZERO, "agent": ZERO, "rider": ZERO, "tax": ZERO}


def complete_splits(pricing: dict, rider_total: Decimal, pc: Decimal, ac: Decimal) -> dict:
    net = pricing["goods_net"]
    merchant = net - pc - ac
    agent = ac - pricing["agent_sub"]
    cash = pricing["cash_full"]
    s = {"customer": cash, "merchant": merchant, "agent": agent, "rider": rider_total, "tax": pricing["tax_total"]}
    s["platform"] = cash - merchant - agent - rider_total - pricing["tax_total"]
    return s


def cancel_ratio(stage: str, fault: str) -> Decimal | None:
    """顾客违约扣留商品比例；None 表示无扣留（全退或商家空跑费场景另算）。"""
    if fault != "CUSTOMER" or stage == "BEFORE_ACCEPT":
        return None
    return Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")


def cancel_splits(pricing: dict, rule: dict, stage: str, fault: str, rider_total: Decimal, rates_fn) -> tuple[dict, Decimal]:
    """返回 (splits, 本次用于阶梯计费的有效基数)。rates_fn(base)->(pc, ac)。"""
    d = rule["decimals"]
    s = zero_splits()
    if stage == "BEFORE_ACCEPT" or fault == "PLATFORM":
        return s, ZERO
    if fault == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            base = pricing["delivery"]["rider_base_fee"]
            s["merchant"] = -base
            s["rider"] = base
        return s, ZERO
    ratio = cancel_ratio(stage, fault)
    tax_ret = quant(pricing["tax_total"] * ratio, d)
    goods_cash = quant(pricing["goods_with_tax"] * ratio, d)
    if pricing["inclusive"]:
        net_ret = goods_cash - tax_ret
    else:
        net_ret = quant(pricing["goods_net"] * ratio, d)
        goods_cash = net_ret + tax_ret
    sub_p = quant(pricing["platform_sub"] * ratio, d)
    sub_a = quant(pricing["agent_sub"] * ratio, d)
    cash = goods_cash - sub_p - sub_a
    base_ret = quant(pricing["commission_base"] * ratio, d)
    pc, ac = rates_fn(base_ret)
    merchant = net_ret - pc - ac
    agent = ac - sub_a
    rider = ZERO
    if stage == "RIDER_PICKED_UP":
        cash += pricing["delivery"]["customer_delivery_fee"]
        rider = rider_total
    s.update({"customer": cash, "merchant": merchant, "agent": agent, "rider": rider, "tax": tax_ret})
    s["platform"] = cash - merchant - agent - rider - tax_ret
    return s, ZERO
