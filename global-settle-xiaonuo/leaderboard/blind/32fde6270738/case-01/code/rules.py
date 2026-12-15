# -*- coding: utf-8 -*-
"""多国分类税率规则、商家/门店专属协议覆盖（STORE > MERCHANT > COUNTRY）与超额累进阶梯抽成引擎。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_any_stage_fault
from errors import ApiError
from utils import (
    ISO_DEFAULT_DECIMALS,
    iso_epoch_ms,
    normalize_iso,
    parse_non_neg_decimal,
    quantize_amount,
)

VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}
VALID_CONTRACT_TARGETS = {"STORE", "MERCHANT"}


def _clean_commission_tiers(tiers_in: Any) -> list[dict[str, Any]]:
    if not isinstance(tiers_in, list):
        raise ApiError(400, "INVALID_TIERS", "commission_tiers 必须为列表")
    tiers_clean: list[dict[str, Any]] = []
    for idx, t in enumerate(tiers_in):
        min_gmv = parse_non_neg_decimal(t.get("min_gmv", "0"), f"tier[{idx}].min_gmv")
        max_gmv_raw = t.get("max_gmv")
        max_gmv = (
            parse_non_neg_decimal(max_gmv_raw, f"tier[{idx}].max_gmv")
            if max_gmv_raw is not None
            else None
        )
        if max_gmv is not None and max_gmv <= min_gmv:
            raise ApiError(400, "INVALID_TIERS", f"tier[{idx}] max_gmv 必须大于 min_gmv")
        p_rate = parse_non_neg_decimal(t.get("platform_rate", "0"), f"tier[{idx}].platform_rate")
        a_rate = parse_non_neg_decimal(t.get("agent_rate", "0"), f"tier[{idx}].agent_rate")
        tiers_clean.append(
            {
                "min_gmv": str(min_gmv),
                "max_gmv": str(max_gmv) if max_gmv is not None else None,
                "platform_rate": str(p_rate),
                "agent_rate": str(a_rate),
            }
        )
    tiers_clean.sort(key=lambda x: Decimal(x["min_gmv"]))
    return tiers_clean


def publish_rule(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    rule_id = str(payload.get("rule_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
    tax_mode = str(payload.get("tax_mode") or "").strip().upper()

    if not rule_id or not country or not settlement_currency:
        raise ApiError(400, "INVALID_PAYLOAD", "rule_id、country、settlement_currency 不能为空")
    if tax_mode not in VALID_TAX_MODES:
        raise ApiError(400, "INVALID_TAX_MODE", f"非法计税模式: {tax_mode}")

    try:
        currency_decimals = int(payload.get("currency_decimals", 2))
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "INVALID_DECIMALS", "currency_decimals 必须为非负整数") from exc
    if currency_decimals < 0 or currency_decimals > 8:
        raise ApiError(400, "INVALID_DECIMALS", "currency_decimals 超出合法范围")

    try:
        delay_days = int(payload.get("settlement_delay_days", 0))
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "INVALID_DELAY_DAYS", "settlement_delay_days 必须为非负整数") from exc
    if delay_days < 0:
        raise ApiError(400, "INVALID_DELAY_DAYS", "settlement_delay_days 不能为负")

    raw_default_rate = payload.get("default_tax_rate")
    if raw_default_rate is None:
        raw_default_rate = payload.get("tax_rate", "0")
    default_tax_rate = str(parse_non_neg_decimal(raw_default_rate, "default_tax_rate"))

    cat_rates_in = payload.get("category_tax_rates") or {}
    if not isinstance(cat_rates_in, dict):
        raise ApiError(400, "INVALID_CATEGORY_TAX_RATES", "category_tax_rates 必须为对象")
    cat_rates_clean: dict[str, str] = {}
    for k, v in cat_rates_in.items():
        cat_rates_clean[str(k).strip().upper()] = str(parse_non_neg_decimal(v, f"category_tax_rates.{k}"))

    tiers_clean = _clean_commission_tiers(payload.get("commission_tiers") or [])
    rebates_in = payload.get("annual_rebate_tiers") or []
    ext_config = payload.get("ext_config") or {}

    eff_from_raw = payload.get("effective_from")
    eff_from_iso = normalize_iso(eff_from_raw, "effective_from")
    eff_from_ms = iso_epoch_ms(eff_from_iso, "effective_from")

    eff_to_raw = payload.get("effective_to")
    eff_to_iso = normalize_iso(eff_to_raw, "effective_to") if eff_to_raw else None
    eff_to_ms = iso_epoch_ms(eff_to_iso, "effective_to") if eff_to_iso else None
    if eff_to_ms is not None and eff_to_ms <= eff_from_ms:
        raise ApiError(400, "INVALID_EFFECTIVE_RANGE", "effective_to 必须晚于 effective_from")

    pub_raw = payload.get("published_at") or payload.get("recorded_at") or eff_from_raw
    pub_iso = normalize_iso(pub_raw, "published_at")
    pub_ms = iso_epoch_ms(pub_iso, "published_at")

    dup = conn.execute(
        "SELECT rule_id FROM settlement_rules WHERE rule_id = ?",
        (rule_id,),
    ).fetchone()
    if dup is not None:
        return {"ok": True, "rule_id": rule_id, "duplicate": True}

    conn.execute(
        """
        INSERT INTO settlement_rules (
            rule_id, country, settlement_currency, currency_decimals,
            effective_from, effective_from_ms, effective_to, effective_to_ms,
            published_at, published_ms, tax_mode, default_tax_rate,
            category_tax_rates_json, settlement_delay_days,
            commission_tiers_json, annual_rebate_tiers_json, ext_config_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rule_id,
            country,
            settlement_currency,
            currency_decimals,
            eff_from_iso,
            eff_from_ms,
            eff_to_iso,
            eff_to_ms,
            pub_iso,
            pub_ms,
            tax_mode,
            default_tax_rate,
            json.dumps(cat_rates_clean, ensure_ascii=False),
            delay_days,
            json.dumps(tiers_clean, ensure_ascii=False),
            json.dumps(rebates_in, ensure_ascii=False),
            json.dumps(ext_config, ensure_ascii=False),
        ),
    )
    check_any_stage_fault("RULE_PUBLISH")
    return {"ok": True, "rule_id": rule_id}


def override_contract_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    contract_id = str(payload.get("contract_id") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    target_type = str(payload.get("target_type") or "").strip().upper()

    if not contract_id or not target_id:
        raise ApiError(400, "INVALID_PAYLOAD", "contract_id 与 target_id 不能为空")
    if target_type not in VALID_CONTRACT_TARGETS:
        raise ApiError(400, "INVALID_TARGET_TYPE", f"非法协议目标类型: {target_type}")

    dup = conn.execute(
        "SELECT target_id FROM contract_overrides WHERE contract_id = ?",
        (contract_id,),
    ).fetchone()
    if dup is not None:
        return {"ok": True, "contract_id": contract_id, "target_id": dup["target_id"], "duplicate": True}

    tiers_clean = _clean_commission_tiers(payload.get("commission_tiers") or [])
    delay_raw = payload.get("settlement_delay_days")
    delay_days: int | None = None
    if delay_raw is not None:
        try:
            delay_days = int(delay_raw)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "INVALID_DELAY_DAYS", "settlement_delay_days 必须为非负整数") from exc
        if delay_days < 0:
            raise ApiError(400, "INVALID_DELAY_DAYS", "settlement_delay_days 不能为负")

    eff_from_raw = payload.get("effective_from")
    eff_from_iso = normalize_iso(eff_from_raw, "effective_from")
    eff_from_ms = iso_epoch_ms(eff_from_iso, "effective_from")

    eff_to_raw = payload.get("effective_to")
    eff_to_iso = normalize_iso(eff_to_raw, "effective_to") if eff_to_raw else None
    eff_to_ms = iso_epoch_ms(eff_to_iso, "effective_to") if eff_to_iso else None
    if eff_to_ms is not None and eff_to_ms <= eff_from_ms:
        raise ApiError(400, "INVALID_EFFECTIVE_RANGE", "effective_to 必须晚于 effective_from")

    rec_raw = payload.get("recorded_at") or eff_from_raw
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    conn.execute(
        """
        INSERT INTO contract_overrides (
            contract_id, target_id, target_type, commission_tiers_json, settlement_delay_days,
            effective_from, effective_from_ms, effective_to, effective_to_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            contract_id,
            target_id,
            target_type,
            json.dumps(tiers_clean, ensure_ascii=False),
            delay_days,
            eff_from_iso,
            eff_from_ms,
            eff_to_iso,
            eff_to_ms,
            rec_iso,
            rec_ms,
        ),
    )
    check_any_stage_fault("CONTRACT_OVERRIDE")
    return {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _find_contract_for_target(
    conn: sqlite3.Connection,
    target_type: str,
    target_id: str,
    at_ms: int,
    as_of_ms: int | None = None,
) -> dict[str, Any] | None:
    if as_of_ms is None:
        row = conn.execute(
            """
            SELECT * FROM contract_overrides
            WHERE target_type = ?
              AND target_id = ?
              AND effective_from_ms <= ?
              AND (effective_to_ms IS NULL OR ? < effective_to_ms)
            ORDER BY recorded_ms DESC, effective_from_ms DESC, seq DESC
            LIMIT 1
            """,
            (target_type, target_id, at_ms, at_ms),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM contract_overrides
            WHERE target_type = ?
              AND target_id = ?
              AND effective_from_ms <= ?
              AND (effective_to_ms IS NULL OR ? < effective_to_ms)
              AND recorded_ms <= ?
            ORDER BY recorded_ms DESC, effective_from_ms DESC, seq DESC
            LIMIT 1
            """,
            (target_type, target_id, at_ms, at_ms, as_of_ms),
        ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["commission_tiers"] = json.loads(d.pop("commission_tiers_json") or "[]")
    return d


def resolve_effective_terms(
    conn: sqlite3.Connection,
    *,
    rule: dict[str, Any],
    store_id: str | None,
    merchant_id: str,
    at_ms: int,
    as_of_ms: int | None = None,
) -> tuple[list[dict[str, Any]], int, str | None]:
    """按优先级 STORE 协议 > MERCHANT 协议 > 国家通用规则 解析 (commission_tiers, delay_days, contract_id)。"""
    if store_id:
        store_ctr = _find_contract_for_target(conn, "STORE", store_id, at_ms, as_of_ms)
        if store_ctr is not None:
            delay = (
                int(store_ctr["settlement_delay_days"])
                if store_ctr.get("settlement_delay_days") is not None
                else int(rule["settlement_delay_days"])
            )
            return store_ctr["commission_tiers"], delay, store_ctr["contract_id"]

    merch_ctr = _find_contract_for_target(conn, "MERCHANT", merchant_id, at_ms, as_of_ms)
    if merch_ctr is not None:
        delay = (
            int(merch_ctr["settlement_delay_days"])
            if merch_ctr.get("settlement_delay_days") is not None
            else int(rule["settlement_delay_days"])
        )
        return merch_ctr["commission_tiers"], delay, merch_ctr["contract_id"]

    return rule.get("commission_tiers") or [], int(rule["settlement_delay_days"]), None


def compute_progressive_commission(
    tiers: list[dict[str, Any]],
    start_gmv: Decimal,
    delta_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段计算 [start_gmv, start_gmv + delta_gmv) 区间应缴的 (platform_comm, agent_comm)。"""
    zero = quantize_amount(Decimal("0"), decimals)
    if not tiers or delta_gmv <= Decimal("0"):
        return zero, zero

    start = max(Decimal("0"), start_gmv)
    end = start + delta_gmv
    raw_p = Decimal("0")
    raw_a = Decimal("0")
    covered_up_to = start

    for idx, tier in enumerate(tiers):
        min_g = Decimal(str(tier["min_gmv"]))
        max_g = Decimal(str(tier["max_gmv"])) if tier.get("max_gmv") is not None else None
        p_rate = Decimal(str(tier["platform_rate"]))
        a_rate = Decimal(str(tier["agent_rate"]))

        seg_low = max(start, min_g)
        seg_high = end if max_g is None else min(end, max_g)
        if idx == len(tiers) - 1 and max_g is not None and end > max_g:
            # 若最后一档有上界但金额超出，按最高档兜底
            seg_high = end
        if seg_high > seg_low:
            span = seg_high - seg_low
            raw_p += span * p_rate
            raw_a += span * a_rate
            covered_up_to = max(covered_up_to, seg_high)

    if covered_up_to == start and tiers:
        p_rate = Decimal(str(tiers[-1]["platform_rate"]))
        a_rate = Decimal(str(tiers[-1]["agent_rate"]))
        raw_p = delta_gmv * p_rate
        raw_a = delta_gmv * a_rate

    return quantize_amount(raw_p, decimals), quantize_amount(raw_a, decimals)


def _hydrate_rule(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["category_tax_rates"] = json.loads(d.pop("category_tax_rates_json") or "{}")
    d["commission_tiers"] = json.loads(d.pop("commission_tiers_json") or "[]")
    d["annual_rebate_tiers"] = json.loads(d.pop("annual_rebate_tiers_json") or "[]")
    d["ext_config"] = json.loads(d.pop("ext_config_json") or "{}")
    return d


def find_active_rule(
    conn: sqlite3.Connection,
    country: str,
    at_ms: int,
    as_of_ms: int | None = None,
) -> dict[str, Any] | None:
    cc = country.strip().upper()
    if as_of_ms is None:
        row = conn.execute(
            """
            SELECT * FROM settlement_rules
            WHERE country = ?
              AND effective_from_ms <= ?
              AND (effective_to_ms IS NULL OR ? < effective_to_ms)
            ORDER BY published_ms DESC, effective_from_ms DESC, seq DESC
            LIMIT 1
            """,
            (cc, at_ms, at_ms),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM settlement_rules
            WHERE country = ?
              AND effective_from_ms <= ?
              AND (effective_to_ms IS NULL OR ? < effective_to_ms)
              AND published_ms <= ?
            ORDER BY published_ms DESC, effective_from_ms DESC, seq DESC
            LIMIT 1
            """,
            (cc, at_ms, at_ms, as_of_ms),
        ).fetchone()
    return _hydrate_rule(row) if row is not None else None


def get_rule_by_id(conn: sqlite3.Connection, rule_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM settlement_rules WHERE rule_id = ?",
        (rule_id,),
    ).fetchone()
    return _hydrate_rule(row) if row is not None else None


def get_active_rule_api(conn: sqlite3.Connection, query: dict[str, str]) -> dict[str, Any]:
    country = str(query.get("country") or "").strip().upper()
    at_raw = query.get("at")
    as_of_raw = query.get("as_of")
    if not country or not at_raw:
        raise ApiError(400, "INVALID_QUERY", "缺少 country 或 at 参数")
    at_ms = iso_epoch_ms(at_raw, "at")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    rule = find_active_rule(conn, country, at_ms, as_of_ms)
    if rule is None:
        raise ApiError(404, "RULE_NOT_FOUND", f"未找到匹配规则: {country} @ {at_raw}")
    return {
        "ok": True,
        "rule_id": rule["rule_id"],
        "country": rule["country"],
        "settlement_currency": rule["settlement_currency"],
        "currency_decimals": rule["currency_decimals"],
        "tax_mode": rule["tax_mode"],
    }


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    ccy = currency.strip().upper()
    row = conn.execute(
        "SELECT currency_decimals FROM settlement_rules WHERE settlement_currency = ? ORDER BY published_ms DESC, seq DESC LIMIT 1",
        (ccy,),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    return ISO_DEFAULT_DECIMALS.get(ccy, 2)
