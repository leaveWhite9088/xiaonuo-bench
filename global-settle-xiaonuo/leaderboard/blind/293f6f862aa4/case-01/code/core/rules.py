# -*- coding: utf-8 -*-
"""多国分类税率与阶梯清结算规则发布及双时间线命中服务。"""
from __future__ import annotations

import json
from typing import Any

from core.utils import BizError, ISO_DEFAULT_DECIMALS, parse_iso_ts, to_dec
from db import TrackedConnection

VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}


def publish_rule(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
    raw_decimals = payload.get("currency_decimals")
    effective_from = str(payload.get("effective_from") or "").strip()
    raw_eff_to = payload.get("effective_to")
    effective_to = str(raw_eff_to).strip() if raw_eff_to is not None and str(raw_eff_to).strip() else None
    published_at = str(payload.get("published_at") or payload.get("recorded_at") or effective_from).strip()
    tax_mode = str(payload.get("tax_mode") or "").strip().upper()

    # 兼容简写：仅传 tax_rate 未传 default_tax_rate 时等价使用 tax_rate
    raw_default_tax = payload.get("default_tax_rate")
    if raw_default_tax is None:
        raw_default_tax = payload.get("tax_rate")

    if not rule_id or not country or not settlement_currency:
        raise BizError(400, "INVALID_RULE", "rule_id, country, settlement_currency 不能为空")
    if not isinstance(raw_decimals, int) or isinstance(raw_decimals, bool) or raw_decimals < 0 or raw_decimals > 6:
        raise BizError(400, "INVALID_DECIMALS", f"非法 currency_decimals: {raw_decimals}")
    if tax_mode not in VALID_TAX_MODES:
        raise BizError(400, "INVALID_TAX_MODE", f"非法 tax_mode: {tax_mode}")

    default_tax_rate = str(to_dec(raw_default_tax, "default_tax_rate", allow_neg=False, allow_zero=True))
    eff_from_ts = parse_iso_ts(effective_from, "effective_from")
    eff_to_ts = parse_iso_ts(effective_to, "effective_to") if effective_to else None
    if eff_to_ts is not None and eff_to_ts <= eff_from_ts:
        raise BizError(400, "INVALID_EFFECTIVE_RANGE", "effective_to 必须晚于 effective_from")
    pub_ts = parse_iso_ts(published_at, "published_at")

    cat_rates_raw = payload.get("category_tax_rates") or {}
    if not isinstance(cat_rates_raw, dict):
        raise BizError(400, "INVALID_CATEGORY_TAX", "category_tax_rates 必须为对象")
    cat_rates: dict[str, str] = {}
    for k, v in cat_rates_raw.items():
        cat_rates[str(k).strip().upper()] = str(to_dec(v, f"category_tax_rates.{k}", allow_neg=False, allow_zero=True))

    delay_days = payload.get("settlement_delay_days", 0)
    if not isinstance(delay_days, int) or isinstance(delay_days, bool) or delay_days < 0:
        raise BizError(400, "INVALID_DELAY_DAYS", f"非法 settlement_delay_days: {delay_days}")

    tiers_raw = payload.get("commission_tiers") or []
    if not isinstance(tiers_raw, list) or len(tiers_raw) == 0:
        raise BizError(400, "INVALID_COMMISSION_TIERS", "commission_tiers 必须为非空数组")
    norm_tiers: list[dict[str, Any]] = []
    for idx, t in enumerate(tiers_raw):
        if not isinstance(t, dict):
            raise BizError(400, "INVALID_COMMISSION_TIER", "档位项必须为对象")
        min_gmv = to_dec(t.get("min_gmv", "0"), f"tier[{idx}].min_gmv")
        max_gmv = to_dec(t["max_gmv"], f"tier[{idx}].max_gmv") if t.get("max_gmv") is not None else None
        if max_gmv is not None and max_gmv <= min_gmv:
            raise BizError(400, "INVALID_COMMISSION_TIER", "max_gmv 必须大于 min_gmv")
        p_rate = to_dec(t.get("platform_rate"), f"tier[{idx}].platform_rate")
        a_rate = to_dec(t.get("agent_rate", "0"), f"tier[{idx}].agent_rate")
        norm_tiers.append({
            "min_gmv": str(min_gmv),
            "max_gmv": str(max_gmv) if max_gmv is not None else None,
            "platform_rate": str(p_rate),
            "agent_rate": str(a_rate),
        })
    norm_tiers.sort(key=lambda x: to_dec(x["min_gmv"]))

    rebates_raw = payload.get("annual_rebate_tiers") or []
    if not isinstance(rebates_raw, list):
        raise BizError(400, "INVALID_REBATE_TIERS", "annual_rebate_tiers 必须为数组")
    ext_config = payload.get("ext_config") if isinstance(payload.get("ext_config"), dict) else {}

    existing = conn.execute(
        "SELECT rule_id FROM settlement_rules WHERE rule_id = ?",
        (rule_id,),
    ).fetchone()
    resp = {"ok": True, "rule_id": rule_id}
    if existing is not None:
        return 200, resp

    conn.execute(
        """
        INSERT INTO settlement_rules (
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_from_ts, effective_to, effective_to_ts,
            published_at, published_at_ts, tax_mode, default_tax_rate,
            category_tax_rates_json, settlement_delay_days,
            commission_tiers_json, annual_rebate_tiers_json, ext_config_json, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rule_id,
            country,
            settlement_currency,
            raw_decimals,
            effective_from,
            eff_from_ts,
            effective_to,
            eff_to_ts,
            published_at,
            pub_ts,
            tax_mode,
            default_tax_rate,
            json.dumps(cat_rates, ensure_ascii=False),
            delay_days,
            json.dumps(norm_tiers, ensure_ascii=False),
            json.dumps(rebates_raw, ensure_ascii=False),
            json.dumps(ext_config, ensure_ascii=False),
            json.dumps(payload, ensure_ascii=False),
        ),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('RULE_PUBLISH', ?, ?, ?, ?)
        """,
        (rule_id, country, json.dumps(resp, ensure_ascii=False), pub_ts),
    )
    return 200, resp


def _hydrate_rule(row: Any) -> dict[str, Any]:
    return {
        "rule_id": str(row["rule_id"]),
        "country": str(row["country"]),
        "settlement_currency": str(row["settlement_currency"]),
        "currency_decimals": int(row["currency_decimals"]),
        "effective_from": str(row["effective_from"]),
        "effective_to": row["effective_to"],
        "published_at": str(row["published_at"]),
        "tax_mode": str(row["tax_mode"]),
        "default_tax_rate": str(row["default_tax_rate"]),
        "category_tax_rates": json.loads(row["category_tax_rates_json"] or "{}"),
        "settlement_delay_days": int(row["settlement_delay_days"]),
        "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
        "annual_rebate_tiers": json.loads(row["annual_rebate_tiers_json"] or "[]"),
        "ext_config": json.loads(row["ext_config_json"] or "{}"),
    }


def find_active_rule(
    conn: TrackedConnection,
    country: str,
    at_ts: int,
    as_of_ts: int | None = None,
) -> dict[str, Any] | None:
    clauses = [
        "country = ?",
        "effective_from_ts <= ?",
        "(effective_to_ts IS NULL OR ? < effective_to_ts)",
    ]
    params: list[Any] = [country.upper(), at_ts, at_ts]
    if as_of_ts is not None:
        clauses.append("published_at_ts <= ?")
        params.append(as_of_ts)

    row = conn.execute(
        f"""
        SELECT * FROM settlement_rules
        WHERE {' AND '.join(clauses)}
        ORDER BY published_at_ts DESC, effective_from_ts DESC, seq DESC
        LIMIT 1
        """,
        tuple(params),
    ).fetchone()
    return _hydrate_rule(row) if row is not None else None


def get_active_rule(conn: TrackedConnection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = (query.get("country") or "").strip().upper()
    at_raw = (query.get("at") or "").strip()
    as_of_raw = (query.get("as_of") or "").strip()
    if not country or not at_raw:
        raise BizError(400, "MISSING_PARAMS", "必须提供 country 与 at 查询参数")

    at_ts = parse_iso_ts(at_raw, "at")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None
    rule = find_active_rule(conn, country, at_ts, as_of_ts)
    if rule is None:
        raise BizError(404, "RULE_NOT_FOUND", f"未找到国家 {country} 在 {at_raw} 生效的清结算规则")

    return 200, {
        "ok": True,
        "rule_id": rule["rule_id"],
        "country": rule["country"],
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": rule["currency_decimals"],
        "tax_mode": rule["tax_mode"],
    }


def get_currency_decimals(conn: TrackedConnection, currency: str) -> int:
    ccy = currency.strip().upper()
    row = conn.execute(
        "SELECT currency_decimals FROM settlement_rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
        (ccy,),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    return ISO_DEFAULT_DECIMALS.get(ccy, 2)
