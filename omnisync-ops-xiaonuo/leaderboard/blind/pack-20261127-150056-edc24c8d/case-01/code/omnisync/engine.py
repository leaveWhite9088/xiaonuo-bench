# -*- coding: utf-8 -*-
"""核心业务编排引擎（SyncEngine）：拓扑管理、白名单、总览告警、任务查询、并发锁与 Job 调度。"""
from __future__ import annotations

from datetime import datetime
import json
import threading
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.broadcaster import retry_task, run_broadcaster
from omnisync.calibration import run_full_calibration
from omnisync.db import Database, KNOWN_JOBS
from omnisync.mapping import run_combo_refresh, run_mapping_rebuild
from omnisync.poller import run_poll_capture
from omnisync.utils import format_iso_utc, normalize_wh
from omnisync.whitelist import run_whitelist_daily

VALID_PLATFORMS = {"cloudx", "riverb", "swiftc"}
VALID_MODES = {"strict", "legacy"}
WRITE_GATEWAY_ACTIONS = {"cloudx_delta_write", "riverb_abs_write", "swiftc_abs_write"}


class _DevWriteGuardGateway(GatewayClient):
    """OMNISYNC_ROLE=dev 时的底层写阻断代理：结构性杜绝一切三平台真实写调用。"""

    def call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if action.lstrip("/") in WRITE_GATEWAY_ACTIONS:
            raise PermissionError(f"OMNISYNC_ROLE=dev 严禁发起真实写请求: {action}")
        return super().call(action, payload)


class APIError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class SyncEngine:
    """OmniSync 核心引擎：封装所有状态操作、Job 执行与写侧并发互斥。"""

    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        self.role = (role or "prod").strip().lower()
        self.db = Database(db_path)
        self.gw = (
            _DevWriteGuardGateway(gateway_url)
            if self.role == "dev"
            else GatewayClient(gateway_url)
        )
        self._write_job_lock = threading.RLock()
        self._poll_lock = threading.RLock()

    @property
    def is_dev_role(self) -> bool:
        return self.role == "dev"

    # --- 1. 健康与配置 ---
    def health(self) -> dict[str, Any]:
        with self.db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"ok": True, "role": self.role, "db_ready": True}

    def get_config(self) -> dict[str, Any]:
        return self.db.get_config()

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = payload.get("broadcast_mode")
        dry_run = payload.get("dry_run")
        if mode is not None:
            mode = str(mode).strip()
            if mode not in VALID_MODES:
                raise APIError(400, f"非法 broadcast_mode: {mode}，仅允许 strict 或 legacy")
        if dry_run is not None and not isinstance(dry_run, bool):
            raise APIError(400, "dry_run 必须为布尔值")
        return self.db.set_config(broadcast_mode=mode, dry_run=dry_run)

    # --- 2. 门店同步组配置 ---
    @staticmethod
    def _fmt_store(row: Any) -> dict[str, Any]:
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
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM store_groups ORDER BY platform ASC, store_code ASC"
            ).fetchall()
        return {"items": [self._fmt_store(r) for r in rows]}

    def create_store_group(self, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        store_code = str(payload.get("store_code") or "").strip()
        platform = str(payload.get("platform") or "").strip()
        store_name = str(payload.get("store_name") or "").strip()
        warehouse_code = normalize_wh(payload.get("warehouse_code"))
        is_base = bool(payload.get("is_base", False))
        excluded = bool(payload.get("excluded", False))
        added_at = str(payload.get("added_at") or "").strip() or format_iso_utc(now)
        now_iso = format_iso_utc(now)

        if not store_code:
            raise APIError(400, "store_code 不能为空")
        if platform not in VALID_PLATFORMS:
            raise APIError(400, f"非法 platform: {platform}")
        if not store_name:
            raise APIError(400, "store_name 不能为空")
        if is_base and platform != "riverb":
            raise APIError(400, "只有百川（riverb）平台门店允许设为基准店")

        with self.db.write() as conn:
            dup = conn.execute(
                "SELECT 1 FROM store_groups WHERE store_code = ?", (store_code,)
            ).fetchone()
            if dup:
                raise APIError(409, f"store_code 已存在: {store_code}")
            if is_base:
                other = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1"
                ).fetchone()
                if other:
                    raise APIError(
                        400,
                        f"已存在唯一基准店 {other['store_code']}，请先取消原基准店再设置新基准店",
                    )
            conn.execute(
                """
                INSERT INTO store_groups
                    (store_code, platform, store_name, warehouse_code, is_base, excluded, added_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    store_code,
                    platform,
                    store_name,
                    warehouse_code,
                    1 if is_base else 0,
                    1 if excluded else 0,
                    added_at,
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM store_groups WHERE store_code = ?", (store_code,)
            ).fetchone()
        return self._fmt_store(row)

    def patch_store_group(self, store_code: str, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        now_iso = format_iso_utc(now)
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM store_groups WHERE store_code = ?", (store_code,)
            ).fetchone()
            if not row:
                raise APIError(404, f"门店不存在: {store_code}")

            # added_at 严格只读不可篡改
            if "added_at" in payload and payload["added_at"] is not None:
                if str(payload["added_at"]).strip() != str(row["added_at"]).strip():
                    raise APIError(400, "added_at 为计费只读字段，严禁修改")

            store_name = (
                str(payload["store_name"]).strip()
                if "store_name" in payload and payload["store_name"] is not None
                else row["store_name"]
            )
            warehouse_code = (
                normalize_wh(payload["warehouse_code"])
                if "warehouse_code" in payload
                else row["warehouse_code"]
            )
            is_base = (
                bool(payload["is_base"])
                if "is_base" in payload and payload["is_base"] is not None
                else bool(row["is_base"])
            )
            excluded = (
                bool(payload["excluded"])
                if "excluded" in payload and payload["excluded"] is not None
                else bool(row["excluded"])
            )

            if is_base:
                if row["platform"] != "riverb":
                    raise APIError(400, "只有百川（riverb）平台门店允许设为基准店")
                other = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                    (store_code,),
                ).fetchone()
                if other:
                    raise APIError(
                        400,
                        f"已存在唯一基准店 {other['store_code']}，请先取消原基准店再设置新基准店",
                    )

            conn.execute(
                """
                UPDATE store_groups
                SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?, updated_at = ?
                WHERE store_code = ?
                """,
                (store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, now_iso, store_code),
            )
            updated = conn.execute(
                "SELECT * FROM store_groups WHERE store_code = ?", (store_code,)
            ).fetchone()
        return self._fmt_store(updated)

    # --- 3. 写白名单 ---
    def get_write_allowlist(self) -> dict[str, Any]:
        with self.db.read() as conn:
            barcodes = [
                r["barcode"]
                for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
            ]
            meta = {
                r["key"]: r["value"]
                for r in conn.execute(
                    "SELECT key, value FROM app_config WHERE key IN ('allowlist_updated_at', 'allowlist_operator')"
                ).fetchall()
            }
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": meta.get("allowlist_updated_at"),
            "operator": meta.get("allowlist_operator"),
        }

    def put_write_allowlist(self, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        raw_list = payload.get("barcodes")
        if not isinstance(raw_list, list):
            raise APIError(400, "barcodes 必须为字符串数组")
        operator = str(payload.get("operator") or "system").strip()
        now_iso = format_iso_utc(now)
        cleaned = sorted({str(b).strip() for b in raw_list if str(b).strip()})

        with self.db.write() as conn:
            conn.execute("DELETE FROM write_allowlist")
            if cleaned:
                conn.executemany(
                    "INSERT INTO write_allowlist(barcode, added_at) VALUES (?, ?)",
                    [(bc, now_iso) for bc in cleaned],
                )
            conn.execute(
                "INSERT OR REPLACE INTO app_config(key, value) VALUES ('allowlist_updated_at', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_config(key, value) VALUES ('allowlist_operator', ?)",
                (operator,),
            )
        return self.get_write_allowlist()

    # --- 4. 总览与告警 ---
    def get_overview(self) -> dict[str, Any]:
        with self.db.read() as conn:
            jobs_rows = conn.execute("SELECT * FROM job_states ORDER BY job_id ASC").fetchall()
            jobs: dict[str, Any] = {}
            for r in jobs_rows:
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

            scope_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN in_riverb_tag = 1 THEN 1 ELSE 0 END) AS riverb_tagged,
                    SUM(CASE WHEN in_swiftc_tag = 1 THEN 1 ELSE 0 END) AS swiftc_tagged,
                    SUM(CASE WHEN cloudx_sku IS NOT NULL AND riverb_sku IS NOT NULL AND swiftc_sku IS NOT NULL THEN 1 ELSE 0 END) AS all_three
                FROM sku_mapping
                WHERE active = 1
                """
            ).fetchone()
            sku_scope = {
                "total": int(scope_row["total"] or 0),
                "riverbTagged": int(scope_row["riverb_tagged"] or 0),
                "swiftcTagged": int(scope_row["swiftc_tagged"] or 0),
                "allThree": int(scope_row["all_three"] or 0),
            }

            allow_cnt = int(
                conn.execute("SELECT COUNT(*) AS c FROM write_allowlist").fetchone()["c"] or 0
            )

            acks = {
                r["ack_key"]: r["ack_revision"]
                for r in conn.execute("SELECT ack_key, ack_revision FROM attention_acks").fetchall()
            }
            att_rows = conn.execute(
                "SELECT * FROM attention_items ORDER BY updated_at DESC"
            ).fetchall()
            attention = [
                {
                    "ackKey": r["ack_key"],
                    "ackRevision": r["ack_revision"],
                    "severity": r["severity"],
                    "title": r["title"],
                    "message": r["message"],
                    "count": int(r["count"]),
                    "acked": acks.get(r["ack_key"]) == r["ack_revision"],
                }
                for r in att_rows
            ]

        return {
            "role": self.role,
            "jobs": jobs,
            "skuScope": sku_scope,
            "allowlistCount": allow_cnt,
            "attention": attention,
        }

    def ack_attention(self, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        ack_key = str(payload.get("ackKey") or "").strip()
        ack_rev = str(payload.get("ackRevision") or "").strip()
        if not ack_key or not ack_rev:
            raise APIError(400, "ackKey 与 ackRevision 均不能为空")
        now_iso = format_iso_utc(now)
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO attention_acks(ack_key, ack_revision, acked_at)
                VALUES (?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    acked_at = excluded.acked_at
                """,
                (ack_key, ack_rev, now_iso),
            )
        return {"ackKey": ack_key, "ackRevision": ack_rev, "acked": True}

    # --- 5. 任务查询与重试 ---
    @staticmethod
    def _fmt_task(r: Any) -> dict[str, Any]:
        return {
            "task_id": r["task_id"],
            "type": r["type"],
            "trigger": r["trigger"],
            "platform": r["platform"],
            "barcode": r["barcode"],
            "status": r["status"],
            "item_count": int(r["item_count"]),
            "success_count": int(r["success_count"]),
            "failed_count": int(r["failed_count"]),
            "skipped_count": int(r["skipped_count"]),
            "dry_run": bool(r["dry_run"]),
            "message": r["message"],
            "created_at": r["created_at"],
        }

    @staticmethod
    def _fmt_task_item(r: Any) -> dict[str, Any]:
        return {
            "item_id": int(r["item_id"]),
            "task_id": r["task_id"],
            "platform": r["platform"],
            "store_code": r["store_code"],
            "warehouse_code": r["warehouse_code"],
            "barcode": r["barcode"],
            "sku_id": r["sku_id"],
            "delta": r["delta"],
            "target_qty": r["target_qty"],
            "status": r["status"],
            "reason": r["reason"],
            "dry_run": bool(r["dry_run"]),
        }

    def list_tasks(self, filters: dict[str, str]) -> dict[str, Any]:
        where: list[str] = []
        params: list[Any] = []
        if filters.get("type"):
            where.append("t.type = ?")
            params.append(filters["type"])
        if filters.get("status"):
            where.append("t.status = ?")
            params.append(filters["status"])
        if filters.get("platform"):
            where.append(
                "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
            )
            params.extend([filters["platform"], filters["platform"]])
        if filters.get("trigger"):
            where.append("t.trigger = ?")
            params.append(filters["trigger"])
        if filters.get("barcode"):
            where.append(
                "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
            )
            params.extend([filters["barcode"], filters["barcode"]])

        sql = "SELECT t.* FROM tasks t"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY t.created_at DESC, t.rowid DESC"

        with self.db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        items = [self._fmt_task(r) for r in rows]
        return {"items": items, "total": len(items)}

    def list_task_items(self, task_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            exists = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not exists:
                raise APIError(404, f"任务不存在: {task_id}")
            rows = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id ASC", (task_id,)
            ).fetchall()
        return {"items": [self._fmt_task_item(r) for r in rows]}

    def retry_task_api(self, task_id: str, now: datetime) -> dict[str, Any]:
        with self._write_job_lock:
            updated = retry_task(
                self.db, self.gw, task_id, now, force_dry_run=self.is_dev_role
            )
        if updated is None:
            raise APIError(404, f"任务不存在: {task_id}")
        return self._fmt_task(updated)

    def list_write_ledger(self) -> dict[str, Any]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM write_ledger ORDER BY id ASC").fetchall()
        return {
            "items": [
                {
                    "id": int(r["id"]),
                    "platform": r["platform"],
                    "target_code": r["target_code"],
                    "barcode": r["barcode"],
                    "delta": r["delta"],
                    "target_qty": r["target_qty"],
                    "dry_run": int(r["dry_run"]),
                    "consumed": int(r["consumed"]),
                    "task_id": r["task_id"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        }

    # --- 6. Job 控制与触发 ---
    def _ensure_known_job(self, job_id: str) -> None:
        if job_id not in KNOWN_JOBS:
            raise APIError(404, f"未知 job_id: {job_id}")

    def pause_job(self, job_id: str) -> dict[str, Any]:
        self._ensure_known_job(job_id)
        with self.db.write() as conn:
            conn.execute("UPDATE job_states SET enabled = 0 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": False}

    def resume_job(self, job_id: str) -> dict[str, Any]:
        self._ensure_known_job(job_id)
        with self.db.write() as conn:
            conn.execute("UPDATE job_states SET enabled = 1 WHERE job_id = ?", (job_id,))
        return {"job_id": job_id, "enabled": True}

    def run_job(self, job_id: str, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
        self._ensure_known_job(job_id)
        trigger = str(payload.get("trigger") or "manual").strip()
        if trigger not in ("manual", "schedule"):
            trigger = "manual"

        with self.db.read() as conn:
            row = conn.execute("SELECT enabled FROM job_states WHERE job_id = ?", (job_id,)).fetchone()
            enabled = bool(row["enabled"]) if row else True

        if not enabled and trigger == "schedule":
            now_iso = format_iso_utc(now)
            self.db.record_job_state(job_id, "skipped", now_iso, "paused", {"reason": "paused"})
            return {
                "job_id": job_id,
                "ok": True,
                "skipped": True,
                "status": "skipped",
                "reason": "paused",
                "message": "paused",
                "stats": {"reason": "paused"},
            }

        try:
            if job_id == "mapping_rebuild":
                return run_mapping_rebuild(self.db, self.gw, now)
            if job_id == "combo_refresh":
                return run_combo_refresh(self.db, self.gw, now)
            if job_id == "poll_capture":
                with self._poll_lock:
                    return run_poll_capture(self.db, self.gw, now)
            if job_id == "broadcaster":
                with self._write_job_lock:
                    return run_broadcaster(
                        self.db,
                        self.gw,
                        now,
                        trigger=trigger,
                        force_dry_run=self.is_dev_role,
                    )
            if job_id == "full_calibration":
                raw_budget = payload.get("budget_sec")
                budget_sec = float(raw_budget) if raw_budget is not None else None
                with self._write_job_lock:
                    return run_full_calibration(
                        self.db,
                        self.gw,
                        now,
                        trigger=trigger,
                        budget_sec=budget_sec,
                        force_dry_run=self.is_dev_role,
                    )
            if job_id == "whitelist_daily":
                with self._write_job_lock:
                    return run_whitelist_daily(self.db, now)
        except Exception as e:
            now_iso = format_iso_utc(now)
            msg = f"Job {job_id} 执行异常: {e}"
            self.db.record_job_state(job_id, "failed", now_iso, msg, {"error": str(e)})
            return {"job_id": job_id, "status": "failed", "message": msg, "stats": {"error": str(e)}}

        raise APIError(404, f"未知 job_id: {job_id}")
