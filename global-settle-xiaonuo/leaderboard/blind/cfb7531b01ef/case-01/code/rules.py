# -*- coding: utf-8 -*-
"""国家清结算规则发布、商家/门店专属协议覆盖与双时间线规则解析模块。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from money import ZERO, default_decimals_for_currency, norm_ts, to_decimal

VALID_TAX_MODES = frozenset({"INCLUSIVE", "EXCLUSIVE"})
VALID_CONTRACT_TARGETS = frozenset({"MERCHANT", "STORE"})


def _normalize_tiers(commission_tiers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    norm_tiers: list[dict[str, Any]] = []
    for idx, t in enumerate(commission_tiers):
        min_gmv = to_decimal(t.get("min_gmv", "0"), field_name=f"commission_tiers[{idx}].min_gmv")
        max_gmv = to_decimal(t.get("max_gmv"), field_name=f"commission_tiers[{idx}].max_gmv", allow_none=True)
        p_rate = to_decimal(t.get("platform_rate", "0"), field_name=f"commission_tiers[{idx}].platform_rate")
        a_rate = to_decimal(t.get("agent_rate", "0"), field_name=f"commission_tiers[{idx}].agent_rate")
        assert min_gmv is not None and p_rate is not None and a_rate is not None
        norm_tiers.append({
            "min_gmv": str(min_gmv),
            "max_gmv": str(max_gmv) if max_gmv is not None else None,
            "platform_rate": str(p_rate),
            "agent_rate": str(a_rate),
        })
    return norm_tiers


def publish_rule(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rule_id = (payload.get("rule_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    settlement_currency = (payload.get("settlement_currency") or "").strip().upper()
    tax_mode = (payload.get("tax_mode") or "").strip().upper()
    if not rule_id or not country or not settlement_currency or tax_mode not in VALID_TAX_MODES:
        return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}

    try:
        currency_decimals = int(payload.get("currency_decimals", default_decimals_for_currency(settlement_currency)))
        if currency_decimals < 0 or currency_decimals > 6:
            raise ValueError("currency_decimals out of range")
        settlement_delay_days = int(payload.get("settlement_delay_days", 0))
        if settlement_delay_days < 0:
            raise ValueError("settlement_delay_days cannot be negative")

        effective_from = norm_ts(payload.get("effective_from"))
        effective_to = norm_ts(payload.get("effective_to")) if payload.get("effective_to") else None
        published_at = norm_ts(payload.get("published_at") or payload.get("effective_from"))

        raw_default_tax = payload.get("default_tax_rate")
        if raw_default_tax is None:
            raw_default_tax = payload.get("tax_rate", "0")
        default_tax_rate = to_decimal(raw_default_tax, field_name="default_tax_rate")
        assert default_tax_rate is not None and default_tax_rate >= ZERO

        raw_cat_rates = payload.get("category_tax_rates") or {}
        if not isinstance(raw_cat_rates, dict):
            raise ValueError("category_tax_rates must be an object")
        cat_rates: dict[str, str] = {}
        for k, v in raw_cat_rates.items():
            rate = to_decimal(v, field_name=f"category_tax_rates.{k}")
            assert rate is not None and rate >= ZERO
            cat_rates[str(k)] = str(rate)

        commission_tiers = payload.get("commission_tiers") or []
        if not isinstance(commission_tiers, list):
            raise ValueError("commission_tiers must be a list")
        norm_tiers = _normalize_tiers(commission_tiers)

        annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
        if not isinstance(annual_rebate_tiers, list):
            raise ValueError("annual_rebate_tiers must be a list")

        ext_config = payload.get("ext_config") or {}
        if not isinstance(ext_config, dict):
            raise ValueError("ext_config must be an object")
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_RULE_VALUES", "detail": str(exc)}

    conn.execute(
        """
        INSERT INTO rules(
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_to, published_at, tax_mode,
            default_tax_rate, category_tax_rates_json, settlement_delay_days,
            commission_tiers_json, annual_rebate_tiers_json, ext_config_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(rule_id) DO UPDATE SET
            country=excluded.country,
            settlement_currency=excluded.settlement_currency,
            currency_decimals=excluded.currency_decimals,
            effective_from=excluded.effective_from,
            effective_to=excluded.effective_to,
            published_at=excluded.published_at,
            tax_mode=excluded.tax_mode,
            default_tax_rate=excluded.default_tax_rate,
            category_tax_rates_json=excluded.category_tax_rates_json,
            settlement_delay_days=excluded.settlement_delay_days,
            commission_tiers_json=excluded.commission_tiers_json,
            annual_rebate_tiers_json=excluded.annual_rebate_tiers_json,
            ext_config_json=excluded.ext_config_json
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
            json.dumps(cat_rates, ensure_ascii=False),
            settlement_delay_days,
            json.dumps(norm_tiers, ensure_ascii=False),
            json.dumps(annual_rebate_tiers, ensure_ascii=False),
            json.dumps(ext_config, ensure_ascii=False),
        ),
    )
    return 200, {"ok": True, "rule_id": rule_id}


def override_contract(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    contract_id = (payload.get("contract_id") or "").strip()
    target_id = (payload.get("target_id") or "").strip()
    target_type = (payload.get("target_type") or "").strip().upper()
    if not contract_id or not target_id or target_type not in VALID_CONTRACT_TARGETS:
        return 400, {"ok": False, "error": "INVALID_CONTRACT_PAYLOAD"}

    try:
        raw_tiers = payload.get("commission_tiers") or []
        if not isinstance(raw_tiers, list):
            raise ValueError("commission_tiers must be a list")
        norm_tiers = _normalize_tiers(raw_tiers)

        delay_raw = payload.get("settlement_delay_days")
        delay = int(delay_raw) if delay_raw is not None else None
        if delay is not None and delay < 0:
            raise ValueError("settlement_delay_days cannot be negative")

        effective_from = norm_ts(payload.get("effective_from"))
        effective_to = norm_ts(payload.get("effective_to")) if payload.get("effective_to") else None
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("effective_from"))
        assert effective_from is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_CONTRACT_VALUES", "detail": str(exc)}

    conn.execute(
        """
        INSERT INTO contract_overrides(
            contract_id, target_id, target_type, commission_tiers_json,
            settlement_delay_days, effective_from, effective_to, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(contract_id) DO UPDATE SET
            target_id=excluded.target_id,
            target_type=excluded.target_type,
            commission_tiers_json=excluded.commission_tiers_json,
            settlement_delay_days=excluded.settlement_delay_days,
            effective_from=excluded.effective_from,
            effective_to=excluded.effective_to,
            recorded_at=excluded.recorded_at
        """,
        (
            contract_id,
            target_id,
            target_type,
            json.dumps(norm_tiers, ensure_ascii=False),
            delay,
            effective_from,
            effective_to,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _row_to_rule(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "rule_id": row["rule_id"],
        "country": row["country"],
        "settlement_currency": row["settlement_currency"],
        "currency_decimals": int(row["currency_decimals"]),
        "effective_from": row["effective_from"],
        "effective_to": row["effective_to"],
        "published_at": row["published_at"],
        "tax_mode": row["tax_mode"],
        "default_tax_rate": row["default_tax_rate"],
        "category_tax_rates": json.loads(row["category_tax_rates_json"] or "{}"),
        "settlement_delay_days": int(row["settlement_delay_days"]),
        "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
        "annual_rebate_tiers": json.loads(row["annual_rebate_tiers_json"] or "[]"),
        "ext_config": json.loads(row["ext_config_json"] or "{}"),
    }


def find_active_rule(
    conn: sqlite3.Connection,
    country: str,
    *,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """按双时间线 (at 业务生效时间, as_of 发布知晓时间) 检索命中的国家规则。"""
    cc = country.strip().upper()
    if as_of is not None:
        row = conn.execute(
            """
            SELECT * FROM rules
            WHERE country = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
              AND published_at <= ?
            ORDER BY effective_from DESC, published_at DESC, id DESC
            LIMIT 1
            """,
            (cc, at, at, as_of),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM rules
            WHERE country = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
            ORDER BY effective_from DESC, published_at DESC, id DESC
            LIMIT 1
            """,
            (cc, at, at),
        ).fetchone()
    return _row_to_rule(row) if row is not None else None


def find_active_contract(
    conn: sqlite3.Connection,
    target_type: str,
    target_id: str | None,
    *,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    if not target_id:
        return None
    if as_of is not None:
        row = conn.execute(
            """
            SELECT * FROM contract_overrides
            WHERE target_type = ? AND target_id = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
              AND recorded_at <= ?
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (target_type, target_id, at, at, as_of),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM contract_overrides
            WHERE target_type = ? AND target_id = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (target_type, target_id, at, at),
        ).fetchone()
    if row is None:
        return None
    return {
        "contract_id": row["contract_id"],
        "target_id": row["target_id"],
        "target_type": row["target_type"],
        "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
        "settlement_delay_days": row["settlement_delay_days"],
    }


def resolve_effective_rule(
    conn: sqlite3.Connection,
    country: str,
    *,
    merchant_id: str | None = None,
    store_id: str | None = None,
    at: str,
    as_of: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """按优先级（门店协议 > 商家协议 > 国家通用规则）合并生成有效清结算规则。"""
    base = find_active_rule(conn, country, at=at, as_of=as_of)
    if base is None:
        return None, None
    merged = dict(base)
    contract = find_active_contract(conn, "STORE", store_id, at=at, as_of=as_of)
    if contract is None:
        contract = find_active_contract(conn, "MERCHANT", merchant_id, at=at, as_of=as_of)
    if contract is None:
        return merged, None
    if contract["commission_tiers"]:
        merged["commission_tiers"] = contract["commission_tiers"]
    if contract["settlement_delay_days"] is not None:
        merged["settlement_delay_days"] = int(contract["settlement_delay_days"])
    return merged, contract["contract_id"]


def get_rule_by_id(conn: sqlite3.Connection, rule_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    return _row_to_rule(row) if row is not None else None


def get_active_rule_http(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = (query.get("country") or "").strip().upper()
    at_raw = query.get("at")
    as_of_raw = query.get("as_of")
    if not country or not at_raw:
        return 400, {"ok": False, "error": "MISSING_COUNTRY_OR_AT"}
    try:
        at = norm_ts(at_raw)
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    assert at is not None
    rule = find_active_rule(conn, country, at=at, as_of=as_of)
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


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
        (currency.upper(),),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    return default_decimals_for_currency(currency)
