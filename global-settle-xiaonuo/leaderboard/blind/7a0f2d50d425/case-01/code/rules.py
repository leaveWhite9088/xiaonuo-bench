# -*- coding: utf-8 -*-
"""国家清结算规则：发布（双时间线）与按时点命中。"""
from __future__ import annotations

from decimal import Decimal

from money import ApiError, dec, jdump, jload, parse_ts, require_str


def publish_rule(db, payload: dict) -> tuple[int, dict]:
    rule_id = require_str(payload, "rule_id")
    country = require_str(payload, "country")
    ccy = require_str(payload, "settlement_currency")
    decimals = payload.get("currency_decimals")
    if isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 6:
        raise ApiError(400, "INVALID_DECIMALS", "currency_decimals 非法")
    eff = parse_ts(payload.get("effective_from"), "effective_from")
    eff_to = parse_ts(payload.get("effective_to"), "effective_to", allow_none=True)
    pub = parse_ts(payload.get("published_at"), "published_at", allow_none=True) or eff
    mode = payload.get("tax_mode", "EXCLUSIVE")
    if mode not in ("EXCLUSIVE", "INCLUSIVE"):
        raise ApiError(400, "INVALID_TAX_MODE", "tax_mode 非法")
    rate = payload.get("default_tax_rate", payload.get("tax_rate", "0"))
    default_rate = dec(rate, "default_tax_rate")
    cats = {}
    for k, v in (payload.get("category_tax_rates") or {}).items():
        cats[str(k)] = str(dec(v, f"category_tax_rates.{k}"))
    delay = payload.get("settlement_delay_days", 0)
    if isinstance(delay, bool) or not isinstance(delay, int) or delay < 0:
        raise ApiError(400, "INVALID_DELAY", "settlement_delay_days 非法")
    tiers = []
    for t in payload.get("commission_tiers") or []:
        tiers.append({
            "min_gmv": str(dec(t.get("min_gmv", "0"), "min_gmv")),
            "max_gmv": None if t.get("max_gmv") is None else str(dec(t.get("max_gmv"), "max_gmv")),
            "platform_rate": str(dec(t.get("platform_rate", "0"), "platform_rate")),
            "agent_rate": str(dec(t.get("agent_rate", "0"), "agent_rate")),
        })
    rebates = []
    for t in payload.get("annual_rebate_tiers") or []:
        rebates.append({"min_annual_gmv": str(dec(t.get("min_annual_gmv", "0"), "min_annual_gmv")),
                        "rebate_rate": str(dec(t.get("rebate_rate", "0"), "rebate_rate"))})
    ext = payload.get("ext_config") if isinstance(payload.get("ext_config"), dict) else {}
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO rules(rule_id,country,settlement_currency,currency_decimals,effective_from,effective_to,"
            "published_at,tax_mode,default_tax_rate,category_tax_rates,settlement_delay_days,commission_tiers,"
            "annual_rebate_tiers,ext_config) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(rule_id) DO UPDATE SET country=excluded.country, settlement_currency=excluded.settlement_currency,"
            "currency_decimals=excluded.currency_decimals, effective_from=excluded.effective_from,"
            "effective_to=excluded.effective_to, published_at=excluded.published_at, tax_mode=excluded.tax_mode,"
            "default_tax_rate=excluded.default_tax_rate, category_tax_rates=excluded.category_tax_rates,"
            "settlement_delay_days=excluded.settlement_delay_days, commission_tiers=excluded.commission_tiers,"
            "annual_rebate_tiers=excluded.annual_rebate_tiers, ext_config=excluded.ext_config",
            (rule_id, country, ccy, decimals, eff, eff_to, pub, mode, str(default_rate), jdump(cats), delay,
             jdump(tiers), jdump(rebates), jdump(ext)))
    return 200, {"ok": True, "rule_id": rule_id}


def find_rule(conn, country: str, at: str, as_of: str | None = None):
    sql = ("SELECT * FROM rules WHERE country=? AND effective_from<=? AND (effective_to IS NULL OR effective_to>?)")
    args: list = [country, at, at]
    if as_of:
        sql += " AND published_at<=?"
        args.append(as_of)
    sql += " ORDER BY effective_from DESC, published_at DESC LIMIT 1"
    return conn.execute(sql, args).fetchone()


def rule_view(row) -> dict:
    return {
        "rule_id": row["rule_id"], "country": row["country"],
        "settlement_currency": row["settlement_currency"], "decimals": row["currency_decimals"],
        "tax_mode": row["tax_mode"], "default_tax_rate": Decimal(row["default_tax_rate"]),
        "category_tax_rates": {k: Decimal(v) for k, v in (jload(row["category_tax_rates"], {}) or {}).items()},
        "delay_days": row["settlement_delay_days"],
        "tiers": jload(row["commission_tiers"], []) or [],
        "rebates": jload(row["annual_rebate_tiers"], []) or [],
        "ext": jload(row["ext_config"], {}) or {},
    }


def get_active_rule(db, query: dict) -> tuple[int, dict]:
    country = query.get("country")
    if not country:
        raise ApiError(400, "INVALID_REQUEST", "country 缺失")
    at = parse_ts(query.get("at"), "at", allow_none=True)
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    if at is None:
        at = as_of or "9999-12-31T23:59:59Z"
        if as_of is None:
            from datetime import datetime, timezone
            at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = db.connect()
    try:
        row = find_rule(conn, country, at, as_of)
        if row is None:
            raise ApiError(404, "RULE_NOT_FOUND", f"{country}@{at}")
        return 200, {"ok": True, "rule_id": row["rule_id"], "country": row["country"],
                     "settlement_currency": row["settlement_currency"],
                     "currency_decimals": row["currency_decimals"], "tax_mode": row["tax_mode"]}
    finally:
        conn.close()
