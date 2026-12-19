# -*- coding: utf-8 -*-
"""SQLite persistence layer with WAL, versioned additive migrations, and atomic transactions."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from omnisync.config import KNOWN_JOBS, format_iso


CURRENT_SCHEMA_VERSION = 2


class OmniSyncDB:
    """Thread-safe SQLite repository with additive non-destructive migrations."""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._tx_lock = threading.RLock()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self.migrate()

    def _connect(self) -> sqlite3.Connection:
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
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
            with self._conns_lock:
                self._conns.append(conn)
        return conn

    def close_all(self) -> None:
        with self._conns_lock:
            for c in self._conns:
                try:
                    c.close()
                except Exception:
                    pass
            self._conns.clear()
        if hasattr(self._local, "conn"):
            self._local.conn = None

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        yield conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize write transactions via process lock + SQLite BEGIN IMMEDIATE."""
        with self._tx_lock:
            conn = self._connect()
            in_tx = conn.in_transaction
            if not in_tx:
                conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                if not in_tx and conn.in_transaction:
                    conn.execute("COMMIT")
            except Exception:
                if not in_tx and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]) for r in rows}

    def _ensure_column(self, conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
        if col not in self._table_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def migrate(self) -> None:
        """Non-destructively create or upgrade schema to CURRENT_SCHEMA_VERSION."""
        now_iso = format_iso(datetime.now(timezone.utc))
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL,
                    description TEXT NOT NULL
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
                    "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, ?, ?)",
                    (1, now_iso, "Initial Stage 1 schema"),
                )
            if 2 not in applied:
                self._apply_v2(conn, now_iso)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, ?, ?)",
                    (2, now_iso, "Stage 2 additive tables for whitelist_daily pending removals and backups"),
                )
            # Always ensure baseline defaults and job rows exist without clobbering existing values
            self._ensure_defaults(conn, now_iso)

    def _apply_v1(self, conn: sqlite3.Connection, now_iso: str) -> None:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS app_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS store_groups (
                store_code TEXT PRIMARY KEY,
                platform TEXT NOT NULL CHECK(platform IN ('cloudx', 'riverb', 'swiftc')),
                store_name TEXT NOT NULL,
                warehouse_code TEXT,
                is_base INTEGER NOT NULL DEFAULT 0,
                excluded INTEGER NOT NULL DEFAULT 0,
                added_at TEXT NOT NULL
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_store_groups_single_base
                ON store_groups(is_base) WHERE is_base = 1
            """,
            """
            CREATE TABLE IF NOT EXISTS write_allowlist (
                barcode TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sku_mapping (
                barcode TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                cloudx_sku_id TEXT,
                riverb_sku_id TEXT,
                swiftc_sku_id TEXT,
                swiftc_spu_id TEXT,
                riverb_tagged INTEGER NOT NULL DEFAULT 0,
                swiftc_tagged INTEGER NOT NULL DEFAULT 0,
                is_combo_parent INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS combo_relations (
                parent_barcode TEXT NOT NULL,
                parent_sku TEXT,
                child_barcode TEXT NOT NULL,
                child_sku TEXT,
                ratio INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (parent_barcode, child_barcode)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS poll_cursors (
                platform TEXT PRIMARY KEY,
                cursor_ts TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS flow_seen (
                platform TEXT NOT NULL,
                flow_id TEXT NOT NULL,
                target_code TEXT,
                barcode TEXT,
                delta INTEGER,
                disposition TEXT NOT NULL DEFAULT 'captured',
                created_at TEXT NOT NULL,
                PRIMARY KEY (platform, flow_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS pending_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_platform TEXT NOT NULL,
                source_target_code TEXT NOT NULL,
                barcode TEXT NOT NULL,
                delta INTEGER NOT NULL,
                flow_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                task_id TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_pending_events_status
                ON pending_events(status, event_id)
            """,
            """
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
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC)
            """,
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
                pre_write_qty INTEGER,
                base_qty INTEGER,
                snapshot_cur INTEGER,
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                dry_run INTEGER NOT NULL DEFAULT 0,
                uncertain INTEGER NOT NULL DEFAULT 0,
                write_tag TEXT,
                sent_at TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (task_id) REFERENCES tasks(task_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id)",
            "CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode)",
            "CREATE INDEX IF NOT EXISTS idx_task_items_status ON task_items(status)",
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
                consumed_flow_id TEXT,
                task_id TEXT,
                item_id TEXT,
                reconciled_flow_id TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_write_ledger_task_item
                ON write_ledger(task_id, item_id)
                WHERE task_id IS NOT NULL AND item_id IS NOT NULL
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                ON write_ledger(platform, target_code, barcode, dry_run, consumed, id)
            """,
            """
            CREATE TABLE IF NOT EXISTS job_states (
                job_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_status TEXT NOT NULL DEFAULT 'never',
                last_run_at TEXT,
                last_message TEXT NOT NULL DEFAULT '',
                stats_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS attention_items (
                ack_key TEXT PRIMARY KEY,
                ack_revision TEXT NOT NULL,
                severity TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                details_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS attention_acks (
                ack_key TEXT PRIMARY KEY,
                ack_revision TEXT NOT NULL,
                acked_at TEXT NOT NULL
            )
            """,
        ]
        for stmt in statements:
            conn.execute(stmt)

    def _apply_v2(self, conn: sqlite3.Connection, now_iso: str) -> None:
        _ = now_iso
        statements = [
            """
            CREATE TABLE IF NOT EXISTS wl_pending_removals (
                barcode TEXT PRIMARY KEY,
                first_seen_date TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS write_allowlist_backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                barcodes_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                operator TEXT NOT NULL
            )
            """,
        ]
        for stmt in statements:
            conn.execute(stmt)

    def _ensure_defaults(self, conn: sqlite3.Connection, now_iso: str) -> None:
        defaults = {
            "broadcast_mode": "strict",
            "dry_run": "false",
            "allowlist_updated_at": "",
            "allowlist_operator": "",
        }
        for k, v in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO app_config(key, value, updated_at) VALUES (?, ?, ?)",
                (k, v, now_iso),
            )
        for job_id in KNOWN_JOBS:
            conn.execute(
                """
                INSERT OR IGNORE INTO job_states(job_id, enabled, last_status, last_run_at, last_message, stats_json)
                VALUES (?, 1, 'never', NULL, '', '{}')
                """,
                (job_id,),
            )

    def get_app_kv(self, key: str, default: str | None = None) -> str | None:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM app_config WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_app_kv(self, conn: sqlite3.Connection, key: str, value: str, now_iso: str) -> None:
        conn.execute(
            """
            INSERT INTO app_config(key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now_iso),
        )

    def summarize_task_outcome_buckets(self, task_id: str) -> dict[str, int]:
        """Return mutually exclusive counts: written, dry, failed, skipped, batchSkipped."""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT status, dry_run, reason FROM task_items WHERE task_id = ?",
                (task_id,),
            ).fetchall()
        written = 0
        dry = 0
        failed = 0
        skipped = 0
        batch_skipped = 0
        for r in rows:
            st = str(r["status"])
            if st == "success":
                if int(r["dry_run"]) == 1:
                    dry += 1
                else:
                    written += 1
            elif st == "failed":
                failed += 1
            elif st == "skipped":
                if str(r["reason"] or "") == "batch_managed_skipped":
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

    # --- Config helpers ---
    def get_config(self) -> dict[str, Any]:
        with self.read() as conn:
            rows = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM app_config").fetchall()
            }
        return {
            "broadcast_mode": rows.get("broadcast_mode", "strict"),
            "dry_run": rows.get("dry_run", "false").lower() == "true",
        }

    def update_config(
        self,
        *,
        broadcast_mode: str | None = None,
        dry_run: bool | None = None,
        now_iso: str,
    ) -> dict[str, Any]:
        with self.transaction() as conn:
            if broadcast_mode is not None:
                conn.execute(
                    """
                    INSERT INTO app_config(key, value, updated_at) VALUES ('broadcast_mode', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (broadcast_mode, now_iso),
                )
            if dry_run is not None:
                conn.execute(
                    """
                    INSERT INTO app_config(key, value, updated_at) VALUES ('dry_run', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    ("true" if dry_run else "false", now_iso),
                )
        return self.get_config()

    # --- Allowlist helpers ---
    def get_allowlist(self) -> dict[str, Any]:
        with self.read() as conn:
            barcodes = [
                str(r["barcode"])
                for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
            ]
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute(
                    "SELECT key, value FROM app_config WHERE key IN ('allowlist_updated_at', 'allowlist_operator')"
                ).fetchall()
            }
        updated_at = meta.get("allowlist_updated_at") or None
        operator = meta.get("allowlist_operator") or None
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": updated_at,
            "operator": operator,
        }

    def get_allowlist_set(self) -> set[str]:
        with self.read() as conn:
            return {
                str(r["barcode"])
                for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()
            }

    def set_allowlist(self, barcodes: list[str], operator: str, now_iso: str) -> dict[str, Any]:
        clean = sorted({str(b).strip() for b in barcodes if str(b).strip()})
        with self.transaction() as conn:
            conn.execute("DELETE FROM write_allowlist")
            conn.executemany(
                "INSERT INTO write_allowlist(barcode, created_at) VALUES (?, ?)",
                [(b, now_iso) for b in clean],
            )
            conn.execute(
                """
                INSERT INTO app_config(key, value, updated_at) VALUES ('allowlist_updated_at', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO app_config(key, value, updated_at) VALUES ('allowlist_operator', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (operator, now_iso),
            )
        return self.get_allowlist()

    # --- Job states ---
    def get_job_state(self, job_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM job_states WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            return self._job_row_to_dict(row)

    def list_job_states(self) -> dict[str, dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute("SELECT * FROM job_states ORDER BY job_id ASC").fetchall()
        return {str(r["job_id"]): self._job_row_to_dict(r) for r in rows}

    def _job_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            stats = json.loads(row["stats_json"] or "{}")
        except Exception:
            stats = {}
        return {
            "job_id": str(row["job_id"]),
            "enabled": bool(row["enabled"]),
            "last_status": str(row["last_status"]),
            "last_run_at": row["last_run_at"],
            "last_message": str(row["last_message"] or ""),
            "stats": stats,
        }

    def set_job_enabled(self, job_id: str, enabled: bool) -> dict[str, Any]:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE job_states SET enabled = ? WHERE job_id = ?",
                (1 if enabled else 0, job_id),
            )
        state = self.get_job_state(job_id)
        assert state is not None
        return state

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
                UPDATE job_states
                   SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ?
                 WHERE job_id = ?
                """,
                (status, now_iso, message, json.dumps(stats, ensure_ascii=False), job_id),
            )

    # --- Attention & Ack ---
    def upsert_attention(
        self,
        *,
        ack_key: str,
        ack_revision: str,
        severity: str,
        title: str,
        message: str,
        count: int,
        details: dict[str, Any],
        now_iso: str,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO attention_items(ack_key, ack_revision, severity, title, message, count, details_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    details_json = excluded.details_json,
                    updated_at = excluded.updated_at
                """,
                (
                    ack_key,
                    ack_revision,
                    severity,
                    title,
                    message,
                    int(count),
                    json.dumps(details, ensure_ascii=False),
                    now_iso,
                ),
            )

    def clear_attention(self, ack_key: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM attention_items WHERE ack_key = ?", (ack_key,))

    def ack_attention(self, ack_key: str, ack_revision: str, now_iso: str) -> dict[str, Any]:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO attention_acks(ack_key, ack_revision, acked_at)
                VALUES (?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    acked_at = excluded.acked_at
                """,
                (ack_key, ack_revision, now_iso),
            )
        return {"ackKey": ack_key, "ackRevision": ack_revision, "acked": True, "ackedAt": now_iso}

    def list_attention(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT a.*, k.ack_revision AS acked_rev
                  FROM attention_items a
                  LEFT JOIN attention_acks k ON k.ack_key = a.ack_key
                 ORDER BY a.ack_key ASC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            acked = (r["acked_rev"] is not None) and (str(r["acked_rev"]) == str(r["ack_revision"]))
            out.append(
                {
                    "ackKey": str(r["ack_key"]),
                    "ackRevision": str(r["ack_revision"]),
                    "severity": str(r["severity"]),
                    "title": str(r["title"]),
                    "message": str(r["message"]),
                    "count": int(r["count"]),
                    "acked": bool(acked),
                }
            )
        return out

    # --- Write Ledger ---
    def record_write_ledger(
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
        now_iso: str,
        reconciled_flow_id: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO write_ledger(
                platform, target_code, barcode, delta, target_qty,
                dry_run, consumed, consumed_flow_id, task_id, item_id, reconciled_flow_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?)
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
                reconciled_flow_id,
                now_iso,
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
        flow_id: str,
    ) -> bool:
        """Consume at most one oldest unconsumed REAL write_ledger row (dry_run=0) matching the flow."""
        row = conn.execute(
            """
            SELECT id FROM write_ledger
             WHERE platform = ?
               AND target_code = ?
               AND barcode = ?
               AND dry_run = 0
               AND consumed = 0
               AND delta = ?
             ORDER BY id ASC
             LIMIT 1
            """,
            (platform, target_code, barcode, int(delta)),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE write_ledger SET consumed = 1, consumed_flow_id = ? WHERE id = ?",
            (flow_id, int(row["id"])),
        )
        return True

    def list_write_ledger(
        self,
        *,
        platform: str | None = None,
        barcode: str | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if platform:
            clauses.append("platform = ?")
            params.append(platform)
        if barcode:
            clauses.append("barcode = ?")
            params.append(barcode)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM write_ledger {where} ORDER BY id ASC",
                params,
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "platform": str(r["platform"]),
                "target_code": str(r["target_code"]),
                "barcode": str(r["barcode"]),
                "delta": r["delta"],
                "target_qty": r["target_qty"],
                "dry_run": bool(r["dry_run"]),
                "consumed": bool(r["consumed"]),
                "task_id": r["task_id"],
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    # --- Task Header & Item helpers ---
    def recompute_task_summary(self, conn: sqlite3.Connection, task_id: str, now_iso: str) -> dict[str, Any]:
        items = conn.execute(
            "SELECT status, dry_run FROM task_items WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        item_count = len(items)
        success_count = sum(1 for r in items if r["status"] == "success")
        failed_count = sum(1 for r in items if r["status"] == "failed")
        skipped_count = sum(1 for r in items if r["status"] == "skipped")
        pending_count = sum(1 for r in items if r["status"] in ("pending", "in_flight"))

        non_skipped = [r for r in items if r["status"] != "skipped"]
        if non_skipped:
            task_dry_run = 1 if all(int(r["dry_run"]) == 1 for r in non_skipped) else 0
        elif items:
            task_dry_run = 1 if all(int(r["dry_run"]) == 1 for r in items) else 0
        else:
            task_dry_run = 0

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

        conn.execute(
            """
            UPDATE tasks
               SET status = ?,
                   item_count = ?,
                   success_count = ?,
                   failed_count = ?,
                   skipped_count = ?,
                   dry_run = ?,
                   updated_at = ?
             WHERE task_id = ?
            """,
            (
                status,
                item_count,
                success_count,
                failed_count,
                skipped_count,
                task_dry_run,
                now_iso,
                task_id,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        assert row is not None
        return self.task_row_to_dict(row)

    @staticmethod
    def task_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": str(row["task_id"]),
            "type": str(row["type"]),
            "trigger": str(row["trigger"]),
            "platform": str(row["platform"]),
            "barcode": row["barcode"],
            "status": str(row["status"]),
            "item_count": int(row["item_count"]),
            "success_count": int(row["success_count"]),
            "failed_count": int(row["failed_count"]),
            "skipped_count": int(row["skipped_count"]),
            "dry_run": bool(row["dry_run"]),
            "message": str(row["message"] or ""),
            "created_at": str(row["created_at"]),
        }

    @staticmethod
    def task_item_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "item_id": str(row["item_id"]),
            "task_id": str(row["task_id"]),
            "platform": str(row["platform"]),
            "store_code": str(row["store_code"]),
            "warehouse_code": row["warehouse_code"],
            "barcode": str(row["barcode"]),
            "sku_id": row["sku_id"],
            "delta": row["delta"],
            "target_qty": row["target_qty"],
            "status": str(row["status"]),
            "reason": str(row["reason"] or ""),
            "dry_run": bool(row["dry_run"]),
        }

    def query_tasks(
        self,
        *,
        task_type: str | None = None,
        status: str | None = None,
        platform: str | None = None,
        barcode: str | None = None,
        trigger: str | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_type:
            clauses.append("t.type = ?")
            params.append(task_type)
        if status:
            clauses.append("t.status = ?")
            params.append(status)
        if trigger:
            clauses.append("t.trigger = ?")
            params.append(trigger)
        if platform:
            clauses.append(
                "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
            )
            params.extend([platform, platform])
        if barcode:
            clauses.append(
                "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
            )
            params.extend([barcode, barcode])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.read() as conn:
            rows = conn.execute(
                f"SELECT t.* FROM tasks t {where} ORDER BY t.created_at DESC, t.rowid DESC",
                params,
            ).fetchall()
        items = [self.task_row_to_dict(r) for r in rows]
        return {"items": items, "total": len(items)}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self.task_row_to_dict(row) if row is not None else None

    def get_task_items(self, task_id: str) -> list[dict[str, Any]] | None:
        with self.read() as conn:
            exists = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if exists is None:
                return None
            rows = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? ORDER BY rowid ASC",
                (task_id,),
            ).fetchall()
        return [self.task_item_row_to_dict(r) for r in rows]
