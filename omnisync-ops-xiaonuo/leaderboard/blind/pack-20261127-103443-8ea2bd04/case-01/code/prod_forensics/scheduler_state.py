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
    "poll_capture": "三平台流水轮询捕获",
    "broadcaster": "库存增量批量广播",
    "full_calibration": "每日夜间全量校准",
    "whitelist_daily": "每日白名单自动对账",
}

RETIRED_JOBS = frozenset({"force_resync"})


def trigger_job(job_id: str) -> dict[str, Any]:
    """校验并派发手动作业触发请求。

    force_resync 已在制度 v1.4 退役，必须继续 410；未知作业 404（不得复活退役作业）。
    """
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

    关键修复：
    - 每轮 stats 整包替换而非与上一轮 merge，杜绝 budgetHit / 旧冗余键跨轮残留；
    - 落盘后调用 cache.on_mutation() 立即失效，避免总览读到变更前快照。
    """
    payload: dict[str, Any] = dict(stats or {})
    conn.execute(
        "INSERT INTO job_state (job_id, enabled, last_status, last_run_at, last_message, stats_json) "
        "VALUES (?, 1, ?, ?, ?, ?) "
        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, last_run_at=excluded.last_run_at, "
        "last_message=excluded.last_message, stats_json=excluded.stats_json",
        (job_id, status, now_iso, message, json.dumps(payload, ensure_ascii=False)),
    )
    conn.commit()
    eff_cache = cache or DEFAULT_OVERVIEW_CACHE
    try:
        eff_cache.on_mutation()
    except Exception:
        pass
    return payload


def get_cached_overview(
    conn: sqlite3.Connection,
    *,
    role: str = "prod",
    cache: OverviewTTLCache | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """通过 TTL 缓存加载总览面板状态（缓存键包含 role，避免 dev/prod 串味）。"""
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
        attention: list[dict[str, Any]] = []
        if role == "dev":
            attention.append({"ackKey": "role-dev", "level": "info", "message": "dev 角色：一切真实写操作已结构性阻断"})
        return {
            "role": role,
            "jobs": jobs,
            "allowlistCount": len(wl.get("barcodes") or []),
            "attention": attention,
        }

    return eff_cache.get_or_load("/api/overview", _load, params={"role": role}, now_ts=now_ts)


def format_calibration_summary(base_missing_count: int, store_results: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """生成校准汇总文案与统计字典。

    修复要点：文案中的“基准店缺档”必须使用传入的真实基准缺档数，
    不得被循环里最后一个仓的 store_missing 覆盖（旧实现会导致文案缺档数与真实不符）。
    """
    total_written = 0
    unrun = 0
    for st in store_results:
        try:
            total_written += int(st.get("written", 0) or 0)
        except (TypeError, ValueError):
            pass
        if st.get("unrun"):
            unrun += 1
    base_missing = int(base_missing_count)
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
    """按触发来源、任务类型、状态与条码（含子明细条码）组合筛选任务列表。

    修复要点：各过滤条件相互独立（AND 组合，trigger 与 task_type 不再互斥）；
    barcode 过滤需同时命中任务头 barcode 或任一子明细 task_items.barcode。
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
            "(barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = tasks.task_id AND ti.barcode = ?))"
        )
        params.append(barcode)
        params.append(barcode)
    sql = f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, task_id ASC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def watchdog_kill_stuck_task(conn: sqlite3.Connection, task_id: str, reason: str = "watchdog timeout") -> dict[str, Any] | None:
    """强杀超时卡死任务：将未完结子明细收敛为 failed，并按明细真实结果回填任务头计数。"""
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE task_items SET status = 'failed', reason = ? "
        "WHERE task_id = ? AND status IN ('queued', 'running', 'inflight', 'pending')",
        (reason, task_id),
    )
    agg = conn.execute(
        "SELECT COUNT(*) AS c, "
        "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS s, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS f, "
        "SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS k "
        "FROM task_items WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    item_count = int(agg["c"] or 0)
    success = int(agg["s"] or 0)
    failed = int(agg["f"] or 0)
    skipped = int(agg["k"] or 0)
    final_status = "success" if (item_count > 0 and failed == 0) else "failed"
    conn.execute(
        "UPDATE tasks SET status = ?, message = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ? "
        "WHERE task_id = ?",
        (final_status, reason, item_count, success, failed, skipped, task_id),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return dict(updated) if updated else None
