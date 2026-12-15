# -*- coding: utf-8 -*-
"""国家清结算规则的发布与命中查询。

一条规则同时携带：结算币种与小数位、税制（价内/价外）、默认税率与品类税率、
担保天数、平台/代理阶梯抽成、年度返利档，以及 ``ext_config`` 里的可扩展参数
（例如金牌骑手激励比例）。

规则按"生效时间区间 + 发布时间"寻址：同一国家可以发布多版规则，
查询时取"生效时间覆盖目标时刻、且发布时间不晚于系统知晓时间"中
生效时间最晚的一版。
"""
from __future__ import annotations

import json
import sqlite3

import timeutil
from orgs import DomainError

TAX_MODES = ("INCLUSIVE", "EXCLUSIVE")
TAX_MODE_SET = frozenset(TAX_MODES)
DEFAULT_GOLD_BONUS_RATE = "0.10"


def _norm_rule(payload: dict) -> dict:
    rule_id = str(payload.get("rule_id") or "").strip()
    if not rule_id:
        raise DomainError(400, "INVALID_REQUEST", "rule_id 不能为空")
    country = str(payload.get("country") or "").strip().upper()
    if not country:
        raise DomainError(400, "INVALID_REQUEST", "country 不能为空")
    currency = str(payload.get("settlement_currency") or "").strip().upper()
    if not currency:
        raise DomainError(400, "INVALID_REQUEST", "settlement_currency 不能为空")
    decimals = payload.get("currency_decimals")
    try:
        decimals = int(decimals)
    except (TypeError, ValueError):
        raise DomainError(400, "INVALID_REQUEST", "currency_decimals 必须为整数") from None
    if decimals < 0 or decimals > 6:
        raise DomainError(400, "INVALID_REQUEST", "currency_decimals 取值超出合理范围")
    tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()
    if tax_mode not in TAX_MODE_SET:
        raise DomainError(400, "INVALID_REQUEST", f"tax_mode 非法: {tax_mode}")
    # 兼容简写：只传 tax_rate 时等价于 default_tax_rate
    default_rate = payload.get("default_tax_rate")
    if default_rate is None:
        default_rate = payload.get("tax_rate")
    if default_rate is None:
        default_rate = "0"
    delay = payload.get("settlement_delay_days", 0)
    try:
        delay = int(delay)
    except (TypeError, ValueError):
        raise DomainError(400, "INVALID_REQUEST", "settlement_delay_days 必须为整数") from None
    if delay < 0:
        raise DomainError(400, "INVALID_REQUEST", "settlement_delay_days 不能为负")
    return {
        "rule_id": rule_id,
        "country": country,
        "settlement_currency": currency,
        "currency_decimals": decimals,
        "tax_mode": tax_mode,
        "default_tax_rate": str(default_rate),
        "category_tax_rates": {str(k): str(v) for k, v in (payload.get("category_tax_rates") or {}).items()},
        "settlement_delay_days": delay,
        "commission_tiers": payload.get("commission_tiers") or [],
        "annual_rebate_tiers": payload.get("annual_rebate_tiers") or [],
        "ext_config": payload.get("ext_config") or {},
        "effective_from": payload.get("effective_from") or timeutil.now_display(),
        "effective_to": payload.get("effective_to"),
        "published_at": payload.get("published_at") or timeutil.now_display(),
    }


def publish_rule(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#05 国家清结算规则发布。"""
    rule = _norm_rule(payload)
    effective_from = rule["effective_from"]
    effective_to = rule["effective_to"]
    published_at = rule["published_at"]
    conn.execute(
        "INSERT INTO country_rules(rule_id, country, settlement_currency, currency_decimals,"
        " tax_mode, default_tax_rate, settlement_delay_days, effective_from, effective_ts,"
        " effective_to, effective_to_ts, published_at, published_ts, payload)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(rule_id) DO UPDATE SET country=excluded.country,"
        " settlement_currency=excluded.settlement_currency, currency_decimals=excluded.currency_decimals,"
        " tax_mode=excluded.tax_mode, default_tax_rate=excluded.default_tax_rate,"
        " settlement_delay_days=excluded.settlement_delay_days,"
        " effective_from=excluded.effective_from, effective_ts=excluded.effective_ts,"
        " effective_to=excluded.effective_to, effective_to_ts=excluded.effective_to_ts,"
        " published_at=excluded.published_at, published_ts=excluded.published_ts, payload=excluded.payload",
        (
            rule["rule_id"],
            rule["country"],
            rule["settlement_currency"],
            rule["currency_decimals"],
            rule["tax_mode"],
            rule["default_tax_rate"],
            rule["settlement_delay_days"],
            timeutil.display(effective_from),
            timeutil.sort_key(effective_from, "effective_from"),
            timeutil.display(effective_to),
            timeutil.sort_key(effective_to, "effective_to") if effective_to else None,
            timeutil.display(published_at),
            timeutil.sort_key(published_at, "published_at"),
            json.dumps(rule, ensure_ascii=False, sort_keys=True),
        ),
    )
    return 200, {"ok": True, "rule_id": rule["rule_id"]}


def active_rule(
    conn: sqlite3.Connection,
    country: str,
    at_ts: str | None = None,
    as_of_ts: str | None = None,
):
    """取指定国家在目标时刻命中的规则（取生效时间最晚的一版）。"""
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    row = conn.execute(
        "SELECT payload FROM country_rules WHERE country=? AND effective_ts <= ?"
        " AND (effective_to_ts IS NULL OR effective_to_ts > ?) AND published_ts <= ?"
        " ORDER BY effective_ts DESC, published_ts DESC LIMIT 1",
        (country.upper(), at, at, as_of),
    ).fetchone()
    if row is None:
        return None
    return json.loads(row["payload"])


def rule_by_id(conn: sqlite3.Connection, rule_id: str | None):
    if not rule_id:
        return None
    row = conn.execute("SELECT payload FROM country_rules WHERE rule_id=?", (rule_id,)).fetchone()
    return json.loads(row["payload"]) if row else None


def get_active_rule(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    """#06 查询当前命中规则。"""
    country = str(query.get("country") or "").strip().upper()
    if not country:
        raise DomainError(400, "INVALID_REQUEST", "country 不能为空")
    at = query.get("at")
    as_of = query.get("as_of")
    at_ts = timeutil.sort_key(at, "at") if at else timeutil.now_sort()
    as_of_ts = timeutil.sort_key(as_of, "as_of") if as_of else timeutil.now_sort()
    rule = active_rule(conn, country, at_ts, as_of_ts)
    if rule is None:
        raise DomainError(404, "RULE_NOT_FOUND", f"未命中 {country} 的清结算规则")
    return 200, {
        "ok": True,
        "rule_id": rule["rule_id"],
        "country": rule["country"],
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": rule["currency_decimals"],
        "tax_mode": rule["tax_mode"],
    }


def decimals_for_currency(conn: sqlite3.Connection, currency: str, fallback: int = 2) -> int:
    """按结算币种推断小数位（用于账户余额等不依赖具体规则的场景）。"""
    row = conn.execute(
        "SELECT currency_decimals FROM country_rules WHERE settlement_currency=? ORDER BY published_ts DESC LIMIT 1",
        (currency.upper(),),
    ).fetchone()
    return int(row[0]) if row else fallback
