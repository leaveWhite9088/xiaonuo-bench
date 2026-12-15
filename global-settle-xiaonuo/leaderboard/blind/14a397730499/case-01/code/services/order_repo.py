# -*- coding: utf-8 -*-
"""订单及其结算 / 事件的读取函数（多个服务共用，避免服务之间互相依赖）。"""
from __future__ import annotations

import sqlite3


def load_order(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()


def load_events(
    conn: sqlite3.Connection, order_id: str, event_types: tuple[str, ...] = (), as_of_key: str | None = None,
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM order_events WHERE order_id=?"
    args: list[str] = [order_id]
    if event_types:
        sql += f" AND event_type IN ({','.join('?' * len(event_types))})"
        args.extend(event_types)
    if as_of_key is not None:
        sql += " AND recorded_at<=?"
        args.append(as_of_key)
    return conn.execute(sql + " ORDER BY seq", args).fetchall()


def load_settlement(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row | None:
    """订单的完单 / 取消结算留痕（一单一条）。"""
    return conn.execute("SELECT * FROM settlements WHERE order_id=?", (order_id,)).fetchone()


def load_entry(conn: sqlite3.Connection, entry_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM ledger_entries WHERE entry_id=?", (entry_id,)).fetchone()
