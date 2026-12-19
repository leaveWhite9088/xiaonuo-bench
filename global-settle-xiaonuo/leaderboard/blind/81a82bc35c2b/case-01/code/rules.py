# -*- coding: utf-8 -*-
"""Country settlement rule publishing, bitemporal resolution, and commission tier lookup."""
from __future__ import annotations

from decimal import Decimal
from money import ZERO, json_dumps, json_loads, normalize_iso, parse_decimal
from typing import Any


def publish_rule(conn, payload: dict) -> tuple[int, dict]:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
    if not rule_id or not country or not settlement_currency:
        return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}

    decimals = int(payload.get("currency_decimals", 2))
    eff_from = normalize_iso(payload.get("effective_from")) or "2020-01-01T00:00:00Z"
    eff_to = normalize_iso(payload.get("effective_to")) if payload.get("effective_to") else None
    published_at = normalize_iso(payload.get("published_at")) or eff_from
    tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()
    if tax_mode not in ("INCLUSIVE", "EXCLUSIVE"):
        return 400, {"ok": False, "error": "INVALID_TAX_MODE"}

    default_tax_rate = payload.get("default_tax_rate")
    if default_tax_rate is None:
        default_tax_rate = payload.get("tax_rate", "0")
    default_tax_rate = str(parse_decimal(default_tax_rate, ZERO))

    category_tax_rates = payload.get("category_tax_rates") or {}
    delay_days = int(payload.get("settlement_delay_days", 3))
    commission_tiers = payload.get("commission_tiers") or []
    annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
    ext_config = payload.get("ext_config") or {}

    existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "rule_id": rule_id, "duplicate": True}

    conn.execute(
        """
        INSERT INTO rules(
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_to, published_at, tax_mode,
            default_tax_rate, category_tax_rates_json, settlement_delay_days,
            commission_tiers_json, annual_rebate_tiers_json, ext_config_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rule_id, country, settlement_currency, decimals,
            eff_from, eff_to, published_at, tax_mode,
            default_tax_rate, json_dumps(category_tax_rates), delay_days,
            json_dumps(commission_tiers), json_dumps(annual_rebate_tiers), json_dumps(ext_config),
        ),
    )
    return 200, {"ok": True, "rule_id": rule_id}


def _row_to_rule(row) -> dict[str, Any]:
    return {
        "rule_id": row["rule_id"],
        "country": row["country"],
        "settlement_currency": row["settlement_currency"],
        "currency_decimals": int(row["currency_decimals"]),
        "effective_from": row["effective_from"],
        "effective_to": row["effective_to"],
        "published_at": row["published_at"],
        "tax_mode": row["tax_mode"],
        "default_tax_rate": parse_decimal(row["default_tax_rate"], ZERO),
        "category_tax_rates": {
            str(k).upper(): parse_decimal(v, ZERO)
            for k, v in (json_loads(row["category_tax_rates_json"], {}) or {}).items()
        },
        "settlement_delay_days": int(row["settlement_delay_days"]),
        "commission_tiers": json_loads(row["commission_tiers_json"], []) or [],
        "annual_rebate_tiers": json_loads(row["annual_rebate_tiers_json"], []) or [],
        "ext_config": json_loads(row["ext_config_json"], {}) or {},
    }


def resolve_rule(conn, country: str, at: str, as_of: str | None = None) -> dict[str, Any] | None:
    cc = str(country or "").strip().upper()
    norm_at = normalize_iso(at) or "2099-01-01T00:00:00Z"
    norm_as_of = normalize_iso(as_of) if as_of else None
    if norm_as_of:
        row = conn.execute(
            """
            SELECT * FROM rules
            WHERE country = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
              AND published_at <= ?
            ORDER BY effective_from DESC, published_at DESC, seq DESC
            LIMIT 1
            """,
            (cc, norm_at, norm_at, norm_as_of),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM rules
            WHERE country = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
            ORDER BY effective_from DESC, published_at DESC, seq DESC
            LIMIT 1
            """,
            (cc, norm_at, norm_at),
        ).fetchone()
    return _row_to_rule(row) if row else None


def get_rule_by_id(conn, rule_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    return _row_to_rule(row) if row else None


def get_active_rule(conn, query: dict[str, str]) -> tuple[int, dict]:
    country = query.get("country", "")
    at = query.get("at", "")
    as_of = query.get("as_of")
    if not country or not at:
        return 400, {"ok": False, "error": "MISSING_COUNTRY_OR_AT"}
    rule = resolve_rule(conn, country, at, as_of=as_of)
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


def match_commission_tier(rule: dict[str, Any], cumulative_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """Return (platform_rate, agent_rate) for [min_gmv, max_gmv)."""
    tiers = rule.get("commission_tiers") or []
    sorted_tiers = sorted(
        tiers, key=lambda t: parse_decimal(t.get("min_gmv"), ZERO) or ZERO
    )
    matched = None
    for t in sorted_tiers:
        lo = parse_decimal(t.get("min_gmv"), ZERO) or ZERO
        hi = parse_decimal(t.get("max_gmv"), None)
        if cumulative_gmv >= lo and (hi is None or cumulative_gmv < hi):
            matched = t
            break
    if matched is None and sorted_tiers:
        matched = sorted_tiers[-1]
    if matched is None:
        return ZERO, ZERO
    p_rate = parse_decimal(matched.get("platform_rate"), ZERO) or ZERO
    a_rate = parse_decimal(matched.get("agent_rate"), ZERO) or ZERO
    return p_rate, a_rate
