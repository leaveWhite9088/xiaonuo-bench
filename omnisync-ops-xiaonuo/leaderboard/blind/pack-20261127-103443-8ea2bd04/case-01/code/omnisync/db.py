# -*- coding: utf-8 -*-
"""数据层：SQLite 持久化、表结构、幂等在线平滑迁移与通用辅助。

设计要点：
- 只用标准库 sqlite3；
- 所有建表语句均为 CREATE TABLE IF NOT EXISTS，可安全重入，支持老库无损升级；
- 预留 schema_version 与列补齐逻辑，后续 Stage 演进仅追加不破坏；
- 提供 config / job_state 等元数据的读写辅助。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = 1

# Stage 2 新增 whitelist_daily（每日白名单自动对账）
JOB_IDS = ["mapping_rebuild", "combo_refresh", "poll_capture", "broadcaster", "full_calibration", "whitelist_daily"]

DDL = """
CREATE TABLE IF NOT EXISTS store_groups (
    store_code   TEXT PRIMARY KEY,
    platform     TEXT NOT NULL,
    store_name   TEXT NOT NULL,
    warehouse_code TEXT,
    is_base      INTEGER NOT NULL DEFAULT 0,
    excluded     INTEGER NOT NULL DEFAULT 0,
    added_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sku_mapping (
    barcode    TEXT NOT NULL,
    platform   TEXT NOT NULL,
    sku_id     TEXT,
    spu_id     TEXT,
    name       TEXT,
    is_combo_parent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (barcode, platform)
);

CREATE TABLE IF NOT EXISTS mapping_scope (
    barcode TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS combo_relations (
    parent_barcode TEXT NOT NULL,
    parent_sku     TEXT,
    child_barcode  TEXT NOT NULL,
    child_sku      TEXT,
    ratio          INTEGER NOT NULL,
    PRIMARY KEY (parent_barcode, child_barcode)
);

CREATE TABLE IF NOT EXISTS flow_seen (
    platform   TEXT NOT NULL,
    flow_id    TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (platform, flow_id)
);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    platform     TEXT,
    source_target TEXT,
    barcode      TEXT,
    sku_id       TEXT,
    delta        INTEGER,
    flow_id      TEXT,
    status       TEXT NOT NULL DEFAULT 'queued',
    created_at   TEXT
);

CREATE TABLE IF NOT EXISTS write_ledger (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    platform     TEXT,
    target_code  TEXT,
    barcode      TEXT,
    sku_id       TEXT,
    delta        INTEGER,
    target_qty   INTEGER,
    dry_run      INTEGER NOT NULL DEFAULT 0,
    consumed     INTEGER NOT NULL DEFAULT 0,
    task_id      TEXT,
    created_at   TEXT
);

CREATE TABLE IF NOT EXISTS write_intents (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT,
    item_id      INTEGER,
    platform     TEXT,
    target_code  TEXT,
    store_code   TEXT,
    warehouse_code TEXT,
    barcode      TEXT,
    sku_id       TEXT,
    spu_id       TEXT,
    is_abs       INTEGER NOT NULL DEFAULT 1,
    delta        INTEGER,
    target_qty   INTEGER,
    pre_qty      INTEGER,
    dry_run      INTEGER NOT NULL DEFAULT 0,
    state        TEXT NOT NULL DEFAULT 'intent',
    reason       TEXT,
    created_at   TEXT,
    updated_at   TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id       TEXT PRIMARY KEY,
    type          TEXT,
    trigger       TEXT,
    platform      TEXT,
    barcode       TEXT,
    status        TEXT,
    item_count    INTEGER DEFAULT 0,
    success_count INTEGER DEFAULT 0,
    failed_count  INTEGER DEFAULT 0,
    skipped_count INTEGER DEFAULT 0,
    dry_run       INTEGER DEFAULT 0,
    message       TEXT,
    created_at    TEXT
);

CREATE TABLE IF NOT EXISTS task_items (
    item_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT,
    platform     TEXT,
    store_code   TEXT,
    warehouse_code TEXT,
    barcode      TEXT,
    sku_id       TEXT,
    spu_id       TEXT,
    delta        INTEGER,
    target_qty   INTEGER,
    status       TEXT,
    reason       TEXT,
    dry_run      INTEGER DEFAULT 0,
    created_at   TEXT
);

CREATE TABLE IF NOT EXISTS job_state (
    job_id       TEXT PRIMARY KEY,
    enabled      INTEGER NOT NULL DEFAULT 1,
    last_status  TEXT NOT NULL DEFAULT 'never',
    last_run_at  TEXT,
    last_message TEXT,
    stats        TEXT
);

CREATE TABLE IF NOT EXISTS cursors (
    platform   TEXT PRIMARY KEY,
    cursor_ts  TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS write_allowlist (
    barcode  TEXT PRIMARY KEY,
    added_at TEXT
);

CREATE TABLE IF NOT EXISTS attention_ack (
    ack_key      TEXT PRIMARY KEY,
    ack_revision TEXT,
    acked_at     TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

DEFAULT_META = {
    "schema_version": str(SCHEMA_VERSION),
    "broadcast_mode": "strict",
    "dry_run": "0",
    "allowlist_updated_at": "",
    "allowlist_operator": "",
    "last_mapping_removed": "[]",
    "last_mapping_added": "[]",
    "mapping_rebuilt_at": "",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    s = str(s).strip()
    try:
        if s.endswith("Z"):
            s2 = s[:-1] + "+00:00"
        else:
            s2 = s
        d = datetime.fromisoformat(s2)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc)
    except Exception:
        return None


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception:
        pass
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """建表 + 幂等迁移 + 默认数据播种。可对 Stage 1 老库无损升级。"""
    conn.executescript(DDL)
    # 兼容旧库：确保 write_intents 等新表列存在（后续演进追加列时在此补齐）
    _ensure_columns(conn)
    # 播种 meta 默认值（不覆盖已有）
    for k, v in DEFAULT_META.items():
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (k, v))
    # 播种 job_state
    for jid in JOB_IDS:
        conn.execute(
            "INSERT OR IGNORE INTO job_state(job_id, enabled, last_status, last_run_at, last_message, stats) "
            "VALUES (?, 1, 'never', NULL, '', '{}')",
            (jid,),
        )
    conn.commit()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] for r in rows}
    except Exception:
        return set()


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """为已存在的老表补齐新增列（无损迁移）。"""
    wanted = {
        "write_intents": {
            "store_code": "TEXT",
            "warehouse_code": "TEXT",
            "spu_id": "TEXT",
            "pre_qty": "INTEGER",
            "reason": "TEXT",
        },
        "task_items": {"spu_id": "TEXT"},
        "tasks": {"barcode": "TEXT"},
    }
    for table, cols in wanted.items():
        present = _table_columns(conn, table)
        for col, decl in cols.items():
            if present and col not in present:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                except Exception:
                    pass


# ---------------- meta / config helpers ----------------

def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_config(conn: sqlite3.Connection) -> dict[str, Any]:
    mode = get_meta(conn, "broadcast_mode", "strict") or "strict"
    dry = get_meta(conn, "dry_run", "0") == "1"
    return {"broadcast_mode": mode, "dry_run": dry}


def get_job_state(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM job_state WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return {
            "job_id": job_id,
            "enabled": True,
            "last_status": "never",
            "last_run_at": None,
            "last_message": "",
            "stats": {},
        }
    stats = {}
    try:
        stats = json.loads(row["stats"]) if row["stats"] else {}
    except Exception:
        stats = {}
    return {
        "job_id": row["job_id"],
        "enabled": bool(row["enabled"]),
        "last_status": row["last_status"],
        "last_run_at": row["last_run_at"],
        "last_message": row["last_message"] or "",
        "stats": stats,
    }


def record_job_result(conn: sqlite3.Connection, job_id: str, status: str, message: str, stats: dict[str, Any], now: str) -> None:
    conn.execute(
        "INSERT INTO job_state(job_id, enabled, last_status, last_run_at, last_message, stats) "
        "VALUES (?, 1, ?, ?, ?, ?) "
        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, "
        "last_run_at=excluded.last_run_at, last_message=excluded.last_message, stats=excluded.stats",
        (job_id, status, now, message, json.dumps(stats, ensure_ascii=False)),
    )
    conn.commit()


def set_job_enabled(conn: sqlite3.Connection, job_id: str, enabled: bool) -> None:
    conn.execute(
        "INSERT INTO job_state(job_id, enabled, last_status, stats) VALUES (?, ?, 'never', '{}') "
        "ON CONFLICT(job_id) DO UPDATE SET enabled=excluded.enabled",
        (job_id, 1 if enabled else 0),
    )
    conn.commit()
