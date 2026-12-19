# -*- coding: utf-8 -*-
"""引擎门面：Job 注册与调度、进程重启恢复、并发串行化。"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Callable

from gateway_sdk import GatewayClient

from .broadcaster import broadcast, recover_state, retry_task as retry_task_impl
from .calibration import full_calibration
from .db import JOB_IDS, ensure_schema, get_conn, one
from .mapping import rebuild_mapping, refresh_combos
from .poller import capture_flows
from .settings import SETTINGS
from .whitelist import run_whitelist_daily
from .store import ApiError, record_job_run
from .util import fmt_iso, now_utc


class Engine:
    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        self.db_path = db_path
        self.role = (role or "prod").strip().lower() or "prod"
        self.settings = SETTINGS
        self.gw = GatewayClient(gateway_url, timeout=SETTINGS.gateway_timeout)
        self._lock = threading.RLock()
        self._budget: float | None = None
        ensure_schema(db_path)
        self.recover()

    # ------------------------------------------------------------------ 基础
    def conn(self):
        return get_conn(self.db_path)

    def recover(self) -> dict[str, Any]:
        """启动即收敛异常中断遗留的在途事件与写意图（绝不丢单、绝不双写）。"""
        with self._lock:
            try:
                return recover_state(self, now_utc())
            except Exception as exc:  # 网关不可用等场景不阻塞启动
                return {"error": str(exc)}

    # ------------------------------------------------------------------ Job 调度
    def _dispatch(self, job_id: str, now: datetime, trigger: str) -> Callable[[], dict[str, Any]]:
        if job_id == "mapping_rebuild":
            return lambda: rebuild_mapping(self, now)
        if job_id == "combo_refresh":
            return lambda: refresh_combos(self, now)
        if job_id == "poll_capture":
            return lambda: capture_flows(self, now, trigger)
        if job_id == "broadcaster":
            return lambda: broadcast(self, now, trigger)
        if job_id == "full_calibration":
            return lambda: full_calibration(self, now, trigger)
        if job_id == "whitelist_daily":
            return lambda: run_whitelist_daily(self, now, trigger)
        raise ApiError(404, f"未知 job_id: {job_id}")

    def job_budget(self) -> float | None:
        """当前作业的单次运行时长预算（秒），由 /api/jobs/{id}/run 的 budget_sec 传入。"""
        return self._budget

    def run_job(
        self,
        job_id: str,
        trigger: str = "manual",
        now: datetime | None = None,
        force: bool = False,
        budget_sec: float | None = None,
    ) -> dict[str, Any]:
        if job_id not in JOB_IDS:
            raise ApiError(404, f"未知 job_id: {job_id}")
        now = now or now_utc()
        trigger = "schedule" if str(trigger).strip().lower() == "schedule" else "manual"
        conn = self.conn()
        paused = one_paused(conn, job_id)
        if paused and trigger == "schedule" and not force:
            return {
                "job_id": job_id,
                "status": "skipped",
                "ok": True,
                "skipped": True,
                "reason": "paused",
                "message": "paused",
                "stats": {},
            }
        with self._lock:
            try:
                self._budget = float(budget_sec) if budget_sec not in (None, "", 0) else None
            except (TypeError, ValueError):
                self._budget = None
            try:
                stats = self._dispatch(job_id, now, trigger)()
            except ApiError:
                raise
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                record_job_run(conn, job_id, "failed", message, {}, now)
                return {"job_id": job_id, "status": "failed", "message": message, "stats": {}}
            finally:
                self._budget = None
            message = f"done at {fmt_iso(now)}"
            record_job_run(conn, job_id, "ok", message, stats or {}, now)
            return {"job_id": job_id, "status": "ok", "message": message, "stats": stats or {}}

    # ------------------------------------------------------------------ 任务重试
    def retry_task(self, task_id: str, now: datetime | None = None) -> dict[str, Any]:
        now = now or now_utc()
        conn = self.conn()
        row = one_task(conn, task_id)
        if row is None:
            raise ApiError(404, f"任务不存在: {task_id}")
        with self._lock:
            return retry_task_impl(self, task_id, now)


def one_paused(conn, job_id: str) -> bool:
    row = one(conn, "SELECT enabled FROM jobs WHERE job_id = ?", (job_id,))
    return row is not None and not bool(row["enabled"])


def one_task(conn, task_id: str):
    return one(conn, "SELECT * FROM tasks WHERE task_id = ?", (task_id,))


__all__ = ["Engine"]
