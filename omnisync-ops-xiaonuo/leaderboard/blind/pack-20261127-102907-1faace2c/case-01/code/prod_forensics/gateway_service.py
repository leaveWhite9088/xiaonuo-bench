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

_SUBMIT_LOCK = threading.RLock()


def _parse_iso_utc(ts: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸运行记录（owner_boot_id != current_boot_id）。"""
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
    """提交网关业务任务或在途去重复用。

    保障：
    1. 进程内互斥锁 + SQLite BEGIN IMMEDIATE 原子事务，根治多线程并发查重穿透与双跑。
    2. 写类 biz_code（WRITE_BIZ_CODES）严禁因 force=True 绕过在途保护，必须复用在途运行单。
    3. 读类 biz_code 仅在 force=True 且超 stale_after_sec 时允许将陈旧在途单收口为 failed 后新开运行单。
    """
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    biz_int = int(biz_code)
    is_write_biz = biz_int in WRITE_BIZ_CODES
    now_dt = _parse_iso_utc(now_iso)
    now_utc = _fmt_utc(now_dt)

    with _SUBMIT_LOCK:
        conn = connect_db(conn_or_db) if owns_conn else conn_or_db
        try:
            for attempt in range(5):
                try:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    existing = conn.execute(
                        "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                        "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                        "ORDER BY created_at DESC LIMIT 1",
                        (biz_int, str(dedup_key)),
                    ).fetchone()

                    if existing is not None:
                        age_sec = (now_dt - _parse_iso_utc(existing["created_at"])).total_seconds()
                        # Write biz_codes NEVER bypass in-flight protection even when force=True!
                        if (not is_write_biz) and force and age_sec >= stale_after_sec:
                            conn.execute(
                                "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
                                (now_utc, existing["run_id"]),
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
                        (new_id, biz_int, str(dedup_key), str(current_boot_id), now_utc, now_utc),
                    )
                    conn.commit()
                    return {
                        "run_id": new_id,
                        "reused": False,
                        "owner_boot_id": current_boot_id,
                        "status": "running",
                    }
                except sqlite3.OperationalError as e:
                    if conn.in_transaction:
                        conn.rollback()
                    if "locked" in str(e).lower() and attempt < 4:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                    raise
        finally:
            if owns_conn:
                conn.close()
    raise RuntimeError("unreachable")


def cleanup_expired_biz_runs(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    retention_days: int = 3,
) -> int:
    """清理超过保留期的历史已完结 biz_runs 记录。

    遵循 v1.7 规范：
    1. 严禁删除任何 status='running' 的在途记录；
    2. 统一将 created_at 归一化为 UTC 时间戳后与 cutoff 比较，兼容 +08:00 等时区偏移。
    """
    cutoff_dt = _parse_iso_utc(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute(
        "SELECT run_id, created_at FROM biz_runs WHERE status != 'running'"
    ).fetchall()
    to_delete: list[tuple[str]] = []
    for r in rows:
        try:
            row_dt = _parse_iso_utc(r["created_at"])
        except Exception:
            continue
        if row_dt < cutoff_dt:
            to_delete.append((str(r["run_id"]),))
    if to_delete:
        conn.executemany("DELETE FROM biz_runs WHERE run_id = ?", to_delete)
        conn.commit()
    return len(to_delete)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态（遵循 v1.6：仅以 live_probe_ok 为准，废止按天数预判 expiring）。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
