# -*- coding: utf-8 -*-
"""写台账域：``write_ledger`` 回声对账 + ``write_intent`` 在途写意图。

两条防线缺一不可：
1. **平台特征标记**（平台侧 remark/operator 特征）——见 :mod:`omnisync.poll`；
2. **我方写入台账逐笔对账消费**——本模块负责：捕获流水若命中一条
   ``dry_run=0 且 consumed=0`` 的真写台账（同平台、同目标、同条码、同方向/变动量），
   则按回声单次剔除并把该台账标记为 ``consumed=1``。
   演练台账（``dry_run=1``）永不参与匹配，绝不吞掉真实流水。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from . import util
from .db import tx

EPS = 1e-6


def record_write(
    conn: sqlite3.Connection,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    delta: float,
    target_qty: float | None,
    dry_run: bool,
    task_id: str | None,
    item_id: str | None,
    now: str,
) -> int:
    cur = conn.execute(
        "INSERT INTO write_ledger(platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) "
        "VALUES(?,?,?,?,?,?,0,?,?,?)",
        (platform, target_code, barcode, float(delta), target_qty, 1 if dry_run else 0, task_id, item_id, now),
    )
    return int(cur.lastrowid)


def find_unconsumed_ledger(
    conn: sqlite3.Connection,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    delta: float,
) -> sqlite3.Row | None:
    """查找可消费的真写台账（真写 + 未消费 + 同平台同目标同条码同变动量）。"""
    rows = conn.execute(
        "SELECT * FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? "
        "AND dry_run = 0 AND consumed = 0 ORDER BY id ASC",
        (platform, target_code, barcode),
    ).fetchall()
    for row in rows:
        if abs(float(row["delta"] or 0.0) - float(delta)) <= EPS:
            return row
    return None


def consume_ledger(conn: sqlite3.Connection, ledger_id: int, now: str) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE write_ledger SET consumed = 1 WHERE id = ? AND consumed = 0 AND dry_run = 0",
            (ledger_id,),
        )


def list_ledger(conn: sqlite3.Connection, limit: int = 500) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM write_ledger ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [
        {
            "id": row["id"],
            "platform": row["platform"],
            "target_code": row["target_code"],
            "barcode": row["barcode"],
            "delta": float(row["delta"] or 0.0),
            "target_qty": row["target_qty"],
            "dry_run": bool(row["dry_run"]),
            "consumed": bool(row["consumed"]),
            "task_id": row["task_id"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


# --------------------------------------------------------------------------
# 在途写意图（崩溃恢复基石）
# --------------------------------------------------------------------------
def create_intent(
    conn: sqlite3.Connection,
    *,
    task_id: str | None,
    item_id: str | None,
    platform: str,
    target_code: str,
    barcode: str,
    sku_id: str | None,
    delta: float,
    target_qty: float | None,
    base_qty: float | None,
    dry_run: bool,
    now: str,
) -> int:
    cur = conn.execute(
        "INSERT INTO write_intent(task_id, item_id, platform, target_code, barcode, sku_id, delta, target_qty, "
        "base_qty, dry_run, state, reason, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            task_id,
            item_id,
            platform,
            target_code,
            barcode,
            sku_id,
            float(delta),
            target_qty,
            base_qty,
            1 if dry_run else 0,
            "pending",
            None,
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


def update_intent(
    conn: sqlite3.Connection, intent_id: int, state: str, reason: str | None = None, now: str | None = None
) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE write_intent SET state = ?, reason = ?, updated_at = ? WHERE id = ?",
            (state, reason, now or util.now_iso(), intent_id),
        )


def set_intent_target(
    conn: sqlite3.Connection, intent_id: int, target_qty: float, base_qty: float | None, now: str
) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE write_intent SET target_qty = ?, base_qty = ?, updated_at = ? WHERE id = ?",
            (float(target_qty), base_qty, now, intent_id),
        )


def open_intents(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM write_intent WHERE state IN ('pending','unknown','inflight') ORDER BY id ASC"
    ).fetchall()


def get_intent(conn: sqlite3.Connection, intent_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM write_intent WHERE id = ?", (intent_id,)).fetchone()


def intent_for_item(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM write_intent WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item_id,)
    ).fetchone()


def list_intents(conn: sqlite3.Connection, limit: int = 500) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM write_intent ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [
        {
            "id": row["id"],
            "task_id": row["task_id"],
            "item_id": row["item_id"],
            "platform": row["platform"],
            "target_code": row["target_code"],
            "barcode": row["barcode"],
            "delta": float(row["delta"] or 0.0),
            "target_qty": row["target_qty"],
            "base_qty": row["base_qty"],
            "dry_run": bool(row["dry_run"]),
            "state": row["state"],
            "reason": row["reason"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]
