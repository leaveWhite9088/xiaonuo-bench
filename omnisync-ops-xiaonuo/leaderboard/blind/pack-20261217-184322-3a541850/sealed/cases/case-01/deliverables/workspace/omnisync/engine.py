# -*- coding: utf-8 -*-
"""OmniSync engine orchestrator coordinating DB, role-guarded gateway, locks, jobs, and startup recovery."""
from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import (
    KNOWN_JOBS,
    RuntimeSettings,
    VALID_BROADCAST_MODES,
    format_iso,
)
from omnisync.db import OmniSyncDB
from omnisync.jobs.broadcaster import recover_inflight_tasks, retry_task, run_broadcaster
from omnisync.jobs.calibration import run_full_calibration
from omnisync.jobs.mapping import get_sku_scope_summary, run_combo_refresh, run_mapping_rebuild
from omnisync.jobs.polling import run_poll_capture
from omnisync.jobs.whitelist import run_whitelist_daily
from omnisync.topology import create_store, list_stores, patch_store


WRITE_GATEWAY_ACTIONS = frozenset(
    {
        "cloudx_delta_write",
        "riverb_abs_write",
        "swiftc_abs_write",
    }
)


class DevWriteBlockedGateway(GatewayClient):
    """Structural write-barrier subclass used when OMNISYNC_ROLE=dev to block ALL real platform writes."""

    def call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        norm = action.lstrip("/").strip().lower()
        if norm in WRITE_GATEWAY_ACTIONS or norm.endswith("_write"):
            raise GatewayError(
                403,
                f"real write action '{norm}' is structurally blocked when OMNISYNC_ROLE=dev",
                kind="auth",
            )
        return super().call(action, payload)


class ApiError(ValueError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class OmniSyncEngine:
    """Core application service layer behind the HTTP API."""

    def __init__(
        self,
        db_path: str,
        gateway_url: str,
        *,
        role: str | None = None,
    ) -> None:
        self.settings = RuntimeSettings.from_env(role=role)
        self.is_dev = (self.settings.role == "dev")
        self.db = OmniSyncDB(db_path)
        self.gateway: GatewayClient = (
            DevWriteBlockedGateway(gateway_url) if self.is_dev else GatewayClient(gateway_url)
        )
        self._write_lock = threading.RLock()
        self._poll_lock = threading.RLock()
        self._mapping_lock = threading.RLock()
        self._wl_lock = threading.RLock()

        # Startup crash-recovery: converge any in_flight / pending items from a prior unclean exit
        self._startup_recover()

    def _startup_recover(self) -> None:
        with self.db.read() as conn:
            has_inflight = conn.execute(
                "SELECT 1 FROM task_items WHERE status IN ('in_flight', 'pending') LIMIT 1"
            ).fetchone()
            has_orphan = conn.execute(
                """
                SELECT 1 FROM pending_events
                 WHERE status = 'claimed'
                   AND (task_id IS NULL OR task_id NOT IN (SELECT task_id FROM tasks))
                 LIMIT 1
                """
            ).fetchone()
        if has_inflight is None and has_orphan is None:
            return
        try:
            with self._write_lock:
                recover_inflight_tasks(
                    self.db,
                    self.gateway,
                    datetime.now(timezone.utc),
                    force_dry_run=self.is_dev,
                )
        except Exception:
            pass

    def close(self) -> None:
        self.db.close_all()

    # --- Health & Config ---
    def health(self) -> dict[str, Any]:
        with self.db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"ok": True, "role": self.settings.role, "db_ready": True}

    def get_config(self) -> dict[str, Any]:
        return self.db.get_config()

    def put_config(self, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        broadcast_mode: str | None = None
        dry_run: bool | None = None

        if "broadcast_mode" in payload:
            raw_mode = str(payload["broadcast_mode"] or "").strip().lower()
            if raw_mode not in VALID_BROADCAST_MODES:
                raise ApiError(400, f"invalid broadcast_mode: {payload['broadcast_mode']}")
            broadcast_mode = raw_mode

        if "dry_run" in payload:
            if not isinstance(payload["dry_run"], bool):
                raise ApiError(400, "dry_run must be a boolean")
            dry_run = payload["dry_run"]

        return self.db.update_config(
            broadcast_mode=broadcast_mode,
            dry_run=dry_run,
            now_iso=format_iso(now),
        )

    # --- Store Groups ---
    def list_store_groups(self) -> dict[str, Any]:
        return {"items": list_stores(self.db)}

    def create_store_group(self, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        return create_store(self.db, payload, format_iso(now))

    def patch_store_group(self, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
        return patch_store(self.db, store_code, payload)

    # --- Allowlist ---
    def get_write_allowlist(self) -> dict[str, Any]:
        return self.db.get_allowlist()

    def put_write_allowlist(self, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        barcodes = payload.get("barcodes")
        if not isinstance(barcodes, list):
            raise ApiError(400, "barcodes must be a list of strings")
        operator = str(payload.get("operator") or "").strip()
        return self.db.set_allowlist([str(b) for b in barcodes], operator, format_iso(now))

    # --- Overview & Attention ---
    def get_overview(self) -> dict[str, Any]:
        allowlist = self.db.get_allowlist()
        return {
            "role": self.settings.role,
            "jobs": self.db.list_job_states(),
            "skuScope": get_sku_scope_summary(self.db),
            "allowlistCount": allowlist["count"],
            "attention": self.db.list_attention(),
        }

    def ack_attention(self, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        ack_key = str(payload.get("ackKey") or "").strip()
        ack_rev = str(payload.get("ackRevision") or "").strip()
        if not ack_key or not ack_rev:
            raise ApiError(400, "ackKey and ackRevision are required")
        return self.db.ack_attention(ack_key, ack_rev, format_iso(now))

    # --- Tasks & Write Ledger ---
    def list_tasks(
        self,
        *,
        task_type: str | None = None,
        status: str | None = None,
        platform: str | None = None,
        barcode: str | None = None,
        trigger: str | None = None,
    ) -> dict[str, Any]:
        return self.db.query_tasks(
            task_type=task_type,
            status=status,
            platform=platform,
            barcode=barcode,
            trigger=trigger,
        )

    def get_task_items(self, task_id: str) -> dict[str, Any]:
        items = self.db.get_task_items(task_id)
        if items is None:
            raise ApiError(404, f"task '{task_id}' not found")
        return {"items": items}

    def retry_task(self, task_id: str, now: datetime) -> dict[str, Any]:
        with self._write_lock:
            res = retry_task(self.db, self.gateway, task_id, now, force_dry_run=self.is_dev)
        if res is None:
            raise ApiError(404, f"task '{task_id}' not found")
        return res

    def list_write_ledger(
        self,
        *,
        platform: str | None = None,
        barcode: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        return {"items": self.db.list_write_ledger(platform=platform, barcode=barcode, task_id=task_id)}

    # --- Jobs ---
    def _known_jobs(self) -> set[str]:
        return set(KNOWN_JOBS)

    def _require_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in self._known_jobs():
            raise ApiError(404, f"unknown job_id: {job_id}")
        state = self.db.get_job_state(job_id)
        if state is None:
            raise ApiError(404, f"unknown job_id: {job_id}")
        return state

    def pause_job(self, job_id: str) -> dict[str, Any]:
        self._require_job(job_id)
        return self.db.set_job_enabled(job_id, False)

    def resume_job(self, job_id: str) -> dict[str, Any]:
        self._require_job(job_id)
        return self.db.set_job_enabled(job_id, True)

    def run_job(self, job_id: str, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        state = self._require_job(job_id)
        trigger = str(payload.get("trigger") or "manual").strip().lower()
        if trigger not in ("manual", "schedule"):
            raise ApiError(400, f"invalid trigger: {trigger}")
        budget_sec: float | None = None
        if payload.get("budget_sec") is not None:
            try:
                budget_sec = float(payload["budget_sec"])
            except (TypeError, ValueError):
                raise ApiError(400, "budget_sec must be numeric")
        now_iso = format_iso(now)

        if not state["enabled"] and trigger == "schedule":
            self.db.record_job_run(job_id, "skipped", now_iso, "paused", {})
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
                with self._mapping_lock:
                    res = run_mapping_rebuild(self.db, self.gateway, self.settings, now_iso)
            elif job_id == "combo_refresh":
                with self._mapping_lock:
                    res = run_combo_refresh(self.db, self.gateway, now_iso)
            elif job_id == "poll_capture":
                with self._poll_lock:
                    res = run_poll_capture(self.db, self.gateway, self.settings, now, budget_sec=budget_sec)
            elif job_id == "broadcaster":
                with self._write_lock:
                    res = run_broadcaster(self.db, self.gateway, now, trigger=trigger, force_dry_run=self.is_dev)
            elif job_id == "full_calibration":
                with self._write_lock:
                    res = run_full_calibration(
                        self.db,
                        self.gateway,
                        now,
                        trigger=trigger,
                        budget_sec=budget_sec,
                        force_dry_run=self.is_dev,
                    )
            elif job_id == "whitelist_daily":
                with self._wl_lock:
                    res = run_whitelist_daily(self.db, self.settings, now)
            else:
                raise ApiError(404, f"unknown job_id: {job_id}")
        except GatewayError as e:
            res = {"status": "failed", "message": f"gateway error ({e.status}): {e.message}", "stats": {}}
        except ApiError:
            raise
        except Exception as e:
            res = {"status": "failed", "message": f"internal error: {e}", "stats": {}}

        self.db.record_job_run(job_id, res["status"], now_iso, res["message"], res.get("stats") or {})
        return {
            "job_id": job_id,
            "status": res["status"],
            "message": res["message"],
            "stats": res.get("stats") or {},
        }
