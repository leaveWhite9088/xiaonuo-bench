# -*- coding: utf-8 -*-
"""国家清结算规则：多版本发布与按业务时间命中。"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal

from money import parse_decimal
from timeutil import parse_ts

_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}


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
    commission_tiers: list[dict]
    annual_rebate_tiers: list[dict]
    ext_config: dict
    effective_from: str
    effective_to: str | None
    published_at: str

    def tax_rate_for(self, category: str | None) -> Decimal:
        if category and category in self.category_tax_rates:
            return self.category_tax_rates[category]
        return self.default_tax_rate

    def gold_bonus_rate(self) -> Decimal:
        raw = (self.ext_config or {}).get("gold_rider_bonus_rate")
        if raw is None:
            return Decimal("0.10")
        return parse_decimal(raw, "ext_config.gold_rider_bonus_rate")


def publish_rule(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    rule_id = payload.get("rule_id")
    country = payload.get("country")
    if not rule_id or not country:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "rule_id/country 必填"}
    tax_mode = (payload.get("tax_mode") or "").upper()
    if tax_mode not in _TAX_MODES:
        return 400, {"ok": False, "error": "INVALID_TAX_MODE", "tax_mode": tax_mode}
    default_tax_rate = payload.get("default_tax_rate")
    if default_tax_rate is None:
        default_tax_rate = payload.get("tax_rate")  # 契约兼容简写
    try:
        default_tax_rate_dec = parse_decimal(default_tax_rate, "default_tax_rate")
        category_rates = {
            str(k): parse_decimal(v, f"category_tax_rates.{k}")
            for k, v in (payload.get("category_tax_rates") or {}).items()
        }
    except ValueError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    try:
        decimals = int(payload.get("currency_decimals"))
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "INVALID_DECIMALS", "detail": "currency_decimals 必填且为整数"}
    effective_from = payload.get("effective_from") or payload.get("published_at")
    published_at = payload.get("published_at") or effective_from
    if not effective_from or not published_at:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "effective_from/published_at 必填"}

    existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "rule_id": rule_id, "duplicate": True}

    conn.execute(
        """INSERT INTO rules
           (rule_id, country, settlement_currency, currency_decimals, tax_mode,
            default_tax_rate, category_tax_rates_json, settlement_delay_days,
            commission_tiers_json, annual_rebate_tiers_json, ext_config_json,
            effective_from, effective_to, published_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            rule_id, country, payload.get("settlement_currency"), decimals, tax_mode,
            str(default_tax_rate_dec), json.dumps({k: str(v) for k, v in category_rates.items()}),
            int(payload.get("settlement_delay_days") or 0),
            json.dumps(payload.get("commission_tiers") or []),
            json.dumps(payload.get("annual_rebate_tiers") or []),
            json.dumps(payload.get("ext_config") or {}),
            effective_from, payload.get("effective_to"), published_at,
        ),
    )
    return 200, {"ok": True, "rule_id": rule_id}


def _to_view(row: sqlite3.Row) -> RuleView:
    return RuleView(
        rule_id=row["rule_id"],
        country=row["country"],
        settlement_currency=row["settlement_currency"],
        currency_decimals=int(row["currency_decimals"]),
        tax_mode=row["tax_mode"],
        default_tax_rate=parse_decimal(row["default_tax_rate"]),
        category_tax_rates={k: parse_decimal(v) for k, v in json.loads(row["category_tax_rates_json"]).items()},
        settlement_delay_days=int(row["settlement_delay_days"]),
        commission_tiers=json.loads(row["commission_tiers_json"]),
        annual_rebate_tiers=json.loads(row["annual_rebate_tiers_json"]),
        ext_config=json.loads(row["ext_config_json"]),
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
        published_at=row["published_at"],
    )


def active_rule(conn: sqlite3.Connection, country: str, at: str, as_of: str | None = None) -> RuleView | None:
    """命中规则：effective_from <= at < effective_to（空为无限），多版本取发布时间最新者。"""
    at_dt = parse_ts(at)
    if at_dt is None:
        return None
    as_of_dt = parse_ts(as_of) if as_of else None
    best: sqlite3.Row | None = None
    for row in conn.execute("SELECT * FROM rules WHERE country = ?", (country,)).fetchall():
        if parse_ts(row["effective_from"]) > at_dt:
            continue
        if row["effective_to"] and parse_ts(row["effective_to"]) <= at_dt:
            continue
        if as_of_dt is not None and parse_ts(row["published_at"]) > as_of_dt:
            continue
        if best is None or (parse_ts(row["published_at"]), row["rule_id"]) > (
            parse_ts(best["published_at"]), best["rule_id"]
        ):
            best = row
    return _to_view(best) if best else None


def get_rule_by_id(conn: sqlite3.Connection, rule_id: str | None) -> RuleView | None:
    if not rule_id:
        return None
    row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    return _to_view(row) if row else None


def get_active_rule_endpoint(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    country = query.get("country")
    at = query.get("at")
    if not country or not at:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "country/at 必填"}
    view = active_rule(conn, country, at, query.get("as_of") or None)
    if view is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "country": country}
    return 200, {
        "ok": True,
        "rule_id": view.rule_id,
        "country": view.country,
        "settlement_currency": view.settlement_currency,
        "currency_decimals": view.currency_decimals,
        "tax_mode": view.tax_mode,
    }
