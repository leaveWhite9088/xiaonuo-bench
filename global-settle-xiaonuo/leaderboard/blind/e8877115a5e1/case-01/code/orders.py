# -*- coding: utf-8 -*-
"""订单仓储：订单行、事件幂等表与乱序事件暂存池。"""
from __future__ import annotations

import json
from typing import Any

from money import ZERO, parse_amount


def find(conn, order_id: str):
    return conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()


def insert(conn, row: dict) -> None:
    columns = list(row.keys())
    placeholders = ", ".join("?" for _ in columns)
    conn.execute(
        f"INSERT INTO orders ({', '.join(columns)}) VALUES ({placeholders})",
        [row[c] for c in columns],
    )


def update_fields(conn, order_id: str, fields: dict) -> None:
    if not fields:
        return
    assignments = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE orders SET {assignments} WHERE order_id = ?",
        [*fields.values(), order_id],
    )


# ------------------------------------------------------------------ 事件幂等
def event_seen(conn, event_id: str | None) -> bool:
    if not event_id:
        return False
    return conn.execute(
        "SELECT 1 FROM event_dedup WHERE event_id = ?", (event_id,)
    ).fetchone() is not None


def mark_event(conn, event_id: str | None, endpoint: str, order_id: str | None, created_at: str) -> None:
    if not event_id:
        return
    conn.execute(
        "INSERT OR REPLACE INTO event_dedup (event_id, endpoint, order_id, created_at) VALUES (?, ?, ?, ?)",
        (event_id, endpoint, order_id, created_at),
    )


# ------------------------------------------------------------------ 乱序暂存
def stage_event(conn, order_id: str, event_type: str, payload: dict, recorded_at: str) -> None:
    conn.execute(
        """INSERT INTO staged_events (order_id, event_type, event_id, payload_json, recorded_at, applied)
           VALUES (?, ?, ?, ?, ?, 0)""",
        (order_id, event_type, payload.get("event_id"),
         json.dumps(payload, ensure_ascii=False), recorded_at),
    )


def take_staged(conn, order_id: str, event_types: tuple[str, ...] | None = None) -> list[Any]:
    """取出并消费该单暂存的乱序事件（按记录时间、到达顺序依次汇合）。

    event_types 用于只取某一类事件：建单时只汇合 complete/cancel，
    完单落账后再汇合早到的退款。
    """
    sql = "SELECT * FROM staged_events WHERE order_id = ? AND applied = 0"
    params: list[Any] = [order_id]
    if event_types:
        sql += f" AND event_type IN ({', '.join('?' for _ in event_types)})"
        params.extend(event_types)
    sql += " ORDER BY COALESCE(recorded_at, '') ASC, id ASC"
    rows = conn.execute(sql, params).fetchall()
    if rows:
        ids = [row["id"] for row in rows]
        conn.execute(
            f"UPDATE staged_events SET applied = 1 WHERE id IN ({', '.join('?' for _ in ids)})",
            ids,
        )
    return rows


def staged_payload(row) -> dict:
    return json.loads(row["payload_json"] or "{}")


def dec_or_zero(value: Any):
    if value is None or value == "":
        return ZERO
    return parse_amount(value, "order", allow_negative=True)
