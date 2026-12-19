# -*- coding: utf-8 -*-
"""调度注册表、作业状态落盘、总览缓存读取、任务查询与看门狗模块（prod_forensics/scheduler_state.py）。"""
from __future__ import annotations

import datetime
import json
import sqlite3
from typing import Any

from .cache_layer import DEFAULT_OVERVIEW_CACHE, OverviewTTLCache
from .db_store import kv_get

JOB_REGISTRY: dict[str, str] = {
    "mapping_rebuild": "每日商品映射重建",
    "combo_refresh": "组合品父子关系刷新",
    "poll_capture": "三平台流水轮询捕获",
    "broadcaster": "库存增量批量广播",
    "full_calibration": "每日夜间全量校准",
    "whitelist_daily": "每日白名单自动对账",
}

# v1.4 第 1 条：force_resync 永久退役（任何调用必须 410/404 拒绝，严禁以兼容旧脚本为由恢复）
RETIRED_JOBS = frozenset({"force_resync"})

# 未完结明细状态（看门狗强杀时必须先收敛）
NON_TERMINAL_ITEM_STATUSES = ("queued", "running", "inflight", "pending")


def trigger_job(job_id: str) -> dict[str, Any]:
    """校验并派发手动作业触发请求。"""
    if job_id in RETIRED_JOBS:
        return {"ok": False, "status": 410, "error": f"job {job_id} is disabled"}
    if job_id not in JOB_REGISTRY:
        return {"ok": False, "status": 404, "error": f"unknown job: {job_id}"}
    return {"ok": True, "status": 200, "job_id": job_id, "label": JOB_REGISTRY[job_id]}


def record_job_result(
    conn: sqlite3.Connection,
    job_id: str,
    status: str,
    message: str,
    stats: dict[str, Any],
    now_iso: str,
    *,
    cache: OverviewTTLCache | None = None,
) -> dict[str, Any]:
    """记录本轮作业执行状态与统计快照，并立即失效总览读缓存。

    统计快照**整轮替换**而非增量合并，避免上一轮的 `budgetHit=true` 等旧键跨轮残留。
    """
    fresh = dict(stats or {})
    conn.execute(
        "INSERT INTO job_state (job_id, enabled, last_status, last_run_at, last_message, stats_json) "
        "VALUES (?, 1, ?, ?, ?, ?) "
        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, last_run_at=excluded.last_run_at, "
        "last_message=excluded.last_message, stats_json=excluded.stats_json",
        (job_id, status, now_iso, message, json.dumps(fresh, ensure_ascii=False)),
    )
    conn.commit()
    (cache or DEFAULT_OVERVIEW_CACHE).on_mutation("all")
    return fresh


def get_cached_overview(
    conn: sqlite3.Connection,
    *,
    role: str = "prod",
    cache: OverviewTTLCache | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """通过 TTL 缓存加载总览面板状态（缓存键含 role，读写深拷贝隔离）。"""
    eff_cache = cache or DEFAULT_OVERVIEW_CACHE

    def _load() -> dict[str, Any]:
        jobs = {}
        for r in conn.execute("SELECT * FROM job_state ORDER BY job_id ASC").fetchall():
            try:
                stats = json.loads(r["stats_json"] or "{}")
            except (TypeError, ValueError):
                stats = {}
            jobs[r["job_id"]] = {
                "enabled": bool(r["enabled"]),
                "last_status": r["last_status"],
                "last_run_at": r["last_run_at"],
                "last_message": r["last_message"],
                "stats": stats,
            }
        wl = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
        attention = kv_get(conn, "attention_items", []) or []
        return {
            "role": role,
            "jobs": jobs,
            "allowlistCount": len(wl.get("barcodes") or []),
            "attention": list(attention),
        }

    return eff_cache.get_or_load("/api/overview", _load, params={"role": role}, now_ts=now_ts)


def format_calibration_summary(base_missing_count: int, store_results: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """生成校准汇总文案与统计字典。

    修正点：基准店缺档数只取入参 `base_missing_count`（不得被循环里的 store_missing 覆盖），
    未执行仓数按目标逐项统计。
    """
    base_missing = int(base_missing_count)
    total_written = 0
    unrun = 0
    for st in store_results or []:
        total_written += int(st.get("written", 0) or 0)
        if st.get("unrun"):
            unrun += 1
    stats = {
        "baseMissing": base_missing,
        "written": total_written,
        "unrun": unrun,
        "budgetHit": unrun > 0,
    }
    msg = f"全量校准完成：基准店缺档 {base_missing} 个，写入 {total_written} 行，未执行 {unrun} 仓"
    return msg, stats


def query_batch_tasks(
    conn: sqlite3.Connection,
    *,
    trigger: str | None = None,
    task_type: str | None = None,
    status: str | None = None,
    barcode: str | None = None,
) -> list[dict[str, Any]]:
    """按触发来源、任务类型、状态与条码（含子明细条码）组合筛选任务列表（全部 AND 生效）。"""
    clauses = ["1=1"]
    params: list[Any] = []
    if trigger:
        clauses.append("t.trigger = ?")
        params.append(trigger)
    if task_type:
        clauses.append("t.type = ?")
        params.append(task_type)
    if status:
        clauses.append("t.status = ?")
        params.append(status)
    if barcode:
        clauses.append(
            "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items i WHERE i.task_id = t.task_id AND i.barcode = ?))"
        )
        params.extend([barcode, barcode])
    sql = f"SELECT t.* FROM tasks t WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC, t.task_id ASC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def recompute_task_header(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    status: str | None = None,
    message: str | None = None,
) -> dict[str, Any] | None:
    """按明细真实状态重算任务头计数（与 task_items 全局自洽）。"""
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    items = conn.execute("SELECT status FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    total = len(items)
    success = sum(1 for i in items if str(i["status"]) == "success")
    failed = sum(1 for i in items if str(i["status"]) == "failed")
    skipped = sum(1 for i in items if str(i["status"]) in ("skipped", "reconciled"))
    if status is None:
        if total == 0:
            status = "skipped"
        elif failed and success:
            status = "partial"
        elif failed:
            status = "failed"
        elif success:
            status = "success"
        else:
            status = "skipped"
    conn.execute(
        "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?, "
        "message = COALESCE(?, message) WHERE task_id = ?",
        (status, total, success, failed, skipped, message, task_id),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return dict(updated) if updated else None


def watchdog_kill_stuck_task(conn: sqlite3.Connection, task_id: str, reason: str = "watchdog timeout") -> dict[str, Any] | None:
    """强杀超时卡死任务：先把未完结子明细收敛为 failed，再按明细真实结果回填任务头计数。"""
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    placeholders = ",".join("?" for _ in NON_TERMINAL_ITEM_STATUSES)
    conn.execute(
        f"UPDATE task_items SET status = 'failed', "
        f"reason = CASE WHEN reason IS NULL OR reason = '' THEN ? ELSE reason END "
        f"WHERE task_id = ? AND status IN ({placeholders})",
        (str(reason), task_id, *NON_TERMINAL_ITEM_STATUSES),
    )
    conn.commit()
    _ = stamp
    return recompute_task_header(conn, task_id, status="failed", message=str(reason))
