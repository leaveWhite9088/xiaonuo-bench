# -*- coding: utf-8 -*-
"""商家/门店专属协议覆盖：优先级 门店协议 > 商家协议 > 国家通用规则。"""
from __future__ import annotations

from money import ApiError, dec, jdump, jload, parse_ts, require_str


def upsert_contract(db, payload: dict) -> tuple[int, dict]:
    cid = require_str(payload, "contract_id")
    target_id = require_str(payload, "target_id")
    ttype = payload.get("target_type")
    if ttype not in ("MERCHANT", "STORE"):
        raise ApiError(400, "INVALID_TARGET_TYPE", "target_type 非法")
    tiers = None
    if payload.get("commission_tiers") is not None:
        tiers = []
        for t in payload["commission_tiers"]:
            tiers.append({
                "min_gmv": str(dec(t.get("min_gmv", "0"), "min_gmv")),
                "max_gmv": None if t.get("max_gmv") is None else str(dec(t.get("max_gmv"), "max_gmv")),
                "platform_rate": str(dec(t.get("platform_rate", "0"), "platform_rate")),
                "agent_rate": str(dec(t.get("agent_rate", "0"), "agent_rate")),
            })
    delay = payload.get("settlement_delay_days")
    if delay is not None and (isinstance(delay, bool) or not isinstance(delay, int) or delay < 0):
        raise ApiError(400, "INVALID_DELAY", "settlement_delay_days 非法")
    eff = parse_ts(payload.get("effective_from"), "effective_from")
    eff_to = parse_ts(payload.get("effective_to"), "effective_to", allow_none=True)
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or eff
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO contracts(contract_id,target_id,target_type,commission_tiers,settlement_delay_days,"
            "effective_from,effective_to,recorded_at) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(contract_id) DO UPDATE SET target_id=excluded.target_id, target_type=excluded.target_type,"
            "commission_tiers=excluded.commission_tiers, settlement_delay_days=excluded.settlement_delay_days,"
            "effective_from=excluded.effective_from, effective_to=excluded.effective_to, recorded_at=excluded.recorded_at",
            (cid, target_id, ttype, None if tiers is None else jdump(tiers), delay, eff, eff_to, rec))
    return 200, {"ok": True, "contract_id": cid, "target_id": target_id}


def _active(conn, target_id: str, at: str):
    return conn.execute(
        "SELECT * FROM contracts WHERE target_id=? AND effective_from<=? AND (effective_to IS NULL OR effective_to>?) "
        "ORDER BY effective_from DESC, recorded_at DESC LIMIT 1", (target_id, at, at)).fetchone()


def resolve(conn, store_id: str, merchant_id: str | None, at: str) -> dict:
    """返回 {tiers, delay, contract_id}，字段缺失时为 None（由调用方回落到国家规则）。"""
    out = {"tiers": None, "delay": None, "contract_id": None}
    for tid in (store_id, merchant_id):
        if not tid:
            continue
        c = _active(conn, tid, at)
        if c is None:
            continue
        if out["tiers"] is None and c["commission_tiers"] is not None:
            out["tiers"] = jload(c["commission_tiers"])
            out["contract_id"] = out["contract_id"] or c["contract_id"]
        if out["delay"] is None and c["settlement_delay_days"] is not None:
            out["delay"] = c["settlement_delay_days"]
            out["contract_id"] = out["contract_id"] or c["contract_id"]
    return out


def tiers_for_group(conn, rule_row, contract_id: str | None):
    if contract_id:
        c = conn.execute("SELECT commission_tiers FROM contracts WHERE contract_id=?", (contract_id,)).fetchone()
        if c and c["commission_tiers"]:
            return jload(c["commission_tiers"])
    return jload(rule_row["commission_tiers"], []) or []
