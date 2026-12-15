# -*- coding: utf-8 -*-
"""门店所有权并购过户（双模式交割）。

组织树归属切换通过**新增一条 org_nodes 记录**实现（parent_id 指向新商家、
effective_from 为过户生效时点），双时间线解析天然支持「过户前老单归属旧商家」。

责任归属：
- CLEAN_CUTOFF      历史老单的担保款、过户后新发生的退款/争议扣罚/年度返点，
                    一律继续归属原发生时商家（merchant_id_at_occurrence）及其原代理；
- ASSUME_LIABILITIES 该门店尚未释放的在途担保款自过户生效起改由新商家承接；
                    过户生效后针对历史老单新发生的退款与争议扣罚，商家与代理责任
                    改由新商家（及其上级代理）承担；年度返点重算时该门店全年订单
                    整体并入新商家。
"""
from __future__ import annotations

import json
from typing import Any

import ledger
import org
from errors import bad_request, not_found
from money import ZERO, parse_amount

TRANSFER_MODES = ("CLEAN_CUTOFF", "ASSUME_LIABILITIES")


def _agent_of(conn, merchant_id: str, effective_at: str | None,
              knowledge_at: str | None) -> str | None:
    chain = org.parent_chain(conn, merchant_id, effective_at, knowledge_at) or []
    for node_id in chain:
        row = org.resolve_node(conn, node_id, effective_at, knowledge_at)
        if row is not None and row["node_type"] == "AGENT":
            return node_id
    return None


def transfer_store(conn, store_id: str, payload: dict) -> dict:
    transfer_id = (payload.get("transfer_id") or "").strip()
    if not transfer_id:
        raise bad_request("transfer_id 缺失")
    existing = conn.execute(
        "SELECT * FROM store_transfers WHERE transfer_id = ?", (transfer_id,)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "transfer_id": transfer_id, "store_id": existing["store_id"],
                "new_merchant_id": existing["new_merchant_id"],
                "transfer_mode": existing["transfer_mode"], "duplicate": True}

    mode = (payload.get("transfer_mode") or "").strip().upper()
    if mode not in TRANSFER_MODES:
        raise bad_request(f"transfer_mode 非法: {mode!r}")
    new_merchant_id = (payload.get("new_merchant_id") or "").strip()
    if not new_merchant_id:
        raise bad_request("new_merchant_id 缺失")
    effective_from = payload["_effective_from"]
    recorded_at = payload["_recorded_at"]

    store_row = org.resolve_node(conn, store_id, effective_from, recorded_at)
    if store_row is None:
        raise not_found(f"门店不存在: {store_id}", "STORE_NOT_FOUND")
    if org.resolve_node(conn, new_merchant_id, effective_from, recorded_at) is None:
        raise not_found(f"新商家不存在: {new_merchant_id}", "MERCHANT_NOT_FOUND")
    old_merchant_id = store_row["parent_id"]

    conn.execute(
        """INSERT INTO store_transfers
           (transfer_id, store_id, old_merchant_id, new_merchant_id, transfer_mode,
            effective_from, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (transfer_id, store_id, old_merchant_id, new_merchant_id, mode,
         effective_from, recorded_at),
    )
    # 组织树归属切换：新增一条自 effective_from 生效的门店节点
    conn.execute(
        """INSERT OR REPLACE INTO org_nodes
           (node_id, node_type, parent_id, country, effective_from, recorded_at, metadata, change_id)
           VALUES (?, 'STORE', ?, ?, ?, ?, ?, ?)""",
        (store_id, new_merchant_id, store_row["country"], effective_from, recorded_at,
         store_row["metadata"], f"TRF_{transfer_id}"),
    )

    if mode == "ASSUME_LIABILITIES":
        new_agent_id = _agent_of(conn, new_merchant_id, effective_from, recorded_at)
        _assume_pending(conn, store_id, new_merchant_id, new_agent_id, effective_from, recorded_at)

    return {"ok": True, "transfer_id": transfer_id, "store_id": store_id,
            "new_merchant_id": new_merchant_id, "transfer_mode": mode}


def _assume_pending(conn, store_id: str, new_merchant_id: str, new_agent_id: str | None,
                    effective_from: str, recorded_at: str) -> None:
    """把该门店名下尚未释放的在途担保款改由新商家（及其代理）承接。"""
    rows = conn.execute(
        """SELECT a.id, a.order_id, a.entity_id, a.currency, a.amount
           FROM pending_allocations a JOIN orders o ON o.order_id = a.order_id
           WHERE o.store_id = ? AND a.released = 0 AND a.amount != '0'
           ORDER BY a.id ASC""",
        (store_id,),
    ).fetchall()
    for row in rows:
        amount = parse_amount(row["amount"], "amount", allow_negative=True)
        if amount == ZERO:
            continue
        old_entity = row["entity_id"]
        target = None
        if old_entity == _merchant_of_order(conn, row["order_id"]):
            target = new_merchant_id
        elif new_agent_id and old_entity == _agent_of_order(conn, row["order_id"]):
            target = new_agent_id
        if not target or target == old_entity:
            continue
        ledger.post_movement(conn, old_entity, row["currency"], "PENDING", -amount,
                             row["order_id"], None, effective_from, recorded_at)
        ledger.post_movement(conn, target, row["currency"], "PENDING", amount,
                             row["order_id"], None, effective_from, recorded_at)
        conn.execute(
            "UPDATE pending_allocations SET entity_id = ? WHERE id = ?", (target, row["id"])
        )


def _merchant_of_order(conn, order_id: str) -> str | None:
    row = conn.execute("SELECT merchant_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    return row["merchant_id"] if row is not None else None


def _agent_of_order(conn, order_id: str) -> str | None:
    row = conn.execute("SELECT agent_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    return row["agent_id"] if row is not None else None


def latest_transfer(conn, store_id: str, at: str | None):
    sql = "SELECT * FROM store_transfers WHERE store_id = ?"
    params: list[Any] = [store_id]
    if at:
        sql += " AND effective_from <= ?"
        params.append(at)
    sql += " ORDER BY effective_from DESC, recorded_at DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def resolve_responsibility(conn, order, occurred_at: str | None) -> tuple[str | None, str | None]:
    """返回该事件的责任商家与代理：承债交割后，历史老单的新事件改由新商家承担。"""
    merchant_id = order["merchant_id"]
    agent_id = order["agent_id"]
    row = latest_transfer(conn, order["store_id"], occurred_at)
    if row is None or row["transfer_mode"] != "ASSUME_LIABILITIES":
        return merchant_id, agent_id
    if occurred_at and occurred_at < row["effective_from"]:
        return merchant_id, agent_id
    new_agent = _agent_of(conn, row["new_merchant_id"], occurred_at, None)
    return row["new_merchant_id"], (new_agent or agent_id)


def attribution_merchant(conn, order) -> str | None:
    """年度返点/佣金追溯重算口径：承债交割的门店全年订单整体并入新商家。"""
    row = conn.execute(
        """SELECT * FROM store_transfers WHERE store_id = ?
           ORDER BY effective_from DESC, recorded_at DESC LIMIT 1""",
        (order["store_id"],),
    ).fetchone()
    if row is not None and row["transfer_mode"] == "ASSUME_LIABILITIES":
        return row["new_merchant_id"]
    return order["merchant_id"]
