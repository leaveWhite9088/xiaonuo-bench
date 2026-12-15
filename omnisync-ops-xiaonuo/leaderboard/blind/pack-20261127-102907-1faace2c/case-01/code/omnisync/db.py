# -*- coding: utf-8 -*-
"""SQLite persistence layer with WAL, explicit transactions, and idempotent schema migrations."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from .config import ALL_JOBS, format_iso, utc_now

CURRENT_SCHEMA_VERSION = 2


class Database:
    """Thread-safe SQLite manager supporting safe online migrations and WAL concurrency."""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self.init_and_migrate()

    def _get_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,  # explicit transaction control
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
            with self._lock:
                self._conns.append(conn)
        return conn

    def close_all(self) -> None:
        with self._lock:
            for c in self._conns:
                try:
                    c.close()
                except Exception:
                    pass
            self._conns.clear()
        self._local = threading.local()

    def close_thread_conn(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_conn()
        yield conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._get_conn()
            in_tx = conn.in_transaction
            if not in_tx:
                conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                if not in_tx:
                    conn.execute("COMMIT")
            except Exception:
                if not in_tx and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]) for r in rows}

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
        cols = self._table_columns(conn, table)
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    def init_and_migrate(self) -> None:
        """Create tables if absent and apply additive migrations without dropping existing data."""
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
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
                    added_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS write_allowlist_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    updated_at TEXT,
                    operator TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    riverb_sku_id TEXT,
                    swiftc_sku_id TEXT,
                    swiftc_spu_id TEXT,
                    cloudx_sku_id TEXT,
                    is_combo_parent INTEGER NOT NULL DEFAULT 0,
                    in_riverb_tagged INTEGER NOT NULL DEFAULT 0,
                    in_swiftc_tagged INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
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
                    ratio INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (parent_barcode, child_barcode)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS poll_cursors (
                    cursor_key TEXT PRIMARY KEY,
                    cursor_ts TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS flow_seen (
                    platform TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    flow_created_at TEXT,
                    seen_at TEXT NOT NULL,
                    PRIMARY KEY (platform, flow_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    source_target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    flow_created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    task_id TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_events_status
                ON pending_events(status, event_id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    platform TEXT,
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
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tasks_created
                ON tasks(created_at DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_items (
                    item_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    store_code TEXT NOT NULL,
                    warehouse_code TEXT,
                    target_code TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    sku_id TEXT,
                    spu_id TEXT,
                    delta INTEGER,
                    target_qty INTEGER,
                    base_qty INTEGER,
                    snapshot_cur INTEGER,
                    pre_stock INTEGER,
                    status TEXT NOT NULL,
                    write_state TEXT NOT NULL DEFAULT 'pending',
                    intent_reason TEXT,
                    dispatched_at TEXT,
                    reason TEXT NOT NULL DEFAULT '',
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_task_items_task
                ON task_items(task_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_task_items_barcode
                ON task_items(barcode)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_task_items_write_state
                ON task_items(write_state, status)
                """
            )
            conn.execute(
                """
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
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                ON write_ledger(platform, target_code, barcode, dry_run, consumed, id)
                """
            )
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS attention_alerts (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS attention_acks (
                    ack_key TEXT PRIMARY KEY,
                    ack_revision TEXT NOT NULL,
                    acked_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wl_pending_removals (
                    barcode TEXT PRIMARY KEY,
                    first_seen_date TEXT NOT NULL,
                    last_seen_date TEXT NOT NULL,
                    consecutive_nights INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wl_backups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    barcodes_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

            # Seed defaults idempotently (non-destructive for Stage 1 -> Stage 2 upgrade)
            now_iso = format_iso(utc_now())
            conn.execute(
                "INSERT OR IGNORE INTO app_config(key, value, updated_at) VALUES ('broadcast_mode', 'strict', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_config(key, value, updated_at) VALUES ('dry_run', 'false', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO write_allowlist_meta(id, updated_at, operator) VALUES (1, NULL, NULL)"
            )
            for jid in ALL_JOBS:
                conn.execute(
                    "INSERT OR IGNORE INTO jobs(job_id, enabled, last_status, last_run_at, last_message, stats_json) VALUES (?, 1, 'never', NULL, '', '{}')",
                    (jid,),
                )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (str(CURRENT_SCHEMA_VERSION),),
            )

    # --- Helper queries ---

    def get_meta(self, key: str) -> str | None:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)", (key, value))

    def get_recent_failed_barcodes(self, cutoff_iso: str) -> set[str]:
        """Return barcodes that had a real inventory write failure (dry_run=0, status='failed') since cutoff."""
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT barcode
                FROM task_items
                WHERE status = 'failed'
                  AND dry_run = 0
                  AND (created_at >= ? OR updated_at >= ?)
                """,
                (cutoff_iso, cutoff_iso),
            ).fetchall()
        return {str(r["barcode"]) for r in rows if r["barcode"]}

    def compute_task_item_breakdown(self, task_id: str) -> dict[str, int]:
        """Compute mutually exclusive item stats for INC-03/INC-06."""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT status, dry_run, reason FROM task_items WHERE task_id = ?",
                (task_id,),
            ).fetchall()
        written = 0
        dry = 0
        failed = 0
        batch_skipped = 0
        skipped = 0
        for r in rows:
            st = str(r["status"])
            if st == "success":
                if bool(r["dry_run"]):
                    dry += 1
                else:
                    written += 1
            elif st == "failed":
                failed += 1
            elif st == "skipped":
                if str(r["reason"] or "") == "batch_managed_skip":
                    batch_skipped += 1
                else:
                    skipped += 1
        return {
            "written": written,
            "dry": dry,
            "failed": failed,
            "skipped": skipped,
            "batchSkipped": batch_skipped,
        }

    def get_config(self) -> dict[str, Any]:
        with self.read() as conn:
            rows = conn.execute("SELECT key, value FROM app_config").fetchall()
        data = {str(r["key"]): str(r["value"]) for r in rows}
        return {
            "broadcast_mode": data.get("broadcast_mode", "strict"),
            "dry_run": data.get("dry_run", "false").lower() == "true",
        }

    def set_config(self, updates: dict[str, Any], now_iso: str) -> dict[str, Any]:
        with self.transaction() as conn:
            if "broadcast_mode" in updates:
                conn.execute(
                    "INSERT OR REPLACE INTO app_config(key, value, updated_at) VALUES ('broadcast_mode', ?, ?)",
                    (str(updates["broadcast_mode"]), now_iso),
                )
            if "dry_run" in updates:
                val = "true" if bool(updates["dry_run"]) else "false"
                conn.execute(
                    "INSERT OR REPLACE INTO app_config(key, value, updated_at) VALUES ('dry_run', ?, ?)",
                    (val, now_iso),
                )
        return self.get_config()

    def get_allowlist(self) -> dict[str, Any]:
        with self.read() as conn:
            rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
            meta = conn.execute("SELECT updated_at, operator FROM write_allowlist_meta WHERE id = 1").fetchone()
        barcodes = [str(r["barcode"]) for r in rows]
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": meta["updated_at"] if meta else None,
            "operator": meta["operator"] if meta else None,
        }

    def get_allowlist_set(self) -> set[str]:
        with self.read() as conn:
            rows = conn.execute("SELECT barcode FROM write_allowlist").fetchall()
        return {str(r["barcode"]) for r in rows}

    def set_allowlist(self, barcodes: list[str], operator: str, now_iso: str) -> dict[str, Any]:
        cleaned = sorted({str(b).strip() for b in barcodes if str(b).strip()})
        with self.transaction() as conn:
            conn.execute("DELETE FROM write_allowlist")
            conn.executemany(
                "INSERT INTO write_allowlist(barcode, added_at) VALUES (?, ?)",
                [(b, now_iso) for b in cleaned],
            )
            conn.execute(
                "INSERT OR REPLACE INTO write_allowlist_meta(id, updated_at, operator) VALUES (1, ?, ?)",
                (now_iso, operator),
            )
        return {
            "barcodes": cleaned,
            "count": len(cleaned),
            "updated_at": now_iso,
            "operator": operator,
        }

    def list_stores(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at "
                "FROM store_groups ORDER BY added_at ASC, store_code ASC"
            ).fetchall()
        return [self._row_to_store(r) for r in rows]

    @staticmethod
    def _row_to_store(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "store_code": str(r["store_code"]),
            "platform": str(r["platform"]),
            "store_name": str(r["store_name"]),
            "warehouse_code": r["warehouse_code"],
            "is_base": bool(r["is_base"]),
            "excluded": bool(r["excluded"]),
            "added_at": str(r["added_at"]),
        }

    def get_active_targets(self) -> dict[str, list[dict[str, Any]]]:
        """Return deduplicated active targets per platform (excluding excluded=True stores).

        For riverb, stores sharing the same warehouse_code are deduplicated into a single target
        keyed by target_code = warehouse_code or store_code.
        """
        stores = [s for s in self.list_stores() if not s["excluded"]]
        res: dict[str, list[dict[str, Any]]] = {"cloudx": [], "riverb": [], "swiftc": []}
        seen_rb: dict[str, dict[str, Any]] = {}
        for s in stores:
            plat = s["platform"]
            if plat == "riverb":
                tcode = s["warehouse_code"] or s["store_code"]
                if tcode not in seen_rb:
                    entry = {
                        "platform": "riverb",
                        "target_code": tcode,
                        "warehouse_code": tcode,
                        "store_code": s["store_code"],
                        "is_base": s["is_base"],
                    }
                    seen_rb[tcode] = entry
                    res["riverb"].append(entry)
                elif s["is_base"]:
                    seen_rb[tcode]["is_base"] = True
                    seen_rb[tcode]["store_code"] = s["store_code"]
            elif plat in ("cloudx", "swiftc"):
                res[plat].append(
                    {
                        "platform": plat,
                        "target_code": s["store_code"],
                        "warehouse_code": s["warehouse_code"],
                        "store_code": s["store_code"],
                        "is_base": False,
                    }
                )
        return res

    def get_sku_mapping(self) -> dict[str, dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT barcode, name, riverb_sku_id, swiftc_sku_id, swiftc_spu_id, cloudx_sku_id, "
                "is_combo_parent, in_riverb_tagged, in_swiftc_tagged, updated_at FROM sku_mapping"
            ).fetchall()
        return {
            str(r["barcode"]): {
                "barcode": str(r["barcode"]),
                "name": str(r["name"]),
                "riverb_sku_id": r["riverb_sku_id"],
                "swiftc_sku_id": r["swiftc_sku_id"],
                "swiftc_spu_id": r["swiftc_spu_id"],
                "cloudx_sku_id": r["cloudx_sku_id"],
                "is_combo_parent": bool(r["is_combo_parent"]),
                "in_riverb_tagged": bool(r["in_riverb_tagged"]),
                "in_swiftc_tagged": bool(r["in_swiftc_tagged"]),
                "updated_at": str(r["updated_at"]),
            }
            for r in rows
        }

    def get_combo_relations(self) -> dict[str, list[dict[str, Any]]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT parent_barcode, parent_sku, child_barcode, child_sku, ratio "
                "FROM combo_relations ORDER BY parent_barcode ASC, child_barcode ASC"
            ).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(str(r["parent_barcode"]), []).append(
                {
                    "parent_barcode": str(r["parent_barcode"]),
                    "parent_sku": str(r["parent_sku"]),
                    "child_barcode": str(r["child_barcode"]),
                    "child_sku": str(r["child_sku"]),
                    "ratio": int(r["ratio"]),
                }
            )
        return out

    def record_job_run(
        self,
        job_id: str,
        status: str,
        now_iso: str,
        message: str,
        stats: dict[str, Any],
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ?
                WHERE job_id = ?
                """,
                (status, now_iso, message, json.dumps(stats, ensure_ascii=False), job_id),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            r = conn.execute(
                "SELECT job_id, enabled, last_status, last_run_at, last_message, stats_json FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if not r:
            return None
        try:
            stats = json.loads(r["stats_json"] or "{}")
        except Exception:
            stats = {}
        return {
            "job_id": str(r["job_id"]),
            "enabled": bool(r["enabled"]),
            "last_status": str(r["last_status"]),
            "last_run_at": r["last_run_at"],
            "last_message": str(r["last_message"]),
            "stats": stats,
        }

    def get_all_jobs(self) -> dict[str, dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT job_id, enabled, last_status, last_run_at, last_message, stats_json FROM jobs ORDER BY job_id ASC"
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                stats = json.loads(r["stats_json"] or "{}")
            except Exception:
                stats = {}
            jid = str(r["job_id"])
            out[jid] = {
                "job_id": jid,
                "enabled": bool(r["enabled"]),
                "last_status": str(r["last_status"]),
                "last_run_at": r["last_run_at"],
                "last_message": str(r["last_message"]),
                "stats": stats,
            }
        return out

    def insert_write_ledger(
        self,
        conn: sqlite3.Connection,
        *,
        platform: str,
        target_code: str,
        barcode: str,
        delta: int | None,
        target_qty: int | None,
        dry_run: bool,
        task_id: str | None,
        item_id: str | None,
        created_at: str,
    ) -> None:
        # Prevent duplicate ledger entry for the exact same task item
        if item_id:
            existing = conn.execute(
                "SELECT id FROM write_ledger WHERE item_id = ? AND dry_run = ? LIMIT 1",
                (item_id, 1 if dry_run else 0),
            ).fetchone()
            if existing:
                return
        conn.execute(
            """
            INSERT INTO write_ledger(
                platform, target_code, barcode, delta, target_qty,
                dry_run, consumed, task_id, item_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                platform,
                target_code,
                barcode,
                delta,
                target_qty,
                1 if dry_run else 0,
                task_id,
                item_id,
                created_at,
            ),
        )

    def consume_matching_ledger(
        self,
        conn: sqlite3.Connection,
        *,
        platform: str,
        target_code: str,
        barcode: str,
        delta: int,
    ) -> bool:
        """Match and consume a single unconsumed real-write (dry_run=0) ledger entry."""
        row = conn.execute(
            """
            SELECT id FROM write_ledger
            WHERE platform = ? AND target_code = ? AND barcode = ?
              AND delta = ? AND dry_run = 0 AND consumed = 0
            ORDER BY id ASC
            LIMIT 1
            """,
            (platform, target_code, barcode, int(delta)),
        ).fetchone()
        if not row:
            return False
        conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (row["id"],))
        return True

    def recompute_task_summary(self, conn: sqlite3.Connection, task_id: str, now_iso: str, message: str | None = None) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT platform, barcode, status, dry_run FROM task_items WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        item_count = len(rows)
        success_count = sum(1 for r in rows if r["status"] == "success")
        failed_count = sum(1 for r in rows if r["status"] == "failed")
        skipped_count = sum(1 for r in rows if r["status"] == "skipped")
        pending_count = item_count - success_count - failed_count - skipped_count

        if pending_count > 0:
            status = "queued"
        elif failed_count > 0 and success_count > 0:
            status = "partial"
        elif failed_count > 0:
            status = "failed"
        elif success_count > 0:
            status = "success"
        else:
            status = "skipped"

        non_skipped = [r for r in rows if r["status"] != "skipped"]
        if non_skipped:
            dry_run = 1 if all(bool(r["dry_run"]) for r in non_skipped) else 0
        elif rows:
            dry_run = 1 if all(bool(r["dry_run"]) for r in rows) else 0
        else:
            dry_run = 0

        platforms = sorted({str(r["platform"]) for r in rows if r["platform"]})
        barcodes = sorted({str(r["barcode"]) for r in rows if r["barcode"]})
        plat_val = platforms[0] if len(platforms) == 1 else ("multi" if len(platforms) > 1 else None)
        bc_val = barcodes[0] if len(barcodes) == 1 else None

        if message is None:
            cur = conn.execute("SELECT message FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            message = str(cur["message"]) if cur else ""

        conn.execute(
            """
            UPDATE tasks
            SET platform = ?, barcode = ?, status = ?,
                item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?,
                dry_run = ?, message = ?, updated_at = ?
            WHERE task_id = ?
            """,
            (
                plat_val,
                bc_val,
                status,
                item_count,
                success_count,
                failed_count,
                skipped_count,
                dry_run,
                message,
                now_iso,
                task_id,
            ),
        )
        trow = conn.execute(
            "SELECT task_id, type, trigger, platform, barcode, status, item_count, "
            "success_count, failed_count, skipped_count, dry_run, message, created_at "
            "FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return self.row_to_task(trow)

    @staticmethod
    def row_to_task(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": str(r["task_id"]),
            "type": str(r["type"]),
            "trigger": str(r["trigger"]),
            "platform": r["platform"],
            "barcode": r["barcode"],
            "status": str(r["status"]),
            "item_count": int(r["item_count"]),
            "success_count": int(r["success_count"]),
            "failed_count": int(r["failed_count"]),
            "skipped_count": int(r["skipped_count"]),
            "dry_run": bool(r["dry_run"]),
            "message": str(r["message"]),
            "created_at": str(r["created_at"]),
        }

    @staticmethod
    def row_to_task_item(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "item_id": str(r["item_id"]),
            "task_id": str(r["task_id"]),
            "platform": str(r["platform"]),
            "store_code": str(r["store_code"]),
            "warehouse_code": r["warehouse_code"],
            "barcode": str(r["barcode"]),
            "sku_id": r["sku_id"],
            "delta": r["delta"],
            "target_qty": r["target_qty"],
            "status": str(r["status"]),
            "reason": str(r["reason"]),
            "dry_run": bool(r["dry_run"]),
        }
