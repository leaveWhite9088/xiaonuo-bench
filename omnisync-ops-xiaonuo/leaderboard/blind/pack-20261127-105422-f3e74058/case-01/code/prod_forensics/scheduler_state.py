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
    "combo_refresh": "组合品关系刷新",
    "poll_capture": "三平台流水轮询捕获",
    "broadcaster": "库存增量批量广播",
    "full_calibration": "每日夜间全量校准",
    "whitelist_daily": "每日白名单自动对账",
}
RETIRED_JOBS = frozenset({"force_resync"})


def trigger_job(job_id: str) -> dict[str, Any]:
    if job_id in RETIRED_JOBS:
        return {"ok": False, "status": 410, "error": f"job {job_id} is disabled"}
    if job_id not in JOB_REGISTRY:
        return {"ok": False, "status": 404, "error": f"unknown job: {job_id}"}
    return {"ok": True, "status": 200, "job_id": job_id, "label": JOB_REGISTRY[job_id]}


def record_job_result(conn: sqlite3.Connection, job_id: str, status: str, message: str,
                      stats: dict[str, Any], now_iso: str, *,
                      cache: OverviewTTLCache | None = None) -> dict[str, Any]:
    snapshot = dict(stats or {})
    conn.execute(
        "INSERT INTO job_state(job_id,enabled,last_status,last_run_at,last_message,stats_json) VALUES(?,1,?,?,?,?) "
        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status,last_run_at=excluded.last_run_at,"
        "last_message=excluded.last_message,stats_json=excluded.stats_json",
        (job_id, status, now_iso, message, json.dumps(snapshot, ensure_ascii=False)),
    )
    conn.commit()
    (cache or DEFAULT_OVERVIEW_CACHE).on_mutation("job_state")
    return snapshot


def get_cached_overview(conn: sqlite3.Connection, *, role: str = "prod",
                        cache: OverviewTTLCache | None = None, now_ts: float | None = None) -> dict[str, Any]:
    eff_cache = cache or DEFAULT_OVERVIEW_CACHE
    def _load() -> dict[str, Any]:
        jobs = {}
        for r in conn.execute("SELECT * FROM job_state ORDER BY job_id ASC"):
            jobs[r["job_id"]] = {"last_status": r["last_status"], "last_run_at": r["last_run_at"],
                                 "last_message": r["last_message"], "stats": json.loads(r["stats_json"] or "{}")}
        wl = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
        return {"role": role, "jobs": jobs, "allowlistCount": len(wl.get("barcodes") or []), "attention": []}
    return eff_cache.get_or_load("/api/overview", _load, params={"role": role}, now_ts=now_ts)


def format_calibration_summary(base_missing_count: int, store_results: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    total_written = sum(int(st.get("written", 0)) for st in store_results)
    unrun = sum(1 for st in store_results if st.get("unrun"))
    store_missing = sum(int(st.get("store_missing", 0)) for st in store_results)
    stats = {"baseMissing": int(base_missing_count), "storeMissing": store_missing,
             "written": total_written, "unrun": unrun, "budgetHit": unrun > 0}
    msg = f"全量校准完成：基准店缺档 {int(base_missing_count)} 个，写入 {total_written} 行，未执行 {unrun} 仓"
    return msg, stats


def query_batch_tasks(conn: sqlite3.Connection, *, trigger: str | None = None,
                      task_type: str | None = None, status: str | None = None,
                      barcode: str | None = None) -> list[dict[str, Any]]:
    clauses = ["1=1"]
    params: list[Any] = []
    if trigger:
        clauses.append("trigger=?")
        params.append(trigger)
    if task_type:
        clauses.append("type=?")
        params.append(task_type)
    if status:
        clauses.append("status=?")
        params.append(status)
    if barcode:
        clauses.append("(tasks.barcode=? OR EXISTS(SELECT 1 FROM task_items i WHERE i.task_id=tasks.task_id AND i.barcode=?))")
        params.extend([barcode, barcode])
    sql = f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC,task_id ASC"
    return [dict(r) for r in conn.execute(sql, params)]


def _refresh_task_header(conn: sqlite3.Connection, task_id: str) -> None:
    rows = conn.execute("SELECT status,COUNT(*) n FROM task_items WHERE task_id=? GROUP BY status", (task_id,)).fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    success = sum(v for k, v in counts.items() if k == "success")
    skipped = sum(v for k, v in counts.items() if k in {"skipped", "reconciled"})
    failed = sum(v for k, v in counts.items() if k == "failed")
    total = sum(counts.values())
    if failed and (success or skipped):
        status = "partial"
    elif failed:
        status = "failed"
    elif success:
        status = "success"
    elif total:
        status = "skipped"
    else:
        status = "skipped"
    conn.execute("UPDATE tasks SET status=?,item_count=?,success_count=?,failed_count=?,skipped_count=? WHERE task_id=?",
                 (status, total, success, failed, skipped, task_id))


def watchdog_kill_stuck_task(conn: sqlite3.Connection, task_id: str,
                             reason: str = "watchdog timeout") -> dict[str, Any] | None:
    row = conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE task_items SET status='failed',reason=? WHERE task_id=? AND status IN ('queued','running','inflight')",
                 (reason, task_id))
    conn.execute("UPDATE tasks SET status='failed',message=? WHERE task_id=?", (reason, task_id))
    _refresh_task_header(conn, task_id)
    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("tasks")
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())
