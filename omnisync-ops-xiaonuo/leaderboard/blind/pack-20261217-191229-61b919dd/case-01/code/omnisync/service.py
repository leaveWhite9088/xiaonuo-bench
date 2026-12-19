# -*- coding: utf-8 -*-
"""OmniSync 业务服务层，协调数据库、网关、并发锁与各引擎 Job。"""
from __future__ import annotations

import json
import threading
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import (
    ALL_JOBS,
    VALID_BROADCAST_MODES,
    VALID_PLATFORMS,
    now_utc_iso,
)
from omnisync.db import Database
from omnisync.jobs.broadcaster import recover_inflight, retry_task, run_broadcaster
from omnisync.jobs.calibration import run_full_calibration
from omnisync.jobs.mapping import run_combo_refresh, run_mapping_rebuild
from omnisync.jobs.poll import run_poll_capture
from omnisync.jobs.whitelist import run_whitelist_daily


class ServiceError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class OmniSyncService:
    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        self.role = role or "prod"
        self.db = Database(db_path)
        self.gw = GatewayClient(gateway_url)
        self._write_lock = threading.RLock()
        self._is_dev = self.role == "dev"
        # 启动时尝试收敛异常中断遗留的在途状态
        try:
            with self._write_lock:
                recover_inflight(self.db, self.gw, force_dry=self._is_dev)
        except Exception:
            pass

    def close(self) -> None:
        self.db.close()

    # --- 健康与配置 ---
    def health(self) -> dict[str, Any]:
        return {"ok": True, "role": self.role, "db_ready": True}

    def get_config(self) -> dict[str, Any]:
        return self.db.get_runtime_config()

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if "broadcast_mode" in payload:
            mode = str(payload["broadcast_mode"])
            if mode not in VALID_BROADCAST_MODES:
                raise ServiceError(400, f"非法 broadcast_mode: {mode}")
            self.db.set_config_value("broadcast_mode", mode)
        if "dry_run" in payload:
            val = bool(payload["dry_run"])
            self.db.set_config_value("dry_run", "true" if val else "false")
        return self.db.get_runtime_config()

    # --- 门店同步组 ---
    @staticmethod
    def _format_store(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "store_code": row["store_code"],
            "platform": row["platform"],
            "store_name": row["store_name"],
            "warehouse_code": row["warehouse_code"],
            "is_base": bool(row["is_base"]),
            "excluded": bool(row["excluded"]),
            "added_at": row["added_at"],
        }

    def list_store_groups(self) -> dict[str, Any]:
        rows = self.db.get_all_stores()
        return {"items": [self._format_store(r) for r in rows]}

    def create_store_group(self, payload: dict[str, Any], mock_now: str | None = None) -> dict[str, Any]:
        store_code = str(payload.get("store_code") or "").strip()
        platform = str(payload.get("platform") or "").strip()
        store_name = str(payload.get("store_name") or "").strip()
        if not store_code:
            raise ServiceError(400, "store_code 不能为空")
        if platform not in VALID_PLATFORMS:
            raise ServiceError(400, f"非法 platform: {platform}")
        if not store_name:
            raise ServiceError(400, "store_name 不能为空")

        wh = payload.get("warehouse_code")
        warehouse_code = str(wh).strip() if wh is not None and str(wh).strip() != "" else None
        is_base = bool(payload.get("is_base", False))
        excluded = bool(payload.get("excluded", False))
        added_at = str(payload.get("added_at") or "").strip() or now_utc_iso(mock_now)

        if is_base and platform != "riverb":
            raise ServiceError(400, "仅 riverb 平台门店允许设为基准店")

        with self.db.transaction() as conn:
            exists = conn.execute("SELECT 1 FROM store_groups WHERE store_code = ?", (store_code,)).fetchone()
            if exists:
                raise ServiceError(409, f"store_code 已存在: {store_code}")
            if is_base:
                other_base = conn.execute("SELECT store_code FROM store_groups WHERE is_base = 1").fetchone()
                if other_base:
                    raise ServiceError(400, f"已存在基准店 {other_base['store_code']}，请先取消原基准店")
            conn.execute(
                """
                INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
            )

        row = self.db.query_one("SELECT * FROM store_groups WHERE store_code = ?", (store_code,))
        return self._format_store(row)

    def patch_store_group(self, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM store_groups WHERE store_code = ?", (store_code,)).fetchone()
            if row is None:
                raise ServiceError(404, f"门店不存在: {store_code}")
            cur = dict(row)

            if "added_at" in payload and payload["added_at"] is not None:
                if str(payload["added_at"]) != str(cur["added_at"]):
                    raise ServiceError(400, "added_at 为计费只读字段，严禁修改")

            store_name = str(payload["store_name"]).strip() if "store_name" in payload else cur["store_name"]
            if "warehouse_code" in payload:
                wh = payload["warehouse_code"]
                warehouse_code = str(wh).strip() if wh is not None and str(wh).strip() != "" else None
            else:
                warehouse_code = cur["warehouse_code"]

            is_base = bool(payload["is_base"]) if "is_base" in payload else bool(cur["is_base"])
            excluded = bool(payload["excluded"]) if "excluded" in payload else bool(cur["excluded"])

            if is_base:
                if cur["platform"] != "riverb":
                    raise ServiceError(400, "仅 riverb 平台门店允许设为基准店")
                other_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                    (store_code,),
                ).fetchone()
                if other_base:
                    raise ServiceError(400, f"已存在基准店 {other_base['store_code']}，请先取消原基准店")

            conn.execute(
                """
                UPDATE store_groups
                SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
                WHERE store_code = ?
                """,
                (store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, store_code),
            )
            updated = dict(conn.execute("SELECT * FROM store_groups WHERE store_code = ?", (store_code,)).fetchone())
        return self._format_store(updated)

    # --- 写白名单 ---
    def get_write_allowlist(self) -> dict[str, Any]:
        rows = self.db.query_all("SELECT barcode FROM write_allowlist ORDER BY barcode ASC")
        barcodes = [r["barcode"] for r in rows]
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": self.db.get_config_value("allowlist_updated_at"),
            "operator": self.db.get_config_value("allowlist_operator"),
        }

    def put_write_allowlist(self, payload: dict[str, Any], mock_now: str | None = None) -> dict[str, Any]:
        raw_bcs = payload.get("barcodes")
        if not isinstance(raw_bcs, list):
            raise ServiceError(400, "barcodes 必须为字符串列表")
        barcodes = sorted({str(b).strip() for b in raw_bcs if str(b).strip()})
        operator = str(payload.get("operator") or "").strip() or None
        now_iso = now_utc_iso(mock_now)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM write_allowlist")
            for bc in barcodes:
                conn.execute("INSERT INTO write_allowlist(barcode) VALUES (?)", (bc,))
        self.db.set_config_value("allowlist_updated_at", now_iso)
        if operator is not None:
            self.db.set_config_value("allowlist_operator", operator)
        return self.get_write_allowlist()

    # --- 总览与告警 ---
    def get_overview(self) -> dict[str, Any]:
        job_rows = self.db.query_all("SELECT * FROM job_states ORDER BY job_id ASC")
        jobs: dict[str, Any] = {}
        for r in job_rows:
            try:
                stats = json.loads(r["stats_json"] or "{}")
            except Exception:
                stats = {}
            jobs[r["job_id"]] = {
                "job_id": r["job_id"],
                "enabled": bool(r["enabled"]),
                "last_status": r["last_status"],
                "last_run_at": r["last_run_at"],
                "last_message": r["last_message"],
                "stats": stats,
            }

        sku_rows = self.db.query_all("SELECT riverb_tagged, swiftc_tagged, riverb_sku, swiftc_sku, cloudx_sku FROM sku_mapping")
        sku_scope = {
            "total": len(sku_rows),
            "riverbTagged": sum(1 for r in sku_rows if int(r["riverb_tagged"]) == 1),
            "swiftcTagged": sum(1 for r in sku_rows if int(r["swiftc_tagged"]) == 1),
            "allThree": sum(1 for r in sku_rows if r["riverb_sku"] and r["swiftc_sku"] and r["cloudx_sku"]),
        }

        allow_count = len(self.db.get_allowlist_set())

        att_rows = self.db.query_all("SELECT * FROM attention_items WHERE active = 1 ORDER BY ack_key ASC")
        ack_rows = self.db.query_all("SELECT ack_key, ack_revision FROM attention_acks")
        ack_map = {r["ack_key"]: r["ack_revision"] for r in ack_rows}
        attention = []
        for r in att_rows:
            acked = ack_map.get(r["ack_key"]) == r["ack_revision"]
            attention.append(
                {
                    "ackKey": r["ack_key"],
                    "ackRevision": r["ack_revision"],
                    "severity": r["severity"],
                    "title": r["title"],
                    "message": r["message"],
                    "count": int(r["count"]),
                    "acked": acked,
                }
            )

        return {
            "role": self.role,
            "jobs": jobs,
            "skuScope": sku_scope,
            "allowlistCount": allow_count,
            "attention": attention,
        }

    def ack_attention(self, payload: dict[str, Any], mock_now: str | None = None) -> dict[str, Any]:
        ack_key = str(payload.get("ackKey") or "").strip()
        ack_rev = str(payload.get("ackRevision") or "").strip()
        if not ack_key or not ack_rev:
            raise ServiceError(400, "ackKey 与 ackRevision 均不能为空")
        now_iso = now_utc_iso(mock_now)
        self.db.execute(
            """
            INSERT INTO attention_acks(ack_key, ack_revision, acked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(ack_key) DO UPDATE SET
                ack_revision = excluded.ack_revision,
                acked_at = excluded.acked_at
            """,
            (ack_key, ack_rev, now_iso),
        )
        return {"ok": True, "ackKey": ack_key, "ackRevision": ack_rev}

    # --- 任务查询与重试 ---
    @staticmethod
    def _format_task(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "type": row["type"],
            "trigger": row["trigger"],
            "platform": row["platform"],
            "barcode": row["barcode"],
            "status": row["status"],
            "item_count": int(row["item_count"]),
            "success_count": int(row["success_count"]),
            "failed_count": int(row["failed_count"]),
            "skipped_count": int(row["skipped_count"]),
            "dry_run": bool(row["dry_run"]),
            "message": row["message"] or "",
            "created_at": row["created_at"],
        }

    def list_tasks(self, params: dict[str, str]) -> dict[str, Any]:
        clauses: list[str] = []
        args: list[Any] = []
        if params.get("type"):
            clauses.append("t.type = ?")
            args.append(params["type"])
        if params.get("status"):
            clauses.append("t.status = ?")
            args.append(params["status"])
        if params.get("platform"):
            clauses.append("(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))")
            args.extend([params["platform"], params["platform"]])
        if params.get("barcode"):
            clauses.append("(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))")
            args.extend([params["barcode"], params["barcode"]])
        if params.get("trigger"):
            clauses.append("t.trigger = ?")
            args.append(params["trigger"])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.db.query_all(f"SELECT t.* FROM tasks t {where} ORDER BY t.created_at DESC", tuple(args))
        items = [self._format_task(r) for r in rows]
        return {"items": items, "total": len(items)}

    def get_task_items(self, task_id: str) -> dict[str, Any]:
        task = self.db.query_one("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,))
        if task is None:
            raise ServiceError(404, f"任务不存在: {task_id}")
        rows = self.db.query_all("SELECT * FROM task_items WHERE task_id = ? ORDER BY created_at ASC", (task_id,))
        items = [
            {
                "item_id": r["item_id"],
                "task_id": r["task_id"],
                "platform": r["platform"],
                "store_code": r["store_code"],
                "warehouse_code": r["warehouse_code"],
                "barcode": r["barcode"],
                "sku_id": r["sku_id"],
                "delta": r["delta"],
                "target_qty": r["target_qty"],
                "status": r["status"],
                "reason": r["reason"] or "",
                "dry_run": bool(r["dry_run"]),
            }
            for r in rows
        ]
        return {"items": items}

    def retry_task(self, task_id: str, mock_now: str | None = None) -> dict[str, Any]:
        with self._write_lock:
            row = retry_task(self.db, self.gw, task_id, mock_now=mock_now, force_dry=self._is_dev)
        if row is None:
            raise ServiceError(404, f"任务不存在: {task_id}")
        return self._format_task(row)

    # --- 写台账诊断 ---
    def list_write_ledger(self) -> dict[str, Any]:
        rows = self.db.query_all("SELECT * FROM write_ledger ORDER BY id ASC")
        items = [
            {
                "id": int(r["id"]),
                "platform": r["platform"],
                "target_code": r["target_code"],
                "barcode": r["barcode"],
                "delta": r["delta"],
                "target_qty": r["target_qty"],
                "dry_run": bool(r["dry_run"]),
                "consumed": bool(r["consumed"]),
                "task_id": r["task_id"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
        return {"items": items}

    # --- Job 控制与触发 ---
    def _ensure_job_exists(self, job_id: str) -> dict[str, Any]:
        if job_id not in ALL_JOBS:
            raise ServiceError(404, f"未知 job_id: {job_id}")
        row = self.db.query_one("SELECT * FROM job_states WHERE job_id = ?", (job_id,))
        if row is None:
            raise ServiceError(404, f"未知 job_id: {job_id}")
        return row

    def pause_job(self, job_id: str) -> dict[str, Any]:
        self._ensure_job_exists(job_id)
        self.db.execute("UPDATE job_states SET enabled = 0 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": False}

    def resume_job(self, job_id: str) -> dict[str, Any]:
        self._ensure_job_exists(job_id)
        self.db.execute("UPDATE job_states SET enabled = 1 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": True}

    def run_job(self, job_id: str, payload: dict[str, Any], mock_now: str | None = None) -> dict[str, Any]:
        state = self._ensure_job_exists(job_id)
        trigger = str(payload.get("trigger") or "manual").strip()
        if trigger == "schedule" and not bool(state["enabled"]):
            return {"ok": True, "skipped": True, "reason": "paused", "job_id": job_id, "status": "skipped", "message": "paused", "stats": {}}

        raw_budget = payload.get("budget_sec")
        budget_sec = float(raw_budget) if raw_budget is not None else None

        with self._write_lock:
            if job_id == "mapping_rebuild":
                return run_mapping_rebuild(self.db, self.gw, mock_now=mock_now)
            if job_id == "combo_refresh":
                return run_combo_refresh(self.db, self.gw, mock_now=mock_now)
            if job_id == "poll_capture":
                return run_poll_capture(self.db, self.gw, mock_now=mock_now)
            if job_id == "broadcaster":
                return run_broadcaster(self.db, self.gw, mock_now=mock_now, trigger=trigger, force_dry=self._is_dev)
            if job_id == "full_calibration":
                return run_full_calibration(
                    self.db, self.gw, mock_now=mock_now, trigger=trigger, budget_sec=budget_sec, force_dry=self._is_dev
                )
            if job_id == "whitelist_daily":
                return run_whitelist_daily(self.db, mock_now=mock_now)
        raise ServiceError(404, f"未知 job_id: {job_id}")
