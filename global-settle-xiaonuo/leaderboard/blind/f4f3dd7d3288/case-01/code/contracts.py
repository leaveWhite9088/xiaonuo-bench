# -*- coding: utf-8 -*-
"""商家/门店专属协议覆盖（#16）：门店协议 > 商家协议 > 国家通用规则。"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from money import MoneyError, parse_decimal
from timeutil import parse_ts


@dataclass
class ContractView:
    contract_id: str
    target_id: str
    target_type: str
    commission_tiers: list[dict]
    settlement_delay_days: int | None
    effective_from: str | None
    effective_to: str | None


def upsert_contract(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    contract_id = payload.get("contract_id")
    target_id = payload.get("target_id")
    target_type = (payload.get("target_type") or "").upper()
    if not contract_id or not target_id or target_type not in {"MERCHANT", "STORE"}:
        return 400, {"ok": False, "error": "INVALID_PAYLOAD",
                     "detail": "contract_id/target_id/target_type(MERCHANT|STORE) 必填"}
    tiers = payload.get("commission_tiers") or []
    try:
        for t in tiers:
            parse_decimal(t.get("min_gmv") or "0", "min_gmv")
            parse_decimal(t.get("max_gmv"), "max_gmv", allow_none=True)
            parse_decimal(t.get("platform_rate") or "0", "platform_rate")
            parse_decimal(t.get("agent_rate") or "0", "agent_rate")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    delay = payload.get("settlement_delay_days")
    if delay is not None:
        try:
            delay = int(delay)
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "INVALID_DELAY"}

    existing = conn.execute(
        "SELECT contract_id FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id,
                     "duplicate": True}
    conn.execute(
        """INSERT INTO contracts
           (contract_id, target_id, target_type, commission_tiers_json,
            settlement_delay_days, effective_from, effective_to, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (contract_id, target_id, target_type, json.dumps(tiers), delay,
         payload.get("effective_from"), payload.get("effective_to"),
         payload.get("recorded_at")),
    )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _to_view(row: sqlite3.Row) -> ContractView:
    return ContractView(
        contract_id=row["contract_id"],
        target_id=row["target_id"],
        target_type=row["target_type"],
        commission_tiers=json.loads(row["commission_tiers_json"]),
        settlement_delay_days=row["settlement_delay_days"],
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
    )


def _active_for_target(conn: sqlite3.Connection, target_id: str | None,
                       at: str | None) -> ContractView | None:
    if not target_id:
        return None
    at_dt = parse_ts(at) if at else None
    best: sqlite3.Row | None = None
    for row in conn.execute(
        "SELECT * FROM contracts WHERE target_id = ?", (target_id,)
    ).fetchall():
        if at_dt is not None:
            if row["effective_from"] and parse_ts(row["effective_from"]) > at_dt:
                continue
            if row["effective_to"] and parse_ts(row["effective_to"]) <= at_dt:
                continue
        if best is None or (row["recorded_at"] or "", row["contract_id"]) > (
            best["recorded_at"] or "", best["contract_id"]
        ):
            best = row
    return _to_view(best) if best else None


def resolve_contract(conn: sqlite3.Connection, store_id: str | None,
                     merchant_id: str | None, at: str | None) -> ContractView | None:
    """优先级：门店协议 > 商家协议 > 国家通用规则（返回 None 表示走国家规则）。"""
    view = _active_for_target(conn, store_id, at)
    if view is not None:
        return view
    return _active_for_target(conn, merchant_id, at)
