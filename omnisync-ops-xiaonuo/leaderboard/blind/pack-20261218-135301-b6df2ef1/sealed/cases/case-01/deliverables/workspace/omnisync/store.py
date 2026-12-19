# -*- coding: utf-8 -*-
"""配置 / 门店同步组 / 写白名单 / 告警 / 任务查询 等运维数据面。"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from .db import all_rows, one, tx
from .util import fmt_iso, to_bool, to_int, uniq

PLATFORMS = ("cloudx", "riverb", "swiftc")
BROADCAST_MODES = ("strict", "legacy")
TASK_STATUSES = ("queued", "running", "success", "partial", "failed", "skipped")


class ApiError(Exception):
    """业务校验错误（映射为 HTTP 4xx + {"code": ..., "error": ...}）。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


# --------------------------------------------------------------------------
# 运行配置
# --------------------------------------------------------------------------
def get_config(conn) -> dict[str, Any]:
    row = one(conn, "SELECT broadcast_mode, dry_run FROM app_config WHERE id = 1")
    if row is None:
        return {"broadcast_mode": "strict", "dry_run": False}
    return {"broadcast_mode": str(row["broadcast_mode"]), "dry_run": bool(row["dry_run"])}


def update_config(conn, payload: dict[str, Any]) -> dict[str, Any]:
    current = get_config(conn)
    mode = current["broadcast_mode"]
    dry = current["dry_run"]
    if "broadcast_mode" in payload and payload["broadcast_mode"] is not None:
        mode = str(payload["broadcast_mode"]).strip().lower()
        if mode not in BROADCAST_MODES:
            raise ApiError(400, f"非法 broadcast_mode: {payload['broadcast_mode']}")
    if "dry_run" in payload and payload["dry_run"] is not None:
        dry = to_bool(payload["dry_run"])
    with tx(conn):
        conn.execute(
            "UPDATE app_config SET broadcast_mode = ?, dry_run = ? WHERE id = 1",
            (mode, 1 if dry else 0),
        )
    return get_config(conn)


# --------------------------------------------------------------------------
# 门店同步组
# --------------------------------------------------------------------------
def _store_row(row) -> dict[str, Any]:
    return {
        "store_code": row["store_code"],
        "platform": row["platform"],
        "store_name": row["store_name"],
        "warehouse_code": row["warehouse_code"],
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": row["added_at"],
    }


def list_store_groups(conn) -> list[dict[str, Any]]:
    rows = all_rows(conn, "SELECT * FROM store_groups ORDER BY platform, store_code")
    return [_store_row(r) for r in rows]


def get_store_group(conn, store_code: str):
    return one(conn, "SELECT * FROM store_groups WHERE store_code = ?", (store_code,))


def _validate_platform(platform: Any) -> str:
    value = str(platform or "").strip().lower()
    if value not in PLATFORMS:
        raise ApiError(400, f"非法 platform: {platform}")
    return value


def _ensure_base_uniqueness(conn, store_code: str, platform: str, is_base: bool) -> None:
    if not is_base:
        return
    if platform != "riverb":
        raise ApiError(400, "只有 riverb（百川）平台门店允许设为基准店")
    other = one(
        conn,
        "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
        (store_code,),
    )
    if other is not None:
        raise ApiError(400, f"已存在基准店 {other['store_code']}，请先取消原基准店")


def create_store_group(conn, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    store_code = str(payload.get("store_code") or "").strip()
    if not store_code:
        raise ApiError(400, "store_code 必填")
    platform = _validate_platform(payload.get("platform"))
    store_name = payload.get("store_name")
    warehouse_code = payload.get("warehouse_code")
    if warehouse_code is not None:
        warehouse_code = str(warehouse_code).strip() or None
    is_base = to_bool(payload.get("is_base", False))
    excluded = to_bool(payload.get("excluded", False))
    added_at = payload.get("added_at")
    added_at = str(added_at).strip() if added_at else fmt_iso(now)

    if get_store_group(conn, store_code) is not None:
        raise ApiError(409, f"门店已存在: {store_code}")
    _ensure_base_uniqueness(conn, store_code, platform, is_base)
    with tx(conn):
        conn.execute(
            "INSERT INTO store_groups (store_code, platform, store_name, warehouse_code, is_base, excluded, added_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                store_code,
                platform,
                None if store_name is None else str(store_name),
                warehouse_code,
                1 if is_base else 0,
                1 if excluded else 0,
                added_at,
                fmt_iso(now),
            ),
        )
    return _store_row(get_store_group(conn, store_code))


def patch_store_group(conn, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    row = get_store_group(conn, store_code)
    if row is None:
        raise ApiError(404, f"门店不存在: {store_code}")
    if "added_at" in payload and payload.get("added_at") is not None:
        new_added_at = str(payload.get("added_at")).strip()
        if new_added_at != str(row["added_at"] or "").strip():
            raise ApiError(400, "added_at 为计费只读字段，禁止修改")
    updates: dict[str, Any] = {}
    if "store_name" in payload:
        updates["store_name"] = None if payload["store_name"] is None else str(payload["store_name"])
    if "warehouse_code" in payload:
        wh = payload["warehouse_code"]
        updates["warehouse_code"] = None if wh is None else (str(wh).strip() or None)
    if "is_base" in payload:
        updates["is_base"] = 1 if to_bool(payload["is_base"]) else 0
    if "excluded" in payload:
        updates["excluded"] = 1 if to_bool(payload["excluded"]) else 0

    is_base = bool(updates.get("is_base", row["is_base"]))
    if is_base:
        _ensure_base_uniqueness(conn, store_code, str(row["platform"]), True)
    if updates:
        columns = ", ".join(f"{k} = ?" for k in updates)
        with tx(conn):
            conn.execute(
                f"UPDATE store_groups SET {columns} WHERE store_code = ?",
                (*updates.values(), store_code),
            )
    return _store_row(get_store_group(conn, store_code))


def base_store(conn):
    return one(
        conn,
        "SELECT * FROM store_groups WHERE platform = 'riverb' AND is_base = 1 AND excluded = 0 "
        "ORDER BY store_code LIMIT 1",
    )


def active_targets(conn) -> dict[str, dict[str, Any]]:
    """按平台汇总「活跃写入目标」（共享仓去重 + 排除 excluded 门店）。

    - riverb：目标码 = warehouse_code 或 store_code（共享仓只算一次）
    - cloudx / swiftc：目标码 = store_code
    """
    rows = all_rows(
        conn,
        "SELECT * FROM store_groups WHERE excluded = 0 ORDER BY platform, store_code",
    )
    targets: dict[str, dict[str, Any]] = {"cloudx": {}, "riverb": {}, "swiftc": {}}
    for row in rows:
        platform = str(row["platform"])
        if platform not in targets:
            continue
        if platform == "riverb":
            code = str(row["warehouse_code"] or row["store_code"])
        else:
            code = str(row["store_code"])
        if code in targets[platform]:
            continue
        targets[platform][code] = {
            "target_code": code,
            "platform": platform,
            "store_code": row["store_code"],
            "warehouse_code": row["warehouse_code"],
        }
    return targets


def active_cloudx_stores(conn) -> list[str]:
    rows = all_rows(
        conn,
        "SELECT store_code FROM store_groups WHERE platform = 'cloudx' AND excluded = 0 ORDER BY store_code",
    )
    return [str(r["store_code"]) for r in rows]


def active_swiftc_stores(conn) -> list[str]:
    rows = all_rows(
        conn,
        "SELECT store_code FROM store_groups WHERE platform = 'swiftc' AND excluded = 0 ORDER BY store_code",
    )
    return [str(r["store_code"]) for r in rows]


# --------------------------------------------------------------------------
# 写白名单（灰度）
# --------------------------------------------------------------------------
def get_allowlist(conn) -> dict[str, Any]:
    rows = all_rows(conn, "SELECT barcode FROM write_allowlist ORDER BY barcode")
    meta = one(conn, "SELECT operator, updated_at FROM allowlist_meta WHERE id = 1")
    barcodes = [str(r["barcode"]) for r in rows]
    return {
        "barcodes": barcodes,
        "count": len(barcodes),
        "updated_at": meta["updated_at"] if meta is not None else None,
        "operator": meta["operator"] if meta is not None else None,
    }


def allowlist_set(conn) -> set[str]:
    return {str(r["barcode"]) for r in all_rows(conn, "SELECT barcode FROM write_allowlist")}


def set_allowlist(conn, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    barcodes = payload.get("barcodes")
    if not isinstance(barcodes, list):
        raise ApiError(400, "barcodes 必须为字符串数组")
    cleaned = sorted({str(b).strip() for b in barcodes if str(b).strip()})
    operator = payload.get("operator")
    operator = None if operator is None else str(operator)
    stamp = fmt_iso(now)
    with tx(conn):
        conn.execute("DELETE FROM write_allowlist")
        for barcode in cleaned:
            conn.execute(
                "INSERT OR IGNORE INTO write_allowlist (barcode, added_at) VALUES (?, ?)",
                (barcode, stamp),
            )
        conn.execute(
            "UPDATE allowlist_meta SET operator = ?, updated_at = ? WHERE id = 1",
            (operator, stamp),
        )
    return get_allowlist(conn)


# --------------------------------------------------------------------------
# 告警（attention）
# --------------------------------------------------------------------------
def upsert_attention(
    conn,
    ack_key: str,
    ack_revision: str,
    severity: str,
    title: str,
    message: str,
    count: int,
    payload: dict[str, Any] | None,
    now: datetime,
) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE attention SET active = 0 WHERE ack_key = ? AND ack_revision != ?",
            (ack_key, ack_revision),
        )
        existing = one(
            conn,
            "SELECT id FROM attention WHERE ack_key = ? AND ack_revision = ?",
            (ack_key, ack_revision),
        )
        if existing is None:
            conn.execute(
                "INSERT INTO attention (ack_key, ack_revision, severity, title, message, count, payload, active, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    ack_key,
                    ack_revision,
                    severity,
                    title,
                    message,
                    int(count),
                    json.dumps(payload or {}, ensure_ascii=False),
                    fmt_iso(now),
                ),
            )
        else:
            conn.execute(
                "UPDATE attention SET severity = ?, title = ?, message = ?, count = ?, payload = ?, active = 1 WHERE id = ?",
                (severity, title, message, int(count), json.dumps(payload or {}, ensure_ascii=False), existing["id"]),
            )


def clear_attention(conn, ack_key: str) -> None:
    with tx(conn):
        conn.execute("UPDATE attention SET active = 0 WHERE ack_key = ?", (ack_key,))


def list_attention(conn) -> list[dict[str, Any]]:
    rows = all_rows(conn, "SELECT * FROM attention WHERE active = 1 ORDER BY id DESC")
    acked = {
        (str(r["ack_key"]), str(r["ack_revision"]))
        for r in all_rows(conn, "SELECT ack_key, ack_revision FROM attention_acks")
    }
    items: list[dict[str, Any]] = []
    for row in rows:
        key = str(row["ack_key"])
        rev = str(row["ack_revision"])
        items.append(
            {
                "ackKey": key,
                "ackRevision": rev,
                "severity": row["severity"],
                "title": row["title"],
                "message": row["message"],
                "count": int(row["count"]),
                "acked": (key, rev) in acked,
            }
        )
    return items


def ack_attention(conn, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    ack_key = str(payload.get("ackKey") or "").strip()
    ack_revision = str(payload.get("ackRevision") or "").strip()
    if not ack_key:
        raise ApiError(400, "ackKey 必填")
    with tx(conn):
        conn.execute(
            "INSERT INTO attention_acks (ack_key, ack_revision, acked_at) VALUES (?, ?, ?) "
            "ON CONFLICT(ack_key, ack_revision) DO UPDATE SET acked_at = excluded.acked_at",
            (ack_key, ack_revision, fmt_iso(now)),
        )
    return {"ackKey": ack_key, "ackRevision": ack_revision, "acked": True}


# --------------------------------------------------------------------------
# Job 台账
# --------------------------------------------------------------------------
def job_state(conn) -> dict[str, dict[str, Any]]:
    rows = all_rows(conn, "SELECT * FROM jobs ORDER BY job_id")
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        stats: dict[str, Any] = {}
        if row["stats"]:
            try:
                parsed = json.loads(row["stats"])
                if isinstance(parsed, dict):
                    stats = parsed
            except (TypeError, ValueError):
                stats = {}
        out[str(row["job_id"])] = {
            "job_id": str(row["job_id"]),
            "enabled": bool(row["enabled"]),
            "last_status": str(row["last_status"]),
            "last_run_at": row["last_run_at"],
            "last_message": row["last_message"] or "",
            "stats": stats,
        }
    return out


def is_paused(conn, job_id: str) -> bool:
    row = one(conn, "SELECT enabled FROM jobs WHERE job_id = ?", (job_id,))
    return row is not None and not bool(row["enabled"])


def set_job_paused(conn, job_id: str, paused: bool) -> None:
    with tx(conn):
        conn.execute("UPDATE jobs SET enabled = ? WHERE job_id = ?", (0 if paused else 1, job_id))


def record_job_run(
    conn,
    job_id: str,
    status: str,
    message: str,
    stats: dict[str, Any],
    now: datetime,
) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET last_status = ?, last_run_at = ?, last_message = ?, stats = ? WHERE job_id = ?",
            (
                status,
                fmt_iso(now),
                message,
                json.dumps(stats, ensure_ascii=False, default=str),
                job_id,
            ),
        )


# --------------------------------------------------------------------------
# 任务（tasks / task_items）查询
# --------------------------------------------------------------------------
def task_summary(conn, row) -> dict[str, Any]:
    return {
        "task_id": row["task_id"],
        "type": row["type"],
        "trigger": row["trigger"],
        "platform": row["platform"],
        "barcode": row["barcode"],
        "status": row["status"],
        "item_count": int(row["item_count"]),
        "success_count": int(row["success_count"]),
        "failed_count": int(row["failed_count"]),
        "skipped_count": int(row["skipped_count"]),
        "dry_run": bool(row["dry_run"]),
        "message": row["message"] or "",
        "created_at": row["created_at"],
    }


def list_tasks(conn, params: dict[str, list[str]]) -> list[dict[str, Any]]:
    clauses: list[str] = []
    args: list[Any] = []

    def first(name: str) -> str | None:
        values = params.get(name)
        if not values:
            return None
        value = str(values[0]).strip()
        return value or None

    task_type = first("type")
    if task_type:
        clauses.append("t.type = ?")
        args.append(task_type)
    status = first("status")
    if status:
        clauses.append("t.status = ?")
        args.append(status)
    platform = first("platform")
    if platform:
        clauses.append("t.platform = ?")
        args.append(platform)
    trigger = first("trigger")
    if trigger:
        clauses.append("t.trigger = ?")
        args.append(trigger)
    barcode = first("barcode")
    if barcode:
        clauses.append(
            "(t.barcode = ? OR t.barcode LIKE ? OR EXISTS ("
            "SELECT 1 FROM task_items i WHERE i.task_id = t.task_id AND i.barcode = ?))"
        )
        args.extend([barcode, f"%{barcode}%", barcode])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = all_rows(conn, f"SELECT t.* FROM tasks t{where} ORDER BY t.created_at DESC, t.task_id DESC", tuple(args))
    return [task_summary(conn, r) for r in rows]


def task_row(conn, task_id: str):
    return one(conn, "SELECT * FROM tasks WHERE task_id = ?", (task_id,))


def list_task_items(conn, task_id: str) -> list[dict[str, Any]]:
    rows = all_rows(conn, "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id", (task_id,))
    items: list[dict[str, Any]] = []
    for row in rows:
        items.append(
            {
                "item_id": int(row["item_id"]),
                "task_id": row["task_id"],
                "platform": row["platform"],
                "store_code": row["store_code"],
                "warehouse_code": row["warehouse_code"],
                "barcode": row["barcode"],
                "sku_id": row["sku_id"],
                "delta": row["delta"],
                "target_qty": row["target_qty"],
                "status": row["status"],
                "reason": row["reason"] or "",
                "dry_run": bool(row["dry_run"]),
            }
        )
    return items


def create_task(
    conn,
    task_id: str,
    task_type: str,
    trigger: str,
    platform: str | None,
    barcode: str | None,
    now: datetime,
) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO tasks (task_id, type, trigger, platform, barcode, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
            (task_id, task_type, trigger, platform, barcode, fmt_iso(now), fmt_iso(now)),
        )


def refresh_task_counts(conn, task_id: str, now: datetime) -> dict[str, Any]:
    rows = all_rows(conn, "SELECT status, dry_run FROM task_items WHERE task_id = ?", (task_id,))
    item_count = len(rows)
    success = sum(1 for r in rows if r["status"] == "success")
    failed = sum(1 for r in rows if r["status"] == "failed")
    skipped = sum(1 for r in rows if r["status"] == "skipped")
    dry_run = 1 if rows and all(bool(r["dry_run"]) for r in rows) else 0
    if item_count == 0:
        status = "skipped"
    elif failed == 0 and success > 0:
        status = "success"
    elif failed == 0 and success == 0:
        status = "skipped"
    elif success == 0:
        status = "failed"
    else:
        status = "partial"
    with tx(conn):
        conn.execute(
            "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, "
            "skipped_count = ?, dry_run = ?, updated_at = ? WHERE task_id = ?",
            (status, item_count, success, failed, skipped, dry_run, fmt_iso(now), task_id),
        )
    row = task_row(conn, task_id)
    return task_summary(conn, row)


# --------------------------------------------------------------------------
# 总览
# --------------------------------------------------------------------------
def sku_scope_stats(conn) -> dict[str, int]:
    row = one(
        conn,
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(CASE WHEN in_riverb = 1 THEN 1 ELSE 0 END), 0) AS riverb, "
        "COALESCE(SUM(CASE WHEN in_swiftc = 1 THEN 1 ELSE 0 END), 0) AS swiftc, "
        "COALESCE(SUM(CASE WHEN in_riverb = 1 AND in_swiftc = 1 AND in_cloudx = 1 THEN 1 ELSE 0 END), 0) AS allthree "
        "FROM sku_mapping WHERE in_riverb = 1 OR in_swiftc = 1",
    )
    if row is None:
        return {"total": 0, "riverbTagged": 0, "swiftcTagged": 0, "allThree": 0}
    return {
        "total": int(row["total"] or 0),
        "riverbTagged": int(row["riverb"] or 0),
        "swiftcTagged": int(row["swiftc"] or 0),
        "allThree": int(row["allthree"] or 0),
    }


def overview(conn, role: str) -> dict[str, Any]:
    allow = get_allowlist(conn)
    return {
        "role": role,
        "jobs": job_state(conn),
        "skuScope": sku_scope_stats(conn),
        "allowlistCount": int(allow["count"]),
        "attention": list_attention(conn),
    }


def scope_set(conn) -> set[str]:
    return {str(r["barcode"]) for r in all_rows(conn, "SELECT barcode FROM sync_scope")}


def mapping_rows(conn) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in all_rows(conn, "SELECT * FROM sku_mapping"):
        out[str(row["barcode"])] = dict(row)
    return out


def combo_children(conn) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for row in all_rows(conn, "SELECT * FROM combo_relations"):
        out.setdefault(str(row["parent_barcode"]), []).append(dict(row))
    return out


def combo_parent_set(conn) -> set[str]:
    return {str(r["parent_barcode"]) for r in all_rows(conn, "SELECT DISTINCT parent_barcode FROM combo_relations")} | {
        str(r["barcode"]) for r in all_rows(conn, "SELECT barcode FROM sku_mapping WHERE is_combo_parent = 1")
    }


def ledger_rows(conn, limit: int = 500) -> list[dict[str, Any]]:
    rows = all_rows(
        conn,
        "SELECT * FROM write_ledger ORDER BY id DESC LIMIT ?",
        (int(limit),),
    )
    return [
        {
            "id": int(r["id"]),
            "platform": r["platform"],
            "target_code": r["target_code"],
            "barcode": r["barcode"],
            "delta": r["delta"],
            "target_qty": r["target_qty"],
            "dry_run": bool(r["dry_run"]),
            "consumed": bool(r["consumed"]),
            "task_id": r["task_id"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


__all__ = [
    "ApiError",
    "PLATFORMS",
    "active_targets",
    "active_cloudx_stores",
    "active_swiftc_stores",
    "ack_attention",
    "allowlist_set",
    "base_store",
    "clear_attention",
    "combo_children",
    "combo_parent_set",
    "create_store_group",
    "create_task",
    "get_allowlist",
    "get_config",
    "get_store_group",
    "is_paused",
    "job_state",
    "ledger_rows",
    "list_attention",
    "list_store_groups",
    "list_task_items",
    "list_tasks",
    "mapping_rows",
    "overview",
    "patch_store_group",
    "record_job_run",
    "refresh_task_counts",
    "scope_set",
    "set_allowlist",
    "set_job_paused",
    "sku_scope_stats",
    "task_row",
    "task_summary",
    "update_config",
    "upsert_attention",
    "to_int",
    "uniq",
]
