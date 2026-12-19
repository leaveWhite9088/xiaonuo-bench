# -*- coding: utf-8 -*-
"""商家/门店专属协议覆盖：优先级 门店协议 > 商家协议 > 国家通用规则。"""
from __future__ import annotations

import json
import sqlite3

from money import parse_decimal, AmountError
from timeutil import parse_iso

TARGET_TYPES = ("MERCHANT", "STORE")


def upsert_contract(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    contract_id = payload.get("contract_id")
    target_id = payload.get("target_id")
    target_type = payload.get("target_type") or "MERCHANT"
    if not contract_id or not target_id:
        return 400, {"ok": False, "error": "INVALID_CONTRACT"}
    if target_type not in TARGET_TYPES:
        return 400, {"ok": False, "error": "INVALID_TARGET_TYPE", "target_type": target_type}
    tiers = payload.get("commission_tiers") or []
    try:
        for tier in tiers:
            parse_decimal(tier.get("min_gmv", "0"), "min_gmv")
            if tier.get("max_gmv") is not None:
                parse_decimal(tier["max_gmv"], "max_gmv")
            parse_decimal(tier.get("platform_rate", "0"), "platform_rate")
            parse_decimal(tier.get("agent_rate", "0"), "agent_rate")
        delay = payload.get("settlement_delay_days")
        if delay is not None:
            delay = int(delay)
            if delay < 0:
                return 400, {"ok": False, "error": "INVALID_DELAY"}
    except (AmountError, TypeError, ValueError) as exc:
        return 400, {"ok": False, "error": "INVALID_CONTRACT", "detail": str(exc)}
    conn.execute(
        "INSERT INTO contracts(contract_id, target_id, target_type, commission_tiers_json, "
        "settlement_delay_days, ext_config_json, effective_from, effective_to, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(contract_id) DO UPDATE SET "
        "target_id=excluded.target_id, target_type=excluded.target_type, "
        "commission_tiers_json=excluded.commission_tiers_json, "
        "settlement_delay_days=excluded.settlement_delay_days, "
        "ext_config_json=excluded.ext_config_json, effective_from=excluded.effective_from, "
        "effective_to=excluded.effective_to, recorded_at=excluded.recorded_at",
        (
            contract_id,
            target_id,
            target_type,
            json.dumps(tiers, ensure_ascii=False),
            delay,
            json.dumps(payload.get("ext_config") or {}, ensure_ascii=False),
            payload.get("effective_from"),
            payload.get("effective_to"),
            payload.get("recorded_at") or payload.get("effective_from"),
        ),
    )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _match(conn: sqlite3.Connection, target_id: str, target_type: str, at: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM contracts WHERE target_id = ? AND target_type = ? "
        "AND (effective_from IS NULL OR effective_from <= ?) "
        "AND (effective_to IS NULL OR effective_to = '' OR effective_to > ?) "
        "ORDER BY effective_from DESC, recorded_at DESC LIMIT 1",
        (target_id, target_type, at, at),
    ).fetchone()
    return row


def effective_policy(
    conn: sqlite3.Connection,
    store_id: str,
    merchant_id: str | None,
    country_rule: dict,
    at: str,
) -> dict:
    """返回本单真正生效的计费策略：commission_tiers / settlement_delay_days / source。"""
    policy = {
        "commission_tiers": country_rule.get("commission_tiers") or [],
        "settlement_delay_days": int(country_rule.get("settlement_delay_days", 0)),
        "ext_config": country_rule.get("ext_config") or {},
        "source": "COUNTRY_RULE",
        "contract_id": None,
    }
    for target_id, target_type in ((merchant_id, "MERCHANT"), (store_id, "STORE")):
        if not target_id:
            continue
        row = _match(conn, target_id, target_type, at)
        if row is None:
            continue
        tiers = json.loads(row["commission_tiers_json"] or "[]")
        if tiers:
            policy["commission_tiers"] = tiers
        if row["settlement_delay_days"] is not None:
            policy["settlement_delay_days"] = int(row["settlement_delay_days"])
        ext = json.loads(row["ext_config_json"] or "{}")
        if ext:
            policy["ext_config"] = {**policy["ext_config"], **ext}
        policy["source"] = f"{target_type}_CONTRACT"
        policy["contract_id"] = str(row["contract_id"])
        break
    return policy


def policy_as_rule(policy: dict, base_rule: dict) -> dict:
    """把生效策略合成为“伪规则”，以便复用 progressive_commission。"""
    merged = dict(base_rule)
    merged["commission_tiers"] = policy["commission_tiers"]
    merged["settlement_delay_days"] = policy["settlement_delay_days"]
    merged["ext_config"] = policy.get("ext_config") or base_rule.get("ext_config") or {}
    return merged
