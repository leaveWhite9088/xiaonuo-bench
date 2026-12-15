# -*- coding: utf-8 -*-
"""OmniSync SQLite 持久化层。

- 线程安全：每线程独立连接 + WAL + busy_timeout。
- 建库：首次启动创建全部表结构；已有老库则无损平滑迁移（仅追加缺失列/表，绝不删表清空）。
- 中断收敛：启动时把异常中断遗留的 running/processing 在途状态收敛为可重试失败。
"""
from __future__ import annotations

import sqlite3
import threading

SCHEMA_VERSION = "1"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_store (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS store_groups (
    store_code     TEXT PRIMARY KEY,
    platform       TEXT NOT NULL CHECK (platform IN ('cloudx','riverb','swiftc')),
    store_name     TEXT NOT NULL,
    warehouse_code TEXT,
    is_base        INTEGER NOT NULL DEFAULT 0,
    excluded       INTEGER NOT NULL DEFAULT 0,
    added_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS write_allowlist (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    barcodes   TEXT NOT NULL,
    updated_at TEXT,
    operator   TEXT
);
CREATE TABLE IF NOT EXISTS sku_mapping (
    barcode        TEXT PRIMARY KEY,
    riverb_sku_id  TEXT,
    riverb_is_combo INTEGER NOT NULL DEFAULT 0,
    swiftc_sku_id  TEXT,
    swiftc_spu_id  TEXT,
    cloudx_sku_id  TEXT
);
CREATE TABLE IF NOT EXISTS combo_relations (
    parent_barcode TEXT NOT NULL,
    parent_sku     TEXT,
    child_barcode  TEXT NOT NULL,
    child_sku      TEXT,
    ratio          INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (parent_barcode, child_barcode)
);
CREATE TABLE IF NOT EXISTS scope_snapshot (
    revision   INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_state (
    ack_key      TEXT PRIMARY KEY,
    ack_revision TEXT NOT NULL,
    severity     TEXT NOT NULL DEFAULT 'high',
    title        TEXT NOT NULL,
    message      TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_acks (
    ack_key      TEXT PRIMARY KEY,
    ack_revision TEXT NOT NULL,
    acked_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS poll_cursors (
    platform    TEXT NOT NULL,
    target_code TEXT NOT NULL,
    cursor_ts   TEXT NOT NULL,
    PRIMARY KEY (platform, target_code)
);
CREATE TABLE IF NOT EXISTS flow_seen (
    platform TEXT NOT NULL,
    flow_id  TEXT NOT NULL,
    seen_at  TEXT NOT NULL,
    PRIMARY KEY (platform, flow_id)
);
CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_platform TEXT NOT NULL,
    source_target   TEXT NOT NULL,
    barcode         TEXT NOT NULL,
    delta           INTEGER NOT NULL,
    flow_ref        TEXT,
    status          TEXT NOT NULL DEFAULT 'queued',
    task_id         TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_status ON events(status);
CREATE TABLE IF NOT EXISTS tasks (
    task_id       TEXT PRIMARY KEY,
    type          TEXT NOT NULL,
    trigger       TEXT NOT NULL DEFAULT 'manual',
    platform      TEXT,
    barcode       TEXT,
    status        TEXT NOT NULL,
    item_count    INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    failed_count  INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    dry_run       INTEGER NOT NULL DEFAULT 0,
    message       TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_type ON tasks(type);
CREATE TABLE IF NOT EXISTS task_items (
    item_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id        TEXT NOT NULL,
    platform       TEXT NOT NULL,
    store_code     TEXT,
    warehouse_code TEXT,
    barcode        TEXT NOT NULL,
    sku_id         TEXT,
    delta          INTEGER,
    target_qty     INTEGER,
    status         TEXT NOT NULL,
    reason         TEXT,
    dry_run        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id);
CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode);
CREATE TABLE IF NOT EXISTS write_ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    platform    TEXT NOT NULL,
    target_code TEXT NOT NULL,
    barcode     TEXT NOT NULL,
    delta       INTEGER,
    target_qty  INTEGER,
    dry_run     INTEGER NOT NULL DEFAULT 0,
    consumed    INTEGER NOT NULL DEFAULT 0,
    receipt     TEXT NOT NULL DEFAULT 'pending',
    task_id     TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_match ON write_ledger(platform, target_code, barcode, consumed);
CREATE TABLE IF NOT EXISTS wl_pending (
    barcode    TEXT PRIMARY KEY,
    first_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    job_id       TEXT PRIMARY KEY,
    enabled      INTEGER NOT NULL DEFAULT 1,
    last_status  TEXT NOT NULL DEFAULT 'never',
    last_run_at  TEXT,
    last_message TEXT,
    stats        TEXT
);
"""

DEFAULT_JOBS = [
    ("mapping_rebuild",),
    ("combo_refresh",),
    ("poll_capture",),
    ("broadcaster",),
    ("full_calibration",),
    ("whitelist_daily",),
]


class Database:
    """SQLite 持久化门面。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._init_schema()

    # ---- 连接管理 -------------------------------------------------------
    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._init_lock:
            conn = self.conn
            conn.executescript(SCHEMA_SQL)
            self._migrate_columns(conn)
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)", (SCHEMA_VERSION,)
                )
            for (jid,) in DEFAULT_JOBS:
                conn.execute("INSERT OR IGNORE INTO jobs(job_id) VALUES(?)", (jid,))
            conn.execute(
                "INSERT OR IGNORE INTO config_store(key, value) VALUES('broadcast_mode','strict')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO config_store(key, value) VALUES('dry_run','0')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO write_allowlist(id, barcodes) VALUES(1,'[]')"
            )
            conn.commit()

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection) -> None:
        """老库无损迁移：对每张表补齐缺失列（仅 ADD COLUMN，绝不删数据）。"""
        wanted = {
            "sku_mapping": [("riverb_is_combo", "INTEGER NOT NULL DEFAULT 0")],
            "write_ledger": [("receipt", "TEXT NOT NULL DEFAULT 'pending'")],
            "tasks": [("dry_run", "INTEGER NOT NULL DEFAULT 0")],
            "task_items": [("dry_run", "INTEGER NOT NULL DEFAULT 0")],
            "events": [("task_id", "TEXT")],
        }
        for table, cols in wanted.items():
            try:
                existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            except sqlite3.Error:
                continue
            if not existing:
                continue
            for col_name, col_def in cols:
                if col_name not in existing:
                    try:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
                    except sqlite3.Error:
                        pass

    # ---- 启动收敛 -------------------------------------------------------
    def converge_interrupted(self) -> dict:
        """收敛异常中断遗留的在途状态：
        - running 中的任务标记为 failed（可重试，绝不丢单）；
        - processing 中的事件回退 queued，交由广播器基于 write_ledger 台账幂等对账。
        """
        conn = self.conn
        t = conn.execute(
            "UPDATE tasks SET status='failed', "
            "message=COALESCE(message,'') || ' | 中断恢复：进程重启，任务在途中断，可重试' "
            "WHERE status IN ('running','unknown')"
        ).rowcount
        e = conn.execute(
            "UPDATE events SET status='queued' WHERE status='processing'"
        ).rowcount
        conn.execute(
            "UPDATE write_ledger SET receipt='unknown' WHERE receipt='pending'"
        )
        conn.commit()
        return {"interrupted_tasks": t, "requeued_events": e}

    # ---- 通用辅助 -------------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()
