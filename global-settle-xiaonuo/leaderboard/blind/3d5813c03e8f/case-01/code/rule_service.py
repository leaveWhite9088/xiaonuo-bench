# -*- coding: utf-8 -*-
"""国家清结算规则发布与版本命中服务。"""
from __future__ import annotations

import json
import sqlite3

from org_service import parse_iso


def publish_rule(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    rule_id = payload["rule_id"]
    country = payload["country"]
    settlement_currency = payload["settlement_currency"]
    currency_decimals = int(payload.get("currency_decimals", 2))
    effective_from = payload["effective_from"]
    effective_to = payload.get("effective_to")
    published_at = payload.get("published_at") or effective_from
    tax_mode = payload["tax_mode"]
    default_tax_rate = str(payload.get("default_tax_rate") or payload.get("tax_rate") or "0")
    category_tax_rates_json = json.dumps(payload.get("category_tax_rates") or {}, ensure_ascii=False)
    settlement_delay_days = int(payload.get("settlement_delay_days", 0))
    commission_tiers_json = json.dumps(payload.get("commission_tiers") or [], ensure_ascii=False)
    annual_rebate_tiers_json = json.dumps(payload.get("annual_rebate_tiers") or [], ensure_ascii=False)
    ext_config_json = json.dumps(payload.get("ext_config") or {}, ensure_ascii=False)

    conn.execute(
        """
        INSERT OR REPLACE INTO rules (
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_to, published_at, tax_mode, default_tax_rate,
            category_tax_rates_json, settlement_delay_days,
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
            default_tax_rate,
            category_tax_rates_json,
            settlement_delay_days,
            commission_tiers_json,
            annual_rebate_tiers_json,
            ext_config_json,
        ),
    )
    return 200, {"ok": True, "rule_id": rule_id}


def find_active_rule(
    conn: sqlite3.Connection,
    country: str,
    at: str | None = None,
    as_of: str | None = None,
) -> dict | None:
    rows = conn.execute(
        "SELECT * FROM rules WHERE country = ? ORDER BY effective_from ASC, published_at ASC",
        (country,),
    ).fetchall()
    at_dt = parse_iso(at)
    as_of_dt = parse_iso(as_of)
    matched = None
    for r in rows:
        eff_from = parse_iso(r["effective_from"])
        eff_to = parse_iso(r["effective_to"])
        pub_at = parse_iso(r["published_at"])
        if at_dt:
            if eff_from and eff_from > at_dt:
                continue
            if eff_to and at_dt >= eff_to:
                continue
        if as_of_dt and pub_at and pub_at > as_of_dt:
            continue
        matched = {
            "rule_id": r["rule_id"],
            "country": r["country"],
            "settlement_currency": r["settlement_currency"],
            "currency_decimals": int(r["currency_decimals"]),
            "effective_from": r["effective_from"],
            "effective_to": r["effective_to"],
            "published_at": r["published_at"],
            "tax_mode": r["tax_mode"],
            "default_tax_rate": r["default_tax_rate"],
            "category_tax_rates": json.loads(r["category_tax_rates_json"] or "{}"),
            "settlement_delay_days": int(r["settlement_delay_days"]),
            "commission_tiers": json.loads(r["commission_tiers_json"] or "[]"),
            "annual_rebate_tiers": json.loads(r["annual_rebate_tiers_json"] or "[]"),
            "ext_config": json.loads(r["ext_config_json"] or "{}"),
        }
    return matched


def get_active_rule(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
    country = query.get("country", "")
    at = query.get("at")
    as_of = query.get("as_of")
    rule = find_active_rule(conn, country, at=at, as_of=as_of)
    if not rule:
        return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
    return 200, {
        "ok": True,
        "rule_id": rule["rule_id"],
        "country": rule["country"],
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": rule["currency_decimals"],
        "tax_mode": rule["tax_mode"],
    }
