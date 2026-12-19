# -*- coding: utf-8 -*-
"""门店所有权双模式并购过户：净资产切割 vs 承债整体收购。"""
from __future__ import annotations

import sqlite3

import permissions
from ledger import POOL_PENDING, adjust_pool
from timeutil import to_iso

MODES = ("CLEAN_CUTOFF", "ASSUME_LIABILITIES")


def _agent_of(conn: sqlite3.Connection, merchant_id: str | None) -> str | None:
    if not merchant_id:
        return None
    chain = permissions.lineage(conn, merchant_id)
    return chain[1] if len(chain) >= 2 else None


def assume_owner(conn: sqlite3.Connection, store_id: str, at: str | None) -> tuple[str, str | None] | None:
    """若该门店在 `at` 时点前存在承债式过户，返回承接的 (商家, 代理)。"""
    if not at:
        return None
    row = conn.execute(
        "SELECT * FROM store_transfers WHERE store_id = ? AND transfer_mode = 'ASSUME_LIABILITIES' "
        "AND effective_from <= ? ORDER BY effective_from DESC, seq DESC LIMIT 1",
        (store_id, at),
    ).fetchone()
    if row is None:
        return None
    return str(row["new_merchant_id"]), row["new_agent_id"]


def rebate_owner(conn: sqlite3.Connection, order_row: sqlite3.Row) -> str | None:
    """年度返点归属：承债式过户后该门店全年订单整体并入新商家。"""
    row = conn.execute(
        "SELECT new_merchant_id FROM store_transfers WHERE store_id = ? "
        "AND transfer_mode = 'ASSUME_LIABILITIES' ORDER BY effective_from DESC, seq DESC LIMIT 1",
        (order_row["store_id"],),
    ).fetchone()
    if row is not None:
        return str(row["new_merchant_id"])
    return order_row["merchant_id"]


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    transfer_id = payload.get("transfer_id")
    new_merchant_id = payload.get("new_merchant_id")
    mode = payload.get("transfer_mode")
    effective_from = payload.get("effective_from")
    if not transfer_id or not new_merchant_id or not effective_from:
        return 400, {"ok": False, "error": "INVALID_TRANSFER"}
    if mode not in MODES:
        return 400, {"ok": False, "error": "INVALID_TRANSFER_MODE", "transfer_mode": mode}

    store = permissions.fetch_node(conn, store_id)
    if store is None or str(store["node_type"]) != "STORE":
        return 404, {"ok": False, "error": "STORE_NOT_FOUND", "store_id": store_id}
    merchant = permissions.fetch_node(conn, new_merchant_id)
    if merchant is None or str(merchant["node_type"]) != "MERCHANT":
        return 404, {"ok": False, "error": "MERCHANT_NOT_FOUND", "new_merchant_id": new_merchant_id}

    dup = conn.execute(
        "SELECT * FROM store_transfers WHERE transfer_id = ?", (transfer_id,)
    ).fetchone()
    if dup is not None:
        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": store_id,
            "new_merchant_id": str(dup["new_merchant_id"]),
            "transfer_mode": str(dup["transfer_mode"]),
            "duplicate": True,
        }

    chain = permissions.lineage(conn, store_id)
    old_merchant = chain[1] if len(chain) >= 3 else None
    old_agent = chain[2] if len(chain) >= 4 else None
    new_agent = _agent_of(conn, new_merchant_id)
    recorded_at = payload.get("recorded_at") or effective_from

    conn.execute(
        "INSERT INTO store_transfers(transfer_id, store_id, old_merchant_id, old_agent_id, "
        "new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (transfer_id, store_id, old_merchant, old_agent, new_merchant_id, new_agent, mode,
         effective_from, recorded_at),
    )
    # 组织树重挂父节点（保留历史版本，as_of 可回溯到过户前归属）
    conn.execute(
        "INSERT INTO org_nodes(node_id, node_type, parent_id, country, metadata_json, change_id, "
        "effective_from, recorded_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(node_id, effective_from) DO UPDATE SET parent_id = excluded.parent_id, "
        "recorded_at = excluded.recorded_at",
        (store_id, "STORE", new_merchant_id, store["country"], store["metadata_json"],
         f"TRANSFER:{transfer_id}", effective_from, recorded_at),
    )

    if mode == "ASSUME_LIABILITIES":
        # 1) 未释放的在途担保款改由新商家/新代理承接（账户余额与队列同步搬移）
        def _assume(entity_type: str, new_entity: str | None) -> None:
            if not new_entity:
                return
            rows = conn.execute(
                "SELECT * FROM settlement_items WHERE released = 0 AND entity_type = ? "
                "AND order_id IN (SELECT order_id FROM orders WHERE store_id = ?)",
                (entity_type, store_id),
            ).fetchall()
            for item in rows:
                old_entity = str(item["entity_id"])
                if new_entity is None or old_entity == new_entity:
                    continue
                amount = int(item["amount_minor"])
                decimals = int(item["decimals"])
                currency = str(item["currency"])
                adjust_pool(conn, old_entity, currency, decimals, POOL_PENDING, -amount,
                            entity_type=entity_type, order_id=str(item["order_id"]),
                            entry_type="TRANSFER_ASSUME", occurred_at=effective_from,
                            recorded_at=recorded_at)
                adjust_pool(conn, new_entity, currency, decimals, POOL_PENDING, amount,
                            entity_type=entity_type, order_id=str(item["order_id"]),
                            entry_type="TRANSFER_ASSUME", occurred_at=effective_from,
                            recorded_at=recorded_at)
                conn.execute(
                    "UPDATE settlement_items SET entity_id = ? WHERE seq = ?",
                    (new_entity, int(item["seq"])),
                )

        _assume("MERCHANT", new_merchant_id)
        _assume("AGENT", new_agent)
        # 2) 过户后针对历史老订单的售后退款/争议扣罚改由新商家承担
        conn.execute(
            "UPDATE orders SET liability_merchant_id = ?, liability_agent_id = ? "
            "WHERE store_id = ? AND COALESCE(completed_at, ordered_at) < ?",
            (new_merchant_id, new_agent, store_id, effective_from),
        )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": mode,
    }
