# -*- coding: utf-8 -*-
"""Core OmniSync engine coordinator (Stage 2: whitelist_daily, dev-role structural write block, budget_sec)."""
from __future__ import annotations

from datetime import datetime
import threading
from typing import Any

from gateway_sdk import GatewayClient, GatewayError

from .config import (
    ALL_JOBS,
    VALID_BROADCAST_MODES,
    VALID_PLATFORMS,
    format_iso,
    utc_now,
)
from .db import Database
from .jobs.broadcaster import recover_interrupted_work, retry_task, run_broadcaster
from .jobs.calibration import run_full_calibration
from .jobs.mapping import run_combo_refresh, run_mapping_rebuild
from .jobs.poller import run_poll_capture
from .jobs.whitelist import run_whitelist_daily


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class RoleGuardedGatewayClient(GatewayClient):
    """Defense-in-depth gateway proxy that structurally blocks ALL write actions when role == 'dev'."""

    _WRITE_ACTIONS = frozenset({"cloudx_delta_write", "riverb_abs_write", "swiftc_abs_write"})

    def __init__(self, base_url: str, role: str, timeout: float = 15.0) -> None:
        super().__init__(base_url, timeout=timeout)
        self._role = role

    def call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        norm = action.lstrip("/")
        if self._role == "dev" and (norm in self._WRITE_ACTIONS or norm.endswith("_write")):
            raise GatewayError(403, f"BLOCKED: real write action '{norm}' forbidden when OMNISYNC_ROLE=dev", kind="business")
        return super().call(action, payload)


class OmniSyncEngine:
    """Thread-safe service layer backing the OmniSync HTTP API and background jobs."""

    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        self.role = (role or "prod").strip().lower()
        self.is_dev = self.role == "dev"
        self.db = Database(db_path)
        self.gw: GatewayClient = RoleGuardedGatewayClient(gateway_url, role=self.role)

        self._job_locks: dict[str, threading.Lock] = {jid: threading.Lock() for jid in ALL_JOBS}
        self._retry_locks_guard = threading.Lock()
        self._retry_locks: dict[str, threading.Lock] = {}

        # Startup crash recovery (best-effort; never crashes boot if gateway is temporarily offline)
        try:
            recover_interrupted_work(self.db, self.gw, utc_now(), force_dry_run=self.is_dev)
        except Exception:
            pass

    def close(self) -> None:
        self.db.close_all()

    def _get_retry_lock(self, task_id: str) -> threading.Lock:
        with self._retry_locks_guard:
            lk = self._retry_locks.get(task_id)
            if lk is None:
                lk = threading.Lock()
                self._retry_locks[task_id] = lk
            return lk

    # --- Health & Config ---

    def health(self) -> dict[str, Any]:
        with self.db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"ok": True, "role": self.role, "db_ready": True}

    def get_config(self) -> dict[str, Any]:
        return self.db.get_config()

    def put_config(self, body: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "request body must be a JSON object")
        updates: dict[str, Any] = {}
        if "broadcast_mode" in body:
            bm = str(body["broadcast_mode"]).strip()
            if bm not in VALID_BROADCAST_MODES:
                raise ApiError(400, f"invalid broadcast_mode: {bm!r} (expected strict|legacy)")
            updates["broadcast_mode"] = bm
        if "dry_run" in body:
            if not isinstance(body["dry_run"], bool):
                raise ApiError(400, "dry_run must be a boolean")
            updates["dry_run"] = body["dry_run"]
        return self.db.set_config(updates, format_iso(now_dt))

    # --- Store Groups ---

    def list_store_groups(self) -> dict[str, Any]:
        return {"items": self.db.list_stores()}

    def create_store_group(self, body: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "request body must be a JSON object")
        store_code = str(body.get("store_code") or "").strip()
        platform = str(body.get("platform") or "").strip()
        store_name = str(body.get("store_name") or "").strip()
        raw_wh = body.get("warehouse_code")
        warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None
        is_base = bool(body.get("is_base", False))
        excluded = bool(body.get("excluded", False))
        raw_added = body.get("added_at")
        added_at = str(raw_added).strip() if raw_added is not None and str(raw_added).strip() else format_iso(now_dt)

        if not store_code:
            raise ApiError(400, "store_code is required")
        if platform not in VALID_PLATFORMS:
            raise ApiError(400, f"invalid platform: {platform!r}")
        if is_base and platform != "riverb":
            raise ApiError(400, "only riverb store can be set as is_base=true")

        with self.db.transaction() as conn:
            dup = conn.execute("SELECT 1 FROM store_groups WHERE store_code = ?", (store_code,)).fetchone()
            if dup:
                raise ApiError(409, f"store_code already exists: {store_code}")
            if is_base:
                other = conn.execute("SELECT store_code FROM store_groups WHERE is_base = 1 LIMIT 1").fetchone()
                if other:
                    raise ApiError(400, f"base store already exists: {other['store_code']}")
            conn.execute(
                """
                INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
            )
            row = conn.execute(
                "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at "
                "FROM store_groups WHERE store_code = ?",
                (store_code,),
            ).fetchone()
        return self.db._row_to_store(row)

    def patch_store_group(self, store_code: str, body: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "request body must be a JSON object")
        with self.db.transaction() as conn:
            cur = conn.execute(
                "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at "
                "FROM store_groups WHERE store_code = ?",
                (store_code,),
            ).fetchone()
            if not cur:
                raise ApiError(404, f"store_code not found: {store_code}")

            if "added_at" in body and str(body["added_at"]) != str(cur["added_at"]):
                raise ApiError(400, "added_at is read-only and cannot be modified")

            new_name = str(body["store_name"]).strip() if "store_name" in body else str(cur["store_name"])
            if "warehouse_code" in body:
                raw_wh = body["warehouse_code"]
                new_wh = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None
            else:
                new_wh = cur["warehouse_code"]
            new_is_base = bool(body["is_base"]) if "is_base" in body else bool(cur["is_base"])
            new_excluded = bool(body["excluded"]) if "excluded" in body else bool(cur["excluded"])

            if new_is_base:
                if str(cur["platform"]) != "riverb":
                    raise ApiError(400, "only riverb store can be set as is_base=true")
                other = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ? LIMIT 1",
                    (store_code,),
                ).fetchone()
                if other:
                    raise ApiError(400, f"base store already exists: {other['store_code']}")

            conn.execute(
                """
                UPDATE store_groups
                SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
                WHERE store_code = ?
                """,
                (new_name, new_wh, 1 if new_is_base else 0, 1 if new_excluded else 0, store_code),
            )
            row = conn.execute(
                "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at "
                "FROM store_groups WHERE store_code = ?",
                (store_code,),
            ).fetchone()
        return self.db._row_to_store(row)

    # --- Write Allowlist ---

    def get_write_allowlist(self) -> dict[str, Any]:
        return self.db.get_allowlist()

    def put_write_allowlist(self, body: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "request body must be a JSON object")
        barcodes = body.get("barcodes")
        if not isinstance(barcodes, list):
            raise ApiError(400, "barcodes must be a list of strings")
        operator = str(body.get("operator") or "").strip()
        return self.db.set_allowlist([str(b) for b in barcodes], operator, format_iso(now_dt))

    # --- Overview & Attention ---

    def get_overview(self) -> dict[str, Any]:
        jobs = self.db.get_all_jobs()
        with self.db.read() as conn:
            scope_row = conn.execute(
                """
                SELECT
                    COUNT(1) AS total,
                    SUM(CASE WHEN in_riverb_tagged = 1 THEN 1 ELSE 0 END) AS rb_tagged,
                    SUM(CASE WHEN in_swiftc_tagged = 1 THEN 1 ELSE 0 END) AS sc_tagged,
                    SUM(CASE WHEN riverb_sku_id IS NOT NULL AND swiftc_sku_id IS NOT NULL AND cloudx_sku_id IS NOT NULL THEN 1 ELSE 0 END) AS all_three
                FROM sku_mapping
                """
            ).fetchone()
            wl_cnt = int(conn.execute("SELECT COUNT(1) AS c FROM write_allowlist").fetchone()["c"])
            alerts = conn.execute(
                """
                SELECT a.ack_key, a.ack_revision, a.severity, a.title, a.message, a.count,
                       CASE WHEN k.ack_revision = a.ack_revision THEN 1 ELSE 0 END AS acked
                FROM attention_alerts a
                LEFT JOIN attention_acks k ON k.ack_key = a.ack_key
                ORDER BY a.updated_at DESC, a.ack_key ASC
                """
            ).fetchall()

        attention = [
            {
                "ackKey": str(r["ack_key"]),
                "ackRevision": str(r["ack_revision"]),
                "severity": str(r["severity"]),
                "title": str(r["title"]),
                "message": str(r["message"]),
                "count": int(r["count"]),
                "acked": bool(r["acked"]),
            }
            for r in alerts
        ]
        return {
            "role": self.role,
            "jobs": jobs,
            "skuScope": {
                "total": int(scope_row["total"] or 0),
                "riverbTagged": int(scope_row["rb_tagged"] or 0),
                "swiftcTagged": int(scope_row["sc_tagged"] or 0),
                "allThree": int(scope_row["all_three"] or 0),
            },
            "allowlistCount": wl_cnt,
            "attention": attention,
        }

    def ack_attention(self, body: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "request body must be a JSON object")
        ack_key = str(body.get("ackKey") or "").strip()
        ack_rev = str(body.get("ackRevision") or "").strip()
        if not ack_key or not ack_rev:
            raise ApiError(400, "ackKey and ackRevision are required")
        now_iso = format_iso(now_dt)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO attention_acks(ack_key, ack_revision, acked_at) VALUES (?, ?, ?)",
                (ack_key, ack_rev, now_iso),
            )
        return {"ackKey": ack_key, "ackRevision": ack_rev, "acked": True}

    # --- Tasks & Ledger ---

    def list_tasks(self, query: dict[str, str]) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []

        if query.get("type"):
            clauses.append("t.type = ?")
            params.append(query["type"])
        if query.get("status"):
            clauses.append("t.status = ?")
            params.append(query["status"])
        if query.get("trigger"):
            clauses.append("t.trigger = ?")
            params.append(query["trigger"])
        if query.get("platform"):
            clauses.append(
                "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
            )
            params.extend([query["platform"], query["platform"]])
        if query.get("barcode"):
            clauses.append(
                "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
            )
            params.extend([query["barcode"], query["barcode"]])

        sql = (
            "SELECT t.task_id, t.type, t.trigger, t.platform, t.barcode, t.status, "
            "t.item_count, t.success_count, t.failed_count, t.skipped_count, "
            "t.dry_run, t.message, t.created_at FROM tasks t"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY t.created_at DESC, t.rowid DESC"

        with self.db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        items = [self.db.row_to_task(r) for r in rows]
        return {"items": items, "total": len(items)}

    def get_task_items(self, task_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            exists = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not exists:
                raise ApiError(404, f"task not found: {task_id}")
            rows = conn.execute(
                "SELECT item_id, task_id, platform, store_code, warehouse_code, barcode, "
                "sku_id, delta, target_qty, status, reason, dry_run "
                "FROM task_items WHERE task_id = ? ORDER BY item_id ASC",
                (task_id,),
            ).fetchall()
        return {"items": [self.db.row_to_task_item(r) for r in rows]}

    def retry_task(self, task_id: str, now_dt: datetime) -> dict[str, Any]:
        lock = self._get_retry_lock(task_id)
        with lock:
            summary = retry_task(self.db, self.gw, task_id, now_dt, force_dry_run=self.is_dev)
        if summary is None:
            raise ApiError(404, f"task not found: {task_id}")
        return summary

    def list_write_ledger(self, query: dict[str, str]) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        for col in ("platform", "target_code", "barcode", "task_id"):
            if query.get(col):
                clauses.append(f"{col} = ?")
                params.append(query[col])
        if query.get("dry_run") in ("0", "1", "true", "false"):
            clauses.append("dry_run = ?")
            params.append(1 if query["dry_run"] in ("1", "true") else 0)
        if query.get("consumed") in ("0", "1", "true", "false"):
            clauses.append("consumed = ?")
            params.append(1 if query["consumed"] in ("1", "true") else 0)

        sql = (
            "SELECT id, platform, target_code, barcode, delta, target_qty, "
            "dry_run, consumed, task_id, created_at FROM write_ledger"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"

        with self.db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        items = [
            {
                "id": int(r["id"]),
                "platform": str(r["platform"]),
                "target_code": str(r["target_code"]),
                "barcode": str(r["barcode"]),
                "delta": r["delta"],
                "target_qty": r["target_qty"],
                "dry_run": bool(r["dry_run"]),
                "consumed": bool(r["consumed"]),
                "task_id": r["task_id"],
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
        return {"items": items}

    # --- Job Control & Execution ---

    def _validate_job_id(self, job_id: str) -> dict[str, Any]:
        job = self.db.get_job(job_id)
        if not job:
            raise ApiError(404, f"unknown job_id: {job_id}")
        return job

    def pause_job(self, job_id: str) -> dict[str, Any]:
        self._validate_job_id(job_id)
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET enabled = 0 WHERE job_id = ?", (job_id,))
        return self.db.get_job(job_id) or {"job_id": job_id, "enabled": False}

    def resume_job(self, job_id: str) -> dict[str, Any]:
        self._validate_job_id(job_id)
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET enabled = 1 WHERE job_id = ?", (job_id,))
        return self.db.get_job(job_id) or {"job_id": job_id, "enabled": True}

    def run_job(self, job_id: str, body: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        job = self._validate_job_id(job_id)
        trigger = str(body.get("trigger") or "manual").strip() if isinstance(body, dict) else "manual"
        if trigger not in ("manual", "schedule"):
            raise ApiError(400, f"invalid trigger: {trigger!r}")
        force = bool(body.get("force", False)) if isinstance(body, dict) else False
        raw_budget = body.get("budget_sec") if isinstance(body, dict) else None
        budget_sec = float(raw_budget) if raw_budget is not None else None

        now_iso = format_iso(now_dt)

        if not job["enabled"] and trigger == "schedule" and not force:
            self.db.record_job_run(job_id, "skipped", now_iso, "paused", {})
            return {
                "job_id": job_id,
                "status": "skipped",
                "ok": True,
                "skipped": True,
                "reason": "paused",
                "message": "paused",
                "stats": {},
            }

        lock = self._job_locks.setdefault(job_id, threading.Lock())
        with lock:
            try:
                if job_id == "mapping_rebuild":
                    res = run_mapping_rebuild(self.db, self.gw, now_dt)
                elif job_id == "combo_refresh":
                    res = run_combo_refresh(self.db, self.gw, now_dt)
                elif job_id == "poll_capture":
                    res = run_poll_capture(self.db, self.gw, now_dt, budget_sec=budget_sec)
                elif job_id == "broadcaster":
                    res = run_broadcaster(self.db, self.gw, now_dt, trigger=trigger, force_dry_run=self.is_dev)
                elif job_id == "full_calibration":
                    res = run_full_calibration(
                        self.db, self.gw, now_dt, trigger=trigger, budget_sec=budget_sec, force_dry_run=self.is_dev
                    )
                elif job_id == "whitelist_daily":
                    res = run_whitelist_daily(self.db, now_dt)
                else:
                    raise ApiError(404, f"unknown job_id: {job_id}")
            except GatewayError as e:
                res = {"status": "failed", "message": f"gateway error ({e.status}): {e.message}", "stats": {}}
            except ApiError:
                raise
            except Exception as e:
                res = {"status": "failed", "message": f"internal error: {e}", "stats": {}}

        status = str(res.get("status") or "ok")
        message = str(res.get("message") or "")
        stats = res.get("stats") or {}
        self.db.record_job_run(job_id, status, now_iso, message, stats)
        return {
            "job_id": job_id,
            "status": status,
            "ok": status != "failed",
            "skipped": status == "skipped",
            "message": message,
            "stats": stats,
        }
