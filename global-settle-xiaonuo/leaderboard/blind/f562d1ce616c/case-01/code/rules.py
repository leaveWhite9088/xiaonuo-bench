# -*- coding: utf-8 -*-
"""国家清结算规则发布、双时间线匹配及阶梯费率查询模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from money import ZERO, fmt_amount, parse_decimal, parse_ts, quantize_amount, ts_le, ts_lt


def publish_rule(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
    currency_decimals = int(payload.get("currency_decimals", 2))
    effective_from = str(payload.get("effective_from") or "").strip()
    effective_to = payload.get("effective_to")
    if effective_to is not None:
        effective_to = str(effective_to).strip() or None
    published_at = str(payload.get("published_at") or effective_from).strip()
    tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()

    raw_default_tax = payload.get("default_tax_rate")
    if raw_default_tax is None:
        raw_default_tax = payload.get("tax_rate", "0")
    default_tax_rate = str(parse_decimal(raw_default_tax, "default_tax_rate"))

    category_tax_rates = payload.get("category_tax_rates") or {}
    settlement_delay_days = int(payload.get("settlement_delay_days", 0))
    commission_tiers = payload.get("commission_tiers") or []
    annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
    ext_config = payload.get("ext_config") or {}

    if not rule_id or not country or not settlement_currency or not effective_from or tax_mode not in {"INCLUSIVE", "EXCLUSIVE"}:
        return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}

    existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "rule_id": rule_id}

    conn.execute(
        """
        INSERT INTO rules (
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_to, published_at, tax_mode, default_tax_rate,
            category_tax_rates_json, settlement_delay_days, commission_tiers_json,
            annual_rebate_tiers_json, ext_config_json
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
            json.dumps(category_tax_rates, ensure_ascii=False),
            settlement_delay_days,
            json.dumps(commission_tiers, ensure_ascii=False),
            json.dumps(annual_rebate_tiers, ensure_ascii=False),
            json.dumps(ext_config, ensure_ascii=False),
        ),
    )
    return 200, {"ok": True, "rule_id": rule_id}


def resolve_rule(
    conn: sqlite3.Connection,
    country: str,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """按 (country, at, as_of) 双时间线匹配生效规则。"""
    rows = conn.execute(
        "SELECT * FROM rules WHERE country = ? ORDER BY id ASC",
        (country.upper(),),
    ).fetchall()

    best_key = None
    best_row = None
    for r in rows:
        if as_of is not None and not ts_le(r["published_at"], as_of):
            continue
        if not ts_le(r["effective_from"], at):
            continue
        if r["effective_to"] is not None and not ts_lt(at, r["effective_to"]):
            continue
        key = (parse_ts(r["effective_from"]), parse_ts(r["published_at"]), r["id"])
        if best_key is None or key > best_key:
            best_key = key
            best_row = r

    if best_row is None:
        return None

    return {
        "rule_id": best_row["rule_id"],
        "country": best_row["country"],
        "settlement_currency": best_row["settlement_currency"],
        "currency_decimals": int(best_row["currency_decimals"]),
        "effective_from": best_row["effective_from"],
        "effective_to": best_row["effective_to"],
        "published_at": best_row["published_at"],
        "tax_mode": best_row["tax_mode"],
        "default_tax_rate": parse_decimal(best_row["default_tax_rate"], "default_tax_rate"),
        "category_tax_rates": {
            str(k).upper(): parse_decimal(v, f"category_tax_rates[{k}]")
            for k, v in json.loads(best_row["category_tax_rates_json"] or "{}").items()
        },
        "settlement_delay_days": int(best_row["settlement_delay_days"]),
        "commission_tiers": json.loads(best_row["commission_tiers_json"] or "[]"),
        "annual_rebate_tiers": json.loads(best_row["annual_rebate_tiers_json"] or "[]"),
        "ext_config": json.loads(best_row["ext_config_json"] or "{}"),
    }


def get_active_rule(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = (query.get("country") or "").strip().upper()
    at = (query.get("at") or "").strip()
    as_of = query.get("as_of")
    if not country or not at:
        return 400, {"ok": False, "error": "MISSING_COUNTRY_OR_AT"}

    rule = resolve_rule(conn, country=country, at=at, as_of=as_of)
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


def match_commission_rates(rule: dict[str, Any], prior_monthly_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """根据商家当月累计不含税 GMV 匹配 [min_gmv, max_gmv) 佣金档位，返回 (platform_rate, agent_rate)。"""
    tiers = rule.get("commission_tiers") or []
    for tier in tiers:
        min_gmv = parse_decimal(tier.get("min_gmv", "0"), "min_gmv")
        max_raw = tier.get("max_gmv")
        max_gmv = parse_decimal(max_raw, "max_gmv") if max_raw is not None else None
        if prior_monthly_gmv >= min_gmv and (max_gmv is None or prior_monthly_gmv < max_gmv):
            p_rate = parse_decimal(tier.get("platform_rate", "0"), "platform_rate")
            a_rate = parse_decimal(tier.get("agent_rate", "0"), "agent_rate")
            return p_rate, a_rate
    return ZERO, ZERO


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    """根据币种查询规则中的小数位数，缺省 JPY=0，其余=2。"""
    ccy = (currency or "").strip().upper()
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
        (ccy,),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    if ccy == "JPY":
        return 0
    return 2


def override_contract(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#16 商家/门店专属协议覆盖。"""
    contract_id = str(payload.get("contract_id") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    target_type = str(payload.get("target_type") or "").strip().upper()
    commission_tiers = payload.get("commission_tiers") or []
    delay_raw = payload.get("settlement_delay_days")
    settlement_delay_days = int(delay_raw) if delay_raw is not None else None
    effective_from = str(payload.get("effective_from") or "").strip()
    effective_to = payload.get("effective_to")
    if effective_to is not None:
        effective_to = str(effective_to).strip() or None
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not contract_id or not target_id or target_type not in {"MERCHANT", "STORE"} or not effective_from:
        return 400, {"ok": False, "error": "INVALID_CONTRACT_PAYLOAD"}

    existing = conn.execute(
        "SELECT contract_id, target_id FROM contract_overrides WHERE contract_id = ?",
        (contract_id,),
    ).fetchone()
    if existing:
        return 200, {"ok": True, "contract_id": existing["contract_id"], "target_id": existing["target_id"]}

    conn.execute(
        """
        INSERT INTO contract_overrides (
            contract_id, target_id, target_type, commission_tiers_json,
            settlement_delay_days, effective_from, effective_to, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            contract_id,
            target_id,
            target_type,
            json.dumps(commission_tiers, ensure_ascii=False),
            settlement_delay_days,
            effective_from,
            effective_to,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _find_active_contract(
    conn: sqlite3.Connection,
    target_type: str,
    target_id: str | None,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    if not target_id:
        return None
    rows = conn.execute(
        "SELECT * FROM contract_overrides WHERE target_type = ? AND target_id = ?",
        (target_type, target_id),
    ).fetchall()
    best_key = None
    best_row = None
    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        if not ts_le(r["effective_from"], at):
            continue
        if r["effective_to"] is not None and not ts_lt(at, r["effective_to"]):
            continue
        key = (parse_ts(r["effective_from"]), parse_ts(r["recorded_at"]))
        if best_key is None or key > best_key:
            best_key = key
            best_row = r
    if best_row is None:
        return None
    return {
        "contract_id": best_row["contract_id"],
        "commission_tiers": json.loads(best_row["commission_tiers_json"] or "[]"),
        "settlement_delay_days": best_row["settlement_delay_days"],
    }


def resolve_effective_terms(
    conn: sqlite3.Connection,
    rule: dict[str, Any],
    store_id: str,
    merchant_id: str | None,
    at: str,
    as_of: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """按 门店协议 > 商家协议 > 国家规则 解析佣金阶梯与担保天数。"""
    tiers = rule.get("commission_tiers") or []
    delay = int(rule.get("settlement_delay_days", 0))

    merch_ctr = _find_active_contract(conn, "MERCHANT", merchant_id, at=at, as_of=as_of)
    if merch_ctr is not None:
        if merch_ctr["commission_tiers"]:
            tiers = merch_ctr["commission_tiers"]
        if merch_ctr["settlement_delay_days"] is not None:
            delay = int(merch_ctr["settlement_delay_days"])

    store_ctr = _find_active_contract(conn, "STORE", store_id, at=at, as_of=as_of)
    if store_ctr is not None:
        if store_ctr["commission_tiers"]:
            tiers = store_ctr["commission_tiers"]
        if store_ctr["settlement_delay_days"] is not None:
            delay = int(store_ctr["settlement_delay_days"])

    return tiers, delay


def calc_progressive_commission(
    tiers: list[dict[str, Any]],
    prior_gmv: Decimal,
    order_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段计算 [prior_gmv, prior_gmv + order_gmv) 区间应缴的 (platform_comm, agent_comm)。"""
    if order_gmv <= ZERO or not tiers:
        return quantize_amount(ZERO, decimals), quantize_amount(ZERO, decimals)

    start = max(ZERO, prior_gmv)
    end = start + order_gmv
    p_total = ZERO
    a_total = ZERO

    sorted_tiers = sorted(tiers, key=lambda t: parse_decimal(t.get("min_gmv", "0"), "min_gmv"))
    for tier in sorted_tiers:
        b_min = parse_decimal(tier.get("min_gmv", "0"), "min_gmv")
        b_max_raw = tier.get("max_gmv")
        b_max = parse_decimal(b_max_raw, "max_gmv") if b_max_raw is not None else None
        lo = max(start, b_min)
        hi = min(end, b_max) if b_max is not None else end
        if hi > lo:
            slice_amt = hi - lo
            p_rate = parse_decimal(tier.get("platform_rate", "0"), "platform_rate")
            a_rate = parse_decimal(tier.get("agent_rate", "0"), "agent_rate")
            p_total += slice_amt * p_rate
            a_total += slice_amt * a_rate

    return quantize_amount(p_total, decimals), quantize_amount(a_total, decimals)


def calc_total_progressive_commission(
    tiers: list[dict[str, Any]],
    total_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """计算全月总有效 GMV [0, total_gmv) 对应的超额累进总佣金。"""
    return calc_progressive_commission(tiers, ZERO, max(ZERO, total_gmv), decimals)
