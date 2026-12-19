# -*- coding: utf-8 -*-
"""OmniSync SQLite 持久化层与无损平滑迁移。"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

SCHEMA_VERSION = 1

JOB_IDS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)


class Database:
    """线程安全的 SQLite 数据库管理器，支持 WAL 与版本化无损迁移。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=30000;")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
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

    def init_and_migrate(self) -> None:
        with self.tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    broadcast_mode TEXT NOT NULL DEFAULT 'strict',
                    dry_run INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO config (id, broadcast_mode, dry_run) VALUES (1, 'strict', 0);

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
                    updated_at TEXT,
                    operator TEXT
                );
                CREATE TABLE IF NOT EXISTS allowlist_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    updated_at TEXT,
                    operator TEXT
                );
                INSERT OR IGNORE INTO allowlist_meta (id, updated_at, operator) VALUES (1, NULL, NULL);

                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    riverb_sku TEXT,
                    swiftc_sku TEXT,
                    swiftc_spu TEXT,
                    cloudx_sku TEXT,
                    name TEXT,
                    is_combo_parent INTEGER NOT NULL DEFAULT 0,
                    in_scope INTEGER NOT NULL DEFAULT 1,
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
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    last_cursor_ts TEXT NOT NULL,
                    PRIMARY KEY (platform, target_code)
                );

                CREATE TABLE IF NOT EXISTS flow_seen (
                    platform TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    seen_at TEXT NOT NULL,
                    PRIMARY KEY (platform, flow_id)
                );

                CREATE TABLE IF NOT EXISTS pending_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    source_target TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    task_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    barcode TEXT,
                    status TEXT NOT NULL,
                    item_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    message TEXT,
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
                    delta INTEGER,
                    target_qty INTEGER,
                    snapshot_qty INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    unknown_receipt INTEGER NOT NULL DEFAULT 0,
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
                    task_id TEXT,
                    item_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_status TEXT NOT NULL DEFAULT 'never',
                    last_run_at TEXT,
                    last_message TEXT DEFAULT '',
                    stats_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS attention_state (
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

                CREATE TABLE IF NOT EXISTS wl_pending_removal (
                    barcode TEXT PRIMARY KEY,
                    first_missing_date TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS wl_scope_baseline (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    scope_size INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            for jid in JOB_IDS:
                conn.execute(
                    "INSERT OR IGNORE INTO jobs (job_id, enabled, last_status, last_run_at, last_message, stats_json) VALUES (?, 1, 'never', NULL, '', '{}')",
                    (jid,),
                )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            # 收敛异常中断遗留的在途 pending_events：将卡在 processing 的事件恢复为 queued
            conn.execute("UPDATE pending_events SET status = 'queued' WHERE status = 'processing'")

    def get_config(self) -> dict[str, Any]:
        row = self.query_one("SELECT broadcast_mode, dry_run FROM config WHERE id = 1")
        if not row:
            return {"broadcast_mode": "strict", "dry_run": False}
        return {"broadcast_mode": row["broadcast_mode"], "dry_run": bool(row["dry_run"])}

    def update_config(self, broadcast_mode: str | None = None, dry_run: bool | None = None) -> dict[str, Any]:
        with self.tx() as conn:
            if broadcast_mode is not None:
                conn.execute("UPDATE config SET broadcast_mode = ? WHERE id = 1", (broadcast_mode,))
            if dry_run is not None:
                conn.execute("UPDATE config SET dry_run = ? WHERE id = 1", (1 if dry_run else 0,))
        return self.get_config()

    def get_allowlist(self) -> dict[str, Any]:
        rows = self.query_all("SELECT barcode FROM write_allowlist ORDER BY barcode ASC")
        meta = self.query_one("SELECT updated_at, operator FROM allowlist_meta WHERE id = 1") or {}
        barcodes = [r["barcode"] for r in rows]
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": meta.get("updated_at"),
            "operator": meta.get("operator"),
        }

    def update_job_status(self, job_id: str, status: str, run_at: str, message: str, stats: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE jobs SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ? WHERE job_id = ?",
                (status, run_at, message, json.dumps(stats, ensure_ascii=False), job_id),
            )
