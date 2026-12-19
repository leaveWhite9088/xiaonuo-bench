# -*- coding: utf-8 -*-
"""引擎任务调度协调器（并发锁、暂停/恢复、总览聚合与告警生成）。"""
from __future__ import annotations

from datetime import datetime
import json
import threading
from typing import Any

from gateway_sdk import GatewayClient

from ..config import STAGE1_JOBS, Settings, fmt_ts
from ..db import Database
from .broadcaster import retry_task, run_broadcaster
from .calibration import run_full_calibration
from .mapping import run_combo_refresh, run_mapping_rebuild
from .poll import run_poll_capture


class Engine:
    """持有 DB、网关客户端与各作业串行锁的引擎门面。"""

    def __init__(self, db: Database, gw: GatewayClient, role: str = "prod") -> None:
        self.db = db
        self.gw = gw
        self.role = role
        self._mapping_lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._write_lock = threading.Lock()

    def is_valid_job(self, job_id: str) -> bool:
        return job_id in STAGE1_JOBS

    def pause_job(self, job_id: str) -> dict[str, Any] | None:
        if not self.is_valid_job(job_id):
            return None
        with self.db.tx(immediate=True) as conn:
            conn.execute("UPDATE jobs SET enabled = 0 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": False}

    def resume_job(self, job_id: str) -> dict[str, Any] | None:
        if not self.is_valid_job(job_id):
            return None
        with self.db.tx(immediate=True) as conn:
            conn.execute("UPDATE jobs SET enabled = 1 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": True}

    def run_job(
        self,
        job_id: str,
        now: datetime,
        *,
        trigger: str = "manual",
        force: bool = False,
        budget_sec: float | None = None,
    ) -> dict[str, Any] | None:
        del budget_sec  # 预留字段
        if not self.is_valid_job(job_id):
            return None
        row = self.db.query_one("SELECT enabled FROM jobs WHERE job_id = ?", (job_id,))
        enabled = bool(row["enabled"]) if row else True
        if not enabled and trigger == "schedule" and not force:
            return {
                "ok": True,
                "skipped": True,
                "reason": "paused",
                "job_id": job_id,
                "status": "skipped",
                "message": "paused",
                "stats": {},
            }

        if job_id == "mapping_rebuild":
            with self._mapping_lock:
                res = run_mapping_rebuild(self.db, self.gw, now)
        elif job_id == "combo_refresh":
            with self._mapping_lock:
                res = run_combo_refresh(self.db, self.gw, now)
        elif job_id == "poll_capture":
            with self._poll_lock:
                res = run_poll_capture(self.db, self.gw, now)
        elif job_id == "broadcaster":
            with self._write_lock:
                res = run_broadcaster(self.db, self.gw, now, trigger=trigger)
        else:
            with self._write_lock:
                res = run_full_calibration(self.db, self.gw, now, trigger=trigger)

        now_str = fmt_ts(now)
        status = str(res.get("status") or "ok")
        message = str(res.get("message") or "")
        stats = res.get("stats") or {}
        with self.db.tx(immediate=True) as conn:
            conn.execute(
                "UPDATE jobs SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ? "
                "WHERE job_id = ?",
                (status, now_str, message, json.dumps(stats, ensure_ascii=False), job_id),
            )
        return {
            "job_id": job_id,
            "status": status,
            "message": message,
            "stats": stats,
        }

    def retry_task(self, task_id: str, now: datetime) -> dict[str, Any] | None:
        with self._write_lock:
            return retry_task(self.db, self.gw, task_id, now)

    def build_overview(self) -> dict[str, Any]:
        settings = Settings.from_env()
        job_rows = self.db.query_all("SELECT * FROM jobs ORDER BY job_id ASC")
        jobs_map: dict[str, Any] = {}
        for r in job_rows:
            try:
                stats = json.loads(str(r["stats_json"] or "{}"))
            except Exception:
                stats = {}
            jobs_map[str(r["job_id"])] = {
                "job_id": r["job_id"],
                "enabled": bool(r["enabled"]),
                "last_status": r["last_status"],
                "last_run_at": r["last_run_at"],
                "last_message": r["last_message"] or "",
                "stats": stats,
            }

        scope_row = self.db.query_one(
            "SELECT "
            "COUNT(*) AS total, "
            "SUM(CASE WHEN riverb_tagged = 1 THEN 1 ELSE 0 END) AS riverb_tagged, "
            "SUM(CASE WHEN swiftc_tagged = 1 THEN 1 ELSE 0 END) AS swiftc_tagged, "
            "SUM(CASE WHEN cloudx_sku_id IS NOT NULL AND riverb_sku_id IS NOT NULL AND swiftc_sku_id IS NOT NULL THEN 1 ELSE 0 END) AS all_three "
            "FROM sku_mapping WHERE in_scope = 1"
        )
        sku_scope = {
            "total": int((scope_row or {}).get("total") or 0),
            "riverbTagged": int((scope_row or {}).get("riverb_tagged") or 0),
            "swiftcTagged": int((scope_row or {}).get("swiftc_tagged") or 0),
            "allThree": int((scope_row or {}).get("all_three") or 0),
        }

        wl_row = self.db.query_one("SELECT COUNT(*) AS cnt FROM write_allowlist")
        allowlist_count = int((wl_row or {}).get("cnt") or 0)

        acks = {
            str(r["ack_key"]): str(r["ack_revision"])
            for r in self.db.query_all("SELECT ack_key, ack_revision FROM attention_acks")
        }
        attention: list[dict[str, Any]] = []
        alert_raw = self.db.get_meta("mapping_removal_alert")
        if alert_raw:
            try:
                alert = json.loads(alert_raw)
                rem_cnt = int(alert.get("removed_count") or 0)
                if rem_cnt > settings.mapping_removal_threshold:
                    rev = str(alert.get("revision") or "")
                    attention.append(
                        {
                            "ackKey": "mapping-removal-spike",
                            "ackRevision": rev,
                            "severity": "high",
                            "title": "映射单日移出数量异常",
                            "message": (
                                f"最近一次映射重建移出 {rem_cnt} 个商品，"
                                f"超过阈值 {settings.mapping_removal_threshold}"
                            ),
                            "count": rem_cnt,
                            "acked": acks.get("mapping-removal-spike") == rev,
                        }
                    )
            except Exception:
                pass

        return {
            "role": self.role,
            "jobs": jobs_map,
            "skuScope": sku_scope,
            "allowlistCount": allowlist_count,
            "attention": attention,
        }
