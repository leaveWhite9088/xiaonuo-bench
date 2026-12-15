# -*- coding: utf-8 -*-
"""SQLite persistence layer with schema versioning, concurrency locking, and lossless migrations."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from omnisync.config import KNOWN_JOBS, ensure_utc_iso

CURRENT_SCHEMA_VERSION = 2


class Database:
    """Thread-safe SQLite wrapper supporting lossless online migrations and atomic transactions."""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=10000")
            self._conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            nested = bool(self._conn.in_transaction)
            if not nested:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                if not nested and self._conn.in_transaction:
                    try:
                        self._conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            else:
                if not nested and self._conn.in_transaction:
                    self._conn.execute("COMMIT")

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def ensure_column(self, conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    def migrate(self) -> None:
        now_iso = ensure_utc_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                int(r["version"])
                for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            if 1 not in applied:
                self._apply_v1(conn, now_iso)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (1, now_iso),
                )
            if 2 not in applied:
                self._apply_v2(conn, now_iso)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (2, now_iso),
                )
            self._seed_defaults(conn, now_iso)

    def _apply_v1(self, conn: sqlite3.Connection, now_iso: str) -> None:
        ddl = """
            CREATE TABLE IF NOT EXISTS runtime_config (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                broadcast_mode TEXT NOT NULL DEFAULT 'strict',
                dry_run INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT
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
                updated_at TEXT,
                operator TEXT
            );

            CREATE TABLE IF NOT EXISTS allowlist_meta (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                updated_at TEXT,
                operator TEXT
            );

            CREATE TABLE IF NOT EXISTS sku_mapping (
                barcode TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                riverb_sku TEXT NOT NULL DEFAULT '',
                riverb_tagged INTEGER NOT NULL DEFAULT 0,
                is_combo_parent INTEGER NOT NULL DEFAULT 0,
                swiftc_sku TEXT NOT NULL DEFAULT '',
                swiftc_spu TEXT NOT NULL DEFAULT '',
                swiftc_tagged INTEGER NOT NULL DEFAULT 0,
                cloudx_sku TEXT NOT NULL DEFAULT '',
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS combo_relations (
                parent_barcode TEXT NOT NULL,
                parent_sku TEXT NOT NULL DEFAULT '',
                child_barcode TEXT NOT NULL,
                child_sku TEXT NOT NULL DEFAULT '',
                ratio INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT,
                PRIMARY KEY (parent_barcode, child_barcode)
            );

            CREATE TABLE IF NOT EXISTS poll_cursors (
                platform TEXT PRIMARY KEY,
                cursor_ts TEXT NOT NULL,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS flow_seen (
                platform TEXT NOT NULL,
                flow_id TEXT NOT NULL,
                created_at TEXT,
                seen_at TEXT NOT NULL,
                PRIMARY KEY (platform, flow_id)
            );

            CREATE TABLE IF NOT EXISTS pending_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_platform TEXT NOT NULL,
                source_target TEXT NOT NULL,
                barcode TEXT NOT NULL,
                delta INTEGER NOT NULL,
                flow_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued',
                task_id INTEGER,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                task_id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                trigger TEXT NOT NULL DEFAULT 'manual',
                platform TEXT NOT NULL,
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
            );

            CREATE TABLE IF NOT EXISTS task_items (
                item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                platform TEXT NOT NULL,
                store_code TEXT NOT NULL DEFAULT '',
                warehouse_code TEXT,
                barcode TEXT NOT NULL,
                sku_id TEXT NOT NULL DEFAULT '',
                spu_id TEXT NOT NULL DEFAULT '',
                delta INTEGER NOT NULL DEFAULT 0,
                target_qty INTEGER,
                pre_qty INTEGER,
                status TEXT NOT NULL DEFAULT 'queued',
                reason TEXT NOT NULL DEFAULT '',
                dry_run INTEGER NOT NULL DEFAULT 0,
                unknown_receipt INTEGER NOT NULL DEFAULT 0,
                write_tag TEXT NOT NULL DEFAULT '',
                attempt_at TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS write_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                target_code TEXT NOT NULL,
                barcode TEXT NOT NULL,
                delta INTEGER NOT NULL,
                target_qty INTEGER,
                dry_run INTEGER NOT NULL DEFAULT 0,
                consumed INTEGER NOT NULL DEFAULT 0,
                task_id INTEGER,
                item_id INTEGER,
                write_tag TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS job_state (
                job_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_status TEXT NOT NULL DEFAULT 'never',
                last_run_at TEXT,
                last_message TEXT NOT NULL DEFAULT '',
                stats_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS attention_state (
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

            CREATE TABLE IF NOT EXISTS kv_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_events(status, event_id);
            CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id, status);
            CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode, platform);
            CREATE INDEX IF NOT EXISTS idx_ledger_match ON write_ledger(platform, target_code, barcode, dry_run, consumed, id);
        """
        for stmt in ddl.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)

    def _apply_v2(self, conn: sqlite3.Connection, now_iso: str) -> None:
        """Lossless Stage 1 -> Stage 2 upgrade: adds whitelist tracking & ensures optional columns."""
        self.ensure_column(conn, "task_items", "unknown_receipt", "INTEGER NOT NULL DEFAULT 0")
        self.ensure_column(conn, "task_items", "write_tag", "TEXT NOT NULL DEFAULT ''")
        self.ensure_column(conn, "task_items", "attempt_at", "TEXT")
        self.ensure_column(conn, "write_ledger", "item_id", "INTEGER")
        self.ensure_column(conn, "write_ledger", "write_tag", "TEXT NOT NULL DEFAULT ''")
        v2_ddl = """
            CREATE TABLE IF NOT EXISTS wl_pending_removals (
                barcode TEXT PRIMARY KEY,
                first_seen_date TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS wl_backup (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                barcodes_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """
        for stmt in v2_ddl.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)

    def _seed_defaults(self, conn: sqlite3.Connection, now_iso: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO runtime_config(id, broadcast_mode, dry_run, updated_at) VALUES (1, 'strict', 0, ?)",
            (now_iso,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO allowlist_meta(id, updated_at, operator) VALUES (1, NULL, NULL)"
        )
        for job_id in KNOWN_JOBS:
            conn.execute(
                """
                INSERT OR IGNORE INTO job_state(job_id, enabled, last_status, last_run_at, last_message, stats_json)
                VALUES (?, 1, 'never', NULL, '', '{}')
                """,
                (job_id,),
            )

    def get_config(self) -> dict[str, Any]:
        row = self.query_one("SELECT broadcast_mode, dry_run FROM runtime_config WHERE id = 1")
        if not row:
            return {"broadcast_mode": "strict", "dry_run": False}
        return {
            "broadcast_mode": str(row["broadcast_mode"]),
            "dry_run": bool(row["dry_run"]),
        }

    def update_config(
        self,
        *,
        broadcast_mode: str | None = None,
        dry_run: bool | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        ts = now_iso or ensure_utc_iso()
        with self.transaction() as conn:
            cur = conn.execute("SELECT broadcast_mode, dry_run FROM runtime_config WHERE id = 1").fetchone()
            new_mode = broadcast_mode if broadcast_mode is not None else cur["broadcast_mode"]
            new_dry = (1 if dry_run else 0) if dry_run is not None else cur["dry_run"]
            conn.execute(
                "UPDATE runtime_config SET broadcast_mode = ?, dry_run = ?, updated_at = ? WHERE id = 1",
                (new_mode, new_dry, ts),
            )
        return self.get_config()

    def get_allowlist(self) -> dict[str, Any]:
        rows = self.query_all("SELECT barcode FROM write_allowlist ORDER BY barcode ASC")
        meta = self.query_one("SELECT updated_at, operator FROM allowlist_meta WHERE id = 1") or {}
        barcodes = [str(r["barcode"]) for r in rows]
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": meta.get("updated_at"),
            "operator": meta.get("operator"),
        }

    def set_allowlist(self, barcodes: list[str], operator: str, now_iso: str) -> dict[str, Any]:
        cleaned = sorted({str(b).strip() for b in barcodes if str(b).strip()})
        with self.transaction() as conn:
            conn.execute("DELETE FROM write_allowlist")
            for bc in cleaned:
                conn.execute(
                    "INSERT INTO write_allowlist(barcode, updated_at, operator) VALUES (?, ?, ?)",
                    (bc, now_iso, operator),
                )
            conn.execute(
                "UPDATE allowlist_meta SET updated_at = ?, operator = ? WHERE id = 1",
                (now_iso, operator),
            )
        return self.get_allowlist()

    def get_allowlist_set(self) -> set[str]:
        rows = self.query_all("SELECT barcode FROM write_allowlist")
        return {str(r["barcode"]) for r in rows}

    def get_job_state(self, job_id: str) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM job_state WHERE job_id = ?", (job_id,))
        if not row:
            return None
        try:
            stats = json.loads(row["stats_json"] or "{}")
        except Exception:
            stats = {}
        return {
            "job_id": row["job_id"],
            "enabled": bool(row["enabled"]),
            "last_status": row["last_status"],
            "last_run_at": row["last_run_at"],
            "last_message": row["last_message"],
            "stats": stats,
        }

    def list_jobs(self) -> dict[str, dict[str, Any]]:
        rows = self.query_all("SELECT * FROM job_state ORDER BY job_id ASC")
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                stats = json.loads(row["stats_json"] or "{}")
            except Exception:
                stats = {}
            out[row["job_id"]] = {
                "job_id": row["job_id"],
                "enabled": bool(row["enabled"]),
                "last_status": row["last_status"],
                "last_run_at": row["last_run_at"],
                "last_message": row["last_message"],
                "stats": stats,
            }
        return out

    def set_job_enabled(self, job_id: str, enabled: bool) -> dict[str, Any] | None:
        with self.transaction() as conn:
            cur = conn.execute("UPDATE job_state SET enabled = ? WHERE job_id = ?", (1 if enabled else 0, job_id))
            if cur.rowcount == 0:
                return None
        return self.get_job_state(job_id)

    def record_job_run(
        self,
        job_id: str,
        status: str,
        message: str,
        stats: dict[str, Any],
        now_iso: str,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE job_state
                SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ?
                WHERE job_id = ?
                """,
                (status, now_iso, message, json.dumps(stats, ensure_ascii=False), job_id),
            )

    def get_meta(self, key: str) -> str | None:
        row = self.query_one("SELECT value FROM kv_meta WHERE key = ?", (key,))
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str, now_iso: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kv_meta(key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now_iso),
            )
