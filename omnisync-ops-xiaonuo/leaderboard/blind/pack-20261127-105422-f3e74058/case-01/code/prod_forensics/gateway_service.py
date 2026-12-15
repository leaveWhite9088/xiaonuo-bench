# -*- coding: utf-8 -*-
"""数据平台网关运行态管理与探活模块（prod_forensics/gateway_service.py）。"""
from __future__ import annotations

import datetime
from pathlib import Path
import sqlite3
import threading
import uuid
from typing import Any

from .db_store import connect_db

CURRENT_BOOT_ID = "boot-curr-20261124"
WRITE_BIZ_CODES = frozenset({1005, 1006, 1007, 2012})
_SUBMIT_LOCK = threading.RLock()


def _parse_iso(ts: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = conn.execute(
        "UPDATE biz_runs SET status='failed',updated_at=? WHERE status='running' AND owner_boot_id<>?",
        (now, str(current_boot_id)),
    )
    conn.commit()
    return int(cur.rowcount or 0)


def submit_or_reuse_run(conn_or_db: sqlite3.Connection | str | Path, biz_code: int, dedup_key: str,
                        now_iso: str, *, current_boot_id: str = CURRENT_BOOT_ID, force: bool = False,
                        stale_after_sec: int = 600) -> dict[str, Any]:
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    conn = connect_db(conn_or_db) if owns_conn else conn_or_db
    try:
        with _SUBMIT_LOCK:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_biz_runs_running ON biz_runs(biz_code,dedup_key) WHERE status='running'")
            existing = conn.execute(
                "SELECT run_id,owner_boot_id,status,created_at FROM biz_runs WHERE biz_code=? AND dedup_key=? AND status='running' ORDER BY created_at DESC LIMIT 1",
                (int(biz_code), str(dedup_key)),
            ).fetchone()
            if existing is not None:
                age_sec = (_parse_iso(now_iso) - _parse_iso(existing["created_at"])).total_seconds()
                may_supersede = force and int(biz_code) not in WRITE_BIZ_CODES and age_sec >= stale_after_sec
                if not may_supersede:
                    conn.commit()
                    return {"run_id": existing["run_id"], "reused": True,
                            "owner_boot_id": existing["owner_boot_id"], "status": "running"}
                conn.execute("UPDATE biz_runs SET status='failed',updated_at=? WHERE run_id=?", (now_iso, existing["run_id"]))
            new_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
            conn.execute(
                "INSERT INTO biz_runs(run_id,biz_code,dedup_key,owner_boot_id,status,created_at,updated_at) VALUES(?,?,?,?,'running',?,?)",
                (new_id, int(biz_code), str(dedup_key), str(current_boot_id), now_iso, now_iso),
            )
            conn.commit()
            return {"run_id": new_id, "reused": False, "owner_boot_id": current_boot_id, "status": "running"}
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        if owns_conn:
            conn.close()


def cleanup_expired_biz_runs(conn: sqlite3.Connection, now_iso: str, *, retention_days: int = 3) -> int:
    cutoff = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    expired = []
    for row in conn.execute("SELECT run_id,created_at FROM biz_runs WHERE status<>'running'"):
        if _parse_iso(row["created_at"]) < cutoff:
            expired.append(row["run_id"])
    if expired:
        conn.executemany("DELETE FROM biz_runs WHERE run_id=? AND status<>'running'", [(x,) for x in expired])
    conn.commit()
    return len(expired)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
