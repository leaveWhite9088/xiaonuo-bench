# -*- coding: utf-8 -*-
"""SQLite 持久化层：WAL 模式、并发事务控制、无损 Schema 迁移与数据访问辅助。"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

SCHEMA_VERSION = 2

KNOWN_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)


class Database:
    """线程安全的 SQLite 管理器（WAL + busy_timeout + BEGIN IMMEDIATE 写锁）。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._local = threading.local()
        self.init_and_migrate()

    def _connect(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self._local.conn = conn
        return conn

    def close_thread_conn(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        yield self._connect()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self._connect()
            in_tx = conn.in_transaction
            if not in_tx:
                conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                if not in_tx and conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if not in_tx and conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def init_and_migrate(self) -> None:
        """无损建表与增量迁移（绝不删表清空老数据）。"""
        with self._write_lock:
            conn = self._connect()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS store_groups (
                    store_code TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    store_name TEXT NOT NULL,
                    warehouse_code TEXT,
                    is_base INTEGER NOT NULL DEFAULT 0,
                    excluded INTEGER NOT NULL DEFAULT 0,
                    added_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS write_allowlist (
                    barcode TEXT PRIMARY KEY,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    cloudx_sku TEXT,
                    riverb_sku TEXT,
                    swiftc_sku TEXT,
                    swiftc_spu TEXT,
                    in_riverb_tag INTEGER NOT NULL DEFAULT 0,
                    in_swiftc_tag INTEGER NOT NULL DEFAULT 0,
                    is_combo_parent INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS combo_relations (
                    parent_barcode TEXT NOT NULL,
                    parent_sku TEXT,
                    child_barcode TEXT NOT NULL,
                    child_sku TEXT,
                    ratio INTEGER NOT NULL,
                    PRIMARY KEY (parent_barcode, child_barcode)
                );

                CREATE TABLE IF NOT EXISTS poll_cursors (
                    cursor_key TEXT PRIMARY KEY,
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
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    source_target TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    flow_id TEXT,
                    occurred_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    task_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pending_events_status
                    ON pending_events(status, event_id);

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
                CREATE INDEX IF NOT EXISTS idx_tasks_created
                    ON tasks(created_at DESC);

                CREATE TABLE IF NOT EXISTS task_items (
                    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    store_code TEXT NOT NULL,
                    warehouse_code TEXT,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    sku_id TEXT,
                    spu_id TEXT,
                    delta INTEGER,
                    pre_qty INTEGER,
                    target_qty INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    write_tag TEXT NOT NULL DEFAULT '',
                    unknown_receipt INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_task_items_task
                    ON task_items(task_id, item_id);
                CREATE INDEX IF NOT EXISTS idx_task_items_barcode
                    ON task_items(barcode);

                CREATE TABLE IF NOT EXISTS write_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER,
                    target_qty INTEGER,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    task_id TEXT,
                    item_id INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                    ON write_ledger(platform, target_code, barcode, dry_run, consumed, id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_write_ledger_item_unique
                    ON write_ledger(item_id) WHERE item_id IS NOT NULL;

                CREATE TABLE IF NOT EXISTS job_states (
                    job_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_status TEXT NOT NULL DEFAULT 'never',
                    last_run_at TEXT,
                    last_message TEXT NOT NULL DEFAULT '',
                    stats_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS attention_items (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attention_acks (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    acked_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS wl_pending_removals (
                    barcode TEXT PRIMARY KEY,
                    first_seen_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            # 默认配置
            conn.execute(
                "INSERT OR IGNORE INTO app_config(key, value) VALUES ('broadcast_mode', 'strict')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_config(key, value) VALUES ('dry_run', 'false')"
            )
            for jid in KNOWN_JOBS:
                conn.execute(
                    "INSERT OR IGNORE INTO job_states(job_id, enabled, last_status, last_run_at, last_message, stats_json) "
                    "VALUES (?, 1, 'never', NULL, '', '{}')",
                    (jid,),
                )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

            # 启动时清理孤立的 processing 事件（若无对应任务记录则退回 queued）
            conn.execute(
                """
                UPDATE pending_events
                SET status = 'queued', task_id = NULL
                WHERE status = 'processing'
                  AND (task_id IS NULL OR task_id NOT IN (SELECT task_id FROM tasks))
                """
            )

    # --- 便捷读写方法 ---
    def get_config(self) -> dict[str, Any]:
        with self.read() as conn:
            rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_config").fetchall()}
        return {
            "broadcast_mode": rows.get("broadcast_mode", "strict"),
            "dry_run": rows.get("dry_run", "false").lower() == "true",
        }

    def set_config(self, broadcast_mode: str | None = None, dry_run: bool | None = None) -> dict[str, Any]:
        with self.write() as conn:
            if broadcast_mode is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO app_config(key, value) VALUES ('broadcast_mode', ?)",
                    (broadcast_mode,),
                )
            if dry_run is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO app_config(key, value) VALUES ('dry_run', ?)",
                    ("true" if dry_run else "false",),
                )
        return self.get_config()

    def get_allowlist_set(self) -> set[str]:
        with self.read() as conn:
            return {r["barcode"] for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()}

    def record_job_state(
        self,
        job_id: str,
        status: str,
        run_at: str,
        message: str,
        stats: dict[str, Any],
    ) -> None:
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO job_states(job_id, enabled, last_status, last_run_at, last_message, stats_json)
                VALUES (?, 1, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    last_status = excluded.last_status,
                    last_run_at = excluded.last_run_at,
                    last_message = excluded.last_message,
                    stats_json = excluded.stats_json
                """,
                (job_id, status, run_at, message, json.dumps(stats, ensure_ascii=False)),
            )

    def insert_ledger(
        self,
        conn: sqlite3.Connection,
        *,
        platform: str,
        target_code: str,
        barcode: str,
        delta: int | None,
        target_qty: int | None,
        dry_run: bool,
        task_id: str | None,
        item_id: int | None,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO write_ledger
                (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                platform,
                target_code,
                barcode,
                delta,
                target_qty,
                1 if dry_run else 0,
                task_id,
                item_id,
                created_at,
            ),
        )

    def recompute_task_header(self, conn: sqlite3.Connection, task_id: str, updated_at: str) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT status, dry_run FROM task_items WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        item_count = len(rows)
        success_count = sum(1 for r in rows if r["status"] == "success")
        failed_count = sum(1 for r in rows if r["status"] == "failed")
        skipped_count = sum(1 for r in rows if r["status"] == "skipped")
        pending_count = sum(1 for r in rows if r["status"] in ("queued", "inflight"))

        if pending_count > 0:
            status = "queued"
        elif failed_count > 0 and success_count > 0:
            status = "partial"
        elif failed_count > 0 and success_count == 0:
            status = "failed"
        elif success_count > 0:
            status = "success"
        elif skipped_count > 0:
            status = "skipped"
        else:
            status = "success"

        non_skipped = [r for r in rows if r["status"] != "skipped"]
        if non_skipped:
            dry_run_flag = 1 if all(int(r["dry_run"]) == 1 for r in non_skipped) else 0
        else:
            dry_run_flag = 1 if (rows and all(int(r["dry_run"]) == 1 for r in rows)) else 0

        conn.execute(
            """
            UPDATE tasks
            SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?,
                dry_run = ?, updated_at = ?
            WHERE task_id = ?
            """,
            (status, item_count, success_count, failed_count, skipped_count, dry_run_flag, updated_at, task_id),
        )
        row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return dict(row) if row else {}
