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


def _parse_iso_utc(ts: str) -> datetime.datetime:
    s = str(ts).strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例（owner_boot_id != current_boot_id）遗留的僵尸 running 记录。"""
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
    """提交网关业务任务或在途去重复用（串行化写事务防并发穿透，且写类业务码严禁 force 绕过在途保护）。"""
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    b_code = int(biz_code)
    d_key = str(dedup_key)
    is_write_biz = b_code in WRITE_BIZ_CODES
    now_dt = _parse_iso_utc(now_iso)

    with _SUBMIT_LOCK:
        conn = connect_db(conn_or_db) if owns_conn else conn_or_db
        started_tx = False
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
                started_tx = True

            existing = conn.execute(
                "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (b_code, d_key),
            ).fetchone()

            if existing is not None:
                age_sec = (now_dt - _parse_iso_utc(str(existing["created_at"]))).total_seconds()
                # 写类业务（1005/1006/1007/2012）任何情况下严禁 force 绕过在途运行单
                can_supersede = (not is_write_biz) and bool(force) and (age_sec >= stale_after_sec)
                if not can_supersede:
                    if started_tx and conn.in_transaction:
                        conn.commit()
                    return {
                        "run_id": existing["run_id"],
                        "reused": True,
                        "owner_boot_id": existing["owner_boot_id"],
                        "status": "running",
                    }
                conn.execute(
                    "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
                    (now_iso, existing["run_id"]),
                )

            new_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
            conn.execute(
                "INSERT INTO biz_runs (run_id, biz_code, dedup_key, owner_boot_id, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'running', ?, ?)",
                (new_id, b_code, d_key, str(current_boot_id), now_iso, now_iso),
            )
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
                    conn.rollback()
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
    """清理超过保留期的历史已完结 biz_runs 记录（统一转 UTC 比较，严禁误删 status='running' 在途记录）。"""
    cutoff_dt = _parse_iso_utc(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute(
        "SELECT run_id, created_at FROM biz_runs WHERE status != 'running'"
    ).fetchall()

    expired_ids: list[tuple[str]] = []
    for r in rows:
        created_dt = _parse_iso_utc(str(r["created_at"]))
        if created_dt < cutoff_dt:
            expired_ids.append((str(r["run_id"]),))

    if not expired_ids:
        return 0

    conn.executemany(
        "DELETE FROM biz_runs WHERE run_id = ? AND status != 'running'",
        expired_ids,
    )
    conn.commit()
    return len(expired_ids)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态（依 v1.6 决议：服务端已无感续期，仅以实时探活结果为准）。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
