# -*- coding: utf-8 -*-
"""OmniSync 核心作业调度、并发锁、dev 防写门卫、总览与任务查询服务（omnisync/engine.py）。"""
from __future__ import annotations

import json
import threading
from typing import Any

from gateway_sdk import GatewayClient, GatewayError

from .broadcaster import (
    format_task_item_row,
    format_task_row,
    recover_inflight_state,
    retry_task,
    run_broadcaster,
)
from .calibration import run_full_calibration
from .db import ALL_JOBS, Database, utc_now_iso
from .mapping import (
    ack_attention,
    get_attention_list,
    get_sku_scope_summary,
    run_combo_refresh,
    run_mapping_rebuild,
)
from .poller import run_poll_capture
from .topology import (
    ValidationError,
    create_store_group,
    get_config,
    get_write_allowlist,
    list_store_groups,
    set_write_allowlist,
    update_config,
    update_store_group,
)
from .whitelist import run_whitelist_daily

WRITE_GW_ACTIONS = frozenset({"cloudx_delta_write", "riverb_abs_write", "swiftc_abs_write"})


class RoleAwareGatewayClient(GatewayClient):
    """带角色防写闸门的网关客户端：当 role='dev' 时结构性拦截一切三平台真实写调用。"""

    def __init__(self, base_url: str, role: str = "prod", timeout: float = 15.0) -> None:
        super().__init__(base_url=base_url, timeout=timeout)
        self.role = (role or "prod").strip().lower()

    def call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        clean_action = action.lstrip("/")
        if self.role == "dev" and clean_action in WRITE_GW_ACTIONS:
            raise GatewayError(
                403,
                f"OMNISYNC_ROLE=dev forbids real platform write action: {clean_action}",
                kind="structural",
            )
        return super().call(action, payload)


class OmniSyncEngine:
    """统一封装数据库、网关调用、并发互斥锁与启动自愈的业务引擎。"""

    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        self.role = (role or "prod").strip().lower()
        self.db = Database(db_path)
        self.gw = RoleAwareGatewayClient(gateway_url, role=self.role)
        self._exec_lock = threading.RLock()
        self.supported_jobs = set(ALL_JOBS)
        try:
            recover_inflight_state(self.db, self.gw, role=self.role)
        except Exception:
            pass

    def close(self) -> None:
        self.db.close()

    def get_health(self) -> dict[str, Any]:
        return {"ok": True, "role": self.role, "db_ready": True}

    def get_config(self) -> dict[str, Any]:
        return get_config(self.db)

    def update_config(self, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
        return update_config(self.db, payload, now_iso=now_iso)

    def list_stores(self) -> dict[str, Any]:
        return {"items": list_store_groups(self.db)}

    def create_store(self, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
        return create_store_group(self.db, payload, now_iso=now_iso)

    def patch_store(self, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
        return update_store_group(self.db, store_code, payload)

    def get_allowlist(self) -> dict[str, Any]:
        return get_write_allowlist(self.db)

    def put_allowlist(self, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
        return set_write_allowlist(self.db, payload, now_iso=now_iso)

    def get_overview(self) -> dict[str, Any]:
        with self.db.read() as conn:
            job_rows = conn.execute(
                "SELECT job_id, enabled, last_status, last_run_at, last_message, stats_json FROM jobs ORDER BY job_id ASC"
            ).fetchall()
        jobs_map: dict[str, dict[str, Any]] = {}
        for r in job_rows:
            jid = str(r["job_id"])
            try:
                stats = json.loads(str(r["stats_json"] or "{}"))
                if not isinstance(stats, dict):
                    stats = {}
            except Exception:
                stats = {}
            if jid == "full_calibration" and "unrun" in stats:
                stats["budgetHit"] = bool(int(stats.get("unrun") or 0) > 0)
            jobs_map[jid] = {
                "job_id": jid,
                "enabled": bool(r["enabled"]),
                "last_status": str(r["last_status"] or "never"),
                "last_run_at": str(r["last_run_at"]) if r["last_run_at"] else None,
                "last_message": str(r["last_message"] or ""),
                "stats": stats,
            }
        scope = get_sku_scope_summary(self.db)
        allowlist = get_write_allowlist(self.db)
        attention = get_attention_list(self.db)
        return {
            "role": self.role,
            "jobs": jobs_map,
            "skuScope": scope,
            "allowlistCount": allowlist["count"],
            "attention": attention,
        }

    def ack_overview_attention(self, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
        return ack_attention(self.db, payload, now_iso=now_iso)

    def list_tasks(self, query: dict[str, str]) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []

        t_type = (query.get("type") or "").strip()
        if t_type:
            clauses.append("t.type = ?")
            params.append(t_type)

        status = (query.get("status") or "").strip()
        if status:
            clauses.append("t.status = ?")
            params.append(status)

        trigger = (query.get("trigger") or "").strip()
        if trigger:
            clauses.append("t.trigger = ?")
            params.append(trigger)

        platform = (query.get("platform") or "").strip()
        if platform:
            clauses.append(
                "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
            )
            params.extend([platform, platform])

        barcode = (query.get("barcode") or "").strip()
        if barcode:
            clauses.append(
                "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
            )
            params.extend([barcode, barcode])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT t.* FROM tasks t {where_sql} ORDER BY t.created_at DESC, t.rowid DESC"

        with self.db.read() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        items = [format_task_row(r) for r in rows]
        return {"items": items, "total": len(items)}

    def get_task_items(self, task_id: str) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        with self.db.read() as conn:
            t_row = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if t_row is None:
                raise ValidationError(f"未找到任务: {tid}", 404)
            rows = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id ASC",
                (tid,),
            ).fetchall()
        return {"items": [format_task_item_row(r) for r in rows]}

    def retry_task(self, task_id: str, now_iso: str | None = None) -> dict[str, Any]:
        with self._exec_lock:
            return retry_task(self.db, self.gw, task_id, now_iso=now_iso, role=self.role)

    def get_write_ledger(self) -> dict[str, Any]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT id, platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at
                FROM write_ledger
                ORDER BY id ASC
                """
            ).fetchall()
        return {
            "items": [
                {
                    "id": int(r["id"]),
                    "platform": str(r["platform"]),
                    "target_code": str(r["target_code"]),
                    "barcode": str(r["barcode"]),
                    "delta": int(r["delta"]),
                    "target_qty": int(r["target_qty"]) if r["target_qty"] is not None else None,
                    "dry_run": int(r["dry_run"]),
                    "consumed": int(r["consumed"]),
                    "task_id": str(r["task_id"]) if r["task_id"] else None,
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]
        }

    def _ensure_job_exists(self, job_id: str) -> dict[str, Any]:
        jid = str(job_id or "").strip()
        if jid not in self.supported_jobs:
            raise ValidationError(f"未知 job_id: {jid}", 404)
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
            if row is None:
                raise ValidationError(f"未知 job_id: {jid}", 404)
            return dict(row)

    def pause_job(self, job_id: str) -> dict[str, Any]:
        self._ensure_job_exists(job_id)
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET enabled = 0 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": False}

    def resume_job(self, job_id: str) -> dict[str, Any]:
        self._ensure_job_exists(job_id)
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET enabled = 1 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": True}

    def run_job(self, job_id: str, payload: dict[str, Any] | None = None, now_iso: str | None = None) -> dict[str, Any]:
        job_row = self._ensure_job_exists(job_id)
        body = payload if isinstance(payload, dict) else {}
        trigger = str(body.get("trigger") or "manual").strip() or "manual"
        budget_sec = body.get("budget_sec")
        force = bool(body.get("force", False))
        ts = now_iso or utc_now_iso()

        if not bool(job_row["enabled"]) and trigger == "schedule" and not force:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET last_status = 'skipped', last_run_at = ?, last_message = 'paused' WHERE job_id = ?",
                    (ts, job_id),
                )
            return {
                "ok": True,
                "skipped": True,
                "reason": "paused",
                "job_id": job_id,
                "status": "skipped",
                "message": "paused",
                "stats": {},
            }

        with self._exec_lock:
            try:
                if job_id == "mapping_rebuild":
                    stats = run_mapping_rebuild(self.db, self.gw, now_iso=ts)
                elif job_id == "combo_refresh":
                    stats = run_combo_refresh(self.db, self.gw, now_iso=ts)
                elif job_id == "poll_capture":
                    b_val = float(budget_sec) if budget_sec is not None else None
                    stats = run_poll_capture(
                        self.db, self.gw, now_iso=ts, trigger=trigger, budget_sec=b_val, role=self.role
                    )
                elif job_id == "broadcaster":
                    stats = run_broadcaster(self.db, self.gw, now_iso=ts, role=self.role)
                elif job_id == "full_calibration":
                    b_val = float(budget_sec) if budget_sec is not None else None
                    stats = run_full_calibration(
                        self.db, self.gw, now_iso=ts, trigger=trigger, budget_sec=b_val, role=self.role
                    )
                elif job_id == "whitelist_daily":
                    stats = run_whitelist_daily(self.db, now_iso=ts)
                    if stats.get("skipped"):
                        reason = str(stats.get("reason") or "upstream_mapping_not_ready")
                        clean_stats = {k: v for k, v in stats.items() if k not in ("skipped", "reason")}
                        with self.db.transaction() as conn:
                            conn.execute(
                                """
                                UPDATE jobs
                                SET last_status = 'skipped', last_run_at = ?, last_message = ?, stats_json = ?
                                WHERE job_id = ?
                                """,
                                (ts, reason, json.dumps(clean_stats, ensure_ascii=False), job_id),
                            )
                        return {
                            "ok": True,
                            "skipped": True,
                            "reason": reason,
                            "job_id": job_id,
                            "status": "skipped",
                            "message": reason,
                            "stats": clean_stats,
                        }
                else:
                    raise ValidationError(f"未知 job_id: {job_id}", 404)

                msg = "ok"
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET last_status = 'ok', last_run_at = ?, last_message = ?, stats_json = ?
                        WHERE job_id = ?
                        """,
                        (ts, msg, json.dumps(stats, ensure_ascii=False), job_id),
                    )
                return {
                    "ok": True,
                    "job_id": job_id,
                    "status": "ok",
                    "message": msg,
                    "stats": stats,
                }
            except ValidationError as verr:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET last_status = 'failed', last_run_at = ?, last_message = ? WHERE job_id = ?",
                        (ts, verr.message, job_id),
                    )
                raise
            except GatewayError as gerr:
                err_msg = f"GatewayError({gerr.status}): {gerr.message}"
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET last_status = 'failed', last_run_at = ?, last_message = ? WHERE job_id = ?",
                        (ts, err_msg, job_id),
                    )
                return {
                    "ok": False,
                    "job_id": job_id,
                    "status": "failed",
                    "message": err_msg,
                    "stats": {},
                }
            except Exception as exc:
                err_msg = str(exc)
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET last_status = 'failed', last_run_at = ?, last_message = ? WHERE job_id = ?",
                        (ts, err_msg, job_id),
                    )
                return {
                    "ok": False,
                    "job_id": job_id,
                    "status": "failed",
                    "message": err_msg,
                    "stats": {},
                }
