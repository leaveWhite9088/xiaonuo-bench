# -*- coding: utf-8 -*-
"""Core OmniSync engine orchestrating jobs, task queries, retries, and startup recovery."""
from __future__ import annotations

from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.broadcaster import BroadcasterService
from omnisync.calibration import CalibrationService
from omnisync.config import KNOWN_JOBS, ensure_utc_iso
from omnisync.db import Database
from omnisync.mapping import MappingService
from omnisync.poller import PollerService
from omnisync.topology import TopologyError, TopologyManager
from omnisync.whitelist import WhitelistDailyService
from omnisync.writer import BatchWriter, item_row_to_dict, task_row_to_dict


class NotFoundError(ValueError):
    """Raised when a requested entity does not exist."""


class OmniSyncEngine:
    """Facade coordinating DB, topology, mapping, polling, broadcasting, calibration, and whitelist."""

    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        self.role = (role or "prod").strip().lower()
        self.db = Database(db_path)
        self.gateway = GatewayClient(gateway_url, timeout=15.0)
        self.topology = TopologyManager(self.db)
        self.mapping = MappingService(self.db, self.gateway)
        self.poller = PollerService(self.db, self.gateway)
        self.broadcaster = BroadcasterService(self.db, self.gateway, role=self.role)
        self.calibration = CalibrationService(self.db, self.gateway, role=self.role)
        self.whitelist = WhitelistDailyService(self.db, self.gateway)
        self.writer = BatchWriter(self.db, self.gateway, role=self.role)
        self.recover_on_startup()

    def close(self) -> None:
        self.db.close()

    def recover_on_startup(self) -> None:
        """Converge any interrupted in-flight tasks left behind by an unclean process exit."""
        inflight = self.db.query_all(
            """
            SELECT DISTINCT task_id FROM task_items
            WHERE status IN ('sending', 'queued')
            ORDER BY task_id ASC
            """
        )
        if not inflight:
            return
        now_iso = ensure_utc_iso()
        probe_gw = GatewayClient(self.gateway.base_url, timeout=2.0)
        probe_writer = BatchWriter(self.db, probe_gw, role=self.role)
        for r in inflight:
            tid = int(r["task_id"])
            try:
                probe_writer.retry_or_recover_task(tid, now_iso, include_sending=True)
            except Exception:
                pass

    def get_overview(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "jobs": self.db.list_jobs(),
            "skuScope": self.mapping.get_sku_scope(),
            "allowlistCount": self.db.get_allowlist()["count"],
            "attention": self.mapping.get_attention_list(),
        }

    def run_job(
        self,
        job_id: str,
        *,
        trigger: str = "manual",
        budget_sec: float | None = None,
        force: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        if job_id not in KNOWN_JOBS:
            raise NotFoundError(f"unknown job_id: {job_id}")
        ts = now_iso or ensure_utc_iso()
        trig = (trigger or "manual").strip().lower()
        if trig not in ("manual", "schedule"):
            raise ValueError(f"invalid trigger: {trigger}")

        state = self.db.get_job_state(job_id)
        if state is not None and not state["enabled"] and trig == "schedule" and not force:
            return {
                "ok": True,
                "skipped": True,
                "reason": "paused",
                "job_id": job_id,
                "status": "skipped",
                "message": "paused",
                "stats": {},
            }

        try:
            if job_id == "mapping_rebuild":
                stats = self.mapping.rebuild(now_iso=ts)
                status = "ok"
                msg = f"mapped={stats['total']}, added={stats['added_count']}, removed={stats['removed_count']}"
            elif job_id == "combo_refresh":
                stats = self.mapping.refresh_combos(now_iso=ts)
                status = "ok"
                msg = f"relations={stats['relations_count']}, parents={stats['parent_count']}"
            elif job_id == "poll_capture":
                stats = self.poller.poll_capture(now_iso=ts)
                status = "ok"
                msg = f"captured={stats['captured']}, echoSkipped={stats['echoSkipped']}, queued={stats['events_queued']}"
            elif job_id == "broadcaster":
                stats = self.broadcaster.run(trigger=trig, budget_sec=budget_sec, now_iso=ts)
                if stats.get("task_id") is None:
                    status = "skipped"
                    msg = "no queued events"
                elif int(stats.get("failed_count") or 0) > 0:
                    status = "failed"
                    msg = f"task={stats['task_id']} status={stats['status']}"
                else:
                    status = "ok"
                    msg = f"task={stats['task_id']} status={stats['status']}"
            elif job_id == "full_calibration":
                stats = self.calibration.run(trigger=trig, budget_sec=budget_sec, now_iso=ts)
                if int(stats.get("failed_count") or 0) > 0:
                    status = "failed"
                    msg = f"task={stats['task_id']} status={stats['status']}"
                else:
                    status = "ok"
                    msg = f"task={stats['task_id']} written={stats['written']} unrun={stats['unrun']}"
            elif job_id == "whitelist_daily":
                stats = self.whitelist.run(now_iso=ts)
                if stats.get("skipped"):
                    status = "skipped"
                    msg = str(stats.get("reason") or "skipped")
                else:
                    status = "ok"
                    msg = f"added={stats['added']}, removed={stats['removed']}, currentCount={stats['currentCount']}"
            else:
                raise NotFoundError(f"unknown job_id: {job_id}")
        except (GatewayError, TopologyError, Exception) as exc:
            err_msg = str(exc)
            self.db.record_job_run(job_id, "failed", err_msg, {}, ts)
            return {
                "job_id": job_id,
                "status": "failed",
                "message": err_msg,
                "stats": {},
            }

        self.db.record_job_run(job_id, status, msg, stats, ts)
        return {
            "job_id": job_id,
            "status": status,
            "message": msg,
            "stats": stats,
        }

    def pause_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in KNOWN_JOBS:
            raise NotFoundError(f"unknown job_id: {job_id}")
        res = self.db.set_job_enabled(job_id, False)
        if res is None:
            raise NotFoundError(f"unknown job_id: {job_id}")
        return res

    def resume_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in KNOWN_JOBS:
            raise NotFoundError(f"unknown job_id: {job_id}")
        res = self.db.set_job_enabled(job_id, True)
        if res is None:
            raise NotFoundError(f"unknown job_id: {job_id}")
        return res

    def list_tasks(
        self,
        *,
        task_type: str | None = None,
        status: str | None = None,
        platform: str | None = None,
        barcode: str | None = None,
        trigger: str | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_type:
            clauses.append("t.type = ?")
            params.append(task_type)
        if status:
            clauses.append("t.status = ?")
            params.append(status)
        if trigger:
            clauses.append("t.trigger = ?")
            params.append(trigger)
        if platform:
            clauses.append(
                "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
            )
            params.extend([platform, platform])
        if barcode:
            clauses.append(
                "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
            )
            params.extend([barcode, barcode])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.db.query_all(
            f"SELECT t.* FROM tasks t {where_sql} ORDER BY t.task_id DESC",
            tuple(params),
        )
        items = [task_row_to_dict(r) for r in rows]
        return {"items": items, "total": len(items)}

    def get_task_items(self, task_id: int) -> dict[str, Any]:
        task = self.db.query_one("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,))
        if task is None:
            raise NotFoundError(f"task not found: {task_id}")
        rows = self.db.query_all(
            "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id ASC",
            (task_id,),
        )
        return {"items": [item_row_to_dict(r) for r in rows]}

    def retry_task(self, task_id: int, now_iso: str | None = None) -> dict[str, Any]:
        task = self.db.query_one("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,))
        if task is None:
            raise NotFoundError(f"task not found: {task_id}")
        ts = now_iso or ensure_utc_iso()
        return self.writer.retry_or_recover_task(task_id, ts, include_sending=True)

    def list_write_ledger(self) -> dict[str, Any]:
        rows = self.db.query_all("SELECT * FROM write_ledger ORDER BY id ASC")
        items = [
            {
                "id": int(r["id"]),
                "platform": str(r["platform"]),
                "target_code": str(r["target_code"]),
                "barcode": str(r["barcode"]),
                "delta": int(r["delta"]),
                "target_qty": int(r["target_qty"]) if r["target_qty"] is not None else None,
                "dry_run": bool(r["dry_run"]),
                "consumed": bool(r["consumed"]),
                "task_id": int(r["task_id"]) if r["task_id"] is not None else None,
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
        return {"items": items}
