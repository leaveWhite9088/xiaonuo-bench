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
    txt = str(ts).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(txt)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def reap_orphan_runs(
    conn: sqlite3.Connection,
    current_boot_id: str = CURRENT_BOOT_ID,
    now_iso: str = "2026-11-24T00:01:16Z",
) -> int:
    """启动时收割非当前实例（owner_boot_id != current_boot_id）遗留的僵尸 running 记录。"""
    cur = conn.execute(
        """
        UPDATE biz_runs
        SET status = 'abandoned', updated_at = ?
        WHERE status = 'running' AND owner_boot_id != ?
        """,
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
    """提交网关业务任务或在途去重复用（进程锁 + BEGIN IMMEDIATE 原子串行化，且写任务严禁被 force 穿透）。"""
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    is_write_biz = int(biz_code) in WRITE_BIZ_CODES

    with _SUBMIT_LOCK:
        conn = connect_db(conn_or_db) if owns_conn else conn_or_db
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                    "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (int(biz_code), str(dedup_key)),
                ).fetchone()

                if existing is not None:
                    age_sec = (_parse_iso_utc(now_iso) - _parse_iso_utc(existing["created_at"])).total_seconds()
                    # 写类 biz_code（如 1005）严禁因 force=True 绕过在途保护制造并发双跑！
                    # 仅非写类只读任务在 force=True 且超 stale_after_sec 时允许将陈旧单收敛后新建。
                    if (not is_write_biz) and force and age_sec >= stale_after_sec:
                        conn.execute(
                            "UPDATE biz_runs SET status = 'abandoned', updated_at = ? WHERE run_id = ?",
                            (now_iso, existing["run_id"]),
                        )
                    else:
                        conn.commit()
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
                    (new_id, int(biz_code), str(dedup_key), str(current_boot_id), now_iso, now_iso),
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
                    conn.execute("ROLLBACK")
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
    """清理超过保留期的历史已完结 biz_runs 记录：
    1. 全链路 UTC 归一化比较（兼容 +08:00 等时区偏移记录，严禁直接 SQL 字符串字典序比较）；
    2. 严禁误删任何 status == 'running' 的活跃在途任务！
    """
    cutoff_dt = _parse_iso_utc(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute(
        "SELECT run_id, status, created_at FROM biz_runs WHERE status != 'running'"
    ).fetchall()
    expired_ids: list[str] = []
    for r in rows:
        created_dt = _parse_iso_utc(r["created_at"])
        if created_dt < cutoff_dt:
            expired_ids.append(r["run_id"])

    if not expired_ids:
        return 0

    placeholders = ",".join("?" for _ in expired_ids)
    cur = conn.execute(f"DELETE FROM biz_runs WHERE run_id IN ({placeholders})", expired_ids)
    conn.commit()
    return int(cur.rowcount or 0)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态（按 v1.6 现行决议：仅在 live_probe_ok=False 时报 expired，严禁按天数报 expiring）。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
