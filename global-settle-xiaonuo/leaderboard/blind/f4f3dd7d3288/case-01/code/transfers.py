# -*- coding: utf-8 -*-
"""门店所有权双模式并购过户（#31）。

- 组织树归属自 effective_from 切换（通过写入一条组织变更实现，天然支持双时态）；
- CLEAN_CUTOFF：历史老订单的担保款/售后/争议/返点一律留在原发生时商家；
- ASSUME_LIABILITIES：未释放历史在途担保款即时改挂新商家（含代理），
  生效后新发生的售后退款与关联争议扣罚由新商家承担，年度返点全年并入新商家。
"""
from __future__ import annotations

import json
import sqlite3

from money import parse_decimal
from orgs import current_org, org_at
from timeutil import parse_ts
import accounts

_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    transfer_id = payload.get("transfer_id")
    new_merchant_id = payload.get("new_merchant_id")
    mode = (payload.get("transfer_mode") or "").upper()
    if not transfer_id or not new_merchant_id or mode not in _MODES:
        return 400, {"ok": False, "error": "INVALID_PAYLOAD",
                     "detail": "transfer_id/new_merchant_id/transfer_mode 必填"}
    existing = conn.execute(
        "SELECT * FROM store_transfers WHERE transfer_id = ?", (transfer_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "transfer_id": transfer_id, "store_id": store_id,
                     "new_merchant_id": existing["new_merchant_id"],
                     "transfer_mode": existing["transfer_mode"], "duplicate": True}
    store = current_org(conn, store_id)
    if store is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "store_id": store_id}
    new_merchant = current_org(conn, new_merchant_id)
    if new_merchant is None or new_merchant["node_type"] != "MERCHANT":
        return 404, {"ok": False, "error": "MERCHANT_NOT_FOUND",
                     "merchant_id": new_merchant_id}
    effective_from = payload.get("effective_from") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or effective_from

    conn.execute(
        """INSERT INTO store_transfers
           (transfer_id, store_id, new_merchant_id, transfer_mode, effective_from, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (transfer_id, store_id, new_merchant_id, mode, effective_from, recorded_at),
    )
    # 组织树归属切换：追加一条门店变更（父指针指向新商家）
    conn.execute(
        """INSERT OR IGNORE INTO org_changes
           (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
           VALUES (?, ?, 'STORE', ?, ?, ?, ?, '{}')""",
        (f"TRANSFER:{transfer_id}", store_id, new_merchant_id,
         store["country"], effective_from, recorded_at),
    )

    if mode == "ASSUME_LIABILITIES":
        _assume_pending_funds(conn, store_id, new_merchant_id, recorded_at, transfer_id)

    return 200, {"ok": True, "transfer_id": transfer_id, "store_id": store_id,
                 "new_merchant_id": new_merchant_id, "transfer_mode": mode}


def _assume_pending_funds(conn: sqlite3.Connection, store_id: str, new_merchant_id: str,
                          recorded_at: str, transfer_id: str) -> None:
    """未释放历史在途担保款改挂新商家（账本归属与资金池流水同步过户）。"""
    new_merchant = current_org(conn, new_merchant_id)
    new_agent_id = new_merchant["parent_id"] if new_merchant else None
    rows = conn.execute(
        """SELECT e.* FROM ledger_entries e
           WHERE e.released = 0 AND e.store_id = ?
             AND e.entry_type IN ('SETTLEMENT', 'CANCELLATION')""",
        (store_id,),
    ).fetchall()
    for entry in rows:
        old_merchant = entry["merchant_id"]
        old_agent = entry["agent_id"]
        m_delta = parse_decimal(entry["merchant_delta"])
        a_delta = parse_decimal(entry["agent_delta"])
        if old_merchant and m_delta:
            accounts.add_movement(conn, old_merchant, entry["currency"], "PENDING",
                                  -m_delta, "TRANSFER_OUT", transfer_id, recorded_at)
            accounts.add_movement(conn, new_merchant_id, entry["currency"], "PENDING",
                                  m_delta, "TRANSFER_IN", transfer_id, recorded_at)
        if old_agent and a_delta and old_agent != new_agent_id:
            accounts.add_movement(conn, old_agent, entry["currency"], "PENDING",
                                  -a_delta, "TRANSFER_OUT", transfer_id, recorded_at)
            if new_agent_id:
                accounts.add_movement(conn, new_agent_id, entry["currency"], "PENDING",
                                      a_delta, "TRANSFER_IN", transfer_id, recorded_at)
        conn.execute(
            "UPDATE ledger_entries SET merchant_id = ?, agent_id = ? WHERE entry_id = ?",
            (new_merchant_id, new_agent_id, entry["entry_id"]),
        )
        conn.execute(
            "UPDATE orders SET merchant_id = ?, agent_id = ? WHERE order_id = ?",
            (new_merchant_id, new_agent_id, entry["order_id"]),
        )


def latest_transfer(conn: sqlite3.Connection, store_id: str | None,
                    at: str | None = None) -> sqlite3.Row | None:
    """门店最新一笔过户（可选只看到 at 为止已生效的）。"""
    if not store_id:
        return None
    rows = conn.execute(
        "SELECT * FROM store_transfers WHERE store_id = ? ORDER BY effective_from, recorded_at",
        (store_id,),
    ).fetchall()
    if not rows:
        return None
    if at:
        at_dt = parse_ts(at)
        rows = [r for r in rows if parse_ts(r["effective_from"]) <= at_dt]
    return rows[-1] if rows else None


def responsible_parties(conn: sqlite3.Connection, order: sqlite3.Row,
                        event_time: str) -> tuple[str | None, str | None]:
    """售后/争议责任归属裁定：ASSUME 且事件发生于生效后 → 新商家及其代理；否则原发生时商家。"""
    transfer = latest_transfer(conn, order["store_id"], event_time)
    if transfer is not None and transfer["transfer_mode"] == "ASSUME_LIABILITIES":
        new_merchant = current_org(conn, transfer["new_merchant_id"])
        agent = new_merchant["parent_id"] if new_merchant else None
        return transfer["new_merchant_id"], agent
    return order["merchant_id"], order["agent_id"]


def merchant_for_year_recalc(conn: sqlite3.Connection, order: sqlite3.Row,
                             as_of: str) -> str | None:
    """年度返点归属：ASSUME → 全年并入新商家；CLEAN/无过户 → 发生时归属商家。"""
    transfer = latest_transfer(conn, order["store_id"], as_of)
    if transfer is not None and transfer["transfer_mode"] == "ASSUME_LIABILITIES":
        return transfer["new_merchant_id"]
    store_at = org_at(conn, order["store_id"], order["ordered_at"])
    if store_at and store_at["parent_id"]:
        return store_at["parent_id"]
    return order["merchant_id"]
