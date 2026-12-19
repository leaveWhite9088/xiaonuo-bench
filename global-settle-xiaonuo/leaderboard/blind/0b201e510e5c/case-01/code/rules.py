# -*- coding: utf-8 -*-
"""国家清结算规则、商家/门店专属协议覆盖（优先级 STORE > MERCHANT > COUNTRY）与超额累进阶梯计算。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from decimal import Decimal

from utils import AppError, now_iso, parse_iso, quantize_dec, to_dec, to_iso


VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}
VALID_CONTRACT_TARGETS = {"MERCHANT", "STORE"}


def publish_rule(conn: sqlite3.Connection, payload: dict) -> dict:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
    decimals_raw = payload.get("currency_decimals", 2)
    try:
        currency_decimals = int(decimals_raw)
    except (TypeError, ValueError):
        raise AppError(400, "INVALID_DECIMALS", "currency_decimals must be integer")

    eff_from = to_iso(payload.get("effective_from")) or now_iso()
    eff_to = to_iso(payload.get("effective_to")) if payload.get("effective_to") else None
    pub_at = to_iso(payload.get("published_at") or payload.get("recorded_at")) or eff_from
    tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()

    raw_def_tax = payload.get("default_tax_rate")
    if raw_def_tax is None:
        raw_def_tax = payload.get("tax_rate", "0")
    def_tax_dec = to_dec(raw_def_tax, field="default_tax_rate")
    if def_tax_dec is None or def_tax_dec < Decimal("0"):
        raise AppError(400, "INVALID_TAX_RATE", "default_tax_rate must be >= 0")

    if not rule_id or not country or not settlement_currency or tax_mode not in VALID_TAX_MODES:
        raise AppError(400, "INVALID_RULE", "Missing required rule fields or invalid tax_mode")

    cat_rates_in = payload.get("category_tax_rates") or {}
    cat_rates: dict[str, str] = {}
    if isinstance(cat_rates_in, dict):
        for k, v in cat_rates_in.items():
            d = to_dec(v, field=f"category_tax_rates.{k}")
            if d is None or d < Decimal("0"):
                raise AppError(400, "INVALID_TAX_RATE", f"Invalid category tax rate for {k}")
            cat_rates[str(k).upper()] = str(d)

    delay_days = int(payload.get("settlement_delay_days", 0))
    comm_tiers = payload.get("commission_tiers") or []
    rebate_tiers = payload.get("annual_rebate_tiers") or []
    ext_cfg = payload.get("ext_config") if isinstance(payload.get("ext_config"), dict) else {}

    for t in comm_tiers:
        to_dec(t.get("min_gmv", "0"), field="min_gmv")
        if t.get("max_gmv") is not None:
            to_dec(t.get("max_gmv"), field="max_gmv")
        to_dec(t.get("platform_rate", "0"), field="platform_rate")
        to_dec(t.get("agent_rate", "0"), field="agent_rate")

    existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE rules SET
                country = ?, settlement_currency = ?, currency_decimals = ?,
                effective_from = ?, effective_to = ?, published_at = ?,
                tax_mode = ?, default_tax_rate = ?, category_tax_rates_json = ?,
                settlement_delay_days = ?, commission_tiers_json = ?,
                annual_rebate_tiers_json = ?, ext_config_json = ?
            WHERE rule_id = ?
            """,
            (
                country, settlement_currency, currency_decimals,
                eff_from, eff_to, pub_at,
                tax_mode, str(def_tax_dec), json.dumps(cat_rates, ensure_ascii=False),
                delay_days, json.dumps(comm_tiers, ensure_ascii=False),
                json.dumps(rebate_tiers, ensure_ascii=False), json.dumps(ext_cfg, ensure_ascii=False),
                rule_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO rules (
                rule_id, country, settlement_currency, currency_decimals,
                effective_from, effective_to, published_at,
                tax_mode, default_tax_rate, category_tax_rates_json,
                settlement_delay_days, commission_tiers_json,
                annual_rebate_tiers_json, ext_config_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule_id, country, settlement_currency, currency_decimals,
                eff_from, eff_to, pub_at,
                tax_mode, str(def_tax_dec), json.dumps(cat_rates, ensure_ascii=False),
                delay_days, json.dumps(comm_tiers, ensure_ascii=False),
                json.dumps(rebate_tiers, ensure_ascii=False), json.dumps(ext_cfg, ensure_ascii=False),
            ),
        )

    return {"ok": True, "rule_id": rule_id}


def override_contract(conn: sqlite3.Connection, payload: dict) -> dict:
    contract_id = str(payload.get("contract_id") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    target_type = str(payload.get("target_type") or "").strip().upper()
    comm_tiers = payload.get("commission_tiers") or []
    delay_raw = payload.get("settlement_delay_days")
    delay_days = int(delay_raw) if delay_raw is not None else None
    eff_from = to_iso(payload.get("effective_from")) or now_iso()
    eff_to = to_iso(payload.get("effective_to")) if payload.get("effective_to") else None
    rec_at = to_iso(payload.get("recorded_at")) or eff_from

    if not contract_id or not target_id or target_type not in VALID_CONTRACT_TARGETS:
        raise AppError(400, "INVALID_CONTRACT", "Invalid contract_id, target_id or target_type")

    for t in comm_tiers:
        to_dec(t.get("min_gmv", "0"), field="min_gmv")
        if t.get("max_gmv") is not None:
            to_dec(t.get("max_gmv"), field="max_gmv")
        to_dec(t.get("platform_rate", "0"), field="platform_rate")
        to_dec(t.get("agent_rate", "0"), field="agent_rate")

    existing = conn.execute("SELECT contract_id FROM contract_overrides WHERE contract_id = ?", (contract_id,)).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE contract_overrides SET
                target_id = ?, target_type = ?, commission_tiers_json = ?,
                settlement_delay_days = ?, effective_from = ?, effective_to = ?, recorded_at = ?
            WHERE contract_id = ?
            """,
            (
                target_id, target_type, json.dumps(comm_tiers, ensure_ascii=False),
                delay_days, eff_from, eff_to, rec_at, contract_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO contract_overrides (
                contract_id, target_id, target_type, commission_tiers_json,
                settlement_delay_days, effective_from, effective_to, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contract_id, target_id, target_type, json.dumps(comm_tiers, ensure_ascii=False),
                delay_days, eff_from, eff_to, rec_at,
            ),
        )

    return {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _row_to_rule_dict(r: sqlite3.Row) -> dict:
    return {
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
        "seq": r["seq"],
        "contract_id": None,
    }


def find_active_rule(conn: sqlite3.Connection, country: str, at: str, as_of: str | None = None) -> dict:
    cc = (country or "").strip().upper()
    if not cc or not at:
        raise AppError(400, "MISSING_PARAMS", "country and at are required")
    at_dt = parse_iso(at)
    if at_dt is None:
        raise AppError(400, "INVALID_TIMESTAMP", f"Invalid at timestamp: {at}")
    as_of_dt = parse_iso(as_of) if as_of else None

    rows = conn.execute("SELECT * FROM rules WHERE country = ? ORDER BY seq ASC", (cc,)).fetchall()
    matched: list[sqlite3.Row] = []
    for r in rows:
        if as_of_dt is not None:
            pub_dt = parse_iso(r["published_at"])
            if pub_dt and pub_dt > as_of_dt:
                continue
        eff_from_dt = parse_iso(r["effective_from"])
        if eff_from_dt and at_dt < eff_from_dt:
            continue
        if r["effective_to"]:
            eff_to_dt = parse_iso(r["effective_to"])
            if eff_to_dt and at_dt >= eff_to_dt:
                continue
        matched.append(r)

    if not matched:
        raise AppError(404, "RULE_NOT_FOUND", f"No active rule for country={cc} at={at}")

    best = max(
        matched,
        key=lambda r: (
            parse_iso(r["published_at"]) or datetime.min,
            parse_iso(r["effective_from"]) or datetime.min,
            r["seq"],
        ),
    )
    return _row_to_rule_dict(best)


def find_contract_override(
    conn: sqlite3.Connection,
    target_type: str,
    target_id: str,
    at: str,
    as_of: str | None = None,
) -> dict | None:
    if not target_id:
        return None
    at_dt = parse_iso(at)
    if at_dt is None:
        return None
    as_of_dt = parse_iso(as_of) if as_of else None
    rows = conn.execute(
        "SELECT * FROM contract_overrides WHERE target_type = ? AND target_id = ? ORDER BY seq ASC",
        (target_type, target_id),
    ).fetchall()
    matched: list[sqlite3.Row] = []
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        eff_from_dt = parse_iso(r["effective_from"])
        if eff_from_dt and at_dt < eff_from_dt:
            continue
        if r["effective_to"]:
            eff_to_dt = parse_iso(r["effective_to"])
            if eff_to_dt and at_dt >= eff_to_dt:
                continue
        matched.append(r)
    if not matched:
        return None
    best = max(
        matched,
        key=lambda r: (
            parse_iso(r["recorded_at"]) or datetime.min,
            parse_iso(r["effective_from"]) or datetime.min,
            r["seq"],
        ),
    )
    return {
        "contract_id": best["contract_id"],
        "target_id": best["target_id"],
        "target_type": best["target_type"],
        "commission_tiers": json.loads(best["commission_tiers_json"] or "[]"),
        "settlement_delay_days": best["settlement_delay_days"],
    }


def resolve_effective_rule(
    conn: sqlite3.Connection,
    country: str,
    store_id: str | None,
    merchant_id: str | None,
    at: str,
    as_of: str | None = None,
) -> dict:
    """按 门店协议 > 商家协议 > 国家通用规则 优先级合并出最终有效结算规则。"""
    base_rule = dict(find_active_rule(conn, country, at, as_of=as_of))
    override = None
    if store_id:
        override = find_contract_override(conn, "STORE", store_id, at, as_of=as_of)
    if override is None and merchant_id:
        override = find_contract_override(conn, "MERCHANT", merchant_id, at, as_of=as_of)

    if override is not None:
        base_rule["contract_id"] = override["contract_id"]
        if override["commission_tiers"]:
            base_rule["commission_tiers"] = override["commission_tiers"]
        if override["settlement_delay_days"] is not None:
            base_rule["settlement_delay_days"] = int(override["settlement_delay_days"])
    return base_rule


def compute_progressive_commission(
    tiers: list[dict],
    prev_cum_gmv: Decimal,
    order_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段计算单笔订单（或全月总额 prev_cum_gmv=0）的 (platform_comm, agent_comm)。"""
    if not tiers or order_gmv <= Decimal("0"):
        return Decimal("0"), Decimal("0")

    start = max(Decimal("0"), prev_cum_gmv)
    end = start + order_gmv
    sorted_tiers = sorted(tiers, key=lambda t: Decimal(str(t.get("min_gmv", "0"))))

    plat_raw = Decimal("0")
    agent_raw = Decimal("0")

    for t in sorted_tiers:
        min_g = Decimal(str(t.get("min_gmv", "0")))
        max_raw = t.get("max_gmv")
        max_g = Decimal(str(max_raw)) if max_raw is not None else None

        seg_low = max(start, min_g)
        seg_high = min(end, max_g) if max_g is not None else end
        if seg_high > seg_low:
            slice_gmv = seg_high - seg_low
            p_rate = Decimal(str(t.get("platform_rate", "0")))
            a_rate = Decimal(str(t.get("agent_rate", "0")))
            plat_raw += slice_gmv * p_rate
            agent_raw += slice_gmv * a_rate

    return quantize_dec(plat_raw, decimals), quantize_dec(agent_raw, decimals)


def get_active_rule_view(conn: sqlite3.Connection, query: dict[str, str]) -> dict:
    country = query.get("country") or ""
    at = query.get("at") or now_iso()
    as_of = query.get("as_of")
    rule = find_active_rule(conn, country, at, as_of=as_of)
    return {
        "ok": True,
        "rule_id": rule["rule_id"],
        "country": rule["country"],
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": rule["currency_decimals"],
        "tax_mode": rule["tax_mode"],
    }
