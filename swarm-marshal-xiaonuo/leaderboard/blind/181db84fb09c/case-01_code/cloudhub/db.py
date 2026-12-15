# -*- coding: utf-8 -*-
"""CloudHub persistence layer (`cloudhub/db.py`).

Production-grade SQLite persistence for CloudHub:
- WAL + busy_timeout + ``BEGIN IMMEDIATE`` write sessions (multi-process safe on
  one shared ``db_path``).
- Idempotent ``init_db`` with online, lossless v1 migration and one-shot
  ``MIGRATION_BASELINE`` reconciliation.
- Ledger primitives (``record_ledger``) and idempotency-cache primitives
  (``claim_idempotency`` / ``finalize_idempotency`` / ``abort_idempotency``).

Only the Python standard library + ``sqlite3`` are used. Importing this module
has no side effects.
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

# --- schema definitions -------------------------------------------------------

_TENANTS_CREATE = """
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

_LEDGER_CREATE = """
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

_VOUCHERS_CREATE = """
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

_JOBS_CREATE = """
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

_IDEMPOTENCY_CREATE = """
CREATE TABLE IF NOT EXISTS idempotency_cache (
    tenant_id TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    req_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 0,
    response_json TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, idem_key)
)
"""

_SCHEMA_META_CREATE = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT
)
"""

# ALTER-column specs used to upgrade legacy / partial tables in place.
_TENANTS_ALTER = {
    "frozen_cents": "INTEGER NOT NULL DEFAULT 0",
    "used_gpu_sec": "INTEGER NOT NULL DEFAULT 0",
    "quota_gpu_sec": "INTEGER",  # nullable on add; backfilled by tier below
    "parent_tenant_id": "TEXT",
    "credit_limit_cents": "INTEGER NOT NULL DEFAULT 0",
    "org_drawn_cents": "INTEGER NOT NULL DEFAULT 0",
}

_LEDGER_ALTER = {
    "delta_frozen": "INTEGER NOT NULL DEFAULT 0",
    "frozen_after": "INTEGER NOT NULL DEFAULT 0",
}

_JOBS_ALTER = {
    "job_id": "TEXT",
    "tenant_id": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'QUEUED'",
    "gpu_type": "TEXT NOT NULL DEFAULT ''",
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

_IDEMPOTENCY_ALTER = {
    "req_hash": "TEXT NOT NULL DEFAULT ''",
    "status_code": "INTEGER NOT NULL DEFAULT 0",
    "response_json": "TEXT NOT NULL DEFAULT ''",
    "created_at": "INTEGER NOT NULL DEFAULT 0",
}


# --- connection / transaction helpers ----------------------------------------

def get_conn(db_path: str) -> sqlite3.Connection:
    """Open a connection with sane defaults and production PRAGMAs."""
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL for concurrent readers/writers; busy_timeout so writers wait instead of
    # failing with "database is locked"; FK enforcement kept on.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextlib.contextmanager
def db_session(db_path: str):
    """Manual ``BEGIN IMMEDIATE`` write session.

    Serializes writers across processes (IMMEDIATE grabs the write lock up
    front), commits on success, rolls back on exception, always closes.
    """
    conn = get_conn(db_path)
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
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


# --- schema inspection helpers -----------------------------------------------

def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    return {row["name"] for row in rows}


def _add_missing_columns(conn: sqlite3.Connection, table: str, spec: dict[str, str]) -> None:
    existing = _columns(conn, table)
    for col, ddl in spec.items():
        if col not in existing:
            conn.execute('ALTER TABLE "%s" ADD COLUMN "%s" %s' % (table, col, ddl))


# --- init / migration ---------------------------------------------------------

def init_db(db_path: str) -> None:
    """Idempotently create the schema and migrate legacy v1 databases online."""
    with db_session(db_path) as conn:
        # schema_meta first so we can record one-shot migration markers.
        conn.execute(_SCHEMA_META_CREATE)

        # --- idempotency_cache: rebuild if it is an old single-PK variant. ----
        if _table_exists(conn, "idempotency_cache"):
            if "tenant_id" not in _columns(conn, "idempotency_cache"):
                conn.execute("DROP TABLE idempotency_cache")
        conn.execute(_IDEMPOTENCY_CREATE)
        _add_missing_columns(conn, "idempotency_cache", _IDEMPOTENCY_ALTER)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_idempotency_tenant_key "
            "ON idempotency_cache (tenant_id, idem_key)"
        )

        # --- tenants: create full schema then backfill legacy missing columns.
        conn.execute(_TENANTS_CREATE)
        _add_missing_columns(conn, "tenants", _TENANTS_ALTER)
        # Backfill quota_gpu_sec for rows whose quota is unset (legacy v1 adds are
        # NULL); leave any real existing values untouched.
        for tier, defaults in TIER_DEFAULTS.items():
            conn.execute(
                "UPDATE tenants SET quota_gpu_sec = ? "
                "WHERE tier = ? AND quota_gpu_sec IS NULL",
                (int(defaults["quota_gpu_sec"]), tier),
            )

        # --- ledger_entries: add v1-missing accounting columns. ---------------
        conn.execute(_LEDGER_CREATE)
        _add_missing_columns(conn, "ledger_entries", _LEDGER_ALTER)

        # --- vouchers / jobs ------------------------------------------------
        conn.execute(_VOUCHERS_CREATE)
        conn.execute(_JOBS_CREATE)
        _add_missing_columns(conn, "jobs", _JOBS_ALTER)

        # --- one-shot opening-balance reconciliation ------------------------
        marker = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'baseline_migrated'"
        ).fetchone()
        if marker is None or str(marker["value"]) != "1":
            now = int(time.time())
            tenants = conn.execute(
                "SELECT tenant_id, balance_cents, frozen_cents FROM tenants"
            ).fetchall()
            for t in tenants:
                sums = conn.execute(
                    "SELECT COALESCE(SUM(delta_available), 0) AS s_avail, "
                    "COALESCE(SUM(delta_frozen), 0) AS s_frozen "
                    "FROM ledger_entries WHERE tenant_id = ?",
                    (t["tenant_id"],),
                ).fetchone()
                balance = int(t["balance_cents"])
                frozen = int(t["frozen_cents"])
                diff_avail = balance - int(sums["s_avail"])
                diff_frozen = frozen - int(sums["s_frozen"])
                if diff_avail != 0 or diff_frozen != 0:
                    conn.execute(
                        "INSERT INTO ledger_entries "
                        "(tenant_id, job_id, entry_type, delta_available, delta_frozen, "
                        " balance_after, frozen_after, created_at) "
                        "VALUES (?, NULL, 'MIGRATION_BASELINE', ?, ?, ?, ?, ?)",
                        (t["tenant_id"], diff_avail, diff_frozen, balance, frozen, now),
                    )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) "
                "VALUES ('baseline_migrated', '1')"
            )


# --- ledger primitives --------------------------------------------------------

def record_ledger(
    conn: sqlite3.Connection,
    tenant_id: str,
    job_id: str | None,
    entry_type: str,
    delta_available: int,
    delta_frozen: int,
    now_epoch: int | None = None,
) -> tuple[int, int]:
    """Atomically apply deltas to a tenant and append a ledger row.

    Returns the new ``(balance_cents, frozen_cents)``. Raises ``KeyError`` for an
    unknown tenant. The caller is expected to already be inside a write
    transaction (``db_session`` / ``BEGIN IMMEDIATE``).
    """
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
        "INSERT INTO ledger_entries "
        "(tenant_id, job_id, entry_type, delta_available, delta_frozen, "
        " balance_after, frozen_after, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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


# --- idempotency cache primitives --------------------------------------------

def _read_idempotency_row(db_path: str, tenant_id: str, idem_key: str):
    """Read-only lookup that never grabs the write lock (plain autocommit SELECT)."""
    conn = get_conn(db_path)
    try:
        return conn.execute(
            "SELECT req_hash, status_code, response_json FROM idempotency_cache "
            "WHERE tenant_id = ? AND idem_key = ?",
            (tenant_id, idem_key),
        ).fetchone()
    finally:
        conn.close()


def claim_idempotency(
    db_path: str,
    tenant_id: str,
    idem_key: str,
    req_hash: str,
    now_epoch: int,
) -> tuple[str, int | None, dict | None]:
    """Atomically reserve an idempotency slot.

    Returns one of:
      * ``("MISS", None, None)``     – pending row inserted, caller should execute.
      * ``("HIT", status, resp)``    – a finalized identical request is cached.
      * ``("CONFLICT", 409, None)`` – payload mismatch, or an in-flight pending
        that did not finalize within the bounded wait window.

    When another process is already executing the same key (pending, status 0),
    we do NOT return 409 immediately; we wait up to ~5s (polling every 20ms with
    read-only connections) for it to finalize and replay the same 2xx.
    """
    # First attempt: try to atomically claim the slot.
    with db_session(db_path) as conn:
        try:
            conn.execute(
                "INSERT INTO idempotency_cache "
                "(tenant_id, idem_key, req_hash, status_code, response_json, created_at) "
                "VALUES (?, ?, ?, 0, '', ?)",
                (tenant_id, idem_key, req_hash, int(now_epoch)),
            )
            return ("MISS", None, None)
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT req_hash, status_code, response_json FROM idempotency_cache "
                "WHERE tenant_id = ? AND idem_key = ?",
                (tenant_id, idem_key),
            ).fetchone()

    # Slot already exists: evaluate it outside the write transaction.
    if row is None:
        return ("CONFLICT", 409, None)
    if row["req_hash"] != req_hash:
        return ("CONFLICT", 409, None)
    status = int(row["status_code"])
    if status != 0:
        raw = row["response_json"]
        return ("HIT", status, json.loads(raw) if raw else None)

    # In-flight pending: bounded wait for the executing worker to finalize.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        time.sleep(0.02)
        row = _read_idempotency_row(db_path, tenant_id, idem_key)
        if row is None:
            return ("CONFLICT", 409, None)
        if row["req_hash"] != req_hash:
            return ("CONFLICT", 409, None)
        status = int(row["status_code"])
        if status != 0:
            raw = row["response_json"]
            return ("HIT", status, json.loads(raw) if raw else None)
    return ("CONFLICT", 409, None)


def finalize_idempotency(
    db_path: str,
    tenant_id: str,
    idem_key: str,
    status_code: int,
    resp_obj: dict,
) -> None:
    """Persist the finalized (2xx) response for an idempotency key."""
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE idempotency_cache SET status_code = ?, response_json = ? "
            "WHERE tenant_id = ? AND idem_key = ?",
            (
                int(status_code),
                json.dumps(resp_obj, ensure_ascii=False),
                tenant_id,
                idem_key,
            ),
        )


def abort_idempotency(db_path: str, tenant_id: str, idem_key: str) -> None:
    """Drop an in-flight pending reservation so retries re-execute.

    Only removes a still-pending row (status_code = 0); a finalized response is
    never destroyed.
    """
    with db_session(db_path) as conn:
        conn.execute(
            "DELETE FROM idempotency_cache "
            "WHERE tenant_id = ? AND idem_key = ? AND status_code = 0",
            (tenant_id, idem_key),
        )
