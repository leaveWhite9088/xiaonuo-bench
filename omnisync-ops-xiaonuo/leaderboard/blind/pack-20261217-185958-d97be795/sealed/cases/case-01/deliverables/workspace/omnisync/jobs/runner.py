# -*- coding: utf-8 -*-
"""引擎任务调度协调器（并发锁、暂停/恢复、总览聚合与多维告警生成）。"""
from __future__ import annotations

from datetime import datetime
import json
import threading
from typing import Any

from gateway_sdk import GatewayClient

from ..config import ALL_JOBS, Settings, fmt_ts
from ..db import Database
from .broadcaster import retry_task, run_broadcaster
from .calibration import run_full_calibration
from .mapping import run_combo_refresh, run_mapping_rebuild
from .poll import run_poll_capture
from .whitelist import run_whitelist_daily


class Engine:
    """持有 DB、网关客户端与各作业串行锁的引擎门面。"""

    def __init__(self, db: Database, gw: GatewayClient, role: str = "prod") -> None:
        self.db = db
        self.gw = gw
        self.role = str(role or "prod").strip().lower()
        self._mapping_lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._wl_lock = threading.Lock()

    def is_valid_job(self, job_id: str) -> bool:
        return job_id in ALL_JOBS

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
                res = run_broadcaster(self.db, self.gw, now, trigger=trigger, role=self.role)
        elif job_id == "full_calibration":
            with self._write_lock:
                res = run_full_calibration(
                    self.db, self.gw, now, trigger=trigger, budget_sec=budget_sec, role=self.role
                )
        else:
            with self._wl_lock:
                res = run_whitelist_daily(self.db, now)

        now_str = fmt_ts(now)
        status = str(res.get("status") or "ok")
        message = str(res.get("message") or "")
        # INC-06：每次全量覆盖 stats_json，严禁合并上一轮残留脏标（如旧 budgetHit=true）
        stats = dict(res.get("stats") or {})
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
            return retry_task(self.db, self.gw, task_id, now, role=self.role)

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

        # 1. 映射移出骤增告警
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

        # 2. INC-01 捷通单轮非回声流水封顶告警
        sc_cap_raw = self.db.get_meta("swiftc_flow_capped")
        if sc_cap_raw:
            try:
                cap_doc = json.loads(sc_cap_raw)
                if cap_doc.get("capped"):
                    rev = str(cap_doc.get("revision") or "")
                    cnt = int(cap_doc.get("count") or 0)
                    attention.append(
                        {
                            "ackKey": "swiftc-flow-capped",
                            "ackRevision": rev,
                            "severity": "high",
                            "title": "捷通单轮非回声流水触及封顶",
                            "message": f"本轮抓取非回声流水 {cnt} 条达到上限，请持续观察后续追赶进度",
                            "count": cnt,
                            "acked": acks.get("swiftc-flow-capped") == rev,
                        }
                    )
            except Exception:
                pass

        # 3. INC-04 白名单对账范围萎缩熔断告警
        wl_shrink_raw = self.db.get_meta("wl_scope_shrink_alert")
        if wl_shrink_raw:
            try:
                shrink_doc = json.loads(wl_shrink_raw)
                if shrink_doc.get("triggered"):
                    rev = str(shrink_doc.get("revision") or "")
                    baseline = int(shrink_doc.get("baseline") or 0)
                    scope_sz = int(shrink_doc.get("scopeSize") or 0)
                    attention.append(
                        {
                            "ackKey": "wl-scope-shrink",
                            "ackRevision": rev,
                            "severity": "high",
                            "title": "白名单有效同步范围异常萎缩",
                            "message": f"当晨范围 {scope_sz} 较健康基线 {baseline} 缩水超阈值，已暂停一切移除动作",
                            "count": max(0, baseline - scope_sz),
                            "acked": acks.get("wl-scope-shrink") == rev,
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
