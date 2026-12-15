# -*- coding: utf-8 -*-
"""SQLite 数据持久化、在线平滑迁移与并发事务层（omnisync/db.py）。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

SCHEMA_VERSION = 2

STAGE1_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
)

ALL_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str) -> datetime:
    s = str(ts).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Database:
    """线程安全 SQLite 仓储层，内置启动时平滑结构迁移与不删表保证。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_and_migrate()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _table_columns(self, table: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]) for r in rows}

    def _ensure_column(self, table: str, col_name: str, col_def: str) -> None:
        cols = self._table_columns(table)
        if col_name not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _init_and_migrate(self) -> None:
        with self.transaction() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sys_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    broadcast_mode TEXT NOT NULL DEFAULT 'strict',
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO sys_config (id, broadcast_mode, dry_run, updated_at)
                VALUES (1, 'strict', 0, NULL)
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS store_groups (
                    store_code TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    store_name TEXT NOT NULL,
                    warehouse_code TEXT,
                    is_base INTEGER NOT NULL DEFAULT 0,
                    excluded INTEGER NOT NULL DEFAULT 0,
                    added_at TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS write_allowlist (
                    barcode TEXT PRIMARY KEY,
                    added_at TEXT,
                    operator TEXT
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    cloudx_sku_id TEXT,
                    riverb_sku_id TEXT,
                    swiftc_sku_id TEXT,
                    swiftc_spu_id TEXT,
                    is_combo_parent INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS combo_relations (
                    parent_barcode TEXT NOT NULL,
                    parent_sku TEXT NOT NULL DEFAULT '',
                    child_barcode TEXT NOT NULL,
                    child_sku TEXT NOT NULL DEFAULT '',
                    ratio INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (parent_barcode, child_barcode)
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS poll_cursors (
                    cursor_key TEXT PRIMARY KEY,
                    cursor_ts TEXT NOT NULL,
                    updated_at TEXT
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS flow_seen (
                    platform TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    created_at TEXT,
                    seen_at TEXT,
                    PRIMARY KEY (platform, flow_id)
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS write_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL DEFAULT 0,
                    target_qty INTEGER,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    task_id TEXT,
                    item_id INTEGER,
                    intent_token TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._ensure_column("write_ledger", "item_id", "INTEGER")
            self._ensure_column("write_ledger", "intent_token", "TEXT")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    trigger TEXT NOT NULL DEFAULT 'manual',
                    platform TEXT NOT NULL DEFAULT 'all',
                    barcode TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    item_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT
                )
                """
            )
            self._ensure_column("tasks", "updated_at", "TEXT")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_items (
                    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    store_code TEXT NOT NULL,
                    warehouse_code TEXT,
                    barcode TEXT NOT NULL,
                    sku_id TEXT NOT NULL DEFAULT '',
                    spu_id TEXT,
                    delta INTEGER NOT NULL DEFAULT 0,
                    pre_qty INTEGER,
                    snapshot_qty INTEGER,
                    target_qty INTEGER,
                    status TEXT NOT NULL DEFAULT 'queued',
                    reason TEXT NOT NULL DEFAULT '',
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    intent_state TEXT NOT NULL DEFAULT 'pending',
                    intent_token TEXT,
                    updated_at TEXT
                )
                """
            )
            self._ensure_column("task_items", "spu_id", "TEXT")
            self._ensure_column("task_items", "pre_qty", "INTEGER")
            self._ensure_column("task_items", "snapshot_qty", "INTEGER")
            self._ensure_column("task_items", "intent_state", "TEXT NOT NULL DEFAULT 'pending'")
            self._ensure_column("task_items", "intent_token", "TEXT")
            self._ensure_column("task_items", "updated_at", "TEXT")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_status TEXT NOT NULL DEFAULT 'never',
                    last_run_at TEXT,
                    last_message TEXT NOT NULL DEFAULT '',
                    stats_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            for jid in ALL_JOBS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO jobs (job_id, enabled, last_status, last_run_at, last_message, stats_json)
                    VALUES (?, 1, 'never', NULL, '', '{}')
                    """,
                    (jid,),
                )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS attention_alerts (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'high',
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS attention_acks (
                    ack_key TEXT NOT NULL,
                    ack_revision TEXT NOT NULL,
                    acked_at TEXT NOT NULL,
                    PRIMARY KEY (ack_key, ack_revision)
                )
                """
            )

            conn.execute(
                "INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.read() as conn:
            row = conn.execute("SELECT v FROM meta_kv WHERE k = ?", (key,)).fetchone()
            return str(row["v"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO meta_kv (k, v) VALUES (?, ?)", (key, str(value)))
