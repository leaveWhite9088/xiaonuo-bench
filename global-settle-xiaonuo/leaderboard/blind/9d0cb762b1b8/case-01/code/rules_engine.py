# -*- coding: utf-8 -*-
"""国家清结算规则解析：规则发布、生效区间寻址、分类税率与阶梯抽成档位匹配。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from money import parse_decimal, to_minor, AmountError
from money import round_minor  # noqa: F401  (progressive_commission 使用)

DEFAULT_GOLD_BONUS_RATE = Decimal("0.10")


class RuleError(ValueError):
    """规则缺失或非法。"""


def normalize_rule_payload(payload: dict) -> dict:
    """兼容 `tax_rate` 简写并补全缺省字段。"""
    rule = dict(payload)
    if not rule.get("default_tax_rate") and rule.get("tax_rate"):
        rule["default_tax_rate"] = rule["tax_rate"]
    rule.setdefault("default_tax_rate", "0")
    rule.setdefault("category_tax_rates", {})
    rule.setdefault("tax_mode", "INCLUSIVE")
    rule.setdefault("ext_config", {})
    rule.setdefault("commission_tiers", [])
    rule.setdefault("annual_rebate_tiers", [])
    rule.setdefault("settlement_delay_days", 0)
    return rule


def publish_rule(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    rule_id = payload.get("rule_id")
    country = payload.get("country")
    if not rule_id or not country:
        return 400, {"ok": False, "error": "INVALID_RULE", "detail": "rule_id 与 country 必填"}
    rule = normalize_rule_payload(payload)
    tax_mode = str(rule.get("tax_mode") or "INCLUSIVE").upper()
    if tax_mode not in ("INCLUSIVE", "EXCLUSIVE"):
        return 400, {"ok": False, "error": "INVALID_TAX_MODE"}
    try:
        decimals = int(payload.get("currency_decimals", 2))
        delay = int(payload.get("settlement_delay_days", 0))
        to_minor(parse_decimal(rule["default_tax_rate"], "default_tax_rate"), 6)
        for tier in rule.get("commission_tiers") or []:
            parse_decimal(tier.get("min_gmv", "0"), "min_gmv")
            if tier.get("max_gmv") is not None:
                parse_decimal(tier["max_gmv"], "max_gmv")
            parse_decimal(tier.get("platform_rate", "0"), "platform_rate")
            parse_decimal(tier.get("agent_rate", "0"), "agent_rate")
    except (AmountError, TypeError, ValueError) as exc:
        return 400, {"ok": False, "error": "INVALID_RULE", "detail": str(exc)}
    conn.execute(
        "INSERT INTO rules(rule_id, country, settlement_currency, currency_decimals, tax_mode, "
        "settlement_delay_days, effective_from, effective_to, published_at, payload_json) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(rule_id) DO UPDATE SET "
        "country=excluded.country, settlement_currency=excluded.settlement_currency, "
        "currency_decimals=excluded.currency_decimals, tax_mode=excluded.tax_mode, "
        "settlement_delay_days=excluded.settlement_delay_days, effective_from=excluded.effective_from, "
        "effective_to=excluded.effective_to, published_at=excluded.published_at, "
        "payload_json=excluded.payload_json",
        (
            rule_id,
            country,
            payload.get("settlement_currency") or "EUR",
            decimals,
            tax_mode,
            delay,
            payload.get("effective_from") or payload.get("published_at") or "1970-01-01T00:00:00Z",
            payload.get("effective_to"),
            payload.get("published_at") or "1970-01-01T00:00:00Z",
            json.dumps(rule, ensure_ascii=False, sort_keys=True),
        ),
    )
    return 200, {"ok": True, "rule_id": rule_id}


def _row_to_rule(row: sqlite3.Row) -> dict:
    rule = json.loads(row["payload_json"])
    rule["rule_id"] = str(row["rule_id"])
    rule["country"] = str(row["country"])
    rule["settlement_currency"] = str(row["settlement_currency"])
    rule["currency_decimals"] = int(row["currency_decimals"])
    rule["tax_mode"] = str(row["tax_mode"]).upper()
    rule["settlement_delay_days"] = int(row["settlement_delay_days"])
    rule["effective_from"] = str(row["effective_from"])
    rule["effective_to"] = row["effective_to"]
    rule["published_at"] = str(row["published_at"])
    return rule


def resolve_rule(conn: sqlite3.Connection, country: str, at: str | None, as_of: str | None = None) -> dict | None:
    """按业务时间 `at` 命中国家规则；`as_of` 额外约束“系统知晓时间”。"""
    sql = (
        "SELECT * FROM rules WHERE country = ? AND effective_from <= ? "
        "AND (effective_to IS NULL OR effective_to = '' OR effective_to > ?) "
    )
    params: list = [country, at or "9999-12-31T23:59:59Z", at or "0000-01-01T00:00:00Z"]
    if as_of:
        sql += "AND published_at <= ? "
        params.append(as_of)
    sql += "ORDER BY effective_from DESC, published_at DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return _row_to_rule(row) if row else None


def load_rule(conn: sqlite3.Connection, rule_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    return _row_to_rule(row) if row else None


def active_rule(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    country = query.get("country")
    if not country:
        return 400, {"ok": False, "error": "COUNTRY_REQUIRED"}
    rule = resolve_rule(conn, country, query.get("at"), query.get("as_of"))
    if rule is None:
        return 404, {"ok": False, "error": "RULE_NOT_FOUND", "country": country}
    return 200, {
        "ok": True,
        "rule_id": rule["rule_id"],
        "country": rule["country"],
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": rule["currency_decimals"],
        "tax_mode": rule["tax_mode"],
    }


def category_rate(rule: dict, category: str | None) -> Decimal:
    rates = rule.get("category_tax_rates") or {}
    raw = rates.get(category) if category else None
    if raw is None:
        raw = rule.get("default_tax_rate", "0")
    return parse_decimal(raw, "tax_rate")


def commission_rates(rule: dict, cumulative_gmv_minor: int, decimals: int) -> tuple[Decimal, Decimal]:
    """按 `[min_gmv, max_gmv)` 阶梯匹配平台/代理费率。"""
    tiers = rule.get("commission_tiers") or []
    if not tiers:
        return Decimal("0"), Decimal("0")
    gmv = Decimal(cumulative_gmv_minor).scaleb(-int(decimals))
    for tier in tiers:
        lo = parse_decimal(tier.get("min_gmv", "0"), "min_gmv")
        hi_raw = tier.get("max_gmv")
        hi = parse_decimal(hi_raw, "max_gmv") if hi_raw is not None else None
        if gmv >= lo and (hi is None or gmv < hi):
            return (
                parse_decimal(tier.get("platform_rate", "0"), "platform_rate"),
                parse_decimal(tier.get("agent_rate", "0"), "agent_rate"),
            )
    last = tiers[-1]
    return (
        parse_decimal(last.get("platform_rate", "0"), "platform_rate"),
        parse_decimal(last.get("agent_rate", "0"), "agent_rate"),
    )


def gold_bonus_rate(rule: dict) -> Decimal:
    ext = rule.get("ext_config") or {}
    raw = ext.get("gold_rider_bonus_rate")
    if raw is None:
        return DEFAULT_GOLD_BONUS_RATE
    return parse_decimal(raw, "gold_rider_bonus_rate")


def tier_table(rule: dict) -> list[tuple[Decimal, Decimal | None, Decimal, Decimal]]:
    """归一化阶梯表：(min_gmv, max_gmv|None, platform_rate, agent_rate)，单位为主币。"""
    out = []
    for tier in rule.get("commission_tiers") or []:
        lo = parse_decimal(tier.get("min_gmv", "0"), "min_gmv")
        hi_raw = tier.get("max_gmv")
        hi = parse_decimal(hi_raw, "max_gmv") if hi_raw is not None else None
        out.append(
            (
                lo,
                hi,
                parse_decimal(tier.get("platform_rate", "0"), "platform_rate"),
                parse_decimal(tier.get("agent_rate", "0"), "agent_rate"),
            )
        )
    out.sort(key=lambda item: item[0])
    return out


def progressive_commission(
    rule: dict,
    start_minor: int,
    amount_minor: int,
    decimals: int,
) -> tuple[int, int]:
    """**超额累进分段计费**：把 [start, start+amount] 切成各阶梯段分别计费。

    返回 (平台佣金最小单位, 代理佣金最小单位)。当只有单一覆盖全区间阶梯时，
    退化为经典的按率直乘，完全兼容第 1 轮行为。
    """
    tiers = tier_table(rule)
    if not tiers or amount_minor == 0:
        return 0, 0
    scale = Decimal(10) ** int(decimals)
    start = Decimal(int(start_minor))
    end = start + Decimal(int(amount_minor))
    platform_total = Decimal(0)
    agent_total = Decimal(0)
    for lo, hi, p_rate, a_rate in tiers:
        seg_lo = lo * scale
        seg_hi = None if hi is None else hi * scale
        s = max(seg_lo, start)
        e = end if seg_hi is None else min(seg_hi, end)
        if e <= s:
            continue
        width = e - s
        platform_total += width * p_rate
        agent_total += width * a_rate
    return round_minor(platform_total), round_minor(agent_total)


def tier_band_label(rule: dict, cumulative_minor: int, decimals: int) -> str:
    """命中阶梯的文本描述（供报表/审计展示）。"""
    tiers = tier_table(rule)
    gmv = Decimal(int(cumulative_minor)).scaleb(-int(decimals))
    for lo, hi, p_rate, a_rate in tiers:
        if gmv >= lo and (hi is None or gmv < hi):
            return f"[{lo}, {hi if hi is not None else 'inf'})"
    return "[]"
