# -*- coding: utf-8 -*-
"""SQLite 数据层：连接管理、版本化建表与在线平滑迁移。

设计要点
--------
1. **不删表不重建**：所有演进均以 ``CREATE TABLE IF NOT EXISTS`` / 幂等 ``ALTER TABLE ADD COLUMN``
   的增量迁移完成，老库数据零丢失。
2. **在途写意图（write_intent）**：任何平台真实写入之前先把「意图」落库，
   写入成功/失败/回执未知分别回写状态，进程中途崩溃后重启可据此对账收敛。
3. 线程本地连接 + WAL + busy_timeout，配合进程内写锁避免并发双写。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

_local = threading.local()

SCHEMA_VERSION = 1


def connect(db_path: str) -> sqlite3.Connection:
    """返回当前线程的连接（线程本地，自动建库）。"""
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "path", None) == db_path:
        return conn
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    _local.conn = conn
    _local.path = db_path
    return conn


def close_thread_connection() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    _local.conn = None
    _local.path = None


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式 IMMEDIATE 事务：并发写串行化，杜绝写写竞态。"""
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


# --------------------------------------------------------------------------
# 版本化迁移
# --------------------------------------------------------------------------
_MIGRATION_1: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS store_groups (
        store_code     TEXT PRIMARY KEY,
        platform       TEXT NOT NULL,
        store_name     TEXT NOT NULL DEFAULT '',
        warehouse_code TEXT,
        is_base        INTEGER NOT NULL DEFAULT 0,
        excluded       INTEGER NOT NULL DEFAULT 0,
        added_at       TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS app_config (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS write_allowlist (
        barcode    TEXT PRIMARY KEY,
        operator   TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS allowlist_meta (
        id         INTEGER PRIMARY KEY CHECK (id = 1),
        updated_at TEXT,
        operator   TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sku_mapping (
        barcode         TEXT NOT NULL,
        platform        TEXT NOT NULL,
        sku_id          TEXT,
        spu_id          TEXT,
        name            TEXT,
        is_combo_parent INTEGER NOT NULL DEFAULT 0,
        updated_at      TEXT,
        PRIMARY KEY (barcode, platform)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS combo_relations (
        parent_barcode TEXT NOT NULL,
        parent_sku     TEXT,
        child_barcode  TEXT NOT NULL,
        child_sku      TEXT,
        ratio          REAL NOT NULL DEFAULT 1,
        PRIMARY KEY (parent_barcode, child_barcode)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scope_snapshot (
        id         INTEGER PRIMARY KEY CHECK (id = 1),
        revision   TEXT NOT NULL,
        total      INTEGER NOT NULL DEFAULT 0,
        barcodes   TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS flow_seen (
        flow_id  TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        seen_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS poll_cursor (
        platform    TEXT NOT NULL,
        target_code TEXT NOT NULL,
        cursor_ts   TEXT,
        updated_at  TEXT,
        PRIMARY KEY (platform, target_code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        platform      TEXT NOT NULL,
        source_target TEXT NOT NULL,
        barcode       TEXT NOT NULL,
        sku_id        TEXT,
        delta         REAL NOT NULL DEFAULT 0,
        kind          TEXT NOT NULL DEFAULT 'system',
        status        TEXT NOT NULL DEFAULT 'queued',
        reason        TEXT,
        flow_id       TEXT,
        task_id       TEXT,
        created_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id       TEXT PRIMARY KEY,
        type          TEXT NOT NULL,
        trigger       TEXT NOT NULL DEFAULT 'manual',
        platform      TEXT,
        barcode       TEXT,
        status        TEXT NOT NULL DEFAULT 'queued',
        item_count    INTEGER NOT NULL DEFAULT 0,
        success_count INTEGER NOT NULL DEFAULT 0,
        failed_count  INTEGER NOT NULL DEFAULT 0,
        skipped_count INTEGER NOT NULL DEFAULT 0,
        dry_run       INTEGER NOT NULL DEFAULT 0,
        message       TEXT,
        created_at    TEXT NOT NULL,
        updated_at    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_items (
        item_id       TEXT PRIMARY KEY,
        task_id       TEXT NOT NULL,
        platform      TEXT NOT NULL,
        store_code    TEXT,
        warehouse_code TEXT,
        barcode       TEXT NOT NULL,
        sku_id        TEXT,
        delta         REAL NOT NULL DEFAULT 0,
        target_qty    REAL,
        base_qty      REAL,
        status        TEXT NOT NULL DEFAULT 'pending',
        reason        TEXT,
        dry_run       INTEGER NOT NULL DEFAULT 0,
        batch_key     TEXT,
        created_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS write_ledger (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        platform    TEXT NOT NULL,
        target_code TEXT NOT NULL,
        barcode     TEXT NOT NULL,
        delta       REAL NOT NULL DEFAULT 0,
        target_qty  REAL,
        dry_run     INTEGER NOT NULL DEFAULT 0,
        consumed    INTEGER NOT NULL DEFAULT 0,
        task_id     TEXT,
        item_id     TEXT,
        created_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS write_intent (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id     TEXT,
        item_id     TEXT,
        platform    TEXT NOT NULL,
        target_code TEXT NOT NULL,
        barcode     TEXT NOT NULL,
        sku_id      TEXT,
        delta       REAL NOT NULL DEFAULT 0,
        target_qty  REAL,
        base_qty    REAL,
        dry_run     INTEGER NOT NULL DEFAULT 0,
        state       TEXT NOT NULL DEFAULT 'pending',
        reason      TEXT,
        created_at  TEXT NOT NULL,
        updated_at  TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS job_state (
        job_id      TEXT PRIMARY KEY,
        enabled     INTEGER NOT NULL DEFAULT 1,
        last_status TEXT NOT NULL DEFAULT 'never',
        last_run_at TEXT,
        last_message TEXT,
        stats       TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attention (
        ack_key     TEXT PRIMARY KEY,
        ack_revision TEXT NOT NULL,
        severity    TEXT NOT NULL DEFAULT 'mid',
        title       TEXT NOT NULL DEFAULT '',
        message     TEXT NOT NULL DEFAULT '',
        count       INTEGER NOT NULL DEFAULT 0,
        acked       INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL,
        updated_at  TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_status ON events(status)",
    "CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_match ON write_ledger(platform, target_code, barcode, consumed, dry_run)",
    "CREATE INDEX IF NOT EXISTS idx_intent_state ON write_intent(state)",
]

# 迁移表：版本号 -> SQL 列表（后续代际只追加，绝不修改历史版本内容）
MIGRATIONS: dict[int, list[str]] = {1: _MIGRATION_1}

# --------------------------------------------------------------------------
# Stage 2 迁移（v2）：白名单日终对账状态机 + 崩溃恢复日志
# --------------------------------------------------------------------------
_MIGRATION_2: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS wl_state (
        key        TEXT PRIMARY KEY,
        value      TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS wl_pending_removals (
        barcode         TEXT PRIMARY KEY,
        first_seen_date TEXT NOT NULL,
        updated_at      TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recovery_log (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id  INTEGER,
        task_id    TEXT,
        item_id    TEXT,
        action     TEXT,
        detail     TEXT,
        created_at TEXT
    )
    """,
]
MIGRATIONS[2] = _MIGRATION_2


def _post_migration_2(conn: sqlite3.Connection) -> None:
    """v2 幂等加列（老库平滑演进，绝不删表重建）。"""
    add_column(conn, "write_intent", "recovered_at", "TEXT")
    add_column(conn, "write_ledger", "recovered_at", "TEXT")
    add_column(conn, "task_items", "base_qty", "REAL")



def _current_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.Error:
        return 0
    if not row:
        return 0
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return 0


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return False
    return any(r["name"] == column for r in rows)


def add_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """幂等加列：已存在则跳过（老库平滑迁移基石）。"""
    if not _table_exists(conn, table):
        return
    if _column_exists(conn, table, column):
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    except sqlite3.Error:
        pass


def apply_migrations(conn: sqlite3.Connection) -> int:
    """执行所有未落地的版本迁移；返回最终版本号。"""
    version = _current_version(conn)
    for target in sorted(MIGRATIONS):
        if target <= version:
            continue
        with tx(conn):
            for stmt in MIGRATIONS[target]:
                try:
                    conn.execute(stmt)
                except sqlite3.Error:
                    # 单条语句失败（如老库已有同名对象）不应阻断整体升级
                    continue
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(target),),
            )
        version = target
    if version >= 2:
        with tx(conn):
            _post_migration_2(conn)
    return version


def init_db(db_path: str) -> sqlite3.Connection:
    conn = connect(db_path)
    apply_migrations(conn)
    return conn


def get_meta(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return default
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
