# -*- coding: utf-8 -*-
"""Country settlement rules publishing and bitemporal lookup."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from money import parse_iso


def publish_rule(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rule_id = payload.get("rule_id")
    country = payload.get("country")
    settlement_currency = payload.get("settlement_currency")
    currency_decimals = int(payload.get("currency_decimals", 2))
    effective_from = payload.get("effective_from")
    effective_to = payload.get("effective_to")
    published_at = payload.get("published_at") or effective_from
    tax_mode = payload.get("tax_mode", "INCLUSIVE")
    default_tax_rate = payload.get("default_tax_rate")
    if default_tax_rate is None:
        default_tax_rate = payload.get("tax_rate", "0")
    category_tax_rates = payload.get("category_tax_rates") or {}
    settlement_delay_days = int(payload.get("settlement_delay_days", 0))
    commission_tiers = payload.get("commission_tiers") or []
    annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
    ext_config = payload.get("ext_config") or {}

    if not rule_id or not country or not settlement_currency or not effective_from:
        return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}

    conn.execute(
        """
        INSERT OR REPLACE INTO rules (
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_to, published_at, tax_mode,
            default_tax_rate, category_tax_rates_json, settlement_delay_days,
            commission_tiers_json, annual_rebate_tiers_json, ext_config_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rule_id,
            country,
            settlement_currency,
            currency_decimals,
            effective_from,
            effective_to,
            published_at,
            tax_mode,
            str(default_tax_rate),
            json.dumps(category_tax_rates),
            settlement_delay_days,
            json.dumps(commission_tiers),
            json.dumps(annual_rebate_tiers),
            json.dumps(ext_config),
        ),
    )
    return 200, {"ok": True, "rule_id": rule_id}


def find_active_rule(
    conn: sqlite3.Connection,
    country: str,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    rows = conn.execute(
        """
        SELECT * FROM rules
        WHERE country = ?
        ORDER BY effective_from ASC, published_at ASC, rule_id ASC
        """,
        (country,),
    ).fetchall()

    at_dt = parse_iso(at)
    as_of_dt = parse_iso(as_of) if as_of else None

    matched = None
    for r in rows:
        if as_of_dt is not None:
            pub_dt = parse_iso(r["published_at"])
            if pub_dt is not None and pub_dt > as_of_dt:
                continue
        eff_from = parse_iso(r["effective_from"])
        eff_to = parse_iso(r["effective_to"]) if r["effective_to"] else None
        if at_dt is not None:
            if eff_from is not None and at_dt < eff_from:
                continue
            if eff_to is not None and at_dt >= eff_to:
                continue
        matched = r

    if matched is None:
        return None
    return {
        "rule_id": matched["rule_id"],
        "country": matched["country"],
        "settlement_currency": matched["settlement_currency"],
        "currency_decimals": int(matched["currency_decimals"]),
        "effective_from": matched["effective_from"],
        "effective_to": matched["effective_to"],
        "published_at": matched["published_at"],
        "tax_mode": matched["tax_mode"],
        "default_tax_rate": matched["default_tax_rate"],
        "category_tax_rates": json.loads(matched["category_tax_rates_json"] or "{}"),
        "settlement_delay_days": int(matched["settlement_delay_days"]),
        "commission_tiers": json.loads(matched["commission_tiers_json"] or "[]"),
        "annual_rebate_tiers": json.loads(matched["annual_rebate_tiers_json"] or "[]"),
        "ext_config": json.loads(matched["ext_config_json"] or "{}"),
    }


def get_active_rule_api(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = query.get("country")
    at = query.get("at")
    as_of = query.get("as_of")
    if not country or not at:
        return 400, {"ok": False, "error": "MISSING_PARAMS"}
    rule = find_active_rule(conn, country, at, as_of=as_of)
    if rule is None:
        return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
    return 200, {
        "ok": True,
        "rule_id": rule["rule_id"],
        "country": rule["country"],
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": rule["currency_decimals"],
        "tax_mode": rule["tax_mode"],
    }
