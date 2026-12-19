# -*- coding: utf-8 -*-
"""SQLite 持久化层：建表、版本化平滑迁移、连接池与事务封装。

设计要点
--------
1. 所有表均使用 ``CREATE TABLE IF NOT EXISTS`` + 幂等列补齐（``_ensure_column``），
   因此 Stage 1 老库可以直接被新版服务打开并原地升级，绝不删表重建。
2. 连接按线程复用（HTTP 服务是多线程的），并启用 WAL + busy_timeout。
3. 写路径统一使用 ``BEGIN IMMEDIATE`` 事务，保证「读-改-写」原子性。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

SCHEMA_VERSION = 2

_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)""",
    """CREATE TABLE IF NOT EXISTS app_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        broadcast_mode TEXT NOT NULL DEFAULT 'strict',
        dry_run INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS store_groups (
        store_code TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        store_name TEXT,
        warehouse_code TEXT,
        is_base INTEGER NOT NULL DEFAULT 0,
        excluded INTEGER NOT NULL DEFAULT 0,
        added_at TEXT,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS sku_mapping (
        barcode TEXT PRIMARY KEY,
        name TEXT,
        cloudx_sku TEXT,
        riverb_sku TEXT,
        swiftc_sku TEXT,
        swiftc_spu TEXT,
        in_cloudx INTEGER NOT NULL DEFAULT 0,
        in_riverb INTEGER NOT NULL DEFAULT 0,
        in_swiftc INTEGER NOT NULL DEFAULT 0,
        is_combo_parent INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS combo_relations (
        parent_barcode TEXT NOT NULL,
        child_barcode TEXT NOT NULL,
        ratio INTEGER NOT NULL DEFAULT 1,
        parent_sku TEXT,
        child_sku TEXT,
        updated_at TEXT,
        PRIMARY KEY (parent_barcode, child_barcode)
    )""",
    """CREATE TABLE IF NOT EXISTS sync_scope (
        barcode TEXT PRIMARY KEY,
        first_seen TEXT,
        last_seen TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS scope_revision (
        rev INTEGER PRIMARY KEY AUTOINCREMENT,
        added_count INTEGER NOT NULL DEFAULT 0,
        removed_count INTEGER NOT NULL DEFAULT 0,
        added_list TEXT,
        removed_list TEXT,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS attention (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ack_key TEXT NOT NULL,
        ack_revision TEXT NOT NULL,
        severity TEXT NOT NULL DEFAULT 'high',
        title TEXT,
        message TEXT,
        count INTEGER NOT NULL DEFAULT 0,
        payload TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS attention_acks (
        ack_key TEXT NOT NULL,
        ack_revision TEXT NOT NULL,
        acked_at TEXT,
        PRIMARY KEY (ack_key, ack_revision)
    )""",
    """CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 1,
        last_status TEXT NOT NULL DEFAULT 'never',
        last_run_at TEXT,
        last_message TEXT,
        stats TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS flow_seen (
        platform TEXT NOT NULL,
        flow_id TEXT NOT NULL,
        target_code TEXT,
        seen_at TEXT,
        PRIMARY KEY (platform, flow_id)
    )""",
    """CREATE TABLE IF NOT EXISTS poll_cursor (
        platform TEXT NOT NULL,
        target_code TEXT NOT NULL,
        cursor_ts TEXT,
        updated_at TEXT,
        PRIMARY KEY (platform, target_code)
    )""",
    """CREATE TABLE IF NOT EXISTS events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        source_code TEXT,
        barcode TEXT NOT NULL,
        delta INTEGER NOT NULL,
        biz_type TEXT,
        flow_id TEXT,
        flow_ts TEXT,
        status TEXT NOT NULL DEFAULT 'queued',
        trigger TEXT,
        note TEXT,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        type TEXT NOT NULL,
        trigger TEXT NOT NULL DEFAULT 'manual',
        platform TEXT,
        barcode TEXT,
        status TEXT NOT NULL DEFAULT 'queued',
        item_count INTEGER NOT NULL DEFAULT 0,
        success_count INTEGER NOT NULL DEFAULT 0,
        failed_count INTEGER NOT NULL DEFAULT 0,
        skipped_count INTEGER NOT NULL DEFAULT 0,
        dry_run INTEGER NOT NULL DEFAULT 0,
        message TEXT,
        created_at TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS task_items (
        item_id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        platform TEXT NOT NULL,
        store_code TEXT,
        warehouse_code TEXT,
        barcode TEXT,
        sku_id TEXT,
        spu_id TEXT,
        delta INTEGER,
        target_qty INTEGER,
        pre_qty INTEGER,
        status TEXT NOT NULL DEFAULT 'pending',
        reason TEXT,
        dry_run INTEGER NOT NULL DEFAULT 0,
        unknown_receipt INTEGER NOT NULL DEFAULT 0,
        created_at TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS write_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        target_code TEXT NOT NULL,
        barcode TEXT,
        sku_id TEXT,
        delta INTEGER,
        target_qty INTEGER,
        mode TEXT,
        dry_run INTEGER NOT NULL DEFAULT 0,
        consumed INTEGER NOT NULL DEFAULT 0,
        task_id TEXT,
        created_at TEXT,
        note TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS write_intents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT,
        item_id INTEGER,
        platform TEXT NOT NULL,
        target_code TEXT NOT NULL,
        barcode TEXT,
        sku_id TEXT,
        spu_id TEXT,
        mode TEXT NOT NULL,
        delta INTEGER,
        target_qty INTEGER,
        pre_qty INTEGER,
        snapshot_cur INTEGER,
        status TEXT NOT NULL DEFAULT 'pending',
        note TEXT,
        created_at TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS write_allowlist (
        barcode TEXT PRIMARY KEY,
        added_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS allowlist_meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        operator TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS wl_pending (
        barcode TEXT PRIMARY KEY,
        first_seen TEXT NOT NULL,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS wl_baseline (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        scope_size INTEGER NOT NULL,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS wl_backup (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        barcodes TEXT NOT NULL,
        created_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id)""",
    """CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode)""",
    """CREATE INDEX IF NOT EXISTS idx_events_status ON events(status)""",
    """CREATE INDEX IF NOT EXISTS idx_ledger_match ON write_ledger(platform, target_code, barcode, dry_run, consumed)""",
    """CREATE INDEX IF NOT EXISTS idx_attention_key ON attention(ack_key, ack_revision, active)""",
    """CREATE INDEX IF NOT EXISTS idx_tasks_type ON tasks(type, status)""",
]

JOB_IDS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)

_LOCAL = threading.local()
_INIT_LOCK = threading.Lock()


def get_conn(db_path: str) -> sqlite3.Connection:
    """按 (线程, 数据库路径) 复用连接。"""
    key = os.path.abspath(db_path)
    cache = getattr(_LOCAL, "conns", None)
    if cache is None:
        cache = {}
        _LOCAL.conns = cache
    conn = cache.get(key)
    if conn is None:
        conn = sqlite3.connect(key, timeout=30.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        cache[key] = conn
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(r[1]) for r in rows}


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    if column not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def ensure_schema(db_path: str) -> None:
    """建表 + 幂等迁移（可安全重复执行，也可作用于 Stage 1 老库）。"""
    directory = os.path.dirname(os.path.abspath(db_path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    conn = get_conn(db_path)
    with _INIT_LOCK:
        for statement in _DDL:
            conn.execute(statement)
        # --- 幂等列补齐：兼容历史版本库（Stage 1 -> Stage 2 无损升级） ---
        _ensure_column(conn, "store_groups", "created_at", "TEXT")
        _ensure_column(conn, "task_items", "spu_id", "TEXT")
        _ensure_column(conn, "task_items", "pre_qty", "INTEGER")
        _ensure_column(conn, "task_items", "unknown_receipt", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "write_ledger", "mode", "TEXT")
        _ensure_column(conn, "write_ledger", "note", "TEXT")
        _ensure_column(conn, "events", "flow_ts", "TEXT")
        _ensure_column(conn, "events", "note", "TEXT")
        _ensure_column(conn, "poll_cursor", "updated_at", "TEXT")

        conn.execute(
            "INSERT INTO app_config (id, broadcast_mode, dry_run) VALUES (1, 'strict', 0) "
            "ON CONFLICT(id) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO allowlist_meta (id, operator, updated_at) VALUES (1, NULL, NULL) "
            "ON CONFLICT(id) DO NOTHING"
        )
        for job_id in JOB_IDS:
            conn.execute(
                "INSERT INTO jobs (job_id, enabled, last_status) VALUES (?, 1, 'never') "
                "ON CONFLICT(job_id) DO NOTHING",
                (job_id,),
            )
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """写事务（BEGIN IMMEDIATE，保证读-改-写原子）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        conn.execute("COMMIT")


def one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
    return conn.execute(sql, params).fetchone()


def all_rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()
