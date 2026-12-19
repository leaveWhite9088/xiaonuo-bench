# -*- coding: utf-8 -*-
"""SQLite 持久化层与无损平滑迁移。"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from omnisync.config import ALL_JOBS


SCHEMA_VERSION = 2


class Database:
    """线程安全的 SQLite 数据库封装，支持 WAL 模式与无损 Schema 迁移。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._migrate()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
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

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self.transaction() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount

    def _migrate(self) -> None:
        with self.transaction() as conn:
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
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS write_allowlist (
                    barcode TEXT PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    name TEXT,
                    riverb_sku TEXT,
                    riverb_tagged INTEGER NOT NULL DEFAULT 0,
                    is_combo_parent INTEGER NOT NULL DEFAULT 0,
                    swiftc_sku TEXT,
                    swiftc_spu TEXT,
                    swiftc_tagged INTEGER NOT NULL DEFAULT 0,
                    cloudx_sku TEXT,
                    updated_at TEXT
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
                    cursor_ts TEXT NOT NULL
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
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    trigger TEXT NOT NULL DEFAULT 'manual',
                    platform TEXT,
                    barcode TEXT,
                    status TEXT NOT NULL,
                    item_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS task_items (
                    item_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    store_code TEXT,
                    warehouse_code TEXT,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    sku_id TEXT,
                    spu_id TEXT,
                    delta INTEGER,
                    target_qty INTEGER,
                    pre_qty INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    write_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_task_items_task_id ON task_items(task_id);
                CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode);
                CREATE INDEX IF NOT EXISTS idx_task_items_status ON task_items(status);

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
                    item_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_write_ledger_lookup
                    ON write_ledger(platform, target_code, barcode, dry_run, consumed);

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
                    active INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS attention_acks (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    acked_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS wl_pending_removals (
                    barcode TEXT PRIMARY KEY,
                    first_seen_date TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS wl_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_config(key, value) VALUES ('broadcast_mode', 'strict')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_config(key, value) VALUES ('dry_run', 'false')"
            )
            for jid in ALL_JOBS:
                conn.execute(
                    "INSERT OR IGNORE INTO job_states(job_id, enabled, last_status, last_message, stats_json) VALUES (?, 1, 'never', '', '{}')",
                    (jid,),
                )

    # --- 配置辅助 ---
    def get_config_value(self, key: str, default: str | None = None) -> str | None:
        row = self.query_one("SELECT value FROM app_config WHERE key = ?", (key,))
        return row["value"] if row is not None else default

    def set_config_value(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO app_config(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_runtime_config(self) -> dict[str, Any]:
        mode = self.get_config_value("broadcast_mode", "strict") or "strict"
        dry = (self.get_config_value("dry_run", "false") or "false").lower() == "true"
        return {"broadcast_mode": mode, "dry_run": dry}

    def get_allowlist_set(self) -> set[str]:
        rows = self.query_all("SELECT barcode FROM write_allowlist ORDER BY barcode ASC")
        return {r["barcode"] for r in rows}

    def get_active_stores(self) -> list[dict[str, Any]]:
        return self.query_all(
            "SELECT * FROM store_groups WHERE excluded = 0 ORDER BY store_code ASC"
        )

    def get_all_stores(self) -> list[dict[str, Any]]:
        return self.query_all("SELECT * FROM store_groups ORDER BY store_code ASC")

    def update_job_state(
        self,
        job_id: str,
        *,
        last_status: str,
        last_run_at: str,
        last_message: str,
        stats: dict[str, Any],
    ) -> None:
        self.execute(
            """
            INSERT INTO job_states(job_id, enabled, last_status, last_run_at, last_message, stats_json)
            VALUES (?, 1, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                last_status = excluded.last_status,
                last_run_at = excluded.last_run_at,
                last_message = excluded.last_message,
                stats_json = excluded.stats_json
            """,
            (job_id, last_status, last_run_at, last_message, json.dumps(stats, ensure_ascii=False)),
        )

    def set_attention(
        self,
        ack_key: str,
        *,
        active: bool,
        ack_revision: str = "",
        severity: str = "high",
        title: str = "",
        message: str = "",
        count: int = 0,
        updated_at: str = "",
    ) -> None:
        if not active:
            self.execute("UPDATE attention_items SET active = 0, updated_at = ? WHERE ack_key = ?", (updated_at, ack_key))
            return
        self.execute(
            """
            INSERT INTO attention_items(ack_key, ack_revision, severity, title, message, count, active, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(ack_key) DO UPDATE SET
                ack_revision = excluded.ack_revision,
                severity = excluded.severity,
                title = excluded.title,
                message = excluded.message,
                count = excluded.count,
                active = 1,
                updated_at = excluded.updated_at
            """,
            (ack_key, ack_revision, severity, title, message, count, updated_at),
        )
