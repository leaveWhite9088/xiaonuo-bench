# -*- coding: utf-8 -*-
"""商家 / 门店专属协议覆盖（抽成阶梯与担保期）。

优先级：**门店协议 > 商家协议 > 国家通用规则**。

协议与国家规则一样按"生效时间 + 系统知晓时间"双时间线寻址，因此同一商家
在不同时间点可以命中不同版本的协议，历史订单的清算结果不会被后来发布的
协议追溯改写（除非显式触发月度阶梯清算）。
"""
from __future__ import annotations

import json
import sqlite3

import timeutil

TARGET_MERCHANT = "MERCHANT"
TARGET_STORE = "STORE"
TARGET_TYPES = (TARGET_MERCHANT, TARGET_STORE)


class ContractError(Exception):
    """协议覆盖相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()
    return int(row[0]) + 1


def upsert_contract(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#16 商家 / 门店专属协议覆盖。"""
    contract_id = str(payload.get("contract_id") or "").strip()
    if not contract_id:
        raise ContractError(400, "INVALID_REQUEST", "contract_id 不能为空")
    target_id = str(payload.get("target_id") or "").strip()
    if not target_id:
        raise ContractError(400, "INVALID_REQUEST", "target_id 不能为空")
    target_type = str(payload.get("target_type") or TARGET_MERCHANT).strip().upper()
    if target_type not in TARGET_TYPES:
        raise ContractError(400, "INVALID_REQUEST", f"target_type 非法: {target_type}")
    tiers = payload.get("commission_tiers") or []
    delay = payload.get("settlement_delay_days")
    if delay is not None:
        try:
            delay = int(delay)
        except (TypeError, ValueError):
            raise ContractError(400, "INVALID_REQUEST", "settlement_delay_days 必须为整数") from None
        if delay < 0:
            raise ContractError(400, "INVALID_REQUEST", "settlement_delay_days 不能为负")
    effective_from = payload.get("effective_from") or timeutil.now_display()
    effective_to = payload.get("effective_to")
    recorded_at = payload.get("recorded_at") or timeutil.now_display()

    conn.execute(
        "INSERT INTO contract_overrides(contract_id, target_id, target_type, commission_tiers,"
        " settlement_delay_days, effective_from, effective_ts, effective_to, effective_to_ts,"
        " recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(contract_id) DO UPDATE SET target_id=excluded.target_id,"
        " target_type=excluded.target_type, commission_tiers=excluded.commission_tiers,"
        " settlement_delay_days=excluded.settlement_delay_days,"
        " effective_from=excluded.effective_from, effective_ts=excluded.effective_ts,"
        " effective_to=excluded.effective_to, effective_to_ts=excluded.effective_to_ts,"
        " recorded_at=excluded.recorded_at, recorded_ts=excluded.recorded_ts",
        (
            contract_id,
            target_id,
            target_type,
            json.dumps(tiers, ensure_ascii=False),
            delay,
            timeutil.display(effective_from),
            timeutil.sort_key(effective_from, "effective_from"),
            timeutil.display(effective_to),
            timeutil.sort_key(effective_to, "effective_to") if effective_to else None,
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            _next_seq(conn, "contract_overrides"),
        ),
    )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _latest_for_target(
    conn: sqlite3.Connection, target_id: str, target_type: str, at_ts: str, as_of_ts: str
):
    row = conn.execute(
        "SELECT * FROM contract_overrides WHERE target_id=? AND target_type=?"
        " AND effective_ts <= ? AND (effective_to_ts IS NULL OR effective_to_ts > ?)"
        " AND recorded_ts <= ? ORDER BY effective_ts DESC, recorded_ts DESC, seq DESC LIMIT 1",
        (target_id, target_type, at_ts, at_ts, as_of_ts),
    ).fetchone()
    if row is None:
        return None
    return {
        "contract_id": row["contract_id"],
        "target_id": row["target_id"],
        "target_type": row["target_type"],
        "commission_tiers": json.loads(row["commission_tiers"] or "[]"),
        "settlement_delay_days": row["settlement_delay_days"],
        "effective_ts": row["effective_ts"],
    }


def effective_contract(
    conn: sqlite3.Connection,
    store_id: str | None,
    merchant_id: str | None,
    at_ts: str | None = None,
    as_of_ts: str | None = None,
):
    """按"门店 > 商家"优先级解析生效协议；没有协议返回 None。"""
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    if store_id:
        contract = _latest_for_target(conn, store_id, TARGET_STORE, at, as_of)
        if contract is not None:
            return contract
    if merchant_id:
        contract = _latest_for_target(conn, merchant_id, TARGET_MERCHANT, at, as_of)
        if contract is not None:
            return contract
    return None
