# -*- coding: utf-8 -*-
"""SQLite 持久化基础设施与 Stage 1 -> Stage 2 在线无损结构迁移（omnisync/db.py）。"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

SCHEMA_VERSION = 2

STAGE1_JOB_IDS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
)

ALL_JOB_IDS = STAGE1_JOB_IDS + ("whitelist_daily",)


class Database:
    """线程安全的 SQLite 访问层，内置 WAL、读写事务锁与 Stage 1 -> Stage 2 平滑迁移。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._local = threading.local()
        self._all_conns: list[sqlite3.Connection] = []
        self._shared_mem_conn: sqlite3.Connection | None = None
        if self.db_path == ":memory:":
            self._shared_mem_conn = self._open_raw_conn()
        self.migrate()

    def _open_raw_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
        with self.lock:
            self._all_conns.append(conn)
        return conn

    def get_conn(self) -> sqlite3.Connection:
        if self._shared_mem_conn is not None:
            return self._shared_mem_conn
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._open_raw_conn()
            self._local.conn = conn
        return conn

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """串行化写事务（BEGIN IMMEDIATE），防止多线程并发锁冲突与竞态。"""
        with self.lock:
            conn = self.get_conn()
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self.get_conn()
        yield conn

    def _table_columns(self, conn: sqlite3.Connection, table_name: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
        return {str(r["name"]) for r in rows}

    def _ensure_column(self, conn: sqlite3.Connection, table_name: str, col_name: str, col_ddl: str) -> None:
        if col_name not in self._table_columns(conn, table_name):
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl};")

    def migrate(self) -> None:
        """幂等在线无损迁移：保留全部 Stage 1 老数据与在途状态，增量补表/补列并修正历史统计漂移。"""
        with self.lock:
            conn = self.get_conn()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS system_config (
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
                    added_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS wl_pending_removals (
                    barcode TEXT PRIMARY KEY,
                    first_seen_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    riverb_sku_id TEXT,
                    swiftc_sku_id TEXT,
                    swiftc_spu_id TEXT,
                    cloudx_sku_id TEXT,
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
                    platform TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    cursor_ts TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (platform, scope_key)
                );

                CREATE TABLE IF NOT EXISTS flow_seen (
                    platform TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    barcode TEXT,
                    delta INTEGER,
                    flow_ts TEXT,
                    seen_at TEXT NOT NULL,
                    PRIMARY KEY (platform, flow_id)
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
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
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_status_type ON tasks(status, type);

                CREATE TABLE IF NOT EXISTS queued_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    source_platform TEXT NOT NULL,
                    source_target TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    flow_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_queued_events_task ON queued_events(task_id);

                CREATE TABLE IF NOT EXISTS task_items (
                    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    store_code TEXT NOT NULL,
                    warehouse_code TEXT,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    sku_id TEXT NOT NULL DEFAULT '',
                    spu_id TEXT,
                    delta INTEGER NOT NULL DEFAULT 0,
                    target_qty INTEGER,
                    base_qty REAL,
                    snapshot_qty REAL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id);
                CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode);

                CREATE TABLE IF NOT EXISTS write_intents (
                    intent_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    item_id INTEGER NOT NULL UNIQUE,
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    store_code TEXT NOT NULL,
                    warehouse_code TEXT,
                    barcode TEXT NOT NULL,
                    sku_id TEXT NOT NULL,
                    spu_id TEXT,
                    write_mode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    pre_qty REAL,
                    expected_qty INTEGER,
                    reason_tag TEXT NOT NULL,
                    state TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_write_intents_state ON write_intents(state);
                CREATE INDEX IF NOT EXISTS idx_write_intents_task ON write_intents(task_id);

                CREATE TABLE IF NOT EXISTS write_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER UNIQUE,
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    target_qty INTEGER,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    task_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                    ON write_ledger(platform, target_code, barcode, dry_run, consumed);

                CREATE TABLE IF NOT EXISTS job_states (
                    job_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_status TEXT NOT NULL DEFAULT 'never',
                    last_run_at TEXT,
                    last_message TEXT NOT NULL DEFAULT '',
                    stats_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attention_acks (
                    ack_key TEXT NOT NULL,
                    ack_revision TEXT NOT NULL,
                    acked_at TEXT NOT NULL,
                    PRIMARY KEY (ack_key, ack_revision)
                );
                """
            )

        with self.write_tx() as conn:
            # Stage 1 -> Stage 2 兼容补列保护
            self._ensure_column(conn, "write_allowlist", "added_at", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "task_items", "spu_id", "TEXT")
            self._ensure_column(conn, "task_items", "base_qty", "REAL")
            self._ensure_column(conn, "task_items", "snapshot_qty", "REAL")
            self._ensure_column(conn, "write_ledger", "item_id", "INTEGER")

            conn.execute(
                "INSERT OR IGNORE INTO system_config(key, value) VALUES ('broadcast_mode', 'strict');"
            )
            conn.execute(
                "INSERT OR IGNORE INTO system_config(key, value) VALUES ('dry_run', '0');"
            )

            for job_id in ALL_JOB_IDS:
                conn.execute(
                    "INSERT OR IGNORE INTO job_states(job_id, enabled, last_status, last_run_at, last_message, stats_json) "
                    "VALUES (?, 1, 'never', NULL, '', '{}');",
                    (job_id,),
                )

            # 清理历史遗留 job_states 脏标（如 unrun=0 却残留 budgetHit=true）
            j_rows = conn.execute("SELECT job_id, stats_json FROM job_states;").fetchall()
            for jr in j_rows:
                try:
                    st_obj = json.loads(str(jr["stats_json"] or "{}"))
                except Exception:
                    st_obj = {}
                if isinstance(st_obj, dict) and st_obj.get("unrun") == 0 and st_obj.get("budgetHit") is True:
                    st_obj["budgetHit"] = False
                    conn.execute(
                        "UPDATE job_states SET stats_json = ? WHERE job_id = ?;",
                        (json.dumps(st_obj, ensure_ascii=False), str(jr["job_id"])),
                    )

            # 历史已终结任务的头计数一致性自检对齐（不动 queued 与 running 在途任务）
            t_rows = conn.execute(
                "SELECT task_id, item_count, success_count, failed_count, skipped_count "
                "FROM tasks WHERE status NOT IN ('queued', 'running');"
            ).fetchall()
            for tr in t_rows:
                tid = str(tr["task_id"])
                agg = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS c_all,
                        SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS c_ok,
                        SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS c_fail,
                        SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS c_skip
                    FROM task_items WHERE task_id = ?;
                    """,
                    (tid,),
                ).fetchone()
                c_all = int(agg["c_all"] or 0)
                if c_all == 0:
                    continue
                c_ok = int(agg["c_ok"] or 0)
                c_fail = int(agg["c_fail"] or 0)
                c_skip = int(agg["c_skip"] or 0)
                if (
                    c_all != int(tr["item_count"])
                    or c_ok != int(tr["success_count"])
                    or c_fail != int(tr["failed_count"])
                    or c_skip != int(tr["skipped_count"])
                ):
                    if c_fail == 0 and c_ok > 0:
                        new_st = "success"
                    elif c_fail > 0 and c_ok > 0:
                        new_st = "partial"
                    elif c_fail == 0 and c_ok == 0:
                        new_st = "skipped"
                    else:
                        new_st = "failed"
                    conn.execute(
                        "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ? "
                        "WHERE task_id = ?;",
                        (new_st, c_all, c_ok, c_fail, c_skip, tid),
                    )

            # 严防演练记录 dry_run=1 被污染为 consumed=1
            conn.execute("UPDATE write_ledger SET consumed = 0 WHERE dry_run = 1 AND consumed != 0;")

            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                (str(SCHEMA_VERSION),),
            )

    def ping(self) -> bool:
        try:
            with self.read_conn() as conn:
                row = conn.execute("SELECT 1 AS ok;").fetchone()
                return bool(row and row["ok"] == 1)
        except Exception:
            return False

    def close(self) -> None:
        with self.lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        self._local = threading.local()
        self._shared_mem_conn = None
