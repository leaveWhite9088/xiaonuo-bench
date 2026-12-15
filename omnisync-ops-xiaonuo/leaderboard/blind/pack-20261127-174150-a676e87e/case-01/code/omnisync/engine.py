# -*- coding: utf-8 -*-
"""OmniSync 核心编排门面：装配持久化、拓扑、映射、白名单日结、轮询、合批写引擎与 dev 写防火墙（omnisync/engine.py）。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import threading
from typing import Any

_WS_ROOT = str(Path(__file__).resolve().parent.parent)
if _WS_ROOT not in sys.path:
    sys.path.insert(0, _WS_ROOT)

from gateway_sdk import GatewayClient  # noqa: E402

from .clock import format_iso_utc  # noqa: E402
from .db import ALL_JOB_IDS, Database  # noqa: E402
from .guards import DevReadOnlyGatewayProxy  # noqa: E402
from .mapping import MappingManager  # noqa: E402
from .poller import PollCaptureService  # noqa: E402
from .topology import TopologyManager, ValidationError  # noqa: E402
from .whitelist import WhitelistDailyService  # noqa: E402
from .writer import WriteExecutionService  # noqa: E402


class OmniSyncEngine:
    """统一领域服务层，对外提供线程安全的配置、拓扑、Job 控制、任务查询与重试能力。"""

    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        self.role = (role or "prod").strip().lower() or "prod"
        self.is_dev = self.role == "dev"
        self.db = Database(db_path)
        raw_gw = GatewayClient(gateway_url)
        # INC-06：dev 角色在引擎层强制演练 + 在 SDK 传输层套上只读防火墙双重阻断真写
        self.gw: Any = DevReadOnlyGatewayProxy(raw_gw) if self.is_dev else raw_gw

        self.topology = TopologyManager(self.db)
        self.mapping = MappingManager(self.db)
        self.poller = PollCaptureService(self.db, self.topology, self.mapping)
        self.whitelist = WhitelistDailyService(self.db, self.topology, self.mapping)
        self.writer = WriteExecutionService(self.db, self.topology, self.mapping)

        self._catalog_lock = threading.RLock()
        self._poll_lock = threading.RLock()
        self._write_lock = threading.RLock()

        # 启动即自动无损收敛任何异常中断遗留的在途状态
        try:
            with self._write_lock:
                self.writer.recover_inflight(self.gw, datetime.now(timezone.utc), force_dry_run=self.is_dev)
        except Exception:
            pass

    @property
    def valid_job_ids(self) -> tuple[str, ...]:
        return ALL_JOB_IDS

    def get_health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "role": self.role,
            "db_ready": self.db.ping(),
        }

    def get_overview(self) -> dict[str, Any]:
        with self.db.read_conn() as conn:
            j_rows = conn.execute("SELECT * FROM job_states ORDER BY job_id ASC;").fetchall()
            wl_cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM write_allowlist;").fetchone()

        jobs_dict: dict[str, dict[str, Any]] = {}
        for r in j_rows:
            jid = str(r["job_id"])
            try:
                stats = json.loads(str(r["stats_json"] or "{}"))
            except Exception:
                stats = {}
            jobs_dict[jid] = {
                "job_id": jid,
                "enabled": bool(r["enabled"]),
                "last_status": str(r["last_status"] or "never"),
                "last_run_at": r["last_run_at"] if r["last_run_at"] else None,
                "last_message": str(r["last_message"] or ""),
                "stats": stats,
            }

        return {
            "role": self.role,
            "jobs": jobs_dict,
            "skuScope": self.mapping.get_sku_scope_stats(),
            "allowlistCount": int(wl_cnt_row["cnt"] or 0),
            "attention": self.mapping.get_attention_list(),
        }

    # --- Job 控制 ---
    def _ensure_valid_job(self, job_id: str) -> str:
        jid = str(job_id or "").strip()
        if jid not in self.valid_job_ids:
            raise ValidationError(f"Unknown job_id: {jid!r}", 404)
        return jid

    def pause_job(self, job_id: str) -> dict[str, Any]:
        jid = self._ensure_valid_job(job_id)
        with self.db.write_tx() as conn:
            conn.execute("UPDATE job_states SET enabled = 0 WHERE job_id = ?;", (jid,))
        return {"job_id": jid, "enabled": False}

    def resume_job(self, job_id: str) -> dict[str, Any]:
        jid = self._ensure_valid_job(job_id)
        with self.db.write_tx() as conn:
            conn.execute("UPDATE job_states SET enabled = 1 WHERE job_id = ?;", (jid,))
        return {"job_id": jid, "enabled": True}

    def run_job(self, job_id: str, payload: dict[str, Any] | None, now_dt: datetime) -> dict[str, Any]:
        jid = self._ensure_valid_job(job_id)
        body = payload if isinstance(payload, dict) else {}
        trigger = str(body.get("trigger") or "manual").strip().lower()
        if trigger not in ("manual", "schedule"):
            raise ValidationError(f"Invalid trigger: {trigger!r}; expected manual or schedule", 400)
        force = bool(body.get("force", False))

        budget_sec: float | None = None
        if body.get("budget_sec") is not None:
            try:
                budget_sec = float(body["budget_sec"])
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"Invalid budget_sec: {body.get('budget_sec')!r}", 400) from exc

        now_iso = format_iso_utc(now_dt)

        with self.db.read_conn() as conn:
            j_row = conn.execute("SELECT enabled FROM job_states WHERE job_id = ?;", (jid,)).fetchone()
        enabled = bool(j_row["enabled"]) if j_row is not None else True

        if not enabled and trigger == "schedule" and not force:
            with self.db.write_tx() as conn:
                conn.execute(
                    "UPDATE job_states SET last_status = 'skipped', last_run_at = ?, last_message = 'paused' WHERE job_id = ?;",
                    (now_iso, jid),
                )
            return {
                "ok": True,
                "skipped": True,
                "reason": "paused",
                "job_id": jid,
                "status": "skipped",
                "message": "paused",
                "stats": {},
            }

        try:
            job_status = "ok"
            job_msg = "ok"
            if jid == "mapping_rebuild":
                with self._catalog_lock:
                    stats = self.mapping.rebuild_mapping(self.gw, now_dt)
            elif jid == "combo_refresh":
                with self._catalog_lock:
                    stats = self.mapping.refresh_combos(self.gw, now_dt)
            elif jid == "whitelist_daily":
                with self._catalog_lock:
                    job_status, job_msg, stats = self.whitelist.run_whitelist_daily(now_dt)
            elif jid == "poll_capture":
                with self._write_lock:
                    self.writer.recover_inflight(self.gw, now_dt, force_dry_run=self.is_dev)
                with self._poll_lock:
                    stats = self.poller.run_poll_capture(
                        self.gw, now_dt, trigger=trigger, force_dry_run=self.is_dev
                    )
            elif jid == "broadcaster":
                with self._write_lock:
                    stats = self.writer.run_broadcaster(
                        self.gw, now_dt, trigger=trigger, force_dry_run=self.is_dev
                    )
            elif jid == "full_calibration":
                with self._write_lock:
                    stats = self.writer.run_full_calibration(
                        self.gw,
                        now_dt,
                        trigger=trigger,
                        budget_sec=budget_sec,
                        force_dry_run=self.is_dev,
                    )
            else:
                raise ValidationError(f"Unsupported job_id: {jid}", 404)

            # 整包覆写本轮干净 stats_json（杜绝跨轮脏键残留）
            with self.db.write_tx() as conn:
                conn.execute(
                    "UPDATE job_states SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ? WHERE job_id = ?;",
                    (job_status, now_iso, job_msg, json.dumps(stats, ensure_ascii=False), jid),
                )
            res: dict[str, Any] = {
                "ok": True,
                "job_id": jid,
                "status": job_status,
                "message": job_msg,
                "stats": stats,
            }
            if job_status == "skipped":
                res["skipped"] = True
                res["reason"] = job_msg
            return res
        except ValidationError:
            raise
        except Exception as exc:
            err_msg = str(exc)
            with self.db.write_tx() as conn:
                conn.execute(
                    "UPDATE job_states SET last_status = 'failed', last_run_at = ?, last_message = ?, stats_json = '{}' WHERE job_id = ?;",
                    (now_iso, err_msg, jid),
                )
            return {
                "ok": False,
                "job_id": jid,
                "status": "failed",
                "message": err_msg,
                "stats": {},
            }

    # --- 任务查询与重试 ---
    def list_tasks(self, filters: dict[str, str]) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []

        if filters.get("type"):
            clauses.append("t.type = ?")
            params.append(filters["type"])
        if filters.get("status"):
            clauses.append("t.status = ?")
            params.append(filters["status"])
        if filters.get("trigger"):
            clauses.append("t.trigger = ?")
            params.append(filters["trigger"])
        if filters.get("platform"):
            p = filters["platform"]
            clauses.append(
                "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
            )
            params.extend([p, p])
        if filters.get("barcode"):
            bc = filters["barcode"]
            clauses.append(
                "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
            )
            params.extend([bc, bc])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks t {where_sql} ORDER BY t.seq DESC;"
        with self.db.read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        items = [self.writer._task_row_to_dict(r) for r in rows]
        return {"items": items, "total": len(items)}

    def get_task_items(self, task_id: str) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        with self.db.read_conn() as conn:
            t_row = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?;", (tid,)).fetchone()
            if t_row is None:
                raise ValidationError(f"Task '{tid}' not found", 404)
            rows = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id ASC;",
                (tid,),
            ).fetchall()
        items = [
            {
                "item_id": int(r["item_id"]),
                "task_id": str(r["task_id"]),
                "platform": str(r["platform"]),
                "store_code": str(r["store_code"]),
                "warehouse_code": r["warehouse_code"] if r["warehouse_code"] else None,
                "barcode": str(r["barcode"]),
                "sku_id": str(r["sku_id"]),
                "delta": int(r["delta"]),
                "target_qty": int(r["target_qty"]) if r["target_qty"] is not None else None,
                "status": str(r["status"]),
                "reason": str(r["reason"] or ""),
                "dry_run": bool(r["dry_run"]),
            }
            for r in rows
        ]
        return {"items": items}

    def retry_task(self, task_id: str, now_dt: datetime) -> dict[str, Any]:
        with self._write_lock:
            return self.writer.retry_task(self.gw, task_id, now_dt, force_dry_run=self.is_dev)

    def list_write_ledger(self, filters: dict[str, str]) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if filters.get("platform"):
            clauses.append("platform = ?")
            params.append(filters["platform"])
        if filters.get("barcode"):
            clauses.append("barcode = ?")
            params.append(filters["barcode"])
        if filters.get("task_id"):
            clauses.append("task_id = ?")
            params.append(filters["task_id"])
        if filters.get("dry_run") in ("0", "1", "true", "false"):
            val = 1 if filters["dry_run"] in ("1", "true") else 0
            clauses.append("dry_run = ?")
            params.append(val)
        if filters.get("consumed") in ("0", "1", "true", "false"):
            val = 1 if filters["consumed"] in ("1", "true") else 0
            clauses.append("consumed = ?")
            params.append(val)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_conn() as conn:
            rows = conn.execute(f"SELECT * FROM write_ledger {where_sql} ORDER BY id ASC;", params).fetchall()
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
                "task_id": str(r["task_id"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
        return {"items": items}
