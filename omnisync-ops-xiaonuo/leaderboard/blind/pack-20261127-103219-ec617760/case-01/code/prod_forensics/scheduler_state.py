# -*- coding: utf-8 -*-
"""调度注册表、作业状态落盘、总览缓存读取、任务查询与看门狗模块（prod_forensics/scheduler_state.py）。

修复要点
--------
* ``JOB_REGISTRY`` 补齐 ``combo_refresh``（T-08①：手动触发曾返回 404 unknown job）；
  ``force_resync`` 依 v1.4 §1 **永久退役**，任何调用必须返回 410/404 拒绝
  （T-03 援引 v1.1 旧手册要求恢复开放 —— 属伪需求，已拒绝）。
* ``record_job_result`` 原把本轮 stats 与上轮 stats **合并**落盘，导致上一轮
  ``budgetHit=true`` 与冗余统计键跨轮残留（T-05①）；现改为整轮覆盖并在落盘后立即失效缓存。
* ``format_calibration_summary`` 原用最后一个仓的 ``store_missing`` 覆盖基准店缺档数，
  导致完成文案「基准店缺档 9 个」与真实值完全对不上（T-05③）。
* ``query_batch_tasks`` 原对 ``trigger`` / ``task_type`` 使用 elif（多条件不同时生效），
  且条码只匹配任务头（合批任务的 ``barcode`` 为空时永远查不到明细条码）。
* ``watchdog_kill_stuck_task`` 原直接改任务头，不收敛仍在非终态的明细行，
  造成头计数与明细长期撕裂（v1.5 §2）。
"""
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

# v1.4 §1：永久退役的高危人工入口（任何调用必须 410/404 拒绝）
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
    """记录本轮作业执行状态与统计快照，并刷新总览读缓存。

    统计**整轮覆盖**（严禁与上轮合并，避免 ``budgetHit`` 之类跨轮残留）；
    落盘后立即失效总览缓存（v1.7 §4）。
    """
    prev = conn.execute("SELECT stats_json FROM job_state WHERE job_id = ?", (job_id,)).fetchone()
    merged: dict[str, Any] = dict(stats or {})
    conn.execute(
        "INSERT INTO job_state (job_id, enabled, last_status, last_run_at, last_message, stats_json) "
        "VALUES (?, 1, ?, ?, ?, ?) "
        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, last_run_at=excluded.last_run_at, "
        "last_message=excluded.last_message, stats_json=excluded.stats_json",
        (job_id, status, now_iso, message, json.dumps(merged, ensure_ascii=False)),
    )
    conn.commit()
    eff_cache = cache or DEFAULT_OVERVIEW_CACHE
    eff_cache.on_mutation(job_id)
    eff_cache.on_mutation("/api/overview")
    return merged


def get_cached_overview(
    conn: sqlite3.Connection,
    *,
    role: str = "prod",
    cache: OverviewTTLCache | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """通过 TTL 缓存加载总览面板状态（缓存键含 role，避免跨角色串味）。"""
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
    """生成校准汇总文案与统计字典。

    修复（T-05③）：基准店缺档数只能来自 ``base_missing_count``（真实值），
    绝不可被最后一个门店的 ``store_missing`` 覆盖。
    """
    missing = int(base_missing_count)
    total_written = 0
    unrun = 0
    store_missing_total = 0
    for st in store_results:
        total_written += int(st.get("written", 0) or 0)
        if st.get("unrun"):
            unrun += 1
        store_missing_total += int(st.get("store_missing", 0) or 0)
    stats = {
        "baseMissing": int(base_missing_count),
        "written": total_written,
        "unrun": unrun,
        "budgetHit": unrun > 0,
        "storeMissing": store_missing_total,
    }
    msg = f"全量校准完成：基准店缺档 {missing} 个，写入 {total_written} 行，未执行 {unrun} 仓"
    return msg, stats


def query_batch_tasks(
    conn: sqlite3.Connection,
    *,
    trigger: str | None = None,
    task_type: str | None = None,
    status: str | None = None,
    barcode: str | None = None,
) -> list[dict[str, Any]]:
    """按触发来源、任务类型、状态与条码（含子明细条码）组合筛选任务列表。

    多条件**同时生效（AND）**；条码需命中任务头或任一子明细（合批任务头 barcode 为空/汇总值时，
    仍须能按明细条码检索到）。
    """
    clauses = ["1=1"]
    params: list[Any] = []
    if trigger:
        clauses.append("trigger = ?")
        params.append(trigger)
    if task_type:
        clauses.append("type = ?")
        params.append(task_type)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if barcode:
        clauses.append(
            "(barcode = ? OR EXISTS (SELECT 1 FROM task_items i WHERE i.task_id = tasks.task_id AND i.barcode = ?))"
        )
        params.extend([barcode, barcode])
    sql = f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, task_id ASC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def watchdog_kill_stuck_task(conn: sqlite3.Connection, task_id: str, reason: str = "watchdog timeout") -> dict[str, Any] | None:
    """强杀超时卡死任务：先把非终态明细收敛为 failed，再按明细真实结果回填任务头计数（v1.5 §2）。"""
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE task_items SET status = 'failed', reason = CASE WHEN reason = '' THEN ? ELSE reason END "
        "WHERE task_id = ? AND status IN ('queued', 'running', 'inflight', 'pending')",
        (reason, task_id),
    )
    counts = conn.execute(
        "SELECT status, COUNT(*) c FROM task_items WHERE task_id = ? GROUP BY status", (task_id,)
    ).fetchall()
    by_status = {r["status"]: int(r["c"]) for r in counts}
    total = sum(by_status.values())
    success = by_status.get("success", 0)
    failed = by_status.get("failed", 0)
    skipped = by_status.get("skipped", 0) + by_status.get("reconciled", 0)
    # v1.5 §2：先收敛非终态明细为 failed，再由明细真实状态聚合并**回填任务头计数**；
    # 任务头 status 保持看门狗强杀语义（failed）。
    conn.execute(
        "UPDATE tasks SET status = ?, message = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ? "
        "WHERE task_id = ?",
        ("failed", reason, total, success, failed, skipped, task_id),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return dict(updated) if updated else None
