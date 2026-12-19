# -*- coding: utf-8 -*-
"""国家清结算规则发布、专属协议覆盖与超额累进阶梯计费模块。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from decimal_utils import ZERO, ValidationError, iso_key, parse_decimal, quantize_money

VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}
VALID_CONTRACT_TARGETS = {"MERCHANT", "STORE"}


def _decode_rule_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "rule_id": row["rule_id"],
        "contract_id": None,
        "country": row["country"],
        "settlement_currency": row["settlement_currency"],
        "currency_decimals": int(row["currency_decimals"]),
        "effective_from": row["effective_from"],
        "effective_to": row["effective_to"],
        "published_at": row["published_at"],
        "tax_mode": row["tax_mode"],
        "default_tax_rate": Decimal(row["default_tax_rate"]),
        "category_tax_rates": {k.upper(): Decimal(str(v)) for k, v in json.loads(row["category_tax_rates_json"] or "{}").items()},
        "settlement_delay_days": int(row["settlement_delay_days"]),
        "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
        "annual_rebate_tiers": json.loads(row["annual_rebate_tiers_json"] or "[]"),
        "ext_config": json.loads(row["ext_config_json"] or "{}"),
    }


def find_active_rule(
    conn: sqlite3.Connection,
    country: str,
    at_key: str,
    *,
    as_of_key: str | None = None,
) -> dict[str, Any] | None:
    clauses = [
        "country = ?",
        "effective_from_key <= ?",
        "(effective_to_key IS NULL OR effective_to_key > ?)",
    ]
    params: list[Any] = [country.upper(), at_key, at_key]
    if as_of_key is not None:
        clauses.append("published_at_key <= ?")
        params.append(as_of_key)
    row = conn.execute(
        f"""
        SELECT *
        FROM rules
        WHERE {' AND '.join(clauses)}
        ORDER BY published_at_key DESC, effective_from_key DESC, rowid DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    return _decode_rule_row(row) if row else None


def find_contract_override(
    conn: sqlite3.Connection,
    target_type: str,
    target_id: str,
    at_key: str,
    *,
    as_of_key: str | None = None,
) -> sqlite3.Row | None:
    clauses = [
        "target_type = ?",
        "target_id = ?",
        "effective_from_key <= ?",
        "(effective_to_key IS NULL OR effective_to_key > ?)",
    ]
    params: list[Any] = [target_type.upper(), target_id, at_key, at_key]
    if as_of_key is not None:
        clauses.append("recorded_at_key <= ?")
        params.append(as_of_key)
    return conn.execute(
        f"""
        SELECT *
        FROM contract_overrides
        WHERE {' AND '.join(clauses)}
        ORDER BY recorded_at_key DESC, effective_from_key DESC, rowid DESC
        LIMIT 1
        """,
        params,
    ).fetchone()


def resolve_effective_rule(
    conn: sqlite3.Connection,
    country: str,
    merchant_id: str | None,
    store_id: str | None,
    at_key: str,
    *,
    as_of_key: str | None = None,
) -> dict[str, Any] | None:
    """按优先级解析生效规则：门店专属协议 > 商家专属协议 > 国家通用规则。"""
    base = find_active_rule(conn, country, at_key, as_of_key=as_of_key)
    if not base:
        return None
    override = None
    if store_id:
        override = find_contract_override(conn, "STORE", store_id, at_key, as_of_key=as_of_key)
    if override is None and merchant_id:
        override = find_contract_override(conn, "MERCHANT", merchant_id, at_key, as_of_key=as_of_key)
    if override is not None:
        base = dict(base)
        base["contract_id"] = override["contract_id"]
        tiers_raw = override["commission_tiers_json"]
        if tiers_raw:
            tiers = json.loads(tiers_raw)
            if tiers:
                base["commission_tiers"] = tiers
        if override["settlement_delay_days"] is not None:
            base["settlement_delay_days"] = int(override["settlement_delay_days"])
    return base


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY rowid DESC LIMIT 1",
        (currency.upper(),),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    if currency.upper() in {"JPY", "KRW", "VND", "IDR"}:
        return 0
    return 2


def _parse_sorted_tiers(tiers: list[dict[str, Any]]) -> list[tuple[Decimal, Decimal | None, Decimal, Decimal]]:
    parsed: list[tuple[Decimal, Decimal | None, Decimal, Decimal]] = []
    for t in tiers or []:
        lo = Decimal(str(t.get("min_gmv", "0")))
        hi_raw = t.get("max_gmv")
        hi = Decimal(str(hi_raw)) if hi_raw not in (None, "") else None
        p_rate = Decimal(str(t.get("platform_rate", "0")))
        a_rate = Decimal(str(t.get("agent_rate", "0")))
        parsed.append((lo, hi, p_rate, a_rate))
    parsed.sort(key=lambda x: x[0])
    return parsed


def compute_progressive_commission(
    tiers: list[dict[str, Any]],
    start_gmv: Decimal,
    delta_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段计费：对区间 [start_gmv, start_gmv + delta_gmv) 按档位切片累计。"""
    if delta_gmv <= ZERO or not tiers:
        z = quantize_money(ZERO, decimals)
        return z, z
    start = max(ZERO, start_gmv)
    end = start + delta_gmv
    parsed = _parse_sorted_tiers(tiers)

    raw_p = ZERO
    raw_a = ZERO
    covered_end = start
    for lo, hi, p_rate, a_rate in parsed:
        seg_start = max(start, lo)
        seg_end = min(end, hi) if hi is not None else end
        if seg_end > seg_start:
            amt = seg_end - seg_start
            raw_p += amt * p_rate
            raw_a += amt * a_rate
            if seg_end > covered_end:
                covered_end = seg_end
    # 若存在超出最高封顶的尾段，沿用最高档费率
    if covered_end < end and parsed:
        last_p, last_a = parsed[-1][2], parsed[-1][3]
        tail = end - covered_end
        raw_p += tail * last_p
        raw_a += tail * last_a
    # 若 start 低于最低档起点，沿用首档费率
    if parsed and start < parsed[0][0]:
        head = min(end, parsed[0][0]) - start
        if head > ZERO:
            raw_p += head * parsed[0][2]
            raw_a += head * parsed[0][3]

    return quantize_money(raw_p, decimals), quantize_money(raw_a, decimals)


def match_commission_tier(rule: dict[str, Any], monthly_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """兼容单点费率查询（供取消订单等无累计增量的场景使用）。"""
    parsed = _parse_sorted_tiers(rule.get("commission_tiers") or [])
    if not parsed:
        return ZERO, ZERO
    for lo, hi, p_rate, a_rate in parsed:
        if monthly_gmv >= lo and (hi is None or monthly_gmv < hi):
            return p_rate, a_rate
    if monthly_gmv < parsed[0][0]:
        return parsed[0][2], parsed[0][3]
    return parsed[-1][2], parsed[-1][3]


def _normalize_tiers(raw_tiers: Any) -> list[dict[str, Any]]:
    norm: list[dict[str, Any]] = []
    for t in raw_tiers or []:
        lo = parse_decimal(t.get("min_gmv", "0"), "min_gmv", allow_negative=False)
        hi_raw = t.get("max_gmv")
        hi = parse_decimal(hi_raw, "max_gmv", allow_none=True, allow_negative=False)
        pr = parse_decimal(t.get("platform_rate", "0"), "platform_rate", allow_negative=False)
        ar = parse_decimal(t.get("agent_rate", "0"), "agent_rate", allow_negative=False)
        norm.append(
            {
                "min_gmv": format(lo, "f"),
                "max_gmv": format(hi, "f") if hi is not None else None,
                "platform_rate": format(pr, "f"),
                "agent_rate": format(ar, "f"),
            }
        )
    return norm


def publish_rule(db_manager, payload: dict) -> tuple[int, dict]:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
    tax_mode = str(payload.get("tax_mode") or "EXCLUSIVE").strip().upper()
    effective_from = payload.get("effective_from")
    effective_to = payload.get("effective_to")
    published_at = payload.get("published_at") or effective_from

    if not rule_id or not country or not settlement_currency:
        return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}
    if tax_mode not in VALID_TAX_MODES:
        return 400, {"ok": False, "error": f"INVALID_TAX_MODE: {tax_mode}"}

    try:
        currency_decimals = int(payload.get("currency_decimals", 2))
        if currency_decimals < 0 or currency_decimals > 6:
            return 400, {"ok": False, "error": "INVALID_CURRENCY_DECIMALS"}
        delay_days = int(payload.get("settlement_delay_days", 0))
        if delay_days < 0:
            return 400, {"ok": False, "error": "INVALID_SETTLEMENT_DELAY_DAYS"}

        default_tax_raw = payload.get("default_tax_rate")
        if default_tax_raw is None:
            default_tax_raw = payload.get("tax_rate", "0")
        default_tax_rate = parse_decimal(default_tax_raw, "default_tax_rate", allow_negative=False)

        raw_cat_rates = payload.get("category_tax_rates") or {}
        cat_rates: dict[str, str] = {}
        for k, v in raw_cat_rates.items():
            rate = parse_decimal(v, f"category_tax_rates.{k}", allow_negative=False)
            cat_rates[str(k).strip().upper()] = format(rate, "f")

        norm_tiers = _normalize_tiers(payload.get("commission_tiers") or [])
        rebate_tiers = payload.get("annual_rebate_tiers") or []
        ext_config = payload.get("ext_config") or {}
        eff_from_key = iso_key(effective_from, "effective_from")
        eff_to_key = iso_key(effective_to, "effective_to") if effective_to not in (None, "") else None
        pub_key = iso_key(published_at, "published_at")
    except (ValidationError, ValueError, TypeError) as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
        if existing:
            return 200, {"ok": True, "duplicate": True, "rule_id": rule_id}
        conn.execute(
            """
            INSERT INTO rules(
                rule_id, country, settlement_currency, currency_decimals,
                effective_from, effective_from_key, effective_to, effective_to_key,
                published_at, published_at_key, tax_mode, default_tax_rate,
                category_tax_rates_json, settlement_delay_days,
                commission_tiers_json, annual_rebate_tiers_json, ext_config_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule_id,
                country,
                settlement_currency,
                currency_decimals,
                str(effective_from),
                eff_from_key,
                str(effective_to) if effective_to not in (None, "") else None,
                eff_to_key,
                str(published_at),
                pub_key,
                tax_mode,
                format(default_tax_rate, "f"),
                json.dumps(cat_rates, ensure_ascii=False),
                delay_days,
                json.dumps(norm_tiers, ensure_ascii=False),
                json.dumps(rebate_tiers, ensure_ascii=False),
                json.dumps(ext_config, ensure_ascii=False),
            ),
        )
    return 200, {"ok": True, "rule_id": rule_id}


def override_contract(db_manager, payload: dict) -> tuple[int, dict]:
    contract_id = str(payload.get("contract_id") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    target_type = str(payload.get("target_type") or "").strip().upper()
    effective_from = payload.get("effective_from")
    effective_to = payload.get("effective_to")
    recorded_at = payload.get("recorded_at") or effective_from

    if not contract_id or not target_id:
        return 400, {"ok": False, "error": "INVALID_CONTRACT_PAYLOAD"}
    if target_type not in VALID_CONTRACT_TARGETS:
        return 400, {"ok": False, "error": f"INVALID_TARGET_TYPE: {target_type}"}

    try:
        tiers_raw = payload.get("commission_tiers")
        norm_tiers = _normalize_tiers(tiers_raw) if tiers_raw is not None else None
        delay_raw = payload.get("settlement_delay_days")
        delay_days = int(delay_raw) if delay_raw is not None else None
        if delay_days is not None and delay_days < 0:
            return 400, {"ok": False, "error": "INVALID_SETTLEMENT_DELAY_DAYS"}
        eff_from_key = iso_key(effective_from, "effective_from")
        eff_to_key = iso_key(effective_to, "effective_to") if effective_to not in (None, "") else None
        rec_key = iso_key(recorded_at, "recorded_at")
    except (ValidationError, ValueError, TypeError) as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT contract_id, target_id FROM contract_overrides WHERE contract_id = ?",
            (contract_id,),
        ).fetchone()
        if existing:
            return 200, {"ok": True, "duplicate": True, "contract_id": contract_id, "target_id": existing["target_id"]}
        conn.execute(
            """
            INSERT INTO contract_overrides(
                contract_id, target_id, target_type, commission_tiers_json, settlement_delay_days,
                effective_from, effective_from_key, effective_to, effective_to_key,
                recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contract_id,
                target_id,
                target_type,
                json.dumps(norm_tiers, ensure_ascii=False) if norm_tiers is not None else None,
                delay_days,
                str(effective_from),
                eff_from_key,
                str(effective_to) if effective_to not in (None, "") else None,
                eff_to_key,
                str(recorded_at),
                rec_key,
            ),
        )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def get_active_rule(db_manager, query: dict[str, str]) -> tuple[int, dict]:
    country = str(query.get("country") or "").strip().upper()
    at_raw = query.get("at")
    as_of_raw = query.get("as_of")
    if not country or not at_raw:
        return 400, {"ok": False, "error": "MISSING_COUNTRY_OR_AT"}
    try:
        at_key = iso_key(at_raw, "at")
        as_of_key = iso_key(as_of_raw, "as_of") if as_of_raw else None
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        rule = find_active_rule(conn, country, at_key, as_of_key=as_of_key)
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
