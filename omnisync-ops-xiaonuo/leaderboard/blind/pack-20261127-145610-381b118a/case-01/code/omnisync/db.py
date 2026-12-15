# -*- coding: utf-8 -*-
"""数据模型与 SQLite 持久化层（omnisync/db.py）。"""
from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
import threading
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(s: str | None) -> datetime:
    if not s:
        return datetime.now(timezone.utc)
    txt = str(s).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_iso_utc(s: str | None) -> str:
    """将任意可能带 +08:00 等偏移的时间戳统一转换为 UTC Z 格式字符串。"""
    if not s or not str(s).strip():
        return ""
    return format_iso_utc(parse_iso_utc(s))


SCHEMA_VERSION = 2


class Database:
    """线程安全的 SQLite 持久化管理器，支持 Stage 1 -> Stage 2 无损平滑迁移与事务锁。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_and_migrate()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_and_migrate(self) -> None:
        with self._lock:
            conn = self.connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS sys_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS sys_config (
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
                        barcode TEXT PRIMARY KEY,
                        added_at TEXT NOT NULL,
                        operator TEXT
                    );

                    CREATE TABLE IF NOT EXISTS wl_pending_removals (
                        barcode TEXT PRIMARY KEY,
                        first_seen_date TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS sku_mapping (
                        barcode TEXT PRIMARY KEY,
                        name TEXT NOT NULL DEFAULT '',
                        cloudx_sku TEXT,
                        riverb_sku TEXT,
                        swiftc_sku TEXT,
                        swiftc_spu TEXT,
                        riverb_tagged INTEGER NOT NULL DEFAULT 0,
                        swiftc_tagged INTEGER NOT NULL DEFAULT 0,
                        is_combo_parent INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS combo_relations (
                        parent_barcode TEXT NOT NULL,
                        parent_sku TEXT NOT NULL,
                        child_barcode TEXT NOT NULL,
                        child_sku TEXT NOT NULL,
                        ratio INTEGER NOT NULL,
                        PRIMARY KEY (parent_barcode, child_barcode)
                    );

                    CREATE TABLE IF NOT EXISTS poll_cursors (
                        cursor_key TEXT PRIMARY KEY,
                        last_ts TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS flow_seen (
                        platform TEXT NOT NULL,
                        flow_id TEXT NOT NULL,
                        seen_at TEXT NOT NULL,
                        PRIMARY KEY (platform, flow_id)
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
                        task_id TEXT,
                        item_id INTEGER,
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                        ON write_ledger(platform, target_code, barcode, dry_run, consumed);

                    CREATE TABLE IF NOT EXISTS tasks (
                        task_id TEXT PRIMARY KEY,
                        type TEXT NOT NULL,
                        trigger TEXT NOT NULL DEFAULT 'manual',
                        platform TEXT NOT NULL DEFAULT '',
                        barcode TEXT NOT NULL DEFAULT '',
                        source_target TEXT NOT NULL DEFAULT '',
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
                        item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id TEXT NOT NULL,
                        platform TEXT NOT NULL,
                        store_code TEXT NOT NULL,
                        warehouse_code TEXT,
                        barcode TEXT NOT NULL,
                        sku_id TEXT NOT NULL DEFAULT '',
                        spu_id TEXT NOT NULL DEFAULT '',
                        delta INTEGER NOT NULL DEFAULT 0,
                        target_qty INTEGER,
                        pre_qty INTEGER,
                        snapshot_qty INTEGER,
                        base_qty INTEGER,
                        status TEXT NOT NULL,
                        reason TEXT NOT NULL DEFAULT '',
                        dry_run INTEGER NOT NULL DEFAULT 0,
                        intent_ts TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id);
                    CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode);

                    CREATE TABLE IF NOT EXISTS job_states (
                        job_id TEXT PRIMARY KEY,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        last_status TEXT NOT NULL DEFAULT 'never',
                        last_run_at TEXT,
                        last_message TEXT NOT NULL DEFAULT '',
                        stats_json TEXT NOT NULL DEFAULT '{}'
                    );

                    CREATE TABLE IF NOT EXISTS attention_alerts (
                        ack_key TEXT PRIMARY KEY,
                        ack_revision TEXT NOT NULL,
                        severity TEXT NOT NULL,
                        title TEXT NOT NULL,
                        message TEXT NOT NULL,
                        count INTEGER NOT NULL DEFAULT 0,
                        acked_revision TEXT,
                        active INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                # Ensure default config
                cur = conn.execute("SELECT value FROM sys_config WHERE key = 'broadcast_mode'")
                if cur.fetchone() is None:
                    conn.execute("INSERT INTO sys_config(key, value) VALUES ('broadcast_mode', 'strict')")
                cur = conn.execute("SELECT value FROM sys_config WHERE key = 'dry_run'")
                if cur.fetchone() is None:
                    conn.execute("INSERT INTO sys_config(key, value) VALUES ('dry_run', 'false')")

                # Ensure default job_states (including Stage 2 whitelist_daily)
                for jid in (
                    "mapping_rebuild",
                    "combo_refresh",
                    "poll_capture",
                    "broadcaster",
                    "full_calibration",
                    "whitelist_daily",
                ):
                    cur = conn.execute("SELECT job_id FROM job_states WHERE job_id = ?", (jid,))
                    if cur.fetchone() is None:
                        conn.execute(
                            "INSERT INTO job_states(job_id, enabled, last_status, last_run_at, last_message, stats_json) "
                            "VALUES (?, 1, 'never', NULL, '', '{}')",
                            (jid,),
                        )

                # Smoothly add missing columns if migrating from an older schema
                self._ensure_columns(
                    conn,
                    "task_items",
                    {
                        "spu_id": "TEXT NOT NULL DEFAULT ''",
                        "pre_qty": "INTEGER",
                        "snapshot_qty": "INTEGER",
                        "base_qty": "INTEGER",
                        "intent_ts": "TEXT",
                        "created_at": "TEXT NOT NULL DEFAULT ''",
                        "updated_at": "TEXT NOT NULL DEFAULT ''",
                    },
                )
                self._ensure_columns(
                    conn,
                    "tasks",
                    {
                        "source_target": "TEXT NOT NULL DEFAULT ''",
                        "updated_at": "TEXT NOT NULL DEFAULT ''",
                    },
                )
                self._ensure_columns(
                    conn,
                    "write_ledger",
                    {
                        "item_id": "INTEGER",
                    },
                )

                conn.execute(
                    "INSERT OR REPLACE INTO sys_meta(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, cols: dict[str, str]) -> None:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col, col_def in cols.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
