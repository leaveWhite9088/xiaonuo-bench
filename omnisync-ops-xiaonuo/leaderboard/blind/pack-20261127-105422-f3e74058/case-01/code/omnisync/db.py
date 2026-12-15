from __future__ import annotations

from contextlib import contextmanager
import sqlite3
import threading
from typing import Any, Iterator

from .util import iso_time


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS store_groups (
    store_code TEXT PRIMARY KEY,
    platform TEXT NOT NULL CHECK(platform IN ('cloudx','riverb','swiftc')),
    store_name TEXT NOT NULL,
    warehouse_code TEXT,
    is_base INTEGER NOT NULL DEFAULT 0,
    excluded INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_single_base ON store_groups(is_base) WHERE is_base=1;
CREATE TABLE IF NOT EXISTS write_allowlist (
    id INTEGER PRIMARY KEY CHECK(id=1),
    barcodes_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT,
    operator TEXT
);
CREATE TABLE IF NOT EXISTS sku_mapping (
    barcode TEXT PRIMARY KEY,
    cloudx_sku TEXT,
    riverb_sku TEXT,
    swiftc_sku TEXT,
    swiftc_spu TEXT,
    riverb_tagged INTEGER NOT NULL DEFAULT 0,
    swiftc_tagged INTEGER NOT NULL DEFAULT 0,
    is_combo_parent INTEGER NOT NULL DEFAULT 0,
    name TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS combo_relations (
    parent_barcode TEXT NOT NULL,
    parent_sku TEXT,
    child_barcode TEXT NOT NULL,
    child_sku TEXT,
    ratio INTEGER NOT NULL,
    PRIMARY KEY(parent_barcode, child_barcode)
);
CREATE TABLE IF NOT EXISTS poll_cursors (
    platform TEXT NOT NULL,
    target_code TEXT NOT NULL,
    cursor_ts TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(platform, target_code)
);
CREATE TABLE IF NOT EXISTS flow_seen (
    platform TEXT NOT NULL,
    flow_id TEXT NOT NULL,
    barcode TEXT,
    target_code TEXT,
    created_at TEXT,
    captured_at TEXT NOT NULL,
    disposition TEXT NOT NULL,
    PRIMARY KEY(platform, flow_id)
);
CREATE TABLE IF NOT EXISTS sync_events (
    event_id TEXT PRIMARY KEY,
    flow_id TEXT NOT NULL,
    source_platform TEXT NOT NULL,
    source_target TEXT NOT NULL,
    barcode TEXT NOT NULL,
    delta INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    task_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source_platform, flow_id, barcode)
);
CREATE INDEX IF NOT EXISTS ix_events_status ON sync_events(status, source_platform, source_target);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    platform TEXT,
    barcode TEXT,
    target_code TEXT,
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
CREATE INDEX IF NOT EXISTS ix_tasks_query ON tasks(type, status, platform, trigger_kind, created_at);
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
    delta INTEGER NOT NULL DEFAULT 0,
    target_qty INTEGER,
    before_qty INTEGER,
    expected_qty INTEGER,
    snapshot_qty INTEGER,
    status TEXT NOT NULL,
    reason TEXT,
    dry_run INTEGER NOT NULL DEFAULT 0,
    reconcile INTEGER NOT NULL DEFAULT 0,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);
CREATE INDEX IF NOT EXISTS ix_items_task ON task_items(task_id, status);
CREATE INDEX IF NOT EXISTS ix_items_barcode ON task_items(barcode);
CREATE TABLE IF NOT EXISTS write_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    target_code TEXT NOT NULL,
    barcode TEXT NOT NULL,
    delta INTEGER NOT NULL DEFAULT 0,
    target_qty INTEGER,
    dry_run INTEGER NOT NULL,
    consumed INTEGER NOT NULL DEFAULT 0,
    task_id TEXT,
    item_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ledger_match ON write_ledger(platform, target_code, barcode, dry_run, consumed, id);
CREATE TABLE IF NOT EXISTS mapping_alert (
    ack_key TEXT PRIMARY KEY,
    ack_revision TEXT NOT NULL,
    removed_json TEXT NOT NULL,
    count INTEGER NOT NULL,
    acked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attention_acks (
    ack_key TEXT NOT NULL,
    ack_revision TEXT NOT NULL,
    acked_at TEXT NOT NULL,
    PRIMARY KEY(ack_key, ack_revision)
);
CREATE TABLE IF NOT EXISTS job_state (
    job_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_status TEXT NOT NULL DEFAULT 'never',
    last_run_at TEXT,
    last_message TEXT NOT NULL DEFAULT '',
    stats_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS whitelist_pending (
    barcode TEXT PRIMARY KEY,
    first_seen_date TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS whitelist_backups (
    backup_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    allowlist_json TEXT NOT NULL,
    pending_json TEXT NOT NULL,
    baseline INTEGER
);
"""

ITEM_COLUMNS = {
    "target_code": "TEXT",
    "spu_id": "TEXT",
    "before_qty": "INTEGER",
    "expected_qty": "INTEGER",
    "snapshot_qty": "INTEGER",
    "reconcile": "INTEGER NOT NULL DEFAULT 0",
    "attempt_count": "INTEGER NOT NULL DEFAULT 0",
    "updated_at": "TEXT",
}
TASK_COLUMNS = {
    "target_code": "TEXT",
    "updated_at": "TEXT",
}


class Database:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self.migrate()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def migrate(self) -> None:
        with self.lock:
            conn = self.connect()
            try:
                conn.executescript(SCHEMA)
                for table, columns in (("task_items", ITEM_COLUMNS), ("tasks", TASK_COLUMNS)):
                    present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                    for name, ddl in columns.items():
                        if name not in present:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                now = iso_time()
                conn.execute("INSERT OR IGNORE INTO config(key,value) VALUES('broadcast_mode','strict')")
                conn.execute("INSERT OR IGNORE INTO config(key,value) VALUES('dry_run','0')")
                conn.execute("INSERT OR IGNORE INTO write_allowlist(id,barcodes_json) VALUES(1,'[]')")
                for job in ("mapping_rebuild", "combo_refresh", "poll_capture", "broadcaster", "full_calibration", "whitelist_daily"):
                    conn.execute("INSERT OR IGNORE INTO job_state(job_id) VALUES(?)", (job,))
                # A process death cannot leave a permanent in-flight lock. Unknown writes
                # become explicitly retryable; queued source events remain available.
                conn.execute("UPDATE sync_events SET status='queued',task_id=NULL,updated_at=? WHERE status='broadcasting'", (now,))
                conn.execute(
                    """UPDATE task_items SET status='failed',
                       reconcile=CASE WHEN status IN ('running','writing') THEN 1 ELSE reconcile END,
                       reason=CASE WHEN status IN ('running','writing') THEN 'interrupted: upstream reconciliation required'
                              ELSE 'interrupted before write; safe to retry' END,updated_at=?
                       WHERE status IN ('queued','running','writing')""",
                    (now,),
                )
                conn.execute("UPDATE tasks SET status=CASE WHEN status='running' THEN 'failed' ELSE status END,updated_at=? WHERE status='running'", (now,))
                for row in conn.execute("SELECT task_id FROM tasks").fetchall():
                    refresh_task(conn, row["task_id"], now)
                conn.execute("INSERT INTO meta(key,value) VALUES('schema_version','2') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
                conn.commit()
            finally:
                conn.close()

    def config(self, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        owns = conn is None
        local = conn or self.connect()
        try:
            rows = local.execute("SELECT key,value FROM config").fetchall()
            values = {r["key"]: r["value"] for r in rows}
            return {"broadcast_mode": values.get("broadcast_mode", "strict"), "dry_run": values.get("dry_run") == "1"}
        finally:
            if owns:
                local.close()

    def allowlist(self, conn: sqlite3.Connection | None = None) -> list[str]:
        import json
        owns = conn is None
        local = conn or self.connect()
        try:
            row = local.execute("SELECT barcodes_json FROM write_allowlist WHERE id=1").fetchone()
            return list(json.loads(row[0])) if row else []
        finally:
            if owns:
                local.close()


def task_summary(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    return dict(row) if row else None


def refresh_task(conn: sqlite3.Connection, task_id: str, now: str) -> None:
    rows = conn.execute("SELECT status,COUNT(*) n FROM task_items WHERE task_id=? GROUP BY status", (task_id,)).fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    success = counts.get("success", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)
    running = counts.get("running", 0) + counts.get("writing", 0) + counts.get("queued", 0)
    total = success + failed + skipped + running
    if running:
        status = "running"
    elif total == 0 or (skipped and not success and not failed):
        status = "skipped"
    elif failed and not success:
        status = "failed"
    elif failed:
        status = "partial"
    else:
        status = "success"
    conn.execute(
        "UPDATE tasks SET status=?,item_count=?,success_count=?,failed_count=?,skipped_count=?,updated_at=?,message=? WHERE task_id=?",
        (status, total, success, failed, skipped, now, f"{success} success, {failed} failed, {skipped} skipped", task_id),
    )
