# -*- coding: utf-8 -*-
"""门店所有权并购过户（#31）与过户后的责任 / 资金归属裁定。

两种交割模式：

``CLEAN_CUTOFF``（净资产切割交割）
    ``effective_from`` 之后的新订单归新商家；过户前已下达的历史老订单，其待释放
    担保款、过户后才发生的售后退款、关联争议扣罚以及年度返点重算，**一律继续
    归属原发生时商家及其原代理**。

``ASSUME_LIABILITIES``（承债整体收购交割）
    新订单归新商家；该门店名下**尚未释放的在途担保款**自过户生效起改由新商家
    承接；过户生效后针对历史老订单新发生的退款与争议扣罚，商家与代理责任部分
    改由新商家承担；年度返点与佣金追溯重算时该门店全年订单整体并入新商家。

组织树的切换由 :func:`active_transfer` 提供依据，``orgs.store_chain`` 在解析
门店归属时会自动考虑过户记录。
"""
from __future__ import annotations

import sqlite3

import timeutil

MODE_CLEAN_CUTOFF = "CLEAN_CUTOFF"
MODE_ASSUME_LIABILITIES = "ASSUME_LIABILITIES"
TRANSFER_MODES = (MODE_CLEAN_CUTOFF, MODE_ASSUME_LIABILITIES)


class TransferError(Exception):
    """门店过户业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()
    return int(row[0]) + 1


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    """#31 门店所有权并购过户。"""
    transfer_id = str(payload.get("transfer_id") or "").strip()
    if not transfer_id:
        raise TransferError(400, "INVALID_REQUEST", "transfer_id 不能为空")
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    if not new_merchant_id:
        raise TransferError(400, "INVALID_REQUEST", "new_merchant_id 不能为空")
    mode = str(payload.get("transfer_mode") or MODE_CLEAN_CUTOFF).strip().upper()
    if mode not in TRANSFER_MODES:
        raise TransferError(400, "INVALID_REQUEST", f"transfer_mode 非法: {mode}")

    import orgs

    store = orgs.current_node(conn, store_id)
    if store is None or store["node_type"] != "STORE":
        raise TransferError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
    merchant = orgs.current_node(conn, new_merchant_id)
    if merchant is None or merchant["node_type"] != "MERCHANT":
        raise TransferError(404, "MERCHANT_NOT_FOUND", f"新商家不存在: {new_merchant_id}")

    effective_from = payload.get("effective_from") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    conn.execute(
        "INSERT INTO store_transfers(transfer_id, store_id, new_merchant_id, transfer_mode,"
        " effective_from, effective_ts, recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(transfer_id) DO UPDATE SET new_merchant_id=excluded.new_merchant_id,"
        " transfer_mode=excluded.transfer_mode, effective_from=excluded.effective_from,"
        " effective_ts=excluded.effective_ts, recorded_at=excluded.recorded_at,"
        " recorded_ts=excluded.recorded_ts",
        (
            transfer_id,
            store_id,
            new_merchant_id,
            mode,
            timeutil.display(effective_from),
            timeutil.sort_key(effective_from, "effective_from"),
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            _next_seq(conn, "store_transfers"),
        ),
    )
    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": mode,
    }


def active_transfer(conn: sqlite3.Connection, store_id: str | None, at_ts: str | None = None):
    """取该门店在指定时点生效的过户记录（未过户返回 None）。"""
    if not store_id:
        return None
    at = at_ts or timeutil.now_sort()
    return conn.execute(
        "SELECT * FROM store_transfers WHERE store_id=? AND effective_ts<=?"
        " ORDER BY effective_ts DESC, seq DESC LIMIT 1",
        (store_id, at),
    ).fetchone()


def credited_parties(conn: sqlite3.Connection, order, at_ts: str | None = None) -> tuple:
    """事件发生时该订单的商家 / 代理责任方（考虑过户模式）。"""
    original = (order["merchant_id"], order["agent_id"])
    if order is None or not order["store_id"]:
        return original
    row = active_transfer(conn, order["store_id"], at_ts)
    if row is None or row["transfer_mode"] != MODE_ASSUME_LIABILITIES:
        return original
    import orgs

    new_merchant_id = row["new_merchant_id"]
    merchant = orgs.current_node(conn, new_merchant_id)
    agent_id = merchant["parent_id"] if merchant else None
    return new_merchant_id, agent_id


def year_attribution_merchant(conn: sqlite3.Connection, store_id: str | None, year) -> str | None:
    """年度返点追溯重算时的归属商家。

    ``ASSUME_LIABILITIES`` 模式下该门店**全年**订单整体并入新商家；``CLEAN_CUTOFF``
    保持原发生时商家不变。
    """
    if not store_id:
        return None
    rows = conn.execute(
        "SELECT * FROM store_transfers WHERE store_id=? AND transfer_mode=?"
        " AND substr(effective_from,1,4)=? ORDER BY effective_ts DESC, seq DESC",
        (store_id, MODE_ASSUME_LIABILITIES, f"{int(year):04d}"),
    ).fetchall()
    if rows:
        return rows[0]["new_merchant_id"]
    return None
