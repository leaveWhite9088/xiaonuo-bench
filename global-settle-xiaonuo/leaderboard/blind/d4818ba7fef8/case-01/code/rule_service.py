# -*- coding: utf-8 -*-
"""国家清结算规则发布与双时间线解析服务。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import DatabaseManager
from money import (
    DEFAULT_CURRENCY_DECIMALS,
    MAX_TS_US,
    ValidationError,
    ZERO,
    fmt_dec,
    json_dumps,
    parse_iso,
    to_dec,
    to_int,
)

VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}


def _decode_rule_row(row) -> dict[str, Any]:
    cat_raw = json.loads(row["category_tax_rates_json"])
    cat_rates = {str(k): to_dec(v, f"category_tax_rates.{k}") for k, v in cat_raw.items()}
    return {
        "rule_id": str(row["rule_id"]),
        "country": str(row["country"]),
        "settlement_currency": str(row["settlement_currency"]),
        "currency_decimals": int(row["currency_decimals"]),
        "effective_from": str(row["effective_from"]),
        "effective_to": row["effective_to"],
        "published_at": str(row["published_at"]),
        "tax_mode": str(row["tax_mode"]),
        "default_tax_rate": to_dec(row["default_tax_rate"], "default_tax_rate"),
        "category_tax_rates": cat_rates,
        "settlement_delay_days": int(row["settlement_delay_days"]),
        "commission_tiers": json.loads(row["commission_tiers_json"]),
        "annual_rebate_tiers": json.loads(row["annual_rebate_tiers_json"]),
        "ext_config": json.loads(row["ext_config_json"]),
    }


def resolve_active_rule(
    conn,
    country: str,
    at_us: int,
    as_of_us: int | None = None,
) -> dict[str, Any] | None:
    rec = MAX_TS_US if as_of_us is None else as_of_us
    row = conn.execute(
        """
        SELECT *
        FROM rules
        WHERE country = ?
          AND effective_from_us <= ?
          AND (effective_to_us IS NULL OR effective_to_us > ?)
          AND published_at_us <= ?
        ORDER BY published_at_us DESC, effective_from_us DESC, seq DESC
        LIMIT 1
        """,
        (country.upper(), at_us, at_us, rec),
    ).fetchone()
    return _decode_rule_row(row) if row is not None else None


def resolve_currency_decimals(conn, currency: str) -> int:
    ccy = (currency or "").upper()
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency=? ORDER BY seq DESC LIMIT 1",
        (ccy,),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    return DEFAULT_CURRENCY_DECIMALS.get(ccy, 2)


class RuleService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def publish_rule(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            rule_id = str(payload.get("rule_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
            if not rule_id or not country or not settlement_currency:
                raise ValidationError("rule_id, country, settlement_currency 不能为空")
            decimals = to_int(
                payload.get("currency_decimals", DEFAULT_CURRENCY_DECIMALS.get(settlement_currency, 2)),
                "currency_decimals",
                min_value=0,
            )
            eff_iso, eff_us = parse_iso(payload.get("effective_from"), "effective_from")
            eff_to_iso, eff_to_us = parse_iso(payload.get("effective_to"), "effective_to", allow_none=True)
            if eff_to_us is not None and eff_to_us <= eff_us:
                raise ValidationError("effective_to 必须晚于 effective_from")
            if payload.get("published_at") is None:
                pub_iso, pub_us = eff_iso, eff_us
            else:
                pub_iso, pub_us = parse_iso(payload.get("published_at"), "published_at")

            tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()
            if tax_mode not in VALID_TAX_MODES:
                raise ValidationError(f"非法 tax_mode: {tax_mode}")

            default_rate_raw = payload.get("default_tax_rate")
            if default_rate_raw is None:
                default_rate_raw = payload.get("tax_rate", "0")
            default_tax_rate = to_dec(default_rate_raw, "default_tax_rate")
            if default_tax_rate < ZERO:
                raise ValidationError("default_tax_rate 不能为负")

            raw_cat = payload.get("category_tax_rates") or {}
            if not isinstance(raw_cat, dict):
                raise ValidationError("category_tax_rates 必须为对象")
            cat_tax_rates: dict[str, str] = {}
            for k, v in raw_cat.items():
                d = to_dec(v, f"category_tax_rates.{k}")
                if d < ZERO:
                    raise ValidationError(f"品类 {k} 税率不能为负")
                cat_tax_rates[str(k)] = fmt_dec(d)

            delay_days = to_int(payload.get("settlement_delay_days", 0), "settlement_delay_days", min_value=0)
            comm_tiers = payload.get("commission_tiers") or []
            if not isinstance(comm_tiers, list):
                raise ValidationError("commission_tiers 必须为数组")
            norm_comm = []
            for t in comm_tiers:
                min_g = to_dec(t.get("min_gmv", "0"), "commission_tiers.min_gmv")
                max_g = to_dec(t.get("max_gmv"), "commission_tiers.max_gmv", allow_none=True)
                p_r = to_dec(t.get("platform_rate", "0"), "commission_tiers.platform_rate")
                a_r = to_dec(t.get("agent_rate", "0"), "commission_tiers.agent_rate")
                norm_comm.append(
                    {
                        "min_gmv": fmt_dec(min_g),
                        "max_gmv": None if max_g is None else fmt_dec(max_g),
                        "platform_rate": fmt_dec(p_r),
                        "agent_rate": fmt_dec(a_r),
                    }
                )

            rebate_tiers = payload.get("annual_rebate_tiers") or []
            if not isinstance(rebate_tiers, list):
                raise ValidationError("annual_rebate_tiers 必须为数组")

            ext_config = payload.get("ext_config") or {}
            if not isinstance(ext_config, dict):
                raise ValidationError("ext_config 必须为对象")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id=?", (rule_id,)).fetchone()
            if existing is not None:
                return 200, {"ok": True, "rule_id": existing["rule_id"]}
            conn.execute(
                """
                INSERT INTO rules(
                    rule_id, country, settlement_currency, currency_decimals,
                    effective_from, effective_from_us, effective_to, effective_to_us,
                    published_at, published_at_us, tax_mode, default_tax_rate,
                    category_tax_rates_json, settlement_delay_days,
                    commission_tiers_json, annual_rebate_tiers_json, ext_config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    country,
                    settlement_currency,
                    decimals,
                    eff_iso,
                    eff_us,
                    eff_to_iso,
                    eff_to_us,
                    pub_iso,
                    pub_us,
                    tax_mode,
                    fmt_dec(default_tax_rate),
                    json_dumps(cat_tax_rates),
                    delay_days,
                    json_dumps(norm_comm),
                    json_dumps(rebate_tiers),
                    json_dumps(ext_config),
                ),
            )
        return 200, {"ok": True, "rule_id": rule_id}

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        country = str(query.get("country") or "").strip().upper()
        if not country:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": "缺少 country 参数"}
        try:
            _, at_us = parse_iso(query.get("at"), "at")
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        conn = self.db.connect()
        try:
            rule = resolve_active_rule(conn, country, at_us, as_of_us)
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
        finally:
            conn.close()
