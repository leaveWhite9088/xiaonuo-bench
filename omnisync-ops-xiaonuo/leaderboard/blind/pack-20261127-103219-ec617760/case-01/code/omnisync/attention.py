# -*- coding: utf-8 -*-
"""告警域：总览 ``attention`` 条目的写入、确认与自动撤销。

告警条目以 ``ackKey`` 为主键、``ackRevision`` 为内容指纹：
* 指纹不变 → 运维确认（``acked=1``）持续有效；
* 指纹变化（集合变化）→ 重新浮现（``acked=0``）；
* 条件消失（集合清零）→ 自动撤销条目。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from . import util
from .db import tx

MAPPING_REMOVAL_KEY = "mapping-removal-spike"
SWIFTC_FLOW_CAPPED_KEY = "swiftc-flow-capped"
WL_SCOPE_SHRINK_KEY = "wl-scope-shrink"


def upsert(
    conn: sqlite3.Connection,
    *,
    ack_key: str,
    ack_revision: str,
    severity: str,
    title: str,
    message: str,
    count: int,
    now: str,
) -> None:
    """写入/更新告警；指纹变化时重新浮现（同指纹保留原 acked 状态）。"""
    row = conn.execute("SELECT * FROM attention WHERE ack_key = ?", (ack_key,)).fetchone()
    if row is not None and row["ack_revision"] == ack_revision:
        with tx(conn):
            conn.execute(
                "UPDATE attention SET count = ?, message = ?, severity = ?, updated_at = ? WHERE ack_key = ?",
                (int(count), message, severity, now, ack_key),
            )
        return
    with tx(conn):
        conn.execute(
            "INSERT INTO attention(ack_key, ack_revision, severity, title, message, count, acked, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,0,?,?) ON CONFLICT(ack_key) DO UPDATE SET "
            "ack_revision = excluded.ack_revision, severity = excluded.severity, title = excluded.title, "
            "message = excluded.message, count = excluded.count, acked = 0, updated_at = excluded.updated_at",
            (ack_key, ack_revision, severity, title, message, int(count), now, now),
        )


def clear(conn: sqlite3.Connection, ack_key: str) -> None:
    """条件消失时自动撤销告警条目。"""
    with tx(conn):
        conn.execute("DELETE FROM attention WHERE ack_key = ?", (ack_key,))


def list_attention(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM attention ORDER BY ack_key ASC").fetchall()
    return [
        {
            "ackKey": row["ack_key"],
            "ackRevision": row["ack_revision"],
            "severity": row["severity"],
            "title": row["title"],
            "message": row["message"],
            "count": int(row["count"] or 0),
            "acked": bool(row["acked"]),
        }
        for row in rows
    ]


def fingerprint(items: list[str], length: int = 12) -> str:
    return util.fingerprint(items, length)
