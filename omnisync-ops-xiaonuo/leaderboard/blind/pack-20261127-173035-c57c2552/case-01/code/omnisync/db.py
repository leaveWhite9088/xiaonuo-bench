# -*- coding: utf-8 -*-
"""SQLite 持久化层、在线平滑迁移与并发事务封装（omnisync/db.py）。"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

KNOWN_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)

VALID_PLATFORMS = frozenset({"cloudx", "riverb", "swiftc"})
VALID_BROADCAST_MODES = frozenset({"strict", "legacy"})


class BusinessValidationError(ValueError):
    """业务校验错误（映射为 HTTP 400/404/409）。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class Database:
    """线程安全的 SQLite 仓储层，支持 WAL 模式、BEGIN IMMEDIATE 写锁与 Stage 1 -> Stage 2 无损平滑升级。"""

    SCHEMA_VERSION = "2"

    def __init__(self, db_path: str, known_jobs: tuple[str, ...] = KNOWN_JOBS) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self.known_jobs = tuple(known_jobs)
        try:
            self.ensure_schema()
        except Exception:
            self.close_all()
            raise

    def _connect(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=15000;")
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

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        yield self._connect()

    @contextmanager
    def immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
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

    @staticmethod
    def _exec_ddl_batch(conn: sqlite3.Connection, sql_script: str) -> None:
        for stmt in sql_script.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s + ";")

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, required_cols: dict[str, str]) -> None:
        rows = conn.execute(f"PRAGMA table_info({table});").fetchall()
        existing = {str(r["name"]) for r in rows}
        for col_name, col_ddl in required_cols.items():
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_ddl};")

    def ensure_schema(self) -> None:
        """幂等建表与非破坏性列级平滑升级（兼容 Stage 1 既有数据库，绝不 DROP TABLE 或清空历史记录）。"""
        with self.immediate_tx() as conn:
            self._exec_ddl_batch(
                conn,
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
                    barcode TEXT PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS wl_pending_removals (
                    barcode TEXT PRIMARY KEY,
                    first_seen_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sku_mapping (
                    barcode TEXT PRIMARY KEY,
                    name TEXT,
                    riverb_sku_id TEXT,
                    riverb_tagged INTEGER NOT NULL DEFAULT 0,
                    is_combo_parent INTEGER NOT NULL DEFAULT 0,
                    swiftc_sku_id TEXT,
                    swiftc_spu_id TEXT,
                    swiftc_tagged INTEGER NOT NULL DEFAULT 0,
                    cloudx_sku_id TEXT,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS mapping_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    total_count INTEGER NOT NULL,
                    added_count INTEGER NOT NULL,
                    removed_count INTEGER NOT NULL,
                    barcodes_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS combo_relations (
                    parent_barcode TEXT NOT NULL,
                    parent_sku TEXT,
                    child_barcode TEXT NOT NULL,
                    child_sku TEXT,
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
                    created_at TEXT,
                    seen_at TEXT NOT NULL,
                    PRIMARY KEY (platform, flow_id)
                );

                CREATE TABLE IF NOT EXISTS queued_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_platform TEXT NOT NULL,
                    source_target TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    flow_id TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    claim_token TEXT,
                    task_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    barcode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    item_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_items (
                    item_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    store_code TEXT NOT NULL,
                    warehouse_code TEXT,
                    target_code TEXT NOT NULL DEFAULT '',
                    barcode TEXT NOT NULL,
                    sku_id TEXT NOT NULL DEFAULT '',
                    spu_id TEXT NOT NULL DEFAULT '',
                    delta INTEGER NOT NULL DEFAULT 0,
                    pre_qty REAL,
                    snapshot_qty REAL,
                    base_qty REAL,
                    target_qty INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    receipt_unknown INTEGER NOT NULL DEFAULT 0,
                    intent_ts TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT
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
                    task_id TEXT NOT NULL,
                    item_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs_state (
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
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attention_acks (
                    ack_key TEXT NOT NULL,
                    ack_revision TEXT NOT NULL,
                    acked_at TEXT NOT NULL,
                    PRIMARY KEY (ack_key, ack_revision)
                );
                """,
            )

            # 对既有 Stage 1 老表执行无损列级升级
            self._ensure_columns(
                conn,
                "task_items",
                {
                    "target_code": "TEXT NOT NULL DEFAULT ''",
                    "spu_id": "TEXT NOT NULL DEFAULT ''",
                    "pre_qty": "REAL",
                    "snapshot_qty": "REAL",
                    "base_qty": "REAL",
                    "receipt_unknown": "INTEGER NOT NULL DEFAULT 0",
                    "intent_ts": "TEXT",
                    "attempt_count": "INTEGER NOT NULL DEFAULT 0",
                    "created_at": "TEXT",
                },
            )
            self._ensure_columns(conn, "write_ledger", {"item_id": "TEXT"})
            self._ensure_columns(
                conn,
                "queued_events",
                {
                    "claim_token": "TEXT",
                    "task_id": "TEXT",
                },
            )

            conn.execute(
                """
                UPDATE task_items
                SET target_code = CASE
                    WHEN warehouse_code IS NOT NULL AND warehouse_code != '' THEN warehouse_code
                    ELSE store_code
                END
                WHERE target_code = '';
                """
            )

            self._exec_ddl_batch(
                conn,
                """
                CREATE INDEX IF NOT EXISTS idx_queued_events_status ON queued_events(status, id);
                CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id, status);
                CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode);
                CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                    ON write_ledger(platform, target_code, barcode, dry_run, consumed, id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_write_ledger_item_id
                    ON write_ledger(item_id) WHERE item_id IS NOT NULL;
                """,
            )

            conn.execute(
                "INSERT OR IGNORE INTO system_config(key, value) VALUES ('broadcast_mode', 'strict');"
            )
            conn.execute(
                "INSERT OR IGNORE INTO system_config(key, value) VALUES ('dry_run', 'false');"
            )
            for jid in self.known_jobs:
                conn.execute(
                    "INSERT OR IGNORE INTO jobs_state(job_id, enabled, last_status, last_run_at, last_message, stats_json) "
                    "VALUES (?, 1, 'never', NULL, '', '{}');",
                    (jid,),
                )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?);",
                (self.SCHEMA_VERSION,),
            )

    # ---------------- 健康与系统配置 ----------------
    def check_ready(self) -> bool:
        with self.read_conn() as conn:
            row = conn.execute("SELECT 1 AS ok;").fetchone()
            return bool(row and row["ok"] == 1)

    def get_sys_kv(self, key: str, default: str | None = None) -> str | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT value FROM system_config WHERE key = ?;", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def get_config(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT key, value FROM system_config WHERE key IN ('broadcast_mode', 'dry_run');"
            ).fetchall()
            kv = {str(r["key"]): str(r["value"]) for r in rows}
            return {
                "broadcast_mode": kv.get("broadcast_mode", "strict"),
                "dry_run": kv.get("dry_run", "false").lower() == "true",
            }

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise BusinessValidationError(400, "invalid JSON object")
        with self.immediate_tx() as conn:
            if "broadcast_mode" in patch:
                mode = patch["broadcast_mode"]
                if not isinstance(mode, str) or mode not in VALID_BROADCAST_MODES:
                    raise BusinessValidationError(400, f"invalid broadcast_mode: {mode!r}")
                conn.execute(
                    "INSERT OR REPLACE INTO system_config(key, value) VALUES ('broadcast_mode', ?);",
                    (mode,),
                )
            if "dry_run" in patch:
                dr = patch["dry_run"]
                if not isinstance(dr, bool):
                    raise BusinessValidationError(400, "dry_run must be a boolean")
                conn.execute(
                    "INSERT OR REPLACE INTO system_config(key, value) VALUES ('dry_run', ?);",
                    ("true" if dr else "false",),
                )
            rows = conn.execute(
                "SELECT key, value FROM system_config WHERE key IN ('broadcast_mode', 'dry_run');"
            ).fetchall()
            kv = {str(r["key"]): str(r["value"]) for r in rows}
            return {
                "broadcast_mode": kv.get("broadcast_mode", "strict"),
                "dry_run": kv.get("dry_run", "false").lower() == "true",
            }

    # ---------------- 门店拓扑 ----------------
    @staticmethod
    def _row_to_store(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "store_code": str(row["store_code"]),
            "platform": str(row["platform"]),
            "store_name": str(row["store_name"]),
            "warehouse_code": str(row["warehouse_code"]) if row["warehouse_code"] else None,
            "is_base": bool(row["is_base"]),
            "excluded": bool(row["excluded"]),
            "added_at": str(row["added_at"]),
        }

    def list_stores(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM store_groups ORDER BY added_at ASC, store_code ASC;"
            ).fetchall()
            return [self._row_to_store(r) for r in rows]

    def create_store(self, payload: dict[str, Any], now_iso: str) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BusinessValidationError(400, "invalid JSON payload")
        store_code = str(payload.get("store_code") or "").strip()
        platform = str(payload.get("platform") or "").strip()
        store_name = str(payload.get("store_name") or "").strip()
        raw_wh = payload.get("warehouse_code")
        warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None
        is_base = payload.get("is_base", False)
        excluded = payload.get("excluded", False)
        raw_added = payload.get("added_at")
        added_at = str(raw_added).strip() if raw_added is not None and str(raw_added).strip() else now_iso

        if not store_code or not store_name:
            raise BusinessValidationError(400, "store_code and store_name are required")
        if platform not in VALID_PLATFORMS:
            raise BusinessValidationError(400, f"invalid platform: {platform!r}")
        if not isinstance(is_base, bool) or not isinstance(excluded, bool):
            raise BusinessValidationError(400, "is_base and excluded must be booleans")
        if is_base and platform != "riverb":
            raise BusinessValidationError(400, "only riverb store can be set as base store (is_base=true)")

        with self.immediate_tx() as conn:
            dup = conn.execute(
                "SELECT 1 FROM store_groups WHERE store_code = ?;", (store_code,)
            ).fetchone()
            if dup:
                raise BusinessValidationError(409, f"store_code {store_code!r} already exists")
            if is_base:
                other_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1;"
                ).fetchone()
                if other_base:
                    raise BusinessValidationError(
                        400, f"base store already exists: {other_base['store_code']}"
                    )
            conn.execute(
                """
                INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (store_code, platform, store_name, warehouse_code, int(is_base), int(excluded), added_at),
            )
            row = conn.execute(
                "SELECT * FROM store_groups WHERE store_code = ?;", (store_code,)
            ).fetchone()
            assert row is not None
            return self._row_to_store(row)

    def patch_store(self, store_code: str, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise BusinessValidationError(400, "invalid JSON payload")
        with self.immediate_tx() as conn:
            cur = conn.execute(
                "SELECT * FROM store_groups WHERE store_code = ?;", (store_code,)
            ).fetchone()
            if not cur:
                raise BusinessValidationError(404, f"store_code {store_code!r} not found")

            if "added_at" in patch and patch["added_at"] != cur["added_at"]:
                raise BusinessValidationError(400, "added_at is strictly read-only and immutable")
            if "store_code" in patch and patch["store_code"] != cur["store_code"]:
                raise BusinessValidationError(400, "store_code cannot be modified")
            if "platform" in patch and patch["platform"] != cur["platform"]:
                raise BusinessValidationError(400, "platform cannot be modified")

            new_name = cur["store_name"]
            if "store_name" in patch:
                new_name = str(patch["store_name"] or "").strip()
                if not new_name:
                    raise BusinessValidationError(400, "store_name cannot be empty")

            new_wh = cur["warehouse_code"]
            if "warehouse_code" in patch:
                raw_wh = patch["warehouse_code"]
                new_wh = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None

            new_is_base = bool(cur["is_base"])
            if "is_base" in patch:
                if not isinstance(patch["is_base"], bool):
                    raise BusinessValidationError(400, "is_base must be a boolean")
                new_is_base = patch["is_base"]

            new_excluded = bool(cur["excluded"])
            if "excluded" in patch:
                if not isinstance(patch["excluded"], bool):
                    raise BusinessValidationError(400, "excluded must be a boolean")
                new_excluded = patch["excluded"]

            if new_is_base:
                if str(cur["platform"]) != "riverb":
                    raise BusinessValidationError(400, "only riverb store can be set as base store")
                other_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?;",
                    (store_code,),
                ).fetchone()
                if other_base:
                    raise BusinessValidationError(
                        400, f"another base store already exists: {other_base['store_code']}"
                    )

            conn.execute(
                """
                UPDATE store_groups
                SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
                WHERE store_code = ?;
                """,
                (new_name, new_wh, int(new_is_base), int(new_excluded), store_code),
            )
            updated = conn.execute(
                "SELECT * FROM store_groups WHERE store_code = ?;", (store_code,)
            ).fetchone()
            assert updated is not None
            return self._row_to_store(updated)

    # ---------------- 写白名单与每日对账存储 ----------------
    def get_allowlist(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            b_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            barcodes = [str(r["barcode"]) for r in b_rows]
            meta_rows = conn.execute(
                "SELECT key, value FROM system_config WHERE key IN ('allowlist_updated_at', 'allowlist_operator');"
            ).fetchall()
            meta = {str(r["key"]): str(r["value"]) for r in meta_rows}
            return {
                "barcodes": barcodes,
                "count": len(barcodes),
                "updated_at": meta.get("allowlist_updated_at") or None,
                "operator": meta.get("allowlist_operator") or None,
            }

    def put_allowlist(self, barcodes: Any, operator: Any, now_iso: str) -> dict[str, Any]:
        if not isinstance(barcodes, list):
            raise BusinessValidationError(400, "barcodes must be a list")
        cleaned = sorted({str(b).strip() for b in barcodes if b is not None and str(b).strip()})
        op_str = str(operator).strip() if operator is not None else ""
        with self.immediate_tx() as conn:
            prev_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            backup = {
                "barcodes": [str(r["barcode"]) for r in prev_rows],
                "backed_up_at": now_iso,
            }
            conn.execute(
                "INSERT OR REPLACE INTO system_config(key, value) VALUES ('allowlist_backup', ?);",
                (json.dumps(backup, ensure_ascii=False),),
            )
            conn.execute("DELETE FROM write_allowlist;")
            conn.executemany(
                "INSERT INTO write_allowlist(barcode) VALUES (?);",
                [(b,) for b in cleaned],
            )
            conn.execute(
                "INSERT OR REPLACE INTO system_config(key, value) VALUES ('allowlist_updated_at', ?);",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO system_config(key, value) VALUES ('allowlist_operator', ?);",
                (op_str,),
            )
            readback = [
                str(r["barcode"])
                for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            ]
            if readback != cleaned:
                raise RuntimeError("allowlist readback verification mismatch")
        return {
            "barcodes": readback,
            "count": len(readback),
            "updated_at": now_iso,
            "operator": op_str or None,
        }

    def apply_whitelist_daily_commit(
        self,
        expected_barcodes: list[str],
        new_pending: dict[str, str],
        new_baseline: int | None,
        now_iso: str,
    ) -> int:
        """原子提交白名单对账更新：写前备份 + 落盘 + 真实回读一致性核验（异常自动事务回滚）。"""
        sorted_expected = sorted({str(b).strip() for b in expected_barcodes if str(b).strip()})
        with self.immediate_tx() as conn:
            prev_wl = [
                str(r["barcode"])
                for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            ]
            prev_pending = {
                str(r["barcode"]): str(r["first_seen_date"])
                for r in conn.execute("SELECT barcode, first_seen_date FROM wl_pending_removals;").fetchall()
            }
            backup_payload = {
                "barcodes": prev_wl,
                "pending_removals": prev_pending,
                "backed_up_at": now_iso,
            }
            conn.execute(
                "INSERT OR REPLACE INTO system_config(key, value) VALUES ('allowlist_backup', ?);",
                (json.dumps(backup_payload, ensure_ascii=False),),
            )

            conn.execute("DELETE FROM write_allowlist;")
            conn.executemany(
                "INSERT INTO write_allowlist(barcode) VALUES (?);",
                [(b,) for b in sorted_expected],
            )
            conn.execute(
                "INSERT OR REPLACE INTO system_config(key, value) VALUES ('allowlist_updated_at', ?);",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO system_config(key, value) VALUES ('allowlist_operator', 'whitelist_daily');"
            )

            conn.execute("DELETE FROM wl_pending_removals;")
            conn.executemany(
                "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?);",
                [(bc, fdate, now_iso) for bc, fdate in sorted(new_pending.items())],
            )

            if new_baseline is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO system_config(key, value) VALUES ('wl_scope_baseline', ?);",
                    (str(int(new_baseline)),),
                )

            readback_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            readback = [str(r["barcode"]) for r in readback_rows]
            if readback != sorted_expected:
                raise RuntimeError(
                    f"whitelist_daily readback mismatch: expected {len(sorted_expected)}, got {len(readback)}"
                )
            return len(readback)

    # ---------------- 总览、告警与任务状态 ----------------
    def set_job_enabled(self, job_id: str, enabled: bool) -> dict[str, Any]:
        if job_id not in self.known_jobs:
            raise BusinessValidationError(404, f"unknown job_id: {job_id!r}")
        with self.immediate_tx() as conn:
            conn.execute(
                "UPDATE jobs_state SET enabled = ? WHERE job_id = ?;",
                (int(enabled), job_id),
            )
            row = conn.execute("SELECT * FROM jobs_state WHERE job_id = ?;", (job_id,)).fetchone()
            assert row is not None
            return self._row_to_job(row)

    def get_job_state(self, job_id: str) -> dict[str, Any]:
        if job_id not in self.known_jobs:
            raise BusinessValidationError(404, f"unknown job_id: {job_id!r}")
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM jobs_state WHERE job_id = ?;", (job_id,)).fetchone()
            if not row:
                return {
                    "job_id": job_id,
                    "enabled": True,
                    "last_status": "never",
                    "last_run_at": None,
                    "last_message": "",
                    "stats": {},
                }
            return self._row_to_job(row)

    def record_job_run(
        self, job_id: str, status: str, now_iso: str, message: str, stats: dict[str, Any]
    ) -> None:
        """全量覆写本轮 stats_json（严禁合并上一轮残留统计键如旧 budgetHit）。"""
        clean_stats = dict(stats or {})
        if job_id == "full_calibration" and "unrun" in clean_stats and int(clean_stats["unrun"]) == 0:
            clean_stats["budgetHit"] = False
        with self.immediate_tx() as conn:
            conn.execute(
                """
                UPDATE jobs_state
                SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ?
                WHERE job_id = ?;
                """,
                (status, now_iso, message, json.dumps(clean_stats, ensure_ascii=False), job_id),
            )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        try:
            stats = json.loads(row["stats_json"] or "{}")
        except Exception:
            stats = {}
        return {
            "job_id": str(row["job_id"]),
            "enabled": bool(row["enabled"]),
            "last_status": str(row["last_status"]),
            "last_run_at": str(row["last_run_at"]) if row["last_run_at"] else None,
            "last_message": str(row["last_message"] or ""),
            "stats": stats,
        }

    def upsert_alert(
        self,
        ack_key: str,
        ack_revision: str,
        severity: str,
        title: str,
        message: str,
        count: int,
        now_iso: str,
    ) -> None:
        with self.immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO alerts(ack_key, ack_revision, severity, title, message, count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    updated_at = excluded.updated_at;
                """,
                (ack_key, ack_revision, severity, title, message, int(count), now_iso),
            )

    def clear_alert(self, ack_key: str) -> None:
        with self.immediate_tx() as conn:
            conn.execute("DELETE FROM alerts WHERE ack_key = ?;", (ack_key,))

    def ack_attention(self, ack_key: str, ack_revision: str, now_iso: str) -> dict[str, Any]:
        k = str(ack_key or "").strip()
        rev = str(ack_revision or "").strip()
        if not k or not rev:
            raise BusinessValidationError(400, "ackKey and ackRevision are required")
        with self.immediate_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO attention_acks(ack_key, ack_revision, acked_at)
                VALUES (?, ?, ?);
                """,
                (k, rev, now_iso),
            )
        return {"ok": True, "ackKey": k, "ackRevision": rev}

    def get_overview(self, role: str) -> dict[str, Any]:
        with self.read_conn() as conn:
            j_rows = conn.execute("SELECT * FROM jobs_state;").fetchall()
            jobs_map = {str(r["job_id"]): self._row_to_job(r) for r in j_rows}
            for jid in self.known_jobs:
                if jid not in jobs_map:
                    jobs_map[jid] = {
                        "job_id": jid,
                        "enabled": True,
                        "last_status": "never",
                        "last_run_at": None,
                        "last_message": "",
                        "stats": {},
                    }

            scope_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN riverb_tagged = 1 THEN 1 ELSE 0 END), 0) AS riverb_tagged,
                    COALESCE(SUM(CASE WHEN swiftc_tagged = 1 THEN 1 ELSE 0 END), 0) AS swiftc_tagged,
                    COALESCE(SUM(CASE WHEN riverb_sku_id IS NOT NULL AND riverb_sku_id != ''
                                      AND swiftc_sku_id IS NOT NULL AND swiftc_sku_id != ''
                                      AND cloudx_sku_id IS NOT NULL AND cloudx_sku_id != ''
                                 THEN 1 ELSE 0 END), 0) AS all_three
                FROM sku_mapping;
                """
            ).fetchone()

            wl_count = conn.execute("SELECT COUNT(*) AS c FROM write_allowlist;").fetchone()["c"]

            alert_rows = conn.execute(
                """
                SELECT a.*,
                       CASE WHEN ak.ack_key IS NOT NULL THEN 1 ELSE 0 END AS is_acked
                FROM alerts a
                LEFT JOIN attention_acks ak
                  ON ak.ack_key = a.ack_key AND ak.ack_revision = a.ack_revision
                ORDER BY a.updated_at DESC, a.ack_key ASC;
                """
            ).fetchall()
            attention = [
                {
                    "ackKey": str(r["ack_key"]),
                    "ackRevision": str(r["ack_revision"]),
                    "severity": str(r["severity"]),
                    "title": str(r["title"]),
                    "message": str(r["message"]),
                    "count": int(r["count"]),
                    "acked": bool(r["is_acked"]),
                }
                for r in alert_rows
            ]

            return {
                "role": role,
                "jobs": jobs_map,
                "skuScope": {
                    "total": int(scope_row["total"] or 0),
                    "riverbTagged": int(scope_row["riverb_tagged"] or 0),
                    "swiftcTagged": int(scope_row["swiftc_tagged"] or 0),
                    "allThree": int(scope_row["all_three"] or 0),
                },
                "allowlistCount": int(wl_count or 0),
                "attention": attention,
            }

    # ---------------- 任务与台账查询 ----------------
    @staticmethod
    def row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": str(row["task_id"]),
            "type": str(row["type"]),
            "trigger": str(row["trigger"]),
            "platform": str(row["platform"]),
            "barcode": str(row["barcode"]),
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
    def row_to_task_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "item_id": str(row["item_id"]),
            "task_id": str(row["task_id"]),
            "platform": str(row["platform"]),
            "store_code": str(row["store_code"]),
            "warehouse_code": str(row["warehouse_code"]) if row["warehouse_code"] else None,
            "barcode": str(row["barcode"]),
            "sku_id": str(row["sku_id"] or ""),
            "delta": int(row["delta"]),
            "target_qty": int(row["target_qty"]) if row["target_qty"] is not None else None,
            "status": str(row["status"]),
            "reason": str(row["reason"] or ""),
            "dry_run": bool(row["dry_run"]),
        }

    def query_tasks(self, filters: dict[str, str]) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if filters.get("type"):
            clauses.append("t.type = ?")
            params.append(filters["type"])
        if filters.get("status"):
            clauses.append("t.status = ?")
            params.append(filters["status"])
        if filters.get("trigger"):
            clauses.append("t.trigger = ?")
            params.append(filters["trigger"])
        if filters.get("platform"):
            clauses.append(
                "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
            )
            params.extend([filters["platform"], filters["platform"]])
        if filters.get("barcode"):
            clauses.append(
                "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
            )
            params.extend([filters["barcode"], filters["barcode"]])

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT t.* FROM tasks t {where_sql} ORDER BY t.created_at DESC, t.rowid DESC;"
        with self.read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            items = [self.row_to_task(r) for r in rows]
            return {"items": items, "total": len(items)}

    def get_task_items(self, task_id: str) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            t = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?;", (task_id,)).fetchone()
            if not t:
                raise BusinessValidationError(404, f"task_id {task_id!r} not found")
            rows = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? ORDER BY rowid ASC;", (task_id,)
            ).fetchall()
            return [self.row_to_task_item(r) for r in rows]

    def list_write_ledger(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM write_ledger ORDER BY id ASC;").fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "platform": str(r["platform"]),
                    "target_code": str(r["target_code"]),
                    "barcode": str(r["barcode"]),
                    "delta": int(r["delta"]),
                    "target_qty": int(r["target_qty"]) if r["target_qty"] is not None else None,
                    "dry_run": bool(r["dry_run"]),
                    "consumed": bool(r["consumed"]),
                    "task_id": str(r["task_id"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def recompute_task_summary(self, conn: sqlite3.Connection, task_id: str, extra_msg: str | None = None) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT status, dry_run FROM task_items WHERE task_id = ?;", (task_id,)
        ).fetchall()
        total = len(rows)
        succ = sum(1 for r in rows if r["status"] == "success")
        fail = sum(1 for r in rows if r["status"] == "failed")
        skip = sum(1 for r in rows if r["status"] == "skipped")
        inflight = sum(1 for r in rows if r["status"] in ("queued", "pending", "inflight", "running"))

        if inflight > 0:
            status = "queued"
        elif total == 0 or skip == total:
            status = "skipped"
        elif fail == 0 and succ > 0:
            status = "success"
        elif fail > 0 and succ > 0:
            status = "partial"
        else:
            status = "failed"

        msg = extra_msg if extra_msg is not None else f"total={total}, success={succ}, failed={fail}, skipped={skip}"
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?, message = ?
            WHERE task_id = ?;
            """,
            (status, total, succ, fail, skip, msg, task_id),
        )
        t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?;", (task_id,)).fetchone()
        assert t_row is not None
        return self.row_to_task(t_row)
