# -*- coding: utf-8 -*-
"""国家清结算规则发布、双时间线匹配、分类税率拆分与阶梯佣金率解析。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from money import (
    NotFoundError,
    ONE,
    ValidationError,
    ZERO,
    quantize_amount,
    to_decimal,
    to_sortable_ts,
)

VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}


def publish_rule(conn: sqlite3.Connection, payload: dict) -> dict:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
    currency_decimals = payload.get("currency_decimals")
    effective_from_raw = str(payload.get("effective_from") or "").strip()
    effective_to_raw = payload.get("effective_to")
    published_at_raw = str(payload.get("published_at") or effective_from_raw).strip()
    tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()

    default_tax_raw = payload.get("default_tax_rate")
    if default_tax_raw is None:
        default_tax_raw = payload.get("tax_rate", "0")
    default_tax_rate = to_decimal(default_tax_raw, "default_tax_rate")
    if default_tax_rate < ZERO:
        raise ValidationError("default_tax_rate cannot be negative")

    if not rule_id or not country or not settlement_currency or not effective_from_raw:
        raise ValidationError("Missing required rule fields")
    if currency_decimals is None or not isinstance(currency_decimals, int) or currency_decimals < 0:
        raise ValidationError("Invalid currency_decimals")
    if tax_mode not in VALID_TAX_MODES:
        raise ValidationError(f"Invalid tax_mode: {tax_mode}")

    category_tax_rates = payload.get("category_tax_rates") or {}
    if not isinstance(category_tax_rates, dict):
        raise ValidationError("category_tax_rates must be an object")
    for cat, rate in category_tax_rates.items():
        if to_decimal(rate, f"category_tax_rates.{cat}") < ZERO:
            raise ValidationError(f"Negative tax rate for category {cat}")

    settlement_delay_days = int(payload.get("settlement_delay_days") or 0)
    commission_tiers = payload.get("commission_tiers") or []
    annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
    ext_config = payload.get("ext_config") or {}

    eff_from_ts = to_sortable_ts(effective_from_raw)
    eff_to_ts = to_sortable_ts(str(effective_to_raw)) if effective_to_raw else None
    pub_ts = to_sortable_ts(published_at_raw)

    existing = conn.execute(
        "SELECT rule_id FROM country_rules WHERE rule_id = ?",
        (rule_id,),
    ).fetchone()
    if existing:
        return {"ok": True, "rule_id": rule_id}

    conn.execute(
        """
        INSERT INTO country_rules (
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_from_raw, effective_to, effective_to_raw,
            published_at, published_at_raw, tax_mode, default_tax_rate,
            category_tax_rates_json, settlement_delay_days,
            commission_tiers_json, annual_rebate_tiers_json, ext_config_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rule_id,
            country,
            settlement_currency,
            currency_decimals,
            eff_from_ts,
            effective_from_raw,
            eff_to_ts,
            str(effective_to_raw) if effective_to_raw else None,
            pub_ts,
            published_at_raw,
            tax_mode,
            str(default_tax_rate),
            json.dumps(category_tax_rates, ensure_ascii=False),
            settlement_delay_days,
            json.dumps(commission_tiers, ensure_ascii=False),
            json.dumps(annual_rebate_tiers, ensure_ascii=False),
            json.dumps(ext_config, ensure_ascii=False),
        ),
    )
    return {"ok": True, "rule_id": rule_id}


def _row_to_rule(row: sqlite3.Row) -> dict:
    return {
        "rule_id": row["rule_id"],
        "country": row["country"],
        "settlement_currency": row["settlement_currency"],
        "currency_decimals": int(row["currency_decimals"]),
        "effective_from": row["effective_from_raw"],
        "effective_to": row["effective_to_raw"],
        "published_at": row["published_at_raw"],
        "tax_mode": row["tax_mode"],
        "default_tax_rate": Decimal(row["default_tax_rate"]),
        "category_tax_rates": {
            str(k): Decimal(str(v))
            for k, v in json.loads(row["category_tax_rates_json"] or "{}").items()
        },
        "settlement_delay_days": int(row["settlement_delay_days"]),
        "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
        "annual_rebate_tiers": json.loads(row["annual_rebate_tiers_json"] or "[]"),
        "ext_config": json.loads(row["ext_config_json"] or "{}"),
    }


def get_active_rule(
    conn: sqlite3.Connection,
    country: str,
    at: str,
    as_of: str | None = None,
) -> dict:
    if not country or not at:
        raise ValidationError("country and at are required")
    at_ts = to_sortable_ts(at)
    clauses = [
        "country = ?",
        "effective_from <= ?",
        "(effective_to IS NULL OR ? < effective_to)",
    ]
    params: list[str] = [country.upper(), at_ts, at_ts]
    if as_of:
        clauses.append("published_at <= ?")
        params.append(to_sortable_ts(as_of))

    row = conn.execute(
        f"""
        SELECT * FROM country_rules
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, published_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if not row:
        raise NotFoundError(f"No active rule found for {country} at {at}")
    return _row_to_rule(row)


def get_rule_by_id(conn: sqlite3.Connection, rule_id: str) -> dict:
    row = conn.execute("SELECT * FROM country_rules WHERE rule_id = ?", (rule_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Rule not found: {rule_id}")
    return _row_to_rule(row)


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    row = conn.execute(
        """
        SELECT currency_decimals FROM country_rules
        WHERE settlement_currency = ?
        ORDER BY seq DESC LIMIT 1
        """,
        (currency.upper(),),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    if currency.upper() in {"JPY", "KRW", "VND", "IDR"}:
        return 0
    return 2


def resolve_category_tax_rate(rule: dict, category: str | None) -> Decimal:
    cat = (category or "").strip()
    rates: dict[str, Decimal] = rule["category_tax_rates"]
    if cat in rates:
        return rates[cat]
    return rule["default_tax_rate"]


def allocate_merchant_coupons_to_lines(
    lines: list[dict],
    resolved_coupons: list[dict],
    decimals: int,
    fx_rate: Decimal = ONE,
) -> list[Decimal]:
    """将商家自担优惠券按行原价比例分摊到命中的商品行（尾差由最大命中行吸收）。"""
    n = len(lines)
    line_discounts = [ZERO] * n
    if not resolved_coupons or n == 0:
        return line_discounts

    line_raws = [
        to_decimal(ln.get("unit_price"), "unit_price") * to_decimal(ln.get("qty"), "qty") * fx_rate
        for ln in lines
    ]

    for cpn in resolved_coupons:
        m_share = Decimal(str(cpn.get("merchant_share") or "0"))
        if m_share <= ZERO:
            continue
        allowed = set(cpn.get("allowed_categories") or [])
        eligible = [
            i for i, ln in enumerate(lines)
            if line_raws[i] > ZERO and (not allowed or str(ln.get("category") or "DEFAULT") in allowed)
        ]
        if not eligible:
            eligible = [i for i in range(n) if line_raws[i] > ZERO]
        if not eligible:
            continue

        total_elig = sum((line_raws[i] for i in eligible), ZERO)
        allocated = ZERO
        parts: dict[int, Decimal] = {}
        for idx in eligible:
            part = quantize_amount(m_share * line_raws[idx] / total_elig, decimals)
            parts[idx] = part
            allocated += part
        rem = m_share - allocated
        if rem != ZERO:
            max_idx = max(eligible, key=lambda i: line_raws[i])
            parts[max_idx] += rem
        for idx, part in parts.items():
            line_discounts[idx] += part

    return line_discounts


def compute_tax_for_lines(
    lines: list[dict],
    rule: dict,
    decimals: int,
    ratio: Decimal = ONE,
    explicit_tax_charged: Decimal | None = None,
    fx_rate: Decimal = ONE,
    resolved_coupons: list[dict] | None = None,
) -> tuple[Decimal, Decimal, dict[str, Decimal]]:
    """计算按品类税率拆分后的 (item_net, total_tax, tax_breakdown_by_category)。

    - 商家自担券（merchant_share）按命中品类比例扣减商品对价后再拆税/计税；
    - INCLUSIVE: 商品单价已含税，按品类税率剥离内含税；
    - EXCLUSIVE: 商品单价不含税，若未传 explicit_tax_charged 则逐行按品类税率计税，
      若传入 explicit_tax_charged 则按各品类理论税额比例分摊并由最大项吸收尾差。
    """
    tax_mode = rule["tax_mode"]
    tax_breakdown: dict[str, Decimal] = {}
    m_line_discounts = allocate_merchant_coupons_to_lines(
        lines, resolved_coupons or [], decimals, fx_rate=fx_rate
    )

    if tax_mode == "INCLUSIVE":
        total_net = ZERO
        total_tax = ZERO
        line_gross_list: list[tuple[str, Decimal, Decimal]] = []
        raw_total_gross = ZERO
        for i, ln in enumerate(lines):
            cat = str(ln.get("category") or "DEFAULT")
            unit_price = to_decimal(ln.get("unit_price"), "unit_price")
            qty = to_decimal(ln.get("qty"), "qty")
            raw_line = max(ZERO, unit_price * qty * fx_rate - m_line_discounts[i])
            raw_total_gross += raw_line
            rate = resolve_category_tax_rate(rule, cat)
            line_gross_list.append((cat, quantize_amount(raw_line * ratio, decimals), rate))

        # 保证分摊后的含税商品总额与整单留存含税额无 1 分尾差
        expected_total_gross = quantize_amount(raw_total_gross * ratio, decimals)
        sum_line_gross = sum((g for _, g, _ in line_gross_list), ZERO)
        diff = expected_total_gross - sum_line_gross
        if diff != ZERO and line_gross_list:
            max_idx = max(range(len(line_gross_list)), key=lambda i: line_gross_list[i][1])
            cat, g, rate = line_gross_list[max_idx]
            line_gross_list[max_idx] = (cat, g + diff, rate)

        for cat, g, rate in line_gross_list:
            if rate == ZERO:
                net_i = g
                tax_i = ZERO
            else:
                net_i = quantize_amount(g / (ONE + rate), decimals)
                tax_i = g - net_i
            total_net += net_i
            total_tax += tax_i
            tax_breakdown[cat] = tax_breakdown.get(cat, ZERO) + tax_i

        return total_net, total_tax, tax_breakdown

    # EXCLUSIVE 模式
    line_net_list: list[tuple[str, Decimal, Decimal]] = []
    raw_total_net = ZERO
    for i, ln in enumerate(lines):
        cat = str(ln.get("category") or "DEFAULT")
        unit_price = to_decimal(ln.get("unit_price"), "unit_price")
        qty = to_decimal(ln.get("qty"), "qty")
        raw_line = max(ZERO, unit_price * qty * fx_rate - m_line_discounts[i])
        raw_total_net += raw_line
        rate = resolve_category_tax_rate(rule, cat)
        line_net_list.append((cat, quantize_amount(raw_line * ratio, decimals), rate))

    expected_total_net = quantize_amount(raw_total_net * ratio, decimals)
    sum_line_net = sum((n for _, n, _ in line_net_list), ZERO)
    diff = expected_total_net - sum_line_net
    if diff != ZERO and line_net_list:
        max_idx = max(range(len(line_net_list)), key=lambda i: line_net_list[i][1])
        cat, n, rate = line_net_list[max_idx]
        line_net_list[max_idx] = (cat, n + diff, rate)

    total_net = sum((n for _, n, _ in line_net_list), ZERO)

    if explicit_tax_charged is None:
        total_tax = ZERO
        for cat, n, rate in line_net_list:
            tax_i = quantize_amount(n * rate, decimals)
            total_tax += tax_i
            tax_breakdown[cat] = tax_breakdown.get(cat, ZERO) + tax_i
        return total_net, total_tax, tax_breakdown

    # 显式传入 tax_charged 时按留存比例折算并按品类理论税额分摊
    total_tax = quantize_amount(explicit_tax_charged * fx_rate * ratio, decimals)
    cat_weights: dict[str, Decimal] = {}
    for cat, n, rate in line_net_list:
        cat_weights[cat] = cat_weights.get(cat, ZERO) + (n * rate)
    weight_sum = sum(cat_weights.values(), ZERO)

    if weight_sum > ZERO:
        allocated = ZERO
        cats = list(cat_weights.keys())
        for cat in cats:
            part = quantize_amount(total_tax * cat_weights[cat] / weight_sum, decimals)
            tax_breakdown[cat] = part
            allocated += part
        rem = total_tax - allocated
        if rem != ZERO and cats:
            max_cat = max(cats, key=lambda c: cat_weights[c])
            tax_breakdown[max_cat] += rem
    else:
        default_cat = line_net_list[0][0] if line_net_list else "DEFAULT"
        tax_breakdown[default_cat] = total_tax

    return total_net, total_tax, tax_breakdown


def match_commission_tier(rule: dict, cumulative_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """按 [min_gmv, max_gmv) 区间匹配平台与区域代理抽成费率。"""
    tiers = rule.get("commission_tiers") or []
    if not tiers:
        return ZERO, ZERO

    sorted_tiers = sorted(tiers, key=lambda t: to_decimal(t.get("min_gmv", "0"), "min_gmv"))
    chosen = sorted_tiers[-1]
    for tier in sorted_tiers:
        min_gmv = to_decimal(tier.get("min_gmv", "0"), "min_gmv")
        max_raw = tier.get("max_gmv")
        max_gmv = to_decimal(max_raw, "max_gmv") if max_raw is not None else None
        if cumulative_gmv >= min_gmv and (max_gmv is None or cumulative_gmv < max_gmv):
            chosen = tier
            break

    platform_rate = to_decimal(chosen.get("platform_rate", "0"), "platform_rate")
    agent_rate = to_decimal(chosen.get("agent_rate", "0"), "agent_rate")
    return platform_rate, agent_rate


def get_gold_rider_bonus_rate(rule: dict) -> Decimal:
    ext = rule.get("ext_config") or {}
    if "gold_rider_bonus_rate" in ext and ext["gold_rider_bonus_rate"] is not None:
        return to_decimal(ext["gold_rider_bonus_rate"], "gold_rider_bonus_rate")
    return Decimal("0.10")
