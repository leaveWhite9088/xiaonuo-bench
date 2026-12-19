# -*- coding: utf-8 -*-
"""SQLite 持久化层、在线无损迁移与崩溃在途状态收敛（omnisync/db.py）。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from .config import STAGE1_JOBS, fmt_ts, utc_now

CURRENT_SCHEMA_VERSION = 1

SCHEMA_SQL = """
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
    platform TEXT NOT NULL CHECK (platform IN ('cloudx', 'riverb', 'swiftc')),
    store_name TEXT NOT NULL,
    warehouse_code TEXT,
    is_base INTEGER NOT NULL DEFAULT 0,
    excluded INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_store_groups_single_base
    ON store_groups(is_base) WHERE is_base = 1;

CREATE TABLE IF NOT EXISTS write_allowlist (
    barcode TEXT PRIMARY KEY,
    updated_at TEXT,
    operator TEXT
);

CREATE TABLE IF NOT EXISTS sku_mapping (
    barcode TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    cloudx_sku_id TEXT,
    riverb_sku_id TEXT,
    riverb_tagged INTEGER NOT NULL DEFAULT 0,
    is_combo_parent INTEGER NOT NULL DEFAULT 0,
    swiftc_sku_id TEXT,
    swiftc_spu_id TEXT,
    swiftc_tagged INTEGER NOT NULL DEFAULT 0,
    in_scope INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS combo_relations (
    parent_barcode TEXT NOT NULL,
    parent_sku TEXT NOT NULL,
    child_barcode TEXT NOT NULL,
    child_sku TEXT NOT NULL,
    ratio INTEGER NOT NULL,
    updated_at TEXT,
    PRIMARY KEY (parent_barcode, child_barcode)
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_status TEXT NOT NULL DEFAULT 'never',
    last_run_at TEXT,
    last_message TEXT NOT NULL DEFAULT '',
    stats_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS attention_acks (
    ack_key TEXT PRIMARY KEY,
    ack_revision TEXT NOT NULL,
    acked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS poll_cursors (
    cursor_key TEXT PRIMARY KEY,
    last_ts TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flow_seen (
    platform TEXT NOT NULL,
    flow_id TEXT NOT NULL,
    source_target TEXT,
    barcode TEXT,
    delta INTEGER,
    flow_ts TEXT,
    disposition TEXT NOT NULL DEFAULT '',
    seen_at TEXT NOT NULL,
    PRIMARY KEY (platform, flow_id)
);

CREATE TABLE IF NOT EXISTS sync_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    source_target TEXT NOT NULL,
    source_store_code TEXT NOT NULL,
    source_warehouse_code TEXT,
    flow_id TEXT NOT NULL,
    barcode TEXT NOT NULL,
    origin_barcode TEXT,
    delta INTEGER NOT NULL,
    biz_type TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    remark TEXT NOT NULL DEFAULT '',
    event_ts TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    task_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (platform, flow_id, barcode)
);

CREATE INDEX IF NOT EXISTS idx_sync_events_status ON sync_events(status, event_id);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual',
    platform TEXT NOT NULL DEFAULT '',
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

CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC);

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
    base_qty INTEGER,
    target_qty INTEGER,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    dry_run INTEGER NOT NULL DEFAULT 0,
    intent_id TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id);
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
    item_id INTEGER,
    intent_id TEXT,
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    consumed_flow_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_write_ledger_lookup
    ON write_ledger(platform, target_code, barcode, delta, dry_run, consumed);
CREATE UNIQUE INDEX IF NOT EXISTS idx_write_ledger_intent
    ON write_ledger(intent_id) WHERE intent_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS write_intents (
    intent_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    item_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    target_code TEXT NOT NULL,
    store_code TEXT NOT NULL,
    warehouse_code TEXT,
    barcode TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    spu_id TEXT,
    op_type TEXT NOT NULL,
    delta INTEGER,
    pre_qty INTEGER,
    expected_target_qty INTEGER,
    reason TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    error TEXT,
    sent_at TEXT,
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_write_intents_state ON write_intents(state);
CREATE INDEX IF NOT EXISTS idx_write_intents_task ON write_intents(task_id);

CREATE TABLE IF NOT EXISTS mapping_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    total_count INTEGER NOT NULL,
    added_count INTEGER NOT NULL,
    removed_count INTEGER NOT NULL,
    removed_barcodes_json TEXT NOT NULL
);
"""


class Database:
    """单连接加锁 SQLite 封装（零线程连接泄漏，BEGIN IMMEDIATE 串行事务）。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            db_path,
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self.init_and_migrate()

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 10000")
            if self.db_path != ":memory:":
                try:
                    self._conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    pass
                self._conn.execute("PRAGMA synchronous = FULL")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """显式事务上下文，支持同一线程内重入（savepoint）。"""
        with self._lock:
            in_tx = self._conn.in_transaction
            if in_tx:
                sp = "sp_nested"
                self._conn.execute(f"SAVEPOINT {sp}")
                try:
                    yield self._conn
                except Exception:
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    self._conn.execute(f"RELEASE SAVEPOINT {sp}")
                    raise
                else:
                    self._conn.execute(f"RELEASE SAVEPOINT {sp}")
            else:
                mode = "BEGIN IMMEDIATE" if immediate else "BEGIN"
                self._conn.execute(mode)
                try:
                    yield self._conn
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
                else:
                    self._conn.execute("COMMIT")

    def query_all(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.query_one("SELECT value FROM meta WHERE key = ?", (key,))
        return str(row["value"]) if row is not None else default

    def set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def init_and_migrate(self) -> dict[str, int]:
        """无损建表、增量列迁移与中断在途状态安全收敛。"""
        with self._lock:
            # executescript 会隐式提交前序事务，必须置于显式 tx 之外
            self._conn.executescript(SCHEMA_SQL)
        with self.tx(immediate=True) as conn:
            now_str = fmt_ts(utc_now())
            conn.execute(
                "INSERT OR IGNORE INTO runtime_config(id, broadcast_mode, dry_run, updated_at) "
                "VALUES(1, 'strict', 0, ?)",
                (now_str,),
            )
            for job_id in STAGE1_JOBS:
                conn.execute(
                    "INSERT OR IGNORE INTO jobs(job_id, enabled, last_status, last_message, stats_json) "
                    "VALUES(?, 1, 'never', '', '{}')",
                    (job_id,),
                )

            self._apply_column_migrations(conn)
            self.set_meta(conn, "schema_version", str(CURRENT_SCHEMA_VERSION))
            return self._recover_interrupted_state(conn, now_str)

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r[1]) for r in rows}

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        if column not in self._table_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _apply_column_migrations(self, conn: sqlite3.Connection) -> None:
        """为老库安全补充缺失列（永不删表或清空既有业务数据）。"""
        self._ensure_column(conn, "store_groups", "warehouse_code", "TEXT")
        self._ensure_column(conn, "store_groups", "excluded", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "task_items", "intent_id", "TEXT")
        self._ensure_column(conn, "task_items", "attempt_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "write_ledger", "intent_id", "TEXT")
        self._ensure_column(conn, "write_ledger", "consumed_at", "TEXT")
        self._ensure_column(conn, "write_ledger", "consumed_flow_id", "TEXT")
        self._ensure_column(conn, "sync_events", "origin_barcode", "TEXT")
        self._ensure_column(conn, "sync_events", "task_id", "TEXT")

    def _recover_interrupted_state(self, conn: sqlite3.Connection, now_str: str) -> dict[str, int]:
        """启动时将异常中断遗留的在途意图/明细/事件收敛为安全可恢复状态（零盲目重发、零丢单）。"""
        # 1. sent / in_flight 意图无法确定上游是否落账 -> 标记为 unknown，等待上游对账
        cur = conn.execute(
            "UPDATE write_intents SET state = 'unknown', "
            "error = COALESCE(error, 'interrupted_in_flight'), updated_at = ? "
            "WHERE state IN ('sent', 'in_flight')",
            (now_str,),
        )
        recovered_intents = cur.rowcount

        # 2. 关联 unknown 意图的 in_flight 明细 -> 标记为 failed + interrupted_in_flight，保留 intent_id
        cur = conn.execute(
            "UPDATE task_items SET status = 'failed', "
            "reason = 'interrupted_in_flight: unknown_receipt', updated_at = ? "
            "WHERE status IN ('in_flight', 'unknown') AND intent_id IN ("
            "  SELECT intent_id FROM write_intents WHERE state = 'unknown'"
            ")",
            (now_str,),
        )
        recovered_items = cur.rowcount

        # 3. 无已发送意图的 in_flight 明细 -> 退回 queued，可安全补发
        cur = conn.execute(
            "UPDATE task_items SET status = 'queued', reason = 'interrupted_before_send', updated_at = ? "
            "WHERE status = 'in_flight'",
            (now_str,),
        )
        requeued_items = cur.rowcount

        # 4. 孤儿 processing sync_events（没有对应 task_items）-> 退回 queued 防止永久卡死
        cur = conn.execute(
            "UPDATE sync_events SET status = 'queued', task_id = NULL, updated_at = ? "
            "WHERE status = 'processing' AND (task_id IS NULL OR NOT EXISTS ("
            "  SELECT 1 FROM task_items ti WHERE ti.task_id = sync_events.task_id"
            "))",
            (now_str,),
        )
        requeued_events = cur.rowcount

        # 5. 重算所有可能受影响的 processing / queued 任务头状态
        affected = conn.execute(
            "SELECT DISTINCT task_id FROM tasks WHERE status IN ('processing', 'queued')"
        ).fetchall()
        for row in affected:
            recompute_task_status_conn(conn, str(row[0]), now_str)

        return {
            "recovered_intents": recovered_intents,
            "recovered_items": recovered_items,
            "requeued_items": requeued_items,
            "requeued_events": requeued_events,
        }


def recompute_task_status_conn(conn: sqlite3.Connection, task_id: str, now_str: str) -> dict[str, Any] | None:
    """根据 task_items 真实明细状态重算任务头汇总计数与状态。"""
    task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if task is None:
        return None
    rows = conn.execute(
        "SELECT status, dry_run, COUNT(*) AS cnt FROM task_items WHERE task_id = ? GROUP BY status, dry_run",
        (task_id,),
    ).fetchall()
    total = 0
    succ = 0
    fail = 0
    skip = 0
    queued = 0
    in_flight = 0
    any_real_write = False
    for r in rows:
        st = str(r[0])
        dr = int(r[1] or 0)
        cnt = int(r[2])
        total += cnt
        if st == "success":
            succ += cnt
            if dr == 0:
                any_real_write = True
        elif st == "failed":
            fail += cnt
        elif st == "skipped":
            skip += cnt
        elif st == "queued":
            queued += cnt
        else:
            in_flight += cnt

    if total == 0:
        status = "skipped"
    elif in_flight > 0:
        status = "processing"
    elif queued > 0:
        status = "queued"
    elif fail > 0 and succ == 0:
        status = "failed"
    elif fail > 0 and succ > 0:
        status = "partial"
    elif succ > 0:
        status = "success"
    else:
        status = "skipped"

    dry_run_flag = int(task["dry_run"])
    if succ > 0:
        dry_run_flag = 0 if any_real_write else 1

    conn.execute(
        "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, "
        "skipped_count = ?, dry_run = ?, updated_at = ? WHERE task_id = ?",
        (status, total, succ, fail, skip, dry_run_flag, now_str, task_id),
    )
    updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return task_row_to_dict(dict(updated)) if updated is not None else None


def task_row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": row["task_id"],
        "type": row["type"],
        "trigger": row["trigger"],
        "platform": row["platform"],
        "barcode": row["barcode"],
        "status": row["status"],
        "item_count": int(row["item_count"]),
        "success_count": int(row["success_count"]),
        "failed_count": int(row["failed_count"]),
        "skipped_count": int(row["skipped_count"]),
        "dry_run": bool(row["dry_run"]),
        "message": row["message"] or "",
        "created_at": row["created_at"],
    }


def task_item_row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "item_id": int(row["item_id"]),
        "task_id": row["task_id"],
        "platform": row["platform"],
        "store_code": row["store_code"],
        "warehouse_code": row["warehouse_code"],
        "barcode": row["barcode"],
        "sku_id": row["sku_id"],
        "delta": row["delta"],
        "target_qty": row["target_qty"],
        "status": row["status"],
        "reason": row["reason"] or "",
        "dry_run": bool(row["dry_run"]),
    }


def store_row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "store_code": row["store_code"],
        "platform": row["platform"],
        "store_name": row["store_name"],
        "warehouse_code": row["warehouse_code"],
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": row["added_at"],
    }


def ledger_row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "platform": row["platform"],
        "target_code": row["target_code"],
        "barcode": row["barcode"],
        "delta": row["delta"],
        "target_qty": row["target_qty"],
        "dry_run": int(row["dry_run"]),
        "consumed": int(row["consumed"]),
        "task_id": row["task_id"],
        "created_at": row["created_at"],
    }
