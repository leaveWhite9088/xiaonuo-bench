# -*- coding: utf-8 -*-
"""SQLite 持久化、Schema 版本平滑迁移与并发事务层（omnisync/db.py）。"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterable, Iterator

from .utils import format_iso_utc, resolve_now

SCHEMA_VERSION = 2

STAGE1_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
)

STAGE2_JOBS = STAGE1_JOBS + (
    "whitelist_daily",
)


class Database:
    """SQLite 数据库封装：支持 WAL、进程级可重入写锁、幂等表迁移与状态访问。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self.init_and_migrate()

    def _new_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def get_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._new_conn()
            self._local.conn = conn
        return conn

    def close_all(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def release_conn_if_idle(self) -> None:
        """在 Windows 下避免长持 SQLite 连接锁住临时目录文件句柄（仅在无活跃事务时释放当前线程连接）。"""
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None and not conn.in_transaction:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    @contextlib.contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """串行化写事务（BEGIN IMMEDIATE），杜绝多线程 SQLITE_BUSY 与并发写竞态。"""
        with self._lock:
            conn = self.get_conn()
            if conn.in_transaction:
                yield conn
                return
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    @contextlib.contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        yield self.get_conn()

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
        rows = conn.execute(f"PRAGMA table_info({table});").fetchall()
        existing = {r["name"] for r in rows}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def};")

    def init_and_migrate(self, supported_jobs: tuple[str, ...] = STAGE2_JOBS) -> None:
        """创建基础表并执行无损增量迁移，绝不 DROP TABLE 或清空业务数据。"""
        with self.write_tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS config (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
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
                    updated_at TEXT NOT NULL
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
                    cursor_key TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    cursor_ts TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS flow_seen (
                    platform TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    barcode TEXT,
                    target_code TEXT,
                    created_at TEXT,
                    captured_at TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    PRIMARY KEY (platform, flow_id)
                );

                CREATE TABLE IF NOT EXISTS pending_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_platform TEXT NOT NULL,
                    source_target TEXT NOT NULL,
                    source_store_code TEXT,
                    source_flow_id TEXT,
                    barcode TEXT NOT NULL,
                    delta INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    task_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pending_events_status ON pending_events(status, task_id);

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
                    message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT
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
                    target_qty INTEGER,
                    base_qty INTEGER,
                    snapshot_qty INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    write_state TEXT NOT NULL DEFAULT 'pending',
                    intent_token TEXT,
                    ledger_recorded INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
                );
                CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id);
                CREATE INDEX IF NOT EXISTS idx_task_items_barcode ON task_items(barcode);
                CREATE INDEX IF NOT EXISTS idx_task_items_state ON task_items(write_state);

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
                    intent_token TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_write_ledger_match
                    ON write_ledger(platform, target_code, barcode, dry_run, consumed);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_write_ledger_item_unique
                    ON write_ledger(item_id) WHERE item_id IS NOT NULL;

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_status TEXT NOT NULL DEFAULT 'never',
                    last_run_at TEXT,
                    last_message TEXT NOT NULL DEFAULT '',
                    stats_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS attention_alerts (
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
                    ack_key TEXT PRIMARY KEY,
                    acked_revision TEXT NOT NULL,
                    acked_at TEXT NOT NULL
                );
                """
            )

            # 预留向前兼容列检查（平滑兼容 Stage 1 老库，无损增量补列）
            self._ensure_column(conn, "task_items", "target_code", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "task_items", "spu_id", "TEXT")
            self._ensure_column(conn, "task_items", "pre_qty", "REAL")
            self._ensure_column(conn, "task_items", "base_qty", "REAL")
            self._ensure_column(conn, "task_items", "snapshot_qty", "REAL")
            self._ensure_column(conn, "task_items", "write_state", "TEXT NOT NULL DEFAULT 'pending'")
            self._ensure_column(conn, "task_items", "intent_token", "TEXT")
            self._ensure_column(conn, "task_items", "ledger_recorded", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "task_items", "created_at", "TEXT")
            self._ensure_column(conn, "task_items", "updated_at", "TEXT")
            self._ensure_column(conn, "write_ledger", "item_id", "INTEGER")
            self._ensure_column(conn, "write_ledger", "intent_token", "TEXT")
            self._ensure_column(conn, "tasks", "updated_at", "TEXT")

            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS wl_pending_removals (
                    barcode TEXT PRIMARY KEY,
                    first_seen_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            # 默认配置初始化
            conn.execute("INSERT OR IGNORE INTO config(k, v) VALUES ('broadcast_mode', 'strict');")
            conn.execute("INSERT OR IGNORE INTO config(k, v) VALUES ('dry_run', 'false');")
            conn.execute(
                "INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('schema_version', ?);",
                (str(SCHEMA_VERSION),),
            )

            for jid in supported_jobs:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO jobs(job_id, enabled, last_status, last_run_at, last_message, stats_json)
                    VALUES (?, 1, 'never', NULL, '', '{}');
                    """,
                    (jid,),
                )

    def ensure_jobs_registered(self, job_ids: Iterable[str]) -> None:
        with self.write_tx() as conn:
            for jid in job_ids:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO jobs(job_id, enabled, last_status, last_run_at, last_message, stats_json)
                    VALUES (?, 1, 'never', NULL, '', '{}');
                    """,
                    (jid,),
                )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT v FROM meta_kv WHERE k = ?;", (key,)).fetchone()
            return str(row["v"]) if row else default

    def set_meta(self, key: str, val: str) -> None:
        with self.write_tx() as conn:
            conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES (?, ?);", (key, str(val)))

    def get_config(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT k, v FROM config;").fetchall()
            kv = {r["k"]: r["v"] for r in rows}
        bmode = kv.get("broadcast_mode", "strict")
        dry_run = str(kv.get("dry_run", "false")).lower() == "true"
        return {"broadcast_mode": bmode, "dry_run": dry_run}

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self.write_tx() as conn:
            if "broadcast_mode" in updates:
                bm = str(updates["broadcast_mode"])
                if bm not in ("strict", "legacy"):
                    raise ValueError("broadcast_mode 必须为 'strict' 或 'legacy'")
                conn.execute("INSERT OR REPLACE INTO config(k, v) VALUES ('broadcast_mode', ?);", (bm,))
            if "dry_run" in updates:
                dr = updates["dry_run"]
                if not isinstance(dr, bool):
                    raise ValueError("dry_run 必须为布尔值")
                conn.execute(
                    "INSERT OR REPLACE INTO config(k, v) VALUES ('dry_run', ?);",
                    ("true" if dr else "false",),
                )
        return self.get_config()

    # --- Store groups ---
    def list_stores(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at
                FROM store_groups
                ORDER BY added_at ASC, store_code ASC;
                """
            ).fetchall()
        return [
            {
                "store_code": r["store_code"],
                "platform": r["platform"],
                "store_name": r["store_name"],
                "warehouse_code": r["warehouse_code"],
                "is_base": bool(r["is_base"]),
                "excluded": bool(r["excluded"]),
                "added_at": r["added_at"],
            }
            for r in rows
        ]

    def create_store(self, payload: dict[str, Any], now_iso: str) -> dict[str, Any]:
        store_code = str(payload.get("store_code") or "").strip()
        platform = str(payload.get("platform") or "").strip()
        store_name = str(payload.get("store_name") or "").strip()
        wh_raw = payload.get("warehouse_code")
        warehouse_code = str(wh_raw).strip() if wh_raw is not None and str(wh_raw).strip() != "" else None
        is_base = bool(payload.get("is_base", False))
        excluded = bool(payload.get("excluded", False))
        added_at = str(payload.get("added_at") or "").strip() or now_iso

        if not store_code or not store_name:
            raise ValueError("store_code 与 store_name 不能为空")
        if platform not in ("cloudx", "riverb", "swiftc"):
            raise ValueError("platform 必须为 cloudx / riverb / swiftc")
        if is_base and platform != "riverb":
            raise ValueError("只有百川（riverb）平台门店允许设为基准店")
        if is_base and excluded:
            raise ValueError("被排除（excluded=true）的门店不可设为基准店")

        with self.write_tx() as conn:
            dup = conn.execute("SELECT 1 FROM store_groups WHERE store_code = ?;", (store_code,)).fetchone()
            if dup:
                raise KeyError(f"门店编码 {store_code} 已存在")
            if is_base:
                cur_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?;",
                    (store_code,),
                ).fetchone()
                if cur_base:
                    raise ValueError(f"已存在基准店 {cur_base['store_code']}，请先取消原基准店")
            conn.execute(
                """
                INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (store_code, platform, store_name, warehouse_code, int(is_base), int(excluded), added_at),
            )
        return {
            "store_code": store_code,
            "platform": platform,
            "store_name": store_name,
            "warehouse_code": warehouse_code,
            "is_base": is_base,
            "excluded": excluded,
            "added_at": added_at,
        }

    def patch_store(self, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.write_tx() as conn:
            row = conn.execute(
                """
                SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at
                FROM store_groups WHERE store_code = ?;
                """,
                (store_code,),
            ).fetchone()
            if not row:
                raise LookupError(f"未找到门店 {store_code}")

            if "added_at" in payload and str(payload["added_at"]) != str(row["added_at"]):
                raise ValueError("added_at 为计费只读字段，严禁修改")
            if "platform" in payload and str(payload["platform"]) != str(row["platform"]):
                raise ValueError("platform 不可修改")

            store_name = str(payload["store_name"]).strip() if "store_name" in payload else row["store_name"]
            if not store_name:
                raise ValueError("store_name 不能为空")

            if "warehouse_code" in payload:
                wh_raw = payload["warehouse_code"]
                warehouse_code = str(wh_raw).strip() if wh_raw is not None and str(wh_raw).strip() != "" else None
            else:
                warehouse_code = row["warehouse_code"]

            is_base = bool(payload["is_base"]) if "is_base" in payload else bool(row["is_base"])
            excluded = bool(payload["excluded"]) if "excluded" in payload else bool(row["excluded"])

            if is_base and row["platform"] != "riverb":
                raise ValueError("只有百川（riverb）平台门店允许设为基准店")
            if is_base and excluded:
                raise ValueError("被排除（excluded=true）的门店不可设为基准店")

            if is_base:
                cur_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?;",
                    (store_code,),
                ).fetchone()
                if cur_base:
                    raise ValueError(f"已存在基准店 {cur_base['store_code']}，请先取消原基准店")

            conn.execute(
                """
                UPDATE store_groups
                SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
                WHERE store_code = ?;
                """,
                (store_name, warehouse_code, int(is_base), int(excluded), store_code),
            )
            return {
                "store_code": row["store_code"],
                "platform": row["platform"],
                "store_name": store_name,
                "warehouse_code": warehouse_code,
                "is_base": is_base,
                "excluded": excluded,
                "added_at": row["added_at"],
            }

    # --- Write allowlist ---
    def get_allowlist(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            updated_at = self._get_meta_conn(conn, "allowlist_updated_at", None)
            operator = self._get_meta_conn(conn, "allowlist_operator", None)
        barcodes = [r["barcode"] for r in rows]
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": updated_at,
            "operator": operator,
        }

    def put_allowlist(self, barcodes_in: list[Any], operator: str | None, now_iso: str) -> dict[str, Any]:
        if not isinstance(barcodes_in, list):
            raise ValueError("barcodes 必须为数组")
        cleaned = sorted({str(b).strip() for b in barcodes_in if str(b).strip()})
        op = str(operator or "").strip() or "system"
        with self.write_tx() as conn:
            conn.execute("DELETE FROM write_allowlist;")
            conn.executemany("INSERT INTO write_allowlist(barcode) VALUES (?);", [(b,) for b in cleaned])
            conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('allowlist_updated_at', ?);", (now_iso,))
            conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('allowlist_operator', ?);", (op,))
        return {
            "barcodes": cleaned,
            "count": len(cleaned),
            "updated_at": now_iso,
            "operator": op,
        }

    def _get_meta_conn(self, conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
        row = conn.execute("SELECT v FROM meta_kv WHERE k = ?;", (key,)).fetchone()
        return str(row["v"]) if row else default

    # --- Jobs & Overview ---
    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT job_id, enabled, last_status, last_run_at, last_message, stats_json FROM jobs WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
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

    def set_job_enabled(self, job_id: str, enabled: bool) -> dict[str, Any]:
        with self.write_tx() as conn:
            row = conn.execute("SELECT 1 FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
            if not row:
                raise LookupError(f"未知 job_id: {job_id}")
            conn.execute("UPDATE jobs SET enabled = ? WHERE job_id = ?;", (int(enabled), job_id))
        return self.get_job(job_id) or {}

    def record_job_run(
        self,
        job_id: str,
        status: str,
        now_iso: str,
        message: str,
        stats: dict[str, Any],
    ) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET last_status = ?, last_run_at = ?, last_message = ?, stats_json = ?
                WHERE job_id = ?;
                """,
                (status, now_iso, message, json.dumps(stats, ensure_ascii=False), job_id),
            )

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
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO attention_alerts(ack_key, ack_revision, severity, title, message, count, active, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    active = 1,
                    updated_at = excluded.updated_at;
                """,
                (ack_key, ack_revision, severity, title, message, int(count), now_iso),
            )

    def clear_alert(self, ack_key: str, now_iso: str) -> None:
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE attention_alerts SET active = 0, count = 0, updated_at = ? WHERE ack_key = ?;",
                (now_iso, ack_key),
            )

    def ack_alert(self, ack_key: str, ack_revision: str, now_iso: str) -> None:
        if not ack_key or not ack_revision:
            raise ValueError("ackKey 与 ackRevision 不能为空")
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO attention_acks(ack_key, acked_revision, acked_at)
                VALUES (?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    acked_revision = excluded.acked_revision,
                    acked_at = excluded.acked_at;
                """,
                (ack_key, ack_revision, now_iso),
            )

    def get_overview(self, role: str) -> dict[str, Any]:
        with self.read_conn() as conn:
            job_rows = conn.execute(
                "SELECT job_id, enabled, last_status, last_run_at, last_message, stats_json FROM jobs ORDER BY job_id;"
            ).fetchall()
            jobs_dict: dict[str, Any] = {}
            for r in job_rows:
                try:
                    st = json.loads(r["stats_json"] or "{}")
                except Exception:
                    st = {}
                jobs_dict[r["job_id"]] = {
                    "job_id": r["job_id"],
                    "enabled": bool(r["enabled"]),
                    "last_status": r["last_status"],
                    "last_run_at": r["last_run_at"],
                    "last_message": r["last_message"],
                    "stats": st,
                }

            # skuScope 统计有效同步范围（排除纯组合装父商品，或者统计映射表）
            # 注意：同步范围 = 百川标签商品 ∪ 捷通标签商品（非组合父商品的常规同步商品 + 映射范围）
            scope_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN riverb_tagged = 1 THEN 1 ELSE 0 END) AS riverb_tagged,
                    SUM(CASE WHEN swiftc_tagged = 1 THEN 1 ELSE 0 END) AS swiftc_tagged,
                    SUM(CASE WHEN riverb_sku_id IS NOT NULL AND swiftc_sku_id IS NOT NULL AND cloudx_sku_id IS NOT NULL THEN 1 ELSE 0 END) AS all_three
                FROM sku_mapping
                WHERE is_combo_parent = 0;
                """
            ).fetchone()

            wl_cnt = conn.execute("SELECT COUNT(*) AS c FROM write_allowlist;").fetchone()["c"]

            alert_rows = conn.execute(
                """
                SELECT a.ack_key, a.ack_revision, a.severity, a.title, a.message, a.count,
                       k.acked_revision
                FROM attention_alerts a
                LEFT JOIN attention_acks k ON a.ack_key = k.ack_key
                WHERE a.active = 1
                ORDER BY a.updated_at DESC, a.ack_key ASC;
                """
            ).fetchall()

        attention = []
        for r in alert_rows:
            acked = (r["acked_revision"] is not None) and (r["acked_revision"] == r["ack_revision"])
            attention.append(
                {
                    "ackKey": r["ack_key"],
                    "ackRevision": r["ack_revision"],
                    "severity": r["severity"],
                    "title": r["title"],
                    "message": r["message"],
                    "count": int(r["count"]),
                    "acked": bool(acked),
                }
            )

        return {
            "role": role,
            "jobs": jobs_dict,
            "skuScope": {
                "total": int(scope_row["total"] or 0),
                "riverbTagged": int(scope_row["riverb_tagged"] or 0),
                "swiftcTagged": int(scope_row["swiftc_tagged"] or 0),
                "allThree": int(scope_row["all_three"] or 0),
            },
            "allowlistCount": int(wl_cnt or 0),
            "attention": attention,
        }

    # --- Tasks & Ledger Queries ---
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
        if trigger:
            clauses.append("t.trigger = ?")
            params.append(trigger)

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT t.task_id, t.type, t.trigger, t.platform, t.barcode, t.status,
                   t.item_count, t.success_count, t.failed_count, t.skipped_count,
                   t.dry_run, t.message, t.created_at
            FROM tasks t
            {where_sql}
            ORDER BY t.created_at DESC, t.rowid DESC;
        """
        with self.read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()

        items = [
            {
                "task_id": r["task_id"],
                "type": r["type"],
                "trigger": r["trigger"],
                "platform": r["platform"],
                "barcode": r["barcode"],
                "status": r["status"],
                "item_count": int(r["item_count"]),
                "success_count": int(r["success_count"]),
                "failed_count": int(r["failed_count"]),
                "skipped_count": int(r["skipped_count"]),
                "dry_run": bool(r["dry_run"]),
                "message": r["message"] or "",
                "created_at": r["created_at"],
            }
            for r in rows
        ]
        return {"items": items, "total": len(items)}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            r = conn.execute(
                """
                SELECT task_id, type, trigger, platform, barcode, status,
                       item_count, success_count, failed_count, skipped_count,
                       dry_run, message, created_at
                FROM tasks WHERE task_id = ?;
                """,
                (task_id,),
            ).fetchone()
        if not r:
            return None
        return {
            "task_id": r["task_id"],
            "type": r["type"],
            "trigger": r["trigger"],
            "platform": r["platform"],
            "barcode": r["barcode"],
            "status": r["status"],
            "item_count": int(r["item_count"]),
            "success_count": int(r["success_count"]),
            "failed_count": int(r["failed_count"]),
            "skipped_count": int(r["skipped_count"]),
            "dry_run": bool(r["dry_run"]),
            "message": r["message"] or "",
            "created_at": r["created_at"],
        }

    def get_task_items(self, task_id: str) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            t = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?;", (task_id,)).fetchone()
            if not t:
                raise LookupError(f"未找到任务 {task_id}")
            rows = conn.execute(
                """
                SELECT item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id,
                       delta, target_qty, status, reason, dry_run
                FROM task_items
                WHERE task_id = ?
                ORDER BY item_id ASC;
                """,
                (task_id,),
            ).fetchall()
        return [
            {
                "item_id": int(r["item_id"]),
                "task_id": r["task_id"],
                "platform": r["platform"],
                "store_code": r["store_code"],
                "warehouse_code": r["warehouse_code"],
                "barcode": r["barcode"],
                "sku_id": r["sku_id"],
                "delta": r["delta"],
                "target_qty": r["target_qty"],
                "status": r["status"],
                "reason": r["reason"] or "",
                "dry_run": bool(r["dry_run"]),
            }
            for r in rows
        ]

    def list_write_ledger(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at
                FROM write_ledger
                ORDER BY id ASC;
                """
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "platform": r["platform"],
                "target_code": r["target_code"],
                "barcode": r["barcode"],
                "delta": r["delta"],
                "target_qty": r["target_qty"],
                "dry_run": bool(r["dry_run"]),
                "consumed": bool(r["consumed"]),
                "task_id": r["task_id"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
