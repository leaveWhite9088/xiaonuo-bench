# -*- coding: utf-8 -*-
"""清结算核心算式（Round 1 + Round 2）：多税率、联合券分摊、超额累进抽成、
骑手收入、五方守恒分账、取消餐损。

本模块只做纯函数计算（输入规则/合同快照与订单快照，输出 Decimal 计算结果），
便于三轮演进中独立审计与单元测试。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import json
from typing import Any

from money import ApiError, parse_decimal, parse_qty, quantize


@dataclass
class RuleView:
    rule_id: str
    country: str
    settlement_currency: str
    currency_decimals: int
    tax_mode: str
    default_tax_rate: Decimal
    category_tax_rates: dict[str, Decimal]
    settlement_delay_days: int
    commission_tiers: list[dict[str, Any]]
    annual_rebate_tiers: list[dict[str, Any]]
    ext_config: dict[str, Any]
    effective_from: str
    effective_to: str | None
    published_at: str

    def rate_for(self, category: str) -> Decimal:
        if category in self.category_tax_rates:
            return self.category_tax_rates[category]
        return self.default_tax_rate


@dataclass
class FinLine:
    line_id: str
    sku: str
    category: str
    qty: int
    gross: Decimal              # 原价含税/价外商品金额（结算币种）
    rate: Decimal
    merchant_discount: Decimal = Decimal("0")
    platform_discount: Decimal = Decimal("0")
    agent_discount: Decimal = Decimal("0")
    effective_gross: Decimal = Decimal("0")   # gross - merchant_discount
    tax: Decimal = Decimal("0")
    net: Decimal = Decimal("0")
    orig_ex_tax_net: Decimal = Decimal("0")


@dataclass
class ResolvedCoupon:
    coupon_id: str | None
    campaign_id: str | None
    discount_amount: Decimal
    platform_ratio: Decimal
    agent_ratio: Decimal
    merchant_ratio: Decimal
    platform_share: Decimal
    agent_share: Decimal
    merchant_share: Decimal
    allowed_categories: list[str] = field(default_factory=list)
    bound: bool = False
    user_id: str | None = None
    expires_at: str | None = None


@dataclass
class Financials:
    order_currency: str
    settlement_currency: str
    currency_decimals: int
    fx_rate: Decimal
    fx_used_str: str
    tax_mode: str
    commission_base_mode: str
    gold_rider_bonus_rate: Decimal
    lines: list[FinLine]
    delivery: dict[str, Decimal]
    coupons: list[ResolvedCoupon]
    gross_goods: Decimal
    effective_gross_goods: Decimal
    goods_net: Decimal
    commission_base: Decimal
    tax_total: Decimal
    tax_breakdown: dict[str, Decimal]
    discount_total: Decimal
    merchant_discount_total: Decimal
    platform_discount_total: Decimal
    agent_discount_total: Decimal
    customer_paid_expected: Decimal
    customer_paid_input: Decimal | None = None
    tax_charged_input: Decimal | None = None


@dataclass
class SplitResult:
    customer_paid: Decimal
    merchant_net: Decimal
    platform_net: Decimal
    agent_net: Decimal
    rider_net: Decimal
    tax_amount: Decimal
    tax_breakdown: dict[str, Decimal]
    net_goods: Decimal
    goods_net: Decimal = Decimal("0")
    rider_bonus: Decimal = Decimal("0")
    commission_platform: Decimal = Decimal("0")
    commission_agent: Decimal = Decimal("0")
    merchant_discount_used: Decimal = Decimal("0")
    platform_discount_used: Decimal = Decimal("0")
    agent_discount_used: Decimal = Decimal("0")


DELIVERY_KEYS = (
    "customer_delivery_fee",
    "rider_base_fee",
    "distance_surcharge",
    "weather_surcharge",
    "night_surcharge",
)


def view_rule(row) -> RuleView:
    tiers = json.loads(row["commission_tiers_json"] or "[]")
    annual = json.loads(row["annual_rebate_tiers_json"] or "[]")
    cats_raw = json.loads(row["category_tax_rates_json"] or "{}")
    cats: dict[str, Decimal] = {}
    for k, v in (cats_raw or {}).items():
        if v is None:
            continue
        cats[str(k)] = parse_decimal(v, f"category_tax_rates.{k}")
    default_rate = parse_decimal(row["default_tax_rate"], "default_tax_rate")
    return RuleView(
        rule_id=row["rule_id"],
        country=row["country"],
        settlement_currency=row["settlement_currency"],
        currency_decimals=int(row["currency_decimals"]),
        tax_mode=str(row["tax_mode"]).upper(),
        default_tax_rate=default_rate,
        category_tax_rates=cats,
        settlement_delay_days=int(row["settlement_delay_days"] or 0),
        commission_tiers=tiers,
        annual_rebate_tiers=annual,
        ext_config=json.loads(row["ext_config_json"] or "{}"),
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
        published_at=row["published_at"],
    )


def _convert(value: Decimal, fx: Decimal, decimals: int) -> Decimal:
    return quantize(value * fx, decimals)


def _allocate_amount(amount: Decimal, weights: list[tuple[int, Decimal]], decimals: int) -> dict[int, Decimal]:
    """按权重比例分摊金额，尾差闭合到最后一行，保证分摊和严格等于 amount。"""
    result: dict[int, Decimal] = {idx: Decimal("0") for idx, _ in weights}
    if amount == 0 or not weights:
        return result
    total_w = sum((w for _, w in weights), Decimal("0"))
    if total_w <= 0:
        raise ApiError(400, "COUPON_NOT_APPLICABLE", "no eligible positive lines for discount")
    acc = Decimal("0")
    last_idx = weights[-1][0]
    for idx, w in weights[:-1]:
        part = quantize(amount * w / total_w, decimals)
        result[idx] = part
        acc += part
    result[last_idx] = quantize(amount - acc, decimals)
    return result


def prepare_financials(
    payload: dict,
    rule: RuleView,
    resolved_coupons: list[ResolvedCoupon] | None = None,
) -> Financials:
    """校验订单金额字段、换算结算币种、分摊联合券并计算多税率明细。"""
    decimals = rule.currency_decimals
    order_currency = payload.get("order_currency") or rule.settlement_currency
    fx_provided = parse_decimal(payload.get("fx_rate"), "fx_rate", required=False)
    if fx_provided is not None and fx_provided <= 0:
        raise ApiError(400, "INVALID_AMOUNT", "fx_rate must be positive")

    if order_currency == rule.settlement_currency:
        fx = Decimal("1")
        fx_used = "1.0000"
    else:
        if fx_provided is None:
            raise ApiError(400, "FX_RATE_REQUIRED", "fx_rate is required for cross-currency order")
        fx = fx_provided
        fx_used = f"{quantize(fx, 4):.4f}"

    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ApiError(400, "INVALID_LINES", "lines must be a non-empty list")

    lines: list[FinLine] = []
    for idx, raw in enumerate(raw_lines):
        if not isinstance(raw, dict):
            raise ApiError(400, "INVALID_LINES", f"line {idx} must be object")
        line_id = str(raw.get("line_id") or f"L{idx + 1}")
        sku = str(raw.get("sku") or "")
        category = str(raw.get("category") or "DEFAULT")
        unit_price = parse_decimal(raw.get("unit_price"), f"lines[{idx}].unit_price")
        qty = parse_qty(raw.get("qty"), f"lines[{idx}].qty")
        gross = _convert(unit_price * qty, fx, decimals)
        rate = rule.rate_for(category)
        if rule.tax_mode == "INCLUSIVE":
            orig_net = quantize(gross / (Decimal("1") + rate), decimals) if rate else gross
        else:
            orig_net = gross
        lines.append(FinLine(
            line_id=line_id, sku=sku, category=category, qty=qty, gross=gross,
            rate=rate, effective_gross=gross, orig_ex_tax_net=orig_net,
        ))

    delivery_raw = payload.get("delivery_pricing") or {}
    if not isinstance(delivery_raw, dict):
        raise ApiError(400, "INVALID_AMOUNT", "delivery_pricing must be object")
    delivery: dict[str, Decimal] = {}
    for key in DELIVERY_KEYS:
        val = parse_decimal(
            delivery_raw.get(key), f"delivery_pricing.{key}",
            required=(key in ("customer_delivery_fee", "rider_base_fee")),
            default="0",
        )
        delivery[key] = _convert(val, fx, decimals)

    tax_charged = parse_decimal(payload.get("tax_charged"), "tax_charged", required=False)
    if tax_charged is not None:
        tax_charged = _convert(tax_charged, fx, decimals)
    customer_paid_input = parse_decimal(payload.get("customer_paid"), "customer_paid", required=False)
    if customer_paid_input is not None:
        customer_paid_input = _convert(customer_paid_input, fx, decimals)

    coupons = list(resolved_coupons or [])

    # ---- 联合券按命中商品行原价占比分摊 ----
    for cp in coupons:
        if cp.discount_amount <= 0:
            continue
        allowed = {str(c).upper() for c in (cp.allowed_categories or [])}
        eligible: list[tuple[int, Decimal]] = []
        for i, ln in enumerate(lines):
            if ln.gross <= 0:
                continue
            if allowed and ln.category.upper() not in allowed:
                continue
            eligible.append((i, ln.gross))
        if not eligible:
            raise ApiError(400, "COUPON_NOT_APPLICABLE", "no eligible lines for coupon")
        total_weight = sum((w for _, w in eligible), Decimal("0"))
        if cp.discount_amount > total_weight:
            raise ApiError(400, "DISCOUNT_EXCEEDS_ELIGIBLE", "coupon discount exceeds eligible goods amount")
        alloc_m = _allocate_amount(cp.merchant_share, eligible, decimals)
        alloc_p = _allocate_amount(cp.platform_share, eligible, decimals)
        alloc_a = _allocate_amount(cp.agent_share, eligible, decimals)
        for i, _ in eligible:
            lines[i].merchant_discount += alloc_m.get(i, Decimal("0"))
            lines[i].platform_discount += alloc_p.get(i, Decimal("0"))
            lines[i].agent_discount += alloc_a.get(i, Decimal("0"))

    for ln in lines:
        if ln.merchant_discount + ln.platform_discount + ln.agent_discount > ln.gross:
            raise ApiError(400, "DISCOUNT_EXCEEDS_ELIGIBLE", "cumulative discounts exceed line amount")

    # ---- 逐行计税（商家自担折扣降低税基，平台/代理补贴不降税基） ----
    for ln in lines:
        ln.effective_gross = quantize(ln.gross - ln.merchant_discount, decimals)
        if rule.tax_mode == "INCLUSIVE":
            if ln.rate == 0:
                tax = Decimal("0")
            else:
                tax = quantize(ln.effective_gross * ln.rate / (Decimal("1") + ln.rate), decimals)
            ln.tax = tax
            ln.net = ln.effective_gross - tax
        elif rule.tax_mode == "EXCLUSIVE":
            ln.tax = quantize(ln.effective_gross * ln.rate, decimals)
            ln.net = ln.effective_gross
        else:
            raise ApiError(400, "INVALID_RULE", f"unsupported tax_mode {rule.tax_mode}")

    gross_total = quantize(sum((ln.gross for ln in lines), Decimal("0")), decimals)
    computed_tax_total = sum((ln.tax for ln in lines), Decimal("0"))

    if tax_charged is not None:
        target_tax = tax_charged
        if computed_tax_total != 0:
            last_idx = max(range(len(lines)), key=lambda i: (lines[i].tax, i))
            running = Decimal("0")
            for i, ln in enumerate(lines):
                if i == last_idx:
                    new_tax = target_tax - running
                else:
                    new_tax = quantize(ln.tax * target_tax / computed_tax_total, decimals)
                    running += new_tax
                ln.tax = new_tax
                if rule.tax_mode == "INCLUSIVE":
                    ln.net = ln.effective_gross - new_tax
                else:
                    ln.net = ln.effective_gross
        else:
            lines[0].tax = target_tax
            if rule.tax_mode == "INCLUSIVE":
                lines[0].net = lines[0].effective_gross - target_tax
            else:
                lines[0].net = lines[0].effective_gross
        tax_total = quantize(target_tax, decimals)
    else:
        tax_total = quantize(computed_tax_total, decimals)

    tax_by_cat: dict[str, Decimal] = {}
    for ln in lines:
        tax_by_cat[ln.category] = tax_by_cat.get(ln.category, Decimal("0")) + ln.tax
    tax_breakdown = {cat: quantize(amt, decimals) for cat, amt in tax_by_cat.items()}

    effective_gross_total = quantize(sum((ln.effective_gross for ln in lines), Decimal("0")), decimals)
    goods_net_total = quantize(sum((ln.net for ln in lines), Decimal("0")), decimals)
    orig_ex_tax_total = quantize(sum((ln.orig_ex_tax_net for ln in lines), Decimal("0")), decimals)

    merchant_discount_total = quantize(
        sum((ln.merchant_discount for ln in lines), Decimal("0")), decimals)
    platform_discount_total = quantize(
        sum((ln.platform_discount for ln in lines), Decimal("0")), decimals)
    agent_discount_total = quantize(
        sum((ln.agent_discount for ln in lines), Decimal("0")), decimals)
    discount_total = quantize(
        merchant_discount_total + platform_discount_total + agent_discount_total, decimals)

    ext = rule.ext_config if isinstance(rule.ext_config, dict) else {}
    base_mode = str(ext.get("commission_base_mode") or "NET_GOODS").upper()
    if base_mode == "GROSS_EX_TAX":
        commission_base = orig_ex_tax_total
    else:
        base_mode = "NET_GOODS"
        commission_base = goods_net_total
    gold_rate = Decimal("0.10")
    if ext.get("gold_rider_bonus_rate") is not None:
        gold_rate = parse_decimal(ext.get("gold_rider_bonus_rate"), "ext_config.gold_rider_bonus_rate")

    delivery_total = delivery["customer_delivery_fee"]
    if rule.tax_mode == "INCLUSIVE":
        expected = quantize(gross_total - discount_total + delivery_total, decimals)
    else:
        expected = quantize(gross_total - discount_total + tax_total + delivery_total, decimals)

    if customer_paid_input is not None and customer_paid_input != expected:
        raise ApiError(
            400,
            "INVALID_AMOUNT",
            f"customer_paid {customer_paid_input} does not equal computed total {expected}",
        )

    return Financials(
        order_currency=str(order_currency),
        settlement_currency=rule.settlement_currency,
        currency_decimals=decimals,
        fx_rate=fx,
        fx_used_str=fx_used,
        tax_mode=rule.tax_mode,
        commission_base_mode=base_mode,
        gold_rider_bonus_rate=gold_rate,
        lines=lines,
        delivery=delivery,
        coupons=coupons,
        gross_goods=gross_total,
        effective_gross_goods=effective_gross_total,
        goods_net=goods_net_total,
        commission_base=commission_base,
        tax_total=tax_total,
        tax_breakdown=tax_breakdown,
        discount_total=discount_total,
        merchant_discount_total=merchant_discount_total,
        platform_discount_total=platform_discount_total,
        agent_discount_total=agent_discount_total,
        customer_paid_expected=expected,
        customer_paid_input=customer_paid_input,
        tax_charged_input=tax_charged,
    )


# ----------------------------------------------------------------------
# 金融快照序列化（支持老单重建与多次部分退款）
# ----------------------------------------------------------------------
def financial_to_dict(fin: Financials) -> dict:
    def s(v: Decimal) -> str:
        return format(v, "f")

    return {
        "order_currency": fin.order_currency,
        "settlement_currency": fin.settlement_currency,
        "currency_decimals": fin.currency_decimals,
        "fx_rate": s(fin.fx_rate),
        "fx_used_str": fin.fx_used_str,
        "tax_mode": fin.tax_mode,
        "commission_base_mode": fin.commission_base_mode,
        "gold_rider_bonus_rate": s(fin.gold_rider_bonus_rate),
        "delivery": {k: s(v) for k, v in fin.delivery.items()},
        "coupons": [
            {
                "coupon_id": c.coupon_id,
                "campaign_id": c.campaign_id,
                "discount_amount": s(c.discount_amount),
                "platform_ratio": s(c.platform_ratio),
                "agent_ratio": s(c.agent_ratio),
                "merchant_ratio": s(c.merchant_ratio),
                "platform_share": s(c.platform_share),
                "agent_share": s(c.agent_share),
                "merchant_share": s(c.merchant_share),
                "allowed_categories": list(c.allowed_categories or []),
                "bound": bool(c.bound),
                "user_id": c.user_id,
                "expires_at": c.expires_at,
            }
            for c in fin.coupons
        ],
        "lines": [
            {
                "line_id": ln.line_id,
                "sku": ln.sku,
                "category": ln.category,
                "qty": ln.qty,
                "gross": s(ln.gross),
                "rate": s(ln.rate),
                "merchant_discount": s(ln.merchant_discount),
                "platform_discount": s(ln.platform_discount),
                "agent_discount": s(ln.agent_discount),
                "effective_gross": s(ln.effective_gross),
                "tax": s(ln.tax),
                "net": s(ln.net),
                "orig_ex_tax_net": s(ln.orig_ex_tax_net),
            }
            for ln in fin.lines
        ],
        "gross_goods": s(fin.gross_goods),
        "effective_gross_goods": s(fin.effective_gross_goods),
        "goods_net": s(fin.goods_net),
        "commission_base": s(fin.commission_base),
        "tax_total": s(fin.tax_total),
        "tax_breakdown": {k: s(v) for k, v in fin.tax_breakdown.items()},
        "discount_total": s(fin.discount_total),
        "merchant_discount_total": s(fin.merchant_discount_total),
        "platform_discount_total": s(fin.platform_discount_total),
        "agent_discount_total": s(fin.agent_discount_total),
        "customer_paid_expected": s(fin.customer_paid_expected),
    }


def financial_from_dict(d: dict) -> Financials:
    def dec(v, field="value") -> Decimal:
        return parse_decimal(v, field, allow_negative=True)

    lines = [
        FinLine(
            line_id=str(ln["line_id"]),
            sku=str(ln.get("sku") or ""),
            category=str(ln.get("category") or "DEFAULT"),
            qty=int(ln.get("qty") or 1),
            gross=dec(ln["gross"]),
            rate=dec(ln["rate"]),
            merchant_discount=dec(ln.get("merchant_discount", "0")),
            platform_discount=dec(ln.get("platform_discount", "0")),
            agent_discount=dec(ln.get("agent_discount", "0")),
            effective_gross=dec(ln["effective_gross"]),
            tax=dec(ln["tax"]),
            net=dec(ln["net"]),
            orig_ex_tax_net=dec(ln.get("orig_ex_tax_net", ln["gross"])),
        )
        for ln in d.get("lines", [])
    ]
    coupons = [
        ResolvedCoupon(
            coupon_id=c.get("coupon_id"),
            campaign_id=c.get("campaign_id"),
            discount_amount=dec(c["discount_amount"]),
            platform_ratio=dec(c["platform_ratio"]),
            agent_ratio=dec(c["agent_ratio"]),
            merchant_ratio=dec(c["merchant_ratio"]),
            platform_share=dec(c["platform_share"]),
            agent_share=dec(c["agent_share"]),
            merchant_share=dec(c["merchant_share"]),
            allowed_categories=list(c.get("allowed_categories") or []),
            bound=bool(c.get("bound", False)),
            user_id=c.get("user_id"),
            expires_at=c.get("expires_at"),
        )
        for c in d.get("coupons", [])
    ]
    return Financials(
        order_currency=str(d["order_currency"]),
        settlement_currency=str(d["settlement_currency"]),
        currency_decimals=int(d["currency_decimals"]),
        fx_rate=dec(d["fx_rate"]),
        fx_used_str=str(d.get("fx_used_str", "1.0000")),
        tax_mode=str(d["tax_mode"]).upper(),
        commission_base_mode=str(d.get("commission_base_mode", "NET_GOODS")),
        gold_rider_bonus_rate=dec(d.get("gold_rider_bonus_rate", "0.10")),
        lines=lines,
        delivery={k: dec(v) for k, v in d.get("delivery", {}).items()},
        coupons=coupons,
        gross_goods=dec(d["gross_goods"]),
        effective_gross_goods=dec(d["effective_gross_goods"]),
        goods_net=dec(d["goods_net"]),
        commission_base=dec(d["commission_base"]),
        tax_total=dec(d["tax_total"]),
        tax_breakdown={k: dec(v) for k, v in d.get("tax_breakdown", {}).items()},
        discount_total=dec(d.get("discount_total", "0")),
        merchant_discount_total=dec(d.get("merchant_discount_total", "0")),
        platform_discount_total=dec(d.get("platform_discount_total", "0")),
        agent_discount_total=dec(d.get("agent_discount_total", "0")),
        customer_paid_expected=dec(d["customer_paid_expected"]),
    )


# ----------------------------------------------------------------------
# 抽成：超额累进分段计费（Round 2 起全面启用）
# ----------------------------------------------------------------------
def _parse_tiers(tiers: list[dict]) -> list[tuple[Decimal, Decimal | None, Decimal, Decimal]]:
    parsed: list[tuple[Decimal, Decimal | None, Decimal, Decimal]] = []
    for t in tiers or []:
        mn = parse_decimal(t.get("min_gmv", "0"), "commission_tiers.min_gmv", default="0")
        mx_raw = t.get("max_gmv")
        mx = parse_decimal(mx_raw, "commission_tiers.max_gmv") if mx_raw is not None else None
        pr = parse_decimal(t.get("platform_rate", "0"), "commission_tiers.platform_rate", default="0")
        ar = parse_decimal(t.get("agent_rate", "0"), "commission_tiers.agent_rate", default="0")
        parsed.append((mn, mx, pr, ar))
    parsed.sort(key=lambda x: x[0])
    return parsed


def cumulative_commission(
    amount: Decimal, tiers: list[dict], decimals: int
) -> tuple[Decimal, Decimal]:
    """对累计有效 GMV 计算从 0 到 amount 的超额累进平台/代理佣金（按档位分段）。"""
    if amount <= 0:
        return Decimal("0"), Decimal("0")
    parsed = _parse_tiers(tiers)
    if not parsed:
        return Decimal("0"), Decimal("0")
    p_total = Decimal("0")
    a_total = Decimal("0")
    for mn, mx, pr, ar in parsed:
        if amount <= mn:
            break
        upper = amount if mx is None else min(amount, mx)
        if upper <= mn:
            continue
        seg = upper - mn
        p_total += seg * pr
        a_total += seg * ar
        if mx is not None and amount <= mx:
            break
    return quantize(p_total, decimals), quantize(a_total, decimals)


def commission_for_slice(
    prior_gmv: Decimal, slice_amount: Decimal, tiers: list[dict], decimals: int
) -> tuple[Decimal, Decimal]:
    """计算 [prior_gmv, prior_gmv + slice_amount] 区间的增量平台/代理佣金。"""
    if slice_amount <= 0:
        return Decimal("0"), Decimal("0")
    p_end, a_end = cumulative_commission(prior_gmv + slice_amount, tiers, decimals)
    p_beg, a_beg = cumulative_commission(prior_gmv, tiers, decimals)
    return p_end - p_beg, a_end - a_beg


def select_commission_rates(rule: RuleView, cumulative_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """兼容旧接口：返回累计 GMV 所在档位的边际费率。"""
    parsed = _parse_tiers(rule.commission_tiers or [])
    if not parsed:
        return Decimal("0"), Decimal("0")
    chosen = parsed[0]
    for tier in parsed:
        mn, mx, _, _ = tier
        if cumulative_gmv >= mn and (mx is None or cumulative_gmv < mx):
            chosen = tier
            break
    else:
        if cumulative_gmv >= parsed[-1][0]:
            chosen = parsed[-1]
    return chosen[2], chosen[3]


def rider_income_from(
    delivery: dict[str, Decimal], tier: str, gold_rate: Decimal, decimals: int
) -> tuple[Decimal, Decimal]:
    base = delivery["rider_base_fee"]
    surcharge = (
        delivery["distance_surcharge"]
        + delivery["weather_surcharge"]
        + delivery["night_surcharge"]
    )
    bonus = quantize(base * gold_rate, decimals) if str(tier).upper() == "GOLD" else Decimal("0")
    total = quantize(base + surcharge + bonus, decimals)
    return total, bonus


def rider_income(rule: RuleView, delivery: dict[str, Decimal], tier: str) -> tuple[Decimal, Decimal]:
    gold_rate = Decimal("0.10")
    if isinstance(rule.ext_config, dict) and rule.ext_config.get("gold_rider_bonus_rate") is not None:
        gold_rate = parse_decimal(rule.ext_config["gold_rider_bonus_rate"], "ext_config.gold_rider_bonus_rate")
    return rider_income_from(delivery, tier, gold_rate, rule.currency_decimals)


def compute_complete_splits(
    fin: Financials,
    tiers: list[dict],
    prior_gmv: Decimal,
    rider_tier: str,
) -> SplitResult:
    decimals = fin.currency_decimals
    comm_p, comm_a = commission_for_slice(prior_gmv, fin.commission_base, tiers, decimals)
    rider_total, bonus = rider_income_from(
        fin.delivery, rider_tier, fin.gold_rider_bonus_rate, decimals)
    delivery_fee = fin.delivery["customer_delivery_fee"]
    merchant_net = fin.goods_net - comm_p - comm_a
    platform_net = comm_p + delivery_fee - rider_total - fin.platform_discount_total
    agent_net = comm_a - fin.agent_discount_total
    tax_amount = fin.tax_total
    customer_paid = fin.customer_paid_expected
    splits = SplitResult(
        customer_paid=customer_paid,
        merchant_net=quantize(merchant_net, decimals),
        platform_net=quantize(platform_net, decimals),
        agent_net=quantize(agent_net, decimals),
        rider_net=quantize(rider_total, decimals),
        tax_amount=quantize(tax_amount, decimals),
        tax_breakdown=fin.tax_breakdown,
        net_goods=fin.commission_base,
        goods_net=fin.goods_net,
        rider_bonus=bonus,
        commission_platform=comm_p,
        commission_agent=comm_a,
        merchant_discount_used=fin.merchant_discount_total,
        platform_discount_used=fin.platform_discount_total,
        agent_discount_used=fin.agent_discount_total,
    )
    _assert_conservation(splits, decimals)
    return splits


def _zero_breakdown(fin: Financials) -> dict[str, Decimal]:
    cats = {ln.category for ln in fin.lines}
    return {cat: Decimal("0") for cat in cats}


def compute_cancel_splits(
    fin: Financials,
    tiers: list[dict],
    prior_gmv: Decimal,
    rider_tier: str,
    stage: str,
    fault_party: str,
) -> SplitResult:
    decimals = fin.currency_decimals
    valid_stages = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
    valid_faults = {"CUSTOMER", "MERCHANT", "PLATFORM"}
    if stage not in valid_stages:
        raise ApiError(400, "INVALID_STAGE", f"unknown stage {stage}")
    if fault_party not in valid_faults:
        raise ApiError(400, "INVALID_FAULT_PARTY", f"unknown fault_party {fault_party}")

    def zero_result() -> SplitResult:
        res = SplitResult(
            customer_paid=Decimal("0"),
            merchant_net=Decimal("0"),
            platform_net=Decimal("0"),
            agent_net=Decimal("0"),
            rider_net=Decimal("0"),
            tax_amount=Decimal("0"),
            tax_breakdown=_zero_breakdown(fin),
            net_goods=Decimal("0"),
        )
        _assert_conservation(res, decimals)
        return res

    if fault_party == "PLATFORM" or stage == "BEFORE_ACCEPT":
        return zero_result()

    if fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            base = fin.delivery["rider_base_fee"]
            res = SplitResult(
                customer_paid=Decimal("0"),
                merchant_net=quantize(-base, decimals),
                platform_net=Decimal("0"),
                agent_net=Decimal("0"),
                rider_net=quantize(base, decimals),
                tax_amount=Decimal("0"),
                tax_breakdown=_zero_breakdown(fin),
                net_goods=Decimal("0"),
            )
            _assert_conservation(res, decimals)
            return res
        return zero_result()

    # fault_party == CUSTOMER
    if stage == "PREPARING":
        ratio = Decimal("0.30")
        keep_delivery = False
    elif stage == "RIDER_PICKED_UP":
        ratio = Decimal("0.50")
        keep_delivery = True
    else:
        return zero_result()

    retained_goods_net = Decimal("0")
    retained_tax = Decimal("0")
    retained_commission_base = Decimal("0")
    tax_by_cat: dict[str, Decimal] = {ln.category: Decimal("0") for ln in fin.lines}
    for ln in fin.lines:
        if fin.tax_mode == "INCLUSIVE":
            eff_r = quantize(ln.effective_gross * ratio, decimals)
            if ln.rate == 0:
                tax_r = Decimal("0")
            else:
                tax_r = quantize(eff_r * ln.rate / (Decimal("1") + ln.rate), decimals)
            net_r = eff_r - tax_r
        else:
            net_r = quantize(ln.net * ratio, decimals)
            tax_r = quantize(ln.tax * ratio, decimals)
        retained_goods_net += net_r
        retained_tax += tax_r
        tax_by_cat[ln.category] += tax_r
        if fin.commission_base_mode == "GROSS_EX_TAX":
            retained_commission_base += quantize(ln.orig_ex_tax_net * ratio, decimals)
        else:
            retained_commission_base += net_r

    delivery_kept = fin.delivery["customer_delivery_fee"] if keep_delivery else Decimal("0")
    if keep_delivery:
        rider_total, bonus = rider_income_from(
            fin.delivery, rider_tier, fin.gold_rider_bonus_rate, decimals)
    else:
        rider_total, bonus = Decimal("0"), Decimal("0")

    comm_p, comm_a = commission_for_slice(
        prior_gmv, retained_commission_base, tiers, decimals)
    merchant_discount_r = quantize(fin.merchant_discount_total * ratio, decimals)
    platform_discount_r = quantize(fin.platform_discount_total * ratio, decimals)
    agent_discount_r = quantize(fin.agent_discount_total * ratio, decimals)
    merchant_net = retained_goods_net - comm_p - comm_a
    platform_net = comm_p + delivery_kept - rider_total - platform_discount_r
    agent_net = comm_a - agent_discount_r
    customer_paid = (
        retained_goods_net + retained_tax + delivery_kept
        - platform_discount_r - agent_discount_r
    )
    res = SplitResult(
        customer_paid=quantize(customer_paid, decimals),
        merchant_net=quantize(merchant_net, decimals),
        platform_net=quantize(platform_net, decimals),
        agent_net=quantize(agent_net, decimals),
        rider_net=quantize(rider_total, decimals),
        tax_amount=quantize(retained_tax, decimals),
        tax_breakdown={k: quantize(v, decimals) for k, v in tax_by_cat.items()},
        net_goods=quantize(retained_commission_base, decimals),
        goods_net=quantize(retained_goods_net, decimals),
        rider_bonus=bonus,
        commission_platform=comm_p,
        commission_agent=comm_a,
        merchant_discount_used=merchant_discount_r,
        platform_discount_used=platform_discount_r,
        agent_discount_used=agent_discount_r,
    )
    _assert_conservation(res, decimals)
    return res


def _assert_conservation(splits: SplitResult, decimals: int) -> None:
    total = quantize(
        splits.merchant_net
        + splits.platform_net
        + splits.agent_net
        + splits.rider_net
        + splits.tax_amount,
        decimals,
    )
    if total != quantize(splits.customer_paid, decimals):
        raise ApiError(
            500,
            "CONSERVATION_VIOLATION",
            f"five-party sum {total} != customer_paid {splits.customer_paid}",
        )
