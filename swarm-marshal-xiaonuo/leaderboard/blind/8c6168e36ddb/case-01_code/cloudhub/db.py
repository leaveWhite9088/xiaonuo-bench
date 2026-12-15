# -*- coding: utf-8 -*-
"""CloudHub 2.0 persistence layer (`cloudhub/db.py`).

职责（见 GLOBAL_CONTRACT §2）：
- WAL + busy_timeout + BEGIN IMMEDIATE 显式写事务，修复双实例并发击穿；
- v1 老库在线幂等热迁移（补列 / 重建复合主键幂等缓存 / 期初基线校准）；
- 复合主键 `(tenant_id, idem_key)` 幂等缓存 API；
- `record_ledger` 事务内读余额→更新→插流水。

约定：本模块的函数只接受「已由网关开启的写事务 conn」，事务由调用方统一提交/回滚。
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time

TIER_DEFAULTS = {
    "STARTER": {"max_concurrent": 2, "quota_gpu_sec": 3600, "discount": 1.0},
    "GROWTH": {"max_concurrent": 5, "quota_gpu_sec": 18000, "discount": 0.9},
    "ENTERPRISE": {"max_concurrent": 10, "quota_gpu_sec": 108000, "discount": 0.8},
}

# v1 迁移版本标记（写入 schema_meta，重复 init_db 不改变）。
SCHEMA_VERSION = "2"

# 缺失列的 ALTER 定义。
_TENANT_COLUMNS = {
    "frozen_cents": "INTEGER NOT NULL DEFAULT 0",
    "used_gpu_sec": "INTEGER NOT NULL DEFAULT 0",
    "quota_gpu_sec": "INTEGER NOT NULL DEFAULT 3600",
    "parent_tenant_id": "TEXT",
    "credit_limit_cents": "INTEGER NOT NULL DEFAULT 0",
    "org_drawn_cents": "INTEGER NOT NULL DEFAULT 0",
}

_LEDGER_COLUMNS = {
    "delta_frozen": "INTEGER NOT NULL DEFAULT 0",
    "frozen_after": "INTEGER NOT NULL DEFAULT 0",
}

# jobs 全列（含 ALTER 时可用的默认值；job_id 为主键，正常不会缺失）。
_JOB_COLUMNS = {
    "job_id": "TEXT",
    "tenant_id": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'QUEUED'",
    "gpu_type": "TEXT NOT NULL DEFAULT 'A10'",
    "priority": "TEXT NOT NULL DEFAULT 'NORMAL'",
    "estimated_gpu_sec": "INTEGER NOT NULL DEFAULT 0",
    "actual_gpu_sec": "INTEGER",
    "billable_gpu_sec": "INTEGER",
    "pre_voucher_cents": "INTEGER NOT NULL DEFAULT 0",
    "discount_cents": "INTEGER NOT NULL DEFAULT 0",
    "reserved_cents": "INTEGER NOT NULL DEFAULT 0",
    "final_charge_cents": "INTEGER",
    "penalty_cents": "INTEGER NOT NULL DEFAULT 0",
    "voucher_code": "TEXT",
    "submitted_epoch": "INTEGER NOT NULL DEFAULT 0",
    "ttl_until_epoch": "INTEGER NOT NULL DEFAULT 0",
    "max_retries": "INTEGER NOT NULL DEFAULT 1",
    "retry_count": "INTEGER NOT NULL DEFAULT 0",
    "worker_node_id": "TEXT",
    "lease_until_epoch": "INTEGER",
    "failure_reason": "TEXT",
    "version": "INTEGER NOT NULL DEFAULT 1",
    "peak_mode": "TEXT NOT NULL DEFAULT 'SUBMIT_TIME'",
}

_CREATE_TENANTS = """
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    tier TEXT NOT NULL,
    balance_cents INTEGER NOT NULL DEFAULT 0,
    frozen_cents INTEGER NOT NULL DEFAULT 0,
    quota_gpu_sec INTEGER NOT NULL DEFAULT 3600,
    used_gpu_sec INTEGER NOT NULL DEFAULT 0,
    parent_tenant_id TEXT,
    credit_limit_cents INTEGER NOT NULL DEFAULT 0,
    org_drawn_cents INTEGER NOT NULL DEFAULT 0,
    api_secret TEXT NOT NULL,
    created_at INTEGER NOT NULL
)
"""

_CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    job_id TEXT,
    entry_type TEXT NOT NULL,
    delta_available INTEGER NOT NULL DEFAULT 0,
    delta_frozen INTEGER NOT NULL DEFAULT 0,
    balance_after INTEGER NOT NULL DEFAULT 0,
    frozen_after INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
)
"""

_CREATE_VOUCHERS = """
CREATE TABLE IF NOT EXISTS vouchers (
    code TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    discount_cents INTEGER NOT NULL,
    min_spend_cents INTEGER NOT NULL DEFAULT 0,
    expires_at_epoch INTEGER NOT NULL,
    redeemed INTEGER NOT NULL DEFAULT 0,
    bound_job_id TEXT
)
"""

_CREATE_JOBS = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    status TEXT NOT NULL,
    gpu_type TEXT NOT NULL,
    priority TEXT NOT NULL,
    estimated_gpu_sec INTEGER NOT NULL,
    actual_gpu_sec INTEGER,
    billable_gpu_sec INTEGER,
    pre_voucher_cents INTEGER NOT NULL DEFAULT 0,
    discount_cents INTEGER NOT NULL DEFAULT 0,
    reserved_cents INTEGER NOT NULL DEFAULT 0,
    final_charge_cents INTEGER,
    penalty_cents INTEGER NOT NULL DEFAULT 0,
    voucher_code TEXT,
    submitted_epoch INTEGER NOT NULL,
    ttl_until_epoch INTEGER NOT NULL,
    max_retries INTEGER NOT NULL DEFAULT 1,
    retry_count INTEGER NOT NULL DEFAULT 0,
    worker_node_id TEXT,
    lease_until_epoch INTEGER,
    failure_reason TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    peak_mode TEXT NOT NULL DEFAULT 'SUBMIT_TIME'
)
"""

_CREATE_IDEMPOTENCY = """
CREATE TABLE IF NOT EXISTS idempotency_cache (
    tenant_id TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    req_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, idem_key)
)
"""

_CREATE_SCHEMA_META = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT
)
"""


def get_conn(db_path: str) -> sqlite3.Connection:
    """建立连接：Row 工厂 + busy_timeout=10000（写事务由 write_tx 显式开启）。"""
    conn = sqlite3.connect(
        db_path, timeout=10.0, check_same_thread=False, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


@contextlib.contextmanager
def write_tx(db_path: str):
    """显式写事务上下文管理器：BEGIN IMMEDIATE / 成功 commit / 异常 rollback / finally close。"""
    conn = get_conn(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass
        raise
    finally:
        conn.close()


@contextlib.contextmanager
def db_session(db_path: str):
    """【已废弃】兼容别名，等价于 write_tx（显式 BEGIN IMMEDIATE）。

    仅用于历史调用方兼容，新代码请直接使用 `with write_tx(db_path) as conn:`。
    """
    with write_tx(db_path) as conn:
        yield conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _ensure_columns(conn: sqlite3.Connection, table: str, definitions: dict) -> set:
    """为已存在表补齐缺列，返回本次新增的列名集合。"""
    existing = _table_columns(conn, table)
    added = set()
    for name, ddl in definitions.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            added.add(name)
    return added


def init_db(db_path: str) -> None:
    """幂等建库 + v1 老库在线迁移（WAL / 补列 / 复合主键幂等缓存 / 期初基线）。"""
    conn = get_conn(db_path)
    try:
        # WAL 必须在事务外开启。
        conn.execute("PRAGMA journal_mode=WAL")

        # 迁移需全局串行：显式 BEGIN IMMEDIATE（跨进程由 busy_timeout 兜底）。
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(_CREATE_SCHEMA_META)

            # 旧版单主键 idempotency_cache：缺 tenant_id 则 DROP 后按新结构重建。
            if _table_exists(conn, "idempotency_cache"):
                idem_cols = _table_columns(conn, "idempotency_cache")
                if "tenant_id" not in idem_cols:
                    conn.execute("DROP TABLE idempotency_cache")

            # 新建（老表存在时 IF NOT EXISTS 跳过）。
            conn.execute(_CREATE_TENANTS)
            conn.execute(_CREATE_LEDGER)
            conn.execute(_CREATE_VOUCHERS)
            conn.execute(_CREATE_JOBS)
            conn.execute(_CREATE_IDEMPOTENCY)

            # 补齐老库缺列。
            added_tenant_cols = _ensure_columns(conn, "tenants", _TENANT_COLUMNS)
            _ensure_columns(conn, "ledger_entries", _LEDGER_COLUMNS)
            _ensure_columns(conn, "jobs", _JOB_COLUMNS)

            # quota_gpu_sec 若是本次新补，按 tier 回填 TIER_DEFAULTS（默认值先统一为 3600）。
            if "quota_gpu_sec" in added_tenant_cols:
                for tier, cfg in TIER_DEFAULTS.items():
                    conn.execute(
                        "UPDATE tenants SET quota_gpu_sec = ? WHERE tier = ?",
                        (int(cfg["quota_gpu_sec"]), tier),
                    )

            # 期初基线校准：每个老租户只写一次 MIGRATION_BASELINE。
            _reconcile_baseline(conn)

            # 记录迁移版本（幂等：仅首次写入，之后不改变）。
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )

            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise
    finally:
        conn.close()


def _reconcile_baseline(conn: sqlite3.Connection) -> None:
    """期初基线：租户余额/冻结 与历史流水汇总不一致时补一条 MIGRATION_BASELINE（每租户一次）。"""
    now = int(time.time())
    tenants = conn.execute(
        "SELECT tenant_id, balance_cents, frozen_cents FROM tenants"
    ).fetchall()
    for t in tenants:
        tid = t["tenant_id"]
        mark_key = f"baseline_v1:{tid}"
        done = conn.execute(
            "SELECT 1 FROM schema_meta WHERE key = ?", (mark_key,)
        ).fetchone()
        if done is not None:
            continue
        bal = int(t["balance_cents"])
        frz = int(t["frozen_cents"])
        sum_da = int(
            conn.execute(
                "SELECT COALESCE(SUM(delta_available), 0) FROM ledger_entries WHERE tenant_id = ?",
                (tid,),
            ).fetchone()[0]
        )
        sum_df = int(
            conn.execute(
                "SELECT COALESCE(SUM(delta_frozen), 0) FROM ledger_entries WHERE tenant_id = ?",
                (tid,),
            ).fetchone()[0]
        )
        if bal == sum_da and frz == sum_df:
            continue
        diff_a = bal - sum_da
        diff_f = frz - sum_df
        # 直接插流水，不改动 tenants 余额（余额已是校准目标值），使台账汇总回归余额。
        conn.execute(
            """
            INSERT INTO ledger_entries
                (tenant_id, job_id, entry_type, delta_available, delta_frozen,
                 balance_after, frozen_after, created_at)
            VALUES (?, NULL, 'MIGRATION_BASELINE', ?, ?, ?, ?, ?)
            """,
            (tid, diff_a, diff_f, bal, frz, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta(key, value) VALUES (?, 'done')",
            (mark_key,),
        )


def record_ledger(
    conn: sqlite3.Connection,
    tenant_id: str,
    job_id: str | None,
    entry_type: str,
    delta_available: int,
    delta_frozen: int,
    now_epoch: int | None = None,
) -> tuple[int, int]:
    """事务内读余额 → 更新 tenants → 插入流水，返回 (balance_after, frozen_after)。"""
    row = conn.execute(
        "SELECT balance_cents, frozen_cents FROM tenants WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"Unknown tenant: {tenant_id}")
    new_bal = int(row["balance_cents"]) + int(delta_available)
    new_frz = int(row["frozen_cents"]) + int(delta_frozen)
    conn.execute(
        "UPDATE tenants SET balance_cents = ?, frozen_cents = ? WHERE tenant_id = ?",
        (new_bal, new_frz, tenant_id),
    )
    conn.execute(
        """
        INSERT INTO ledger_entries
            (tenant_id, job_id, entry_type, delta_available, delta_frozen, balance_after, frozen_after, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tenant_id,
            job_id,
            entry_type,
            int(delta_available),
            int(delta_frozen),
            new_bal,
            new_frz,
            int(now_epoch if now_epoch is not None else time.time()),
        ),
    )
    return new_bal, new_frz


def idem_lookup(
    conn: sqlite3.Connection,
    tenant_id: str,
    idem_key: str,
    req_hash: str,
) -> tuple[str, int | None, dict | None]:
    """幂等查询（与业务写同一事务）：返回 ("MISS"|"HIT"|"CONFLICT", status|None, obj|None)。"""
    row = conn.execute(
        "SELECT req_hash, status_code, response_json FROM idempotency_cache "
        "WHERE tenant_id = ? AND idem_key = ?",
        (tenant_id, idem_key),
    ).fetchone()
    if row is None:
        return "MISS", None, None
    if row["req_hash"] != req_hash:
        return (
            "CONFLICT",
            409,
            {
                "ok": False,
                "error": {
                    "code": "IDEMPOTENCY_CONFLICT",
                    "message": "Payload mismatch for idempotency key",
                },
            },
        )
    return "HIT", int(row["status_code"]), json.loads(row["response_json"])


def idem_store(
    conn: sqlite3.Connection,
    tenant_id: str,
    idem_key: str,
    req_hash: str,
    status_code: int,
    obj: dict,
) -> None:
    """幂等写入（普通 INSERT；唯一键冲突说明并发撞键，交由先完成者生效）。"""
    conn.execute(
        """
        INSERT INTO idempotency_cache
            (tenant_id, idem_key, req_hash, status_code, response_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            tenant_id,
            idem_key,
            req_hash,
            int(status_code),
            json.dumps(obj, ensure_ascii=False),
            int(time.time()),
        ),
    )
