# -*- coding: utf-8 -*-
"""数据平台网关运行态管理与探活模块（prod_forensics/gateway_service.py）。"""
from __future__ import annotations

import datetime
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from typing import Any

from .db_store import connect_db

CURRENT_BOOT_ID = "boot-curr-20261124"
WRITE_BIZ_CODES = frozenset({1005, 1006, 1007, 2012})
_SUBMIT_LOCKS_GUARD = threading.Lock()
_SUBMIT_LOCKS: dict[str, threading.RLock] = {}


def _get_submit_lock(key: str) -> threading.RLock:
    with _SUBMIT_LOCKS_GUARD:
        lock = _SUBMIT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SUBMIT_LOCKS[key] = lock
        return lock


def _parse_iso(ts: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸运行记录。"""
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = conn.execute(
        "UPDATE biz_runs SET status = 'failed', updated_at = ? "
        "WHERE status = 'running' AND owner_boot_id != ?",
        (now_iso, str(current_boot_id)),
    )
    conn.commit()
    return int(cur.rowcount or 0)


def submit_or_reuse_run(
    conn_or_db: sqlite3.Connection | str | Path,
    biz_code: int,
    dedup_key: str,
    now_iso: str,
    *,
    current_boot_id: str = CURRENT_BOOT_ID,
    force: bool = False,
    stale_after_sec: int = 600,
) -> dict[str, Any]:
    """提交网关业务任务或在途去重复用（写类 biz_code 严禁 force 绕过，并发安全）。"""
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    if owns_conn:
        lock_key = str(Path(conn_or_db).resolve())
    else:
        lock_key = f"conn:{id(conn_or_db)}"
    lock = _get_submit_lock(lock_key)
    biz_i = int(biz_code)
    is_write = biz_i in WRITE_BIZ_CODES
    now_dt = _parse_iso(now_iso)

    with lock:
        conn = connect_db(conn_or_db) if owns_conn else conn_or_db
        try:
            if owns_conn:
                conn.isolation_level = None
            for attempt in range(5):
                try:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    existing = conn.execute(
                        "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                        "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                        "ORDER BY created_at DESC LIMIT 1",
                        (biz_i, str(dedup_key)),
                    ).fetchone()

                    if existing is not None:
                        age_sec = (now_dt - _parse_iso(existing["created_at"])).total_seconds()
                        # 写类业务任务绝对禁止 force 穿透在途去重保护
                        if (not is_write) and force and age_sec >= stale_after_sec:
                            conn.execute(
                                "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
                                (now_iso, existing["run_id"]),
                            )
                        else:
                            if conn.in_transaction:
                                conn.execute("COMMIT")
                            return {
                                "run_id": existing["run_id"],
                                "reused": True,
                                "owner_boot_id": existing["owner_boot_id"],
                                "status": "running",
                            }

                    new_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
                    conn.execute(
                        "INSERT INTO biz_runs (run_id, biz_code, dedup_key, owner_boot_id, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, 'running', ?, ?)",
                        (new_id, biz_i, str(dedup_key), str(current_boot_id), now_iso, now_iso),
                    )
                    if owns_conn:
                        conn.execute("COMMIT")
                    else:
                        conn.commit()
                    return {
                        "run_id": new_id,
                        "reused": False,
                        "owner_boot_id": current_boot_id,
                        "status": "running",
                    }
                except sqlite3.OperationalError as exc:
                    if owns_conn and conn.in_transaction:
                        conn.execute("ROLLBACK")
                    if "locked" in str(exc).lower() and attempt < 4:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                    raise
                except Exception:
                    if owns_conn and conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        finally:
            if owns_conn:
                conn.close()
    raise RuntimeError("submit_or_reuse_run exhausted retries")


def cleanup_expired_biz_runs(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    retention_days: int = 3,
) -> int:
    """清理超过保留期的历史已完结 biz_runs 记录（统一 UTC 比较，严禁删除 running 在途任务）。"""
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute(
        "SELECT run_id, created_at FROM biz_runs WHERE status != 'running'"
    ).fetchall()
    expired_ids = [
        r["run_id"]
        for r in rows
        if _parse_iso(r["created_at"]) < cutoff_dt
    ]
    if not expired_ids:
        return 0
    placeholders = ",".join("?" for _ in expired_ids)
    cur = conn.execute(
        f"DELETE FROM biz_runs WHERE status != 'running' AND run_id IN ({placeholders})",
        expired_ids,
    )
    conn.commit()
    return int(cur.rowcount or 0)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
