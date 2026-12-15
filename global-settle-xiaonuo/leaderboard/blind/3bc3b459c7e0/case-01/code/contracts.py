# -*- coding: utf-8 -*-
"""商家/门店专属协议覆盖（优先级：门店协议 > 商家协议 > 国家通用规则）。"""
from __future__ import annotations

from common import ApiError, dumps, now_iso
from db import DatabaseManager
from money import AmountError, dec
from pricing import progressive_commission  # noqa: F401  (保持引擎单点)


def _normalize_tiers(raw) -> list[dict] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ApiError(400, "INVALID_ARGUMENT", "commission_tiers 必须是数组")
    out = []
    for t in raw:
        if not isinstance(t, dict):
            raise ApiError(400, "INVALID_ARGUMENT", "commission_tiers 元素必须是对象")
        try:
            out.append({
                "min_gmv": str(dec(t.get("min_gmv", "0"), "min_gmv")),
                "max_gmv": None if t.get("max_gmv") is None else str(dec(t["max_gmv"], "max_gmv")),
                "platform_rate": str(dec(t.get("platform_rate", "0"), "platform_rate")),
                "agent_rate": str(dec(t.get("agent_rate", "0"), "agent_rate")),
            })
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
    return out


class ContractService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def override(self, payload: dict) -> tuple[int, dict]:
        contract_id = str(payload.get("contract_id") or "").strip()
        target_id = str(payload.get("target_id") or "").strip()
        target_type = str(payload.get("target_type") or "").strip().upper()
        if not contract_id or not target_id:
            raise ApiError(400, "INVALID_ARGUMENT", "contract_id/target_id 必填")
        if target_type not in ("MERCHANT", "STORE"):
            raise ApiError(400, "INVALID_TARGET_TYPE", "target_type 仅支持 MERCHANT/STORE")
        tiers = _normalize_tiers(payload.get("commission_tiers"))
        delay_raw = payload.get("settlement_delay_days")
        delay = int(delay_raw) if delay_raw is not None else None
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM contracts WHERE contract_id=?", (contract_id,)).fetchone()
            if existing is None:
                seq = conn.execute("SELECT COALESCE(MAX(rowid), 0) + 1 AS n FROM contracts").fetchone()["n"]
                conn.execute(
                    "INSERT INTO contracts(contract_id, target_id, target_type, commission_tiers, "
                    "settlement_delay_days, effective_from, effective_to, recorded_at, created_seq) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (contract_id, target_id, target_type,
                     None if tiers is None else dumps(tiers), delay,
                     str(payload.get("effective_from") or now_iso()), payload.get("effective_to"),
                     payload.get("recorded_at"), int(seq)),
                )
            else:
                conn.execute(
                    "UPDATE contracts SET target_id=?, target_type=?, commission_tiers=?, "
                    "settlement_delay_days=?, effective_from=?, effective_to=?, recorded_at=? "
                    "WHERE contract_id=?",
                    (target_id, target_type, None if tiers is None else dumps(tiers), delay,
                     str(payload.get("effective_from") or existing["effective_from"]),
                     payload.get("effective_to", existing["effective_to"]),
                     payload.get("recorded_at"), contract_id),
                )
        return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}

    def active_contract_for(self, conn, store_id: str, merchant_id: str | None, at: str) -> dict | None:
        rows = conn.execute(
            "SELECT * FROM contracts WHERE target_id IN (?,?) AND effective_from <= ? "
            "ORDER BY CASE target_type WHEN 'STORE' THEN 0 ELSE 1 END, effective_from DESC, created_seq DESC",
            (store_id, merchant_id or "", at),
        ).fetchall()
        for row in rows:
            if row["effective_to"] is None or str(row["effective_to"]) > str(at):
                return dict(row)
        return None

    def apply_override(self, conn, rule: dict, store_id: str, merchant_id: str | None, at: str) -> dict:
        merged = dict(rule)
        contract = self.active_contract_for(conn, store_id, merchant_id, at)
        if contract is not None:
            import json
            if contract.get("commission_tiers"):
                try:
                    merged["commission_tiers"] = json.loads(contract["commission_tiers"])
                except (TypeError, ValueError):
                    pass
            if contract.get("settlement_delay_days") is not None:
                merged["settlement_delay_days"] = int(contract["settlement_delay_days"])
            merged["contract_id"] = contract["contract_id"]
        return merged
