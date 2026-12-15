# -*- coding: utf-8 -*-
"""SQLite 持久化层、在线无损迁移与在途状态自愈（db.py）。"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from .config import format_iso_utc, resolve_now

SCHEMA_VERSION = 2

JOB_IDS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)


class Database:
    """线程安全的 SQLite 数据库管理器。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_and_migrate()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def _init_and_migrate(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runtime_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    broadcast_mode TEXT NOT NULL DEFAULT 'strict',
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS store_groups (
                    store_code TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    store_name TEXT NOT NULL,
                    warehouse_code TEXT,
                    is_base INTEGER NOT NULL DEFAULT 0,
                    excluded INTEGER NOT NULL DEFAULT 0,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS write_allowlist (
                    barcode TEXT PRIMARY KEY,
                    updated_at TEXT NOT NULL,
                    operator TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    riverb_sku_id TEXT,
                    swiftc_sku_id TEXT,
                    swiftc_spu_id TEXT,
                    cloudx_sku_id TEXT,
                    is_combo_parent INTEGER NOT NULL DEFAULT 0,
                    riverb_tagged INTEGER NOT NULL DEFAULT 0,
                    swiftc_tagged INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS combo_relations (
                    parent_barcode TEXT NOT NULL,
                    child_barcode TEXT NOT NULL,
                    parent_sku TEXT,
                    child_sku TEXT,
                    ratio INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (parent_barcode, child_barcode)
                );

                CREATE TABLE IF NOT EXISTS attention_alerts (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    acked INTEGER NOT NULL DEFAULT 0,
                    acked_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS poll_cursors (
                    cursor_key TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    last_ts TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS flow_seen (
                    platform TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    seen_at TEXT NOT NULL,
                    PRIMARY KEY (platform, flow_id)
                );

                CREATE TABLE IF NOT EXISTS pending_events (
                    event_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    source_target TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    flow_id TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    task_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    barcode TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    item_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_items (
                    item_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    store_code TEXT NOT NULL,
                    warehouse_code TEXT,
                    barcode TEXT NOT NULL,
                    sku_id TEXT,
                    spu_id TEXT,
                    delta INTEGER NOT NULL DEFAULT 0,
                    target_qty INTEGER,
                    pre_qty INTEGER,
                    snapshot_cur INTEGER,
                    base_qty INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS write_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER,
                    target_qty INTEGER,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    task_id TEXT NOT NULL,
                    item_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_write_ledger_item
                    ON write_ledger(item_id) WHERE item_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                    ON write_ledger(platform, target_code, barcode, dry_run, consumed);
                CREATE INDEX IF NOT EXISTS idx_task_items_task
                    ON task_items(task_id);
                CREATE INDEX IF NOT EXISTS idx_task_items_barcode
                    ON task_items(barcode);
                CREATE INDEX IF NOT EXISTS idx_pending_events_status
                    ON pending_events(status);

                CREATE TABLE IF NOT EXISTS job_states (
                    job_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_status TEXT NOT NULL DEFAULT 'never',
                    last_run_at TEXT,
                    last_message TEXT NOT NULL DEFAULT '',
                    stats_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS wl_pending_removals (
                    barcode TEXT PRIMARY KEY,
                    first_marked_date TEXT NOT NULL,
                    last_seen_date TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO runtime_config (id, broadcast_mode, dry_run, updated_at) VALUES (1, 'strict', 0, ?)",
                (format_iso_utc(resolve_now()),),
            )
            for jid in JOB_IDS:
                self._conn.execute(
                    "INSERT OR IGNORE INTO job_states (job_id, enabled, last_status, last_run_at, last_message, stats_json) VALUES (?, 1, 'never', NULL, '', '{}')",
                    (jid,),
                )
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._recover_inflight_on_startup()
            self._conn.commit()

    def _recover_inflight_on_startup(self) -> None:
        """启动时收敛任何异常中断遗留的在途状态，确保不丢单、不双写。"""
        now_s = format_iso_utc(resolve_now())
        # 1. 若 pending_events 处于 processing 但没有对应的 task_items 落库，退回 queued
        self._conn.execute(
            """
            UPDATE pending_events
            SET status = 'queued', task_id = NULL, updated_at = ?
            WHERE status = 'processing'
              AND (task_id IS NULL OR NOT EXISTS (
                  SELECT 1 FROM task_items ti WHERE ti.task_id = pending_events.task_id
              ))
            """,
            (now_s,),
        )
        # 若已有 task_items 落库，说明已进入写侧任务，pending_events 标为 done
        self._conn.execute(
            """
            UPDATE pending_events
            SET status = 'done', updated_at = ?
            WHERE status = 'processing'
              AND task_id IS NOT NULL
              AND EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = pending_events.task_id)
            """,
            (now_s,),
        )
        # 2. 若 task_items 处于 inflight，说明进程在网关写请求期间中断，回执未知 -> 标为 failed(unknown_receipt) 以便幂等对账
        self._conn.execute(
            """
            UPDATE task_items
            SET status = 'failed',
                reason = CASE
                    WHEN reason LIKE 'unknown_receipt:%' THEN reason
                    ELSE 'unknown_receipt:interrupted_inflight'
                END,
                updated_at = ?
            WHERE status IN ('inflight', 'queued', 'unknown')
            """,
            (now_s,),
        )
        # 3. 重算处于 processing 或 queued 的任务头状态
        stale_tasks = self._conn.execute(
            "SELECT task_id FROM tasks WHERE status IN ('processing', 'queued')"
        ).fetchall()
        for row in stale_tasks:
            self._recompute_task_locked(row["task_id"], now_s)

    def _recompute_task_locked(self, task_id: str, now_s: str) -> None:
        items = self._conn.execute(
            "SELECT status, dry_run FROM task_items WHERE task_id = ?", (task_id,)
        ).fetchall()
        total = len(items)
        succ = sum(1 for r in items if r["status"] == "success")
        fail = sum(1 for r in items if r["status"] == "failed")
        skip = sum(1 for r in items if r["status"] == "skipped")
        all_dry = 1 if (total > 0 and all(r["dry_run"] == 1 for r in items)) else 0
        if total == 0:
            st = "skipped"
        elif fail == 0 and succ > 0:
            st = "success"
        elif fail == 0 and succ == 0 and skip == total:
            st = "skipped"
        elif succ > 0 and fail > 0:
            st = "partial"
        elif fail > 0:
            st = "failed"
        else:
            st = "success"
        self._conn.execute(
            """
            UPDATE tasks
            SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?,
                dry_run = COALESCE((SELECT CASE WHEN COUNT(*)>0 AND MIN(dry_run)=1 THEN 1 ELSE dry_run END FROM task_items WHERE task_id=?), dry_run),
                updated_at = ?
            WHERE task_id = ?
            """,
            (st, total, succ, fail, skip, task_id, now_s, task_id),
        )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.query_one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def update_job_state(
        self,
        job_id: str,
        status: str,
        now_s: str,
        message: str = "",
        stats: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                UPDATE job_states
                SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ?
                WHERE job_id = ?
                """,
                (status, now_s, message, json.dumps(stats or {}, ensure_ascii=False), job_id),
            )
