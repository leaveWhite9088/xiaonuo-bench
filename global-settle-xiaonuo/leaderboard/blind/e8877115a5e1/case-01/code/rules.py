# -*- coding: utf-8 -*-
"""国家清结算规则仓储：发布、双时间线命中与规则视图装配。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from errors import bad_request
from money import AmountError, ZERO, parse_amount
from timeutil import now_iso

TAX_MODES = ("INCLUSIVE", "EXCLUSIVE")


@dataclass
class RuleView:
    """规则的可计算视图：金额/比例字段全部是 Decimal。"""

    rule_id: str
    country: str
    settlement_currency: str
    decimals: int
    tax_mode: str
    default_tax_rate: Decimal
    category_tax_rates: dict[str, Decimal]
    settlement_delay_days: int
    commission_tiers: list[dict]
    annual_rebate_tiers: list[dict]
    ext_config: dict
    effective_from: str
    effective_to: str | None
    published_at: str


def _dec(value: Any, field_name: str) -> Decimal:
    try:
        return parse_amount(value, field_name)
    except AmountError as exc:
        raise bad_request(str(exc)) from exc


def publish(conn, payload: dict) -> dict:
    rule_id = (payload.get("rule_id") or "").strip()
    if not rule_id:
        raise bad_request("rule_id 缺失")
    country = (payload.get("country") or "").strip().upper()
    if not country:
        raise bad_request("country 缺失")
    currency = (payload.get("settlement_currency") or "").strip().upper()
    if not currency:
        raise bad_request("settlement_currency 缺失")
    try:
        decimals = int(payload.get("currency_decimals", 2))
    except (TypeError, ValueError):
        raise bad_request("currency_decimals 必须是整数")
    if decimals < 0 or decimals > 8:
        raise bad_request("currency_decimals 超出 0-8 范围")

    tax_mode = (payload.get("tax_mode") or "EXCLUSIVE").strip().upper()
    if tax_mode not in TAX_MODES:
        raise bad_request(f"tax_mode 非法: {tax_mode!r}")

    default_rate = payload.get("default_tax_rate")
    if default_rate is None:
        default_rate = payload.get("tax_rate")  # 兼容简写
    if default_rate is None:
        raise bad_request("default_tax_rate 缺失")
    _dec(default_rate, "default_tax_rate")

    category_rates = payload.get("category_tax_rates") or {}
    if not isinstance(category_rates, dict):
        raise bad_request("category_tax_rates 必须是对象")
    for cat, rate in category_rates.items():
        _dec(rate, f"category_tax_rates[{cat}]")

    try:
        delay_days = int(payload.get("settlement_delay_days", 0))
    except (TypeError, ValueError):
        raise bad_request("settlement_delay_days 必须是整数")
    if delay_days < 0:
        raise bad_request("settlement_delay_days 不能为负")

    tiers = payload.get("commission_tiers") or []
    if not isinstance(tiers, list):
        raise bad_request("commission_tiers 必须是数组")
    for tier in tiers:
        if not isinstance(tier, dict):
            raise bad_request("commission_tiers 元素必须是对象")
        _dec(tier.get("min_gmv", "0"), "commission_tiers.min_gmv")
        if tier.get("max_gmv") is not None:
            _dec(tier.get("max_gmv"), "commission_tiers.max_gmv")
        _dec(tier.get("platform_rate", "0"), "commission_tiers.platform_rate")
        _dec(tier.get("agent_rate", "0"), "commission_tiers.agent_rate")

    conn.execute(
        """INSERT OR REPLACE INTO rules
           (rule_id, country, settlement_currency, currency_decimals, effective_from, effective_to,
            published_at, tax_mode, default_tax_rate, category_tax_rates, settlement_delay_days,
            commission_tiers, annual_rebate_tiers, ext_config, raw_payload)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            rule_id,
            country,
            currency,
            decimals,
            payload["_effective_from"],
            payload["_effective_to"],
            payload["_published_at"],
            tax_mode,
            str(_dec(default_rate, "default_tax_rate")),
            json.dumps(category_rates, ensure_ascii=False),
            delay_days,
            json.dumps(tiers, ensure_ascii=False),
            json.dumps(payload.get("annual_rebate_tiers") or [], ensure_ascii=False),
            json.dumps(payload.get("ext_config") or {}, ensure_ascii=False),
            json.dumps(payload, ensure_ascii=False, default=str),
        ),
    )
    return {"ok": True, "rule_id": rule_id}


def get_by_id(conn, rule_id: str | None):
    if not rule_id:
        return None
    return conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()


def resolve(conn, country: str, at: str | None = None, as_of: str | None = None):
    """命中规则：effective_from <= at < effective_to，且 published_at <= as_of（知晓时点）。"""
    sql = (
        "SELECT * FROM rules WHERE country = ?"
        " AND effective_from <= ?"
        " AND (effective_to IS NULL OR effective_to > ?)"
    )
    params: list[Any] = [country.upper(), at or now_iso(), at or now_iso()]
    if as_of:
        sql += " AND published_at <= ?"
        params.append(as_of)
    sql += " ORDER BY effective_from DESC, published_at DESC, id DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def to_view(row) -> RuleView:
    category_rates = {
        str(k): parse_amount(v, "category_tax_rates")
        for k, v in json.loads(row["category_tax_rates"] or "{}").items()
    }
    return RuleView(
        rule_id=row["rule_id"],
        country=row["country"],
        settlement_currency=row["settlement_currency"],
        decimals=int(row["currency_decimals"]),
        tax_mode=row["tax_mode"],
        default_tax_rate=parse_amount(row["default_tax_rate"], "default_tax_rate"),
        category_tax_rates=category_rates,
        settlement_delay_days=int(row["settlement_delay_days"]),
        commission_tiers=json.loads(row["commission_tiers"] or "[]"),
        annual_rebate_tiers=json.loads(row["annual_rebate_tiers"] or "[]"),
        ext_config=json.loads(row["ext_config"] or "{}"),
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
        published_at=row["published_at"],
    )


def rate_for(rule: RuleView, category: str | None) -> Decimal:
    if category and category in rule.category_tax_rates:
        return rule.category_tax_rates[category]
    return rule.default_tax_rate


def pick_commission_tier(tiers: list[dict], gmv: Decimal) -> dict:
    """按 [min_gmv, max_gmv) 命中阶梯档位；越界时取最近的一档。"""
    if not tiers:
        return {"min_gmv": "0", "max_gmv": None, "platform_rate": "0", "agent_rate": "0"}
    chosen = None
    for tier in tiers:
        low = parse_amount(tier.get("min_gmv", "0"), "min_gmv")
        high_raw = tier.get("max_gmv")
        high = parse_amount(high_raw, "max_gmv") if high_raw is not None else None
        if gmv >= low and (high is None or gmv < high):
            chosen = tier
    if chosen is None:
        first_low = parse_amount(tiers[0].get("min_gmv", "0"), "min_gmv")
        chosen = tiers[0] if gmv < first_low else tiers[-1]
    return chosen
