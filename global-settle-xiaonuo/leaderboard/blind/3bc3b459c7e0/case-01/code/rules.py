# -*- coding: utf-8 -*-
"""国家清结算规则发布与按双时间线命中。"""
from __future__ import annotations

from common import ApiError, dumps, loads, now_iso
from db import DatabaseManager
from money import AmountError, dec

TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}


def normalize_rule(payload: dict) -> dict:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("settlement_currency") or "").strip().upper()
    if not rule_id or not country or not currency:
        raise ApiError(400, "INVALID_ARGUMENT", "rule_id/country/settlement_currency 必填")
    try:
        decimals = int(payload.get("currency_decimals", 2))
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_ARGUMENT", "currency_decimals 必须是整数") from None
    if decimals < 0 or decimals > 6:
        raise ApiError(400, "INVALID_ARGUMENT", "currency_decimals 超出合理范围")
    tax_mode = str(payload.get("tax_mode") or "EXCLUSIVE").strip().upper()
    if tax_mode not in TAX_MODES:
        raise ApiError(400, "INVALID_TAX_MODE", f"非法 tax_mode: {tax_mode}")
    default_raw = payload.get("default_tax_rate")
    if default_raw is None:
        default_raw = payload.get("tax_rate", "0")
    try:
        default_tax_rate = dec(default_raw, "default_tax_rate")
        category_rates = {
            str(k).upper(): str(dec(v, f"category_tax_rates.{k}"))
            for k, v in (payload.get("category_tax_rates") or {}).items()
        }
        commission_tiers = []
        for t in payload.get("commission_tiers") or []:
            commission_tiers.append({
                "min_gmv": str(dec(t.get("min_gmv", "0"), "commission_tiers.min_gmv")),
                "max_gmv": None if t.get("max_gmv") is None else str(dec(t["max_gmv"], "max_gmv")),
                "platform_rate": str(dec(t.get("platform_rate", "0"), "platform_rate")),
                "agent_rate": str(dec(t.get("agent_rate", "0"), "agent_rate")),
            })
        rebate_tiers = []
        for t in payload.get("annual_rebate_tiers") or []:
            rebate_tiers.append({
                "min_annual_gmv": str(dec(t.get("min_annual_gmv", "0"), "min_annual_gmv")),
                "rebate_rate": str(dec(t.get("rebate_rate", "0"), "rebate_rate")),
            })
    except AmountError as e:
        raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
    try:
        delay = int(payload.get("settlement_delay_days", 0) or 0)
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_ARGUMENT", "settlement_delay_days 必须是整数") from None
    return {
        "rule_id": rule_id,
        "country": country,
        "settlement_currency": currency,
        "currency_decimals": decimals,
        "effective_from": str(payload.get("effective_from") or now_iso()),
        "effective_to": payload.get("effective_to"),
        "published_at": str(payload.get("published_at") or now_iso()),
        "tax_mode": tax_mode,
        "default_tax_rate": str(default_tax_rate),
        "category_tax_rates": category_rates,
        "settlement_delay_days": delay,
        "commission_tiers": commission_tiers,
        "annual_rebate_tiers": rebate_tiers,
        "ext_config": payload.get("ext_config") or {},
    }


class RuleService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        rule = normalize_rule(payload)
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM rules WHERE rule_id=?", (rule["rule_id"],)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "rule_id": rule["rule_id"]}
            seq = conn.execute("SELECT COALESCE(MAX(rowid), 0) + 1 AS n FROM rules").fetchone()["n"]
            conn.execute(
                "INSERT INTO rules(rule_id, country, settlement_currency, currency_decimals, "
                "effective_from, effective_to, published_at, tax_mode, default_tax_rate, "
                "category_tax_rates, settlement_delay_days, commission_tiers, annual_rebate_tiers, "
                "ext_config, created_seq) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rule["rule_id"], rule["country"], rule["settlement_currency"],
                 rule["currency_decimals"], rule["effective_from"], rule["effective_to"],
                 rule["published_at"], rule["tax_mode"], rule["default_tax_rate"],
                 dumps(rule["category_tax_rates"]), rule["settlement_delay_days"],
                 dumps(rule["commission_tiers"]), dumps(rule["annual_rebate_tiers"]),
                 dumps(rule["ext_config"]), int(seq)),
            )
        return 200, {"ok": True, "rule_id": rule["rule_id"]}

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        country = str(query.get("country") or "").strip().upper()
        at = query.get("at") or now_iso()
        as_of = query.get("as_of")
        if not country:
            raise ApiError(400, "INVALID_ARGUMENT", "country 必填")
        with self.db.transaction(immediate=False) as conn:
            rule = self.get_rule_at(conn, country, at, as_of=as_of)
            if rule is None:
                raise ApiError(404, "RULE_NOT_FOUND", f"{country} 在 {at} 无生效规则")
            return 200, {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": rule["currency_decimals"],
                "tax_mode": rule["tax_mode"],
            }

    def get_rule_at(self, conn, country: str, at: str, as_of: str | None = None) -> dict | None:
        sql = "SELECT * FROM rules WHERE country=? AND effective_from <= ?"
        params: list = [country, at]
        if as_of:
            sql += " AND published_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_from DESC, published_at DESC, created_seq DESC"
        rows = conn.execute(sql, params).fetchall()
        for row in rows:
            if row["effective_to"] is None or str(row["effective_to"]) > str(at):
                rule = dict(row)
                rule["category_tax_rates"] = loads(rule["category_tax_rates"], {}) or {}
                rule["commission_tiers"] = loads(rule["commission_tiers"], []) or []
                rule["annual_rebate_tiers"] = loads(rule["annual_rebate_tiers"], []) or []
                rule["ext_config"] = loads(rule["ext_config"], {}) or {}
                return rule
        return None

    def rule_snapshot_for_order(self, conn, country: str, at: str) -> dict:
        rule = self.get_rule_at(conn, country, at)
        if rule is None:
            raise ApiError(404, "RULE_NOT_FOUND", f"{country} 在 {at} 无生效规则")
        return rule
