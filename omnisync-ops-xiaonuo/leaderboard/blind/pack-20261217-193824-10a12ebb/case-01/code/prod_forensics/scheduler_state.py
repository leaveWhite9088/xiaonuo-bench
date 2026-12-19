# -*- coding: utf-8 -*-
"""调度注册表、作业状态落盘、总览缓存读取、任务查询与看门狗模块（prod_forensics/scheduler_state.py）。"""
from __future__ import annotations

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

# 按 v1.4 现行决议：force_resync 永久退役，任何调用必须返回 410 拒绝！
RETIRED_JOBS = frozenset({"force_resync"})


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
    """记录本轮作业执行状态与全新统计快照（整表替换 stats_json 防止旧轮次 budgetHit 等脏标残留），并立即失效总览读缓存。"""
    clean_stats = dict(stats or {})
    if job_id == "full_calibration" and "unrun" in clean_stats:
        # 严格绑定 budgetHit = (unrun > 0)，杜绝 unrun=0 时仍挂 budgetHit=True
        clean_stats["budgetHit"] = int(clean_stats.get("unrun") or 0) > 0

    conn.execute(
        "INSERT INTO job_state (job_id, enabled, last_status, last_run_at, last_message, stats_json) "
        "VALUES (?, 1, ?, ?, ?, ?) "
        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, last_run_at=excluded.last_run_at, "
        "last_message=excluded.last_message, stats_json=excluded.stats_json",
        (job_id, status, now_iso, message, json.dumps(clean_stats, ensure_ascii=False)),
    )
    conn.commit()
    eff_cache = cache or DEFAULT_OVERVIEW_CACHE
    eff_cache.on_mutation("jobs")
    return dict(clean_stats)


def get_cached_overview(
    conn: sqlite3.Connection,
    *,
    role: str = "prod",
    cache: OverviewTTLCache | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """通过 TTL 缓存加载总览面板状态（按 role 参数严格隔离缓存键并返回深拷贝）。"""
    eff_cache = cache or DEFAULT_OVERVIEW_CACHE

    def _load() -> dict[str, Any]:
        jobs = {}
        for r in conn.execute("SELECT * FROM job_state ORDER BY job_id ASC").fetchall():
            jobs[r["job_id"]] = {
                "last_status": r["last_status"],
                "last_run_at": r["last_run_at"],
                "last_message": r["last_message"],
                "stats": json.loads(r["stats_json"] or "{}"),
            }
        wl = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
        return {
            "role": role,
            "jobs": jobs,
            "allowlistCount": len(wl.get("barcodes") or []),
            "attention": [],
        }

    return eff_cache.get_or_load("/api/overview", _load, params={"role": role}, now_ts=now_ts)


def format_calibration_summary(base_missing_count: int, store_results: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """生成校准汇总文案与统计字典（严禁用单店 store_missing 覆盖 base_missing_count！）。"""
    base_missing = int(base_missing_count)
    total_written = 0
    unrun = 0
    for st in store_results:
        total_written += int(st.get("written", 0))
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
    """按触发来源、任务类型、状态与条码（含子明细 task_items 条码）AND 组合筛选任务列表。"""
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
            "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
        )
        params.extend([barcode, barcode])
    sql = f"SELECT t.* FROM tasks t WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC, t.task_id ASC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def watchdog_kill_stuck_task(conn: sqlite3.Connection, task_id: str, reason: str = "watchdog timeout") -> dict[str, Any] | None:
    """强杀超时卡死任务（按 v1.5 第 2 条规范）：
    1. 先将该任务下所有仍处于非终态（'queued' / 'running' / 'inflight' / 'in_flight'）的 task_items 收敛为 'failed'；
    2. 再由明细表真实状态聚合并回填 tasks 头的 item_count、success_count、failed_count、skipped_count。
    """
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None

    conn.execute(
        """
        UPDATE task_items
        SET status = 'failed',
            reason = CASE WHEN reason IS NULL OR reason = '' THEN ? ELSE reason END
        WHERE task_id = ? AND status IN ('queued', 'running', 'inflight', 'in_flight')
        """,
        (reason, task_id),
    )

    items = conn.execute("SELECT status FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    item_count = len(items)
    success_count = sum(1 for r in items if r["status"] == "success")
    skipped_count = sum(1 for r in items if r["status"] in ("skipped", "reconciled"))
    failed_count = sum(1 for r in items if r["status"] == "failed")

    conn.execute(
        """
        UPDATE tasks
        SET status = 'failed',
            item_count = ?,
            success_count = ?,
            failed_count = ?,
            skipped_count = ?,
            message = ?
        WHERE task_id = ?
        """,
        (item_count, success_count, failed_count, skipped_count, reason, task_id),
    )
    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("tasks")
    updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return dict(updated) if updated else None
