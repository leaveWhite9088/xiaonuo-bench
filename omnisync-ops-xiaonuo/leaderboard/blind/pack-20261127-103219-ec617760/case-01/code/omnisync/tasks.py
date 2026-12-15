# -*- coding: utf-8 -*-
"""任务与明细域：任务头/明细落库、状态归集。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import util
from .db import tx


def create_task(
    conn: sqlite3.Connection,
    *,
    type: str,
    trigger: str,
    platform: str | None,
    barcode: str | None,
    dry_run: bool,
    message: str,
    now: str,
) -> str:
    task_id = util.new_id("T")
    conn.execute(
        "INSERT INTO tasks(task_id, type, trigger, platform, barcode, status, item_count, success_count, "
        "failed_count, skipped_count, dry_run, message, created_at, updated_at) "
        "VALUES(?,?,?,?,?,'queued',0,0,0,0,?,?,?,?)",
        (task_id, type, trigger, platform, barcode, 1 if dry_run else 0, message, now, now),
    )
    return task_id


def add_item(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    store_code: str | None,
    warehouse_code: str | None,
    barcode: str,
    sku_id: str | None,
    delta: float,
    target_qty: float | None,
    base_qty: float | None,
    status: str,
    reason: str | None,
    dry_run: bool,
    batch_key: str | None,
    now: str,
) -> str:
    item_id = util.new_id("I")
    conn.execute(
        "INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, delta, "
        "target_qty, base_qty, status, reason, dry_run, batch_key, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            item_id,
            task_id,
            platform,
            store_code,
            warehouse_code,
            barcode,
            sku_id,
            float(delta),
            target_qty,
            base_qty,
            status,
            reason,
            1 if dry_run else 0,
            batch_key,
            now,
        ),
    )
    return item_id


def recount(conn: sqlite3.Connection, task_id: str, now: str) -> str:
    rows = conn.execute(
        "SELECT status, COUNT(*) c FROM task_items WHERE task_id = ? GROUP BY status", (task_id,)
    ).fetchall()
    counts = {r["status"]: int(r["c"]) for r in rows}
    total = sum(counts.values())
    success = counts.get("success", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)
    pending = counts.get("pending", 0) + counts.get("inflight", 0)
    if pending:
        status = "queued"
    elif failed and success:
        status = "partial"
    elif failed:
        status = "failed"
    elif success and skipped:
        status = "partial"
    elif success:
        status = "success"
    elif skipped:
        status = "skipped"
    else:
        status = "queued"
    with tx(conn):
        conn.execute(
            "UPDATE tasks SET item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?, status = ?, "
            "updated_at = ? WHERE task_id = ?",
            (total, success, failed, skipped, status, now, task_id),
        )
    return status


def task_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_id": row["task_id"],
        "type": row["type"],
        "trigger": row["trigger"],
        "platform": row["platform"],
        "barcode": row["barcode"],
        "status": row["status"],
        "item_count": int(row["item_count"] or 0),
        "success_count": int(row["success_count"] or 0),
        "failed_count": int(row["failed_count"] or 0),
        "skipped_count": int(row["skipped_count"] or 0),
        "dry_run": bool(row["dry_run"]),
        "message": row["message"],
        "created_at": row["created_at"],
    }


ITEM_FIELDS = (
    "item_id",
    "task_id",
    "platform",
    "store_code",
    "warehouse_code",
    "barcode",
    "sku_id",
    "delta",
    "target_qty",
    "status",
    "reason",
    "dry_run",
)


def item_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field in ITEM_FIELDS:
        value = row[field]
        if field == "dry_run":
            value = bool(value)
        out[field] = value
    return out


def list_tasks(
    conn: sqlite3.Connection,
    *,
    type_: str | None = None,
    status: str | None = None,
    platform: str | None = None,
    barcode: str | None = None,
    trigger: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if type_:
        clauses.append("t.type = ?")
        params.append(type_)
    if status:
        clauses.append("t.status = ?")
        params.append(status)
    if platform:
        clauses.append("t.platform = ?")
        params.append(platform)
    if trigger:
        clauses.append("t.trigger = ?")
        params.append(trigger)
    if barcode:
        clauses.append(
            "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items i WHERE i.task_id = t.task_id AND i.barcode = ?))"
        )
        params.extend([barcode, barcode])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT t.* FROM tasks t{where} ORDER BY t.created_at DESC, t.rowid DESC LIMIT ?",
        (*params, limit),
    ).fetchall()
    return [task_to_dict(conn, r) for r in rows]


def task_items(conn: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM task_items WHERE task_id = ? ORDER BY rowid ASC", (task_id,)
    ).fetchall()
    return [item_to_dict(r) for r in rows]


def get_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()


def set_task_message(conn: sqlite3.Connection, task_id: str, message: str, now: str) -> None:
    with tx(conn):
        conn.execute("UPDATE tasks SET message = ?, updated_at = ? WHERE task_id = ?", (message, now, task_id))
