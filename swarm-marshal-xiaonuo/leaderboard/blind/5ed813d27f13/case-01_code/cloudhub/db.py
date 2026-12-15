# -*- coding: utf-8 -*-
"""CloudHub persistence layer (`cloudhub/db.py`).

Provides:
- ``ServiceError`` unified exception.
- Strict type-coercion helpers (``require_int`` / ``require_nonempty_str``).
- Multi-process safe SQLite connection / transaction primitives (WAL +
  ``busy_timeout`` + ``BEGIN IMMEDIATE`` with exponential backoff retry).
- Idempotent schema creation and v1 legacy hot migration with a one-time
  ``MIGRATION_BASELINE`` reconciliation guarded by ``schema_migrations``.
- Atomic idempotent transaction wrapper ``run_idempotent_tx``.
- Shared ``TIER_DEFAULTS`` and ``record_ledger``.
"""
from __future__ import annotations

import contextlib
import json
import random
import sqlite3
import time
from fractions import Fraction

# ---------------------------------------------------------------------------
# Tier configuration (single source of truth, exported to billing.py)
# ---------------------------------------------------------------------------
TIER_DEFAULTS = {
    "STARTER": {"max_concurrent": 2, "quota_gpu_sec": 3600, "discount": Fraction(1, 1)},
    "GROWTH": {"max_concurrent": 5, "quota_gpu_sec": 18000, "discount": Fraction(9, 10)},
    "ENTERPRISE": {"max_concurrent": 10, "quota_gpu_sec": 108000, "discount": Fraction(4, 5)},
}

# Default quota per tier used when back-filling legacy tenants.
_TIER_DEFAULT_QUOTA = {
    "STARTER": 3600,
    "GROWTH": 18000,
    "ENTERPRISE": 108000,
}


# ---------------------------------------------------------------------------
# Exceptions & strict type validation helpers
# ---------------------------------------------------------------------------
class ServiceError(Exception):
    """Unified business exception carrying an HTTP status and error code."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)


def require_int(val, field: str, min_val: int | None = None, max_val: int | None = None) -> int:
    """Strictly validate ``val`` is a real ``int`` (reject ``bool``/``float``/``str``).

    Returns the value as ``int``. Raises ``ServiceError(400, INVALID_ARGUMENT)``
    on type mismatch or out-of-range values.
    """
    if isinstance(val, bool) or not isinstance(val, int):
        raise ServiceError(400, "INVALID_ARGUMENT", f"{field} must be an integer")
    if min_val is not None and val < min_val:
        raise ServiceError(400, "INVALID_ARGUMENT", f"{field} must be >= {min_val}")
    if max_val is not None and val > max_val:
        raise ServiceError(400, "INVALID_ARGUMENT", f"{field} must be <= {max_val}")
    return int(val)


def require_nonempty_str(val, field: str) -> str:
    """Strictly validate ``val`` is a non-empty ``str``; returns it unchanged."""
    if not isinstance(val, str) or not val.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", f"{field} must be a non-empty string")
    return val


# ---------------------------------------------------------------------------
# Connection / transaction primitives
# ---------------------------------------------------------------------------
def get_conn(db_path: str) -> sqlite3.Connection:
    """Open a multi-process safe connection."""
    conn = sqlite3.connect(
        db_path,
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _backoff_delay(attempt: int) -> float:
    base = min(0.005 * (2 ** min(attempt, 9)), 0.5)
    return base + random.uniform(0.0, 0.01)


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


_MAX_BEGIN_ATTEMPTS = 60


def _begin_with_retry(conn: sqlite3.Connection, sql: str) -> None:
    attempt = 0
    while True:
        try:
            conn.execute(sql)
            return
        except sqlite3.OperationalError as exc:
            if _is_busy_error(exc) and attempt < _MAX_BEGIN_ATTEMPTS:
                attempt += 1
                time.sleep(_backoff_delay(attempt))
                continue
            raise


def _execute_with_retry(conn: sqlite3.Connection, sql: str, params=()):
    attempt = 0
    while True:
        try:
            return conn.execute(sql, params)
        except sqlite3.OperationalError as exc:
            if _is_busy_error(exc) and attempt < _MAX_BEGIN_ATTEMPTS:
                attempt += 1
                time.sleep(_backoff_delay(attempt))
                continue
            raise


@contextlib.contextmanager
def db_session(db_path: str, immediate: bool = True):
    """Transactional context manager with ``BEGIN IMMEDIATE`` + retry backoff."""
    conn = get_conn(db_path)
    begin_sql = "BEGIN IMMEDIATE" if immediate else "BEGIN"
    try:
        _begin_with_retry(conn, begin_sql)
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------
def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [str(r[1]) for r in rows]


def _primary_key_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    pk = [(int(r[5]), str(r[1])) for r in rows if int(r[5]) > 0]
    pk.sort()
    return [name for _, name in pk]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


_CREATE_TENANTS = """
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    tier TEXT NOT NULL,
    balance_cents INTEGER NOT NULL DEFAULT 0,
    frozen_cents INTEGER NOT NULL DEFAULT 0,
    quota_gpu_sec INTEGER NOT NULL DEFAULT 3600,
    used_gpu_sec INTEGER NOT NULL DEFAULT 0,
    api_secret TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    parent_tenant_id TEXT,
    credit_limit_cents INTEGER NOT NULL DEFAULT 0,
    org_drawn_cents INTEGER NOT NULL DEFAULT 0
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
    method TEXT NOT NULL,
    pure_path TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    req_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, method, pure_path, idem_key)
)
"""

_CREATE_SCHEMA_MIGRATIONS = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id TEXT PRIMARY KEY,
    applied_at INTEGER NOT NULL
)
"""

# Column DDL fragments used for ALTER-based back-fill of legacy jobs tables.
# Every entry carries a DEFAULT or is nullable so ALTER works on populated tables.
_JOB_MIGRATION_COLUMNS = [
    ("tenant_id", "TEXT NOT NULL DEFAULT ''"),
    ("status", "TEXT NOT NULL DEFAULT 'QUEUED'"),
    ("gpu_type", "TEXT NOT NULL DEFAULT ''"),
    ("priority", "TEXT NOT NULL DEFAULT 'NORMAL'"),
    ("estimated_gpu_sec", "INTEGER NOT NULL DEFAULT 0"),
    ("actual_gpu_sec", "INTEGER"),
    ("billable_gpu_sec", "INTEGER"),
    ("pre_voucher_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("discount_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("reserved_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("final_charge_cents", "INTEGER"),
    ("penalty_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("voucher_code", "TEXT"),
    ("submitted_epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("ttl_until_epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("max_retries", "INTEGER NOT NULL DEFAULT 1"),
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("worker_node_id", "TEXT"),
    ("lease_until_epoch", "INTEGER"),
    ("failure_reason", "TEXT"),
    ("version", "INTEGER NOT NULL DEFAULT 1"),
    ("peak_mode", "TEXT NOT NULL DEFAULT 'SUBMIT_TIME'"),
]


def _ensure_columns(conn: sqlite3.Connection, table: str, columns) -> None:
    existing = set(_table_columns(conn, table))
    for name, ddl in columns:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def _migrate_tenants(conn: sqlite3.Connection) -> None:
    cols = set(_table_columns(conn, "tenants"))
    if "frozen_cents" not in cols:
        conn.execute("ALTER TABLE tenants ADD COLUMN frozen_cents INTEGER NOT NULL DEFAULT 0")
    if "used_gpu_sec" not in cols:
        conn.execute("ALTER TABLE tenants ADD COLUMN used_gpu_sec INTEGER NOT NULL DEFAULT 0")
    if "quota_gpu_sec" not in cols:
        # Add nullable first, then back-fill per tier for existing legacy tenants.
        conn.execute("ALTER TABLE tenants ADD COLUMN quota_gpu_sec INTEGER")
        conn.execute(
            """
            UPDATE tenants
               SET quota_gpu_sec = CASE tier
                       WHEN 'STARTER' THEN 3600
                       WHEN 'GROWTH' THEN 18000
                       WHEN 'ENTERPRISE' THEN 108000
                       ELSE 3600
                   END
             WHERE quota_gpu_sec IS NULL
            """
        )
    if "parent_tenant_id" not in cols:
        conn.execute("ALTER TABLE tenants ADD COLUMN parent_tenant_id TEXT")
    if "credit_limit_cents" not in cols:
        conn.execute(
            "ALTER TABLE tenants ADD COLUMN credit_limit_cents INTEGER NOT NULL DEFAULT 0"
        )
    if "org_drawn_cents" not in cols:
        conn.execute(
            "ALTER TABLE tenants ADD COLUMN org_drawn_cents INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_ledger(conn: sqlite3.Connection) -> None:
    cols = set(_table_columns(conn, "ledger_entries"))
    if "delta_frozen" not in cols:
        conn.execute("ALTER TABLE ledger_entries ADD COLUMN delta_frozen INTEGER NOT NULL DEFAULT 0")
    if "frozen_after" not in cols:
        conn.execute("ALTER TABLE ledger_entries ADD COLUMN frozen_after INTEGER NOT NULL DEFAULT 0")


def _migrate_idempotency(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "idempotency_cache"):
        conn.execute(_CREATE_IDEMPOTENCY)
        return
    cols = _table_columns(conn, "idempotency_cache")
    pk = _primary_key_columns(conn, "idempotency_cache")
    new_pk = ["tenant_id", "method", "pure_path", "idem_key"]
    if "method" not in cols or "pure_path" not in cols or pk != new_pk:
        # Legacy cache (single-key or M1 two-key) is incompatible: drop and
        # rebuild under the four-column composite primary key (RT-01). Old
        # records live in an isolated namespace and are safe to discard.
        conn.execute("DROP TABLE idempotency_cache")
        conn.execute(_CREATE_IDEMPOTENCY)


def _baseline_reconcile(conn: sqlite3.Connection) -> None:
    already = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE migration_id = 'v1_baseline_reconcile'"
    ).fetchone()
    if already is not None:
        return

    now = int(time.time())
    tenants = conn.execute("SELECT * FROM tenants").fetchall()
    for t in tenants:
        tid = t["tenant_id"]
        sums = conn.execute(
            """
            SELECT COALESCE(SUM(delta_available), 0) AS da,
                   COALESCE(SUM(delta_frozen), 0) AS df
              FROM ledger_entries
             WHERE tenant_id = ?
            """,
            (tid,),
        ).fetchone()
        balance = int(t["balance_cents"])
        frozen = int(t["frozen_cents"])
        diff_available = balance - int(sums["da"])
        diff_frozen = frozen - int(sums["df"])
        if diff_available != 0 or diff_frozen != 0:
            conn.execute(
                """
                INSERT INTO ledger_entries
                    (tenant_id, job_id, entry_type, delta_available, delta_frozen,
                     balance_after, frozen_after, created_at)
                VALUES (?, NULL, 'MIGRATION_BASELINE', ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    diff_available,
                    diff_frozen,
                    balance,
                    frozen,
                    int(t["created_at"]),
                ),
            )
    conn.execute(
        "INSERT INTO schema_migrations (migration_id, applied_at) VALUES ('v1_baseline_reconcile', ?)",
        (now,),
    )


def _create_and_migrate(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_TENANTS)
    conn.execute(_CREATE_LEDGER)
    conn.execute(_CREATE_VOUCHERS)
    conn.execute(_CREATE_JOBS)
    conn.execute(_CREATE_SCHEMA_MIGRATIONS)

    _migrate_tenants(conn)
    _migrate_ledger(conn)
    _ensure_columns(conn, "vouchers", [
        ("tenant_id", "TEXT NOT NULL DEFAULT ''"),
        ("discount_cents", "INTEGER NOT NULL DEFAULT 0"),
        ("min_spend_cents", "INTEGER NOT NULL DEFAULT 0"),
        ("expires_at_epoch", "INTEGER NOT NULL DEFAULT 0"),
        ("redeemed", "INTEGER NOT NULL DEFAULT 0"),
        ("bound_job_id", "TEXT"),
    ])
    _ensure_columns(conn, "jobs", _JOB_MIGRATION_COLUMNS)
    _migrate_idempotency(conn)
    _baseline_reconcile(conn)


def init_db(db_path: str) -> None:
    """Enable WAL / synchronous=NORMAL and run idempotent schema migration."""
    conn = get_conn(db_path)
    try:
        # WAL / synchronous cannot be changed inside an active transaction, so
        # apply them first (with lock-retry protection).
        _execute_with_retry(conn, "PRAGMA journal_mode = WAL")
        _execute_with_retry(conn, "PRAGMA synchronous = NORMAL")
        _begin_with_retry(conn, "BEGIN IMMEDIATE")
        try:
            _create_and_migrate(conn)
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------
def record_ledger(
    conn: sqlite3.Connection,
    tenant_id: str,
    job_id: str | None,
    entry_type: str,
    delta_available: int,
    delta_frozen: int,
    now_epoch: int | None = None,
) -> tuple[int, int]:
    row = conn.execute(
        "SELECT balance_cents, frozen_cents FROM tenants WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "NOT_FOUND", f"Unknown tenant: {tenant_id}")
    new_bal = int(row["balance_cents"]) + int(delta_available)
    new_frz = int(row["frozen_cents"]) + int(delta_frozen)
    conn.execute(
        "UPDATE tenants SET balance_cents = ?, frozen_cents = ? WHERE tenant_id = ?",
        (new_bal, new_frz, tenant_id),
    )
    created = int(now_epoch) if now_epoch is not None else int(time.time())
    conn.execute(
        """
        INSERT INTO ledger_entries
            (tenant_id, job_id, entry_type, delta_available, delta_frozen,
             balance_after, frozen_after, created_at)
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
            created,
        ),
    )
    return new_bal, new_frz


# ---------------------------------------------------------------------------
# Atomic idempotent transaction
# ---------------------------------------------------------------------------
def run_idempotent_tx(
    db_path: str,
    tenant_id: str,
    method: str,
    pure_path: str,
    idem_key: str | None,
    req_hash: str,
    fn,
    precheck=None,
) -> tuple[int, dict]:
    """Run ``fn`` inside a single ``BEGIN IMMEDIATE`` transaction with caching.

    Order of operations (RT-01):
    1. If ``precheck`` is provided it runs first, before touching the
       idempotency table; a ``ServiceError`` rolls back immediately.
    2. If ``idem_key`` is set, look up ``(tenant_id, method, pure_path,
       idem_key)``. A hit with matching ``req_hash`` returns the cached
       envelope; a mismatching hash raises ``409 IDEMPOTENCY_CONFLICT``.
    3. On a miss, call ``fn(conn)`` and only when ``200 <= status_code < 300``
       write the cache. Any exception rolls back and never writes a cache row.
    """
    with db_session(db_path, immediate=True) as conn:
        if precheck is not None:
            precheck(conn)

        if idem_key:
            row = conn.execute(
                "SELECT req_hash, status_code, response_json FROM idempotency_cache "
                "WHERE tenant_id = ? AND method = ? AND pure_path = ? AND idem_key = ?",
                (tenant_id, method, pure_path, idem_key),
            ).fetchone()
            if row is not None:
                if row["req_hash"] != req_hash:
                    raise ServiceError(
                        409,
                        "IDEMPOTENCY_CONFLICT",
                        "Idempotency key reused with different request payload",
                    )
                return int(row["status_code"]), json.loads(row["response_json"])

        status_code, data = fn(conn)
        response_obj = {"ok": True, "data": data}
        if idem_key and 200 <= int(status_code) < 300:
            conn.execute(
                """
                INSERT OR REPLACE INTO idempotency_cache
                    (tenant_id, method, pure_path, idem_key, req_hash,
                     status_code, response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id,
                    method,
                    pure_path,
                    idem_key,
                    req_hash,
                    int(status_code),
                    json.dumps(response_obj, ensure_ascii=False),
                    int(time.time()),
                ),
            )
        return int(status_code), response_obj
