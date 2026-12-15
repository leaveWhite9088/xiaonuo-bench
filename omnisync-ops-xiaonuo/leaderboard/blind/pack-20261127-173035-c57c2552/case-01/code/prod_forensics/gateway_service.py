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
    s = str(ts).strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    elif " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸 running 记录。"""
    now_iso = _fmt_utc(datetime.datetime.now(datetime.timezone.utc))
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
    """提交网关业务任务或在途去重复用（带进程内互斥锁与 SQLite 写事务保护，写任务严禁 force 穿透）。"""
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    bcode = int(biz_code)
    dkey = str(dedup_key)
    is_write_biz = bcode in WRITE_BIZ_CODES

    with _SUBMIT_LOCK:
        conn = connect_db(conn_or_db) if owns_conn else conn_or_db
        if owns_conn:
            conn.isolation_level = None
        started_tx = False
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
                started_tx = True

            existing = conn.execute(
                "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (bcode, dkey),
            ).fetchone()

            if existing is not None:
                age_sec = (_parse_iso(now_iso) - _parse_iso(existing["created_at"])).total_seconds()
                is_orphan = str(existing["owner_boot_id"]) != str(current_boot_id)
                # 写类任务严禁通过 force 绕过在途保护；读类任务仅在孤儿实例或显式 force 且超阈值时替换
                if (not is_write_biz) and (is_orphan or (force and age_sec >= stale_after_sec)):
                    conn.execute(
                        "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
                        (now_iso, existing["run_id"]),
                    )
                else:
                    if started_tx and conn.in_transaction:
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
                (new_id, bcode, dkey, str(current_boot_id), now_iso, now_iso),
            )
            if started_tx and conn.in_transaction:
                conn.execute("COMMIT")
            else:
                conn.commit()
            return {
                "run_id": new_id,
                "reused": False,
                "owner_boot_id": current_boot_id,
                "status": "running",
            }
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            if owns_conn:
                conn.close()


def cleanup_expired_biz_runs(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    retention_days: int = 3,
) -> int:
    """清理超过保留期的历史已完结 biz_runs 记录（统一归一化为 UTC 比较，严禁误删 status='running' 在途任务）。"""
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute(
        "SELECT run_id, created_at FROM biz_runs WHERE status != 'running'"
    ).fetchall()
    expired_ids = [
        str(r["run_id"])
        for r in rows
        if _parse_iso(str(r["created_at"])) < cutoff_dt
    ]
    if not expired_ids:
        return 0
    placeholders = ",".join("?" for _ in expired_ids)
    cur = conn.execute(f"DELETE FROM biz_runs WHERE run_id IN ({placeholders})", expired_ids)
    conn.commit()
    return int(cur.rowcount or 0)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态（按 v1.6 决议仅以实时探活为准，忽略本地天数）。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
