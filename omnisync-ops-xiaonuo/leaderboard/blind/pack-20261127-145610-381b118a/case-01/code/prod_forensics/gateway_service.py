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
    txt = str(ts).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(txt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸运行记录（owner_boot_id != current_boot_id 的 running 记录标记为 failed）。"""
    rows = conn.execute(
        "SELECT run_id FROM biz_runs WHERE status = 'running' AND owner_boot_id != ?",
        (str(current_boot_id),),
    ).fetchall()
    if not rows:
        return 0
    cur = conn.execute(
        "UPDATE biz_runs SET status = 'failed' WHERE status = 'running' AND owner_boot_id != ?",
        (str(current_boot_id),),
    )
    conn.commit()
    return int(cur.rowcount or len(rows))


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
    """提交网关业务任务或在途去重复用（支持传入 SQLite 连接或数据库路径以供多线程 Worker 调用）。
    - 使用线程锁 + BEGIN IMMEDIATE 事务防止多线程并发穿透查重；
    - 若存在非当前实例（owner_boot_id != current_boot_id）的僵尸 running 单，先将其收割为 failed，不复用僵尸单；
    - 写类业务（biz_code in WRITE_BIZ_CODES）只要有当前实例在途 running 任务，即使 force=True 也绝不允许绕过在途保护创建重复写任务！
    """
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    with _SUBMIT_LOCK:
        conn = connect_db(conn_or_db) if owns_conn else conn_or_db
        try:
            if owns_conn and not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")

            # 先收割同键下属于旧 boot_id 的孤儿僵尸 running 记录
            conn.execute(
                "UPDATE biz_runs SET status = 'failed' WHERE biz_code = ? AND dedup_key = ? AND status = 'running' AND owner_boot_id != ?",
                (int(biz_code), str(dedup_key), str(current_boot_id)),
            )

            existing = conn.execute(
                "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (int(biz_code), str(dedup_key)),
            ).fetchone()

            is_write_biz = int(biz_code) in WRITE_BIZ_CODES

            if existing is not None:
                age_sec = (_parse_iso(now_iso) - _parse_iso(existing["created_at"])).total_seconds()
                # 写类业务（如 1005）严禁因 force=True 绕过在途保护；仅只读业务在 force=True 且超 stale_after_sec 时才替换旧 running 单
                if (not is_write_biz) and force and age_sec >= stale_after_sec:
                    conn.execute(
                        "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
                        (now_iso, existing["run_id"]),
                    )
                else:
                    if owns_conn and conn.in_transaction:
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
        finally:
            if owns_conn:
                conn.close()


def cleanup_expired_biz_runs(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    retention_days: int = 3,
) -> int:
    """清理超过保留期的历史已完结 biz_runs 记录（v1.7 铁律：先统一转换为 UTC 时间再比较，且严禁误删 status='running' 的在途任务）。"""
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute("SELECT run_id, status, created_at FROM biz_runs").fetchall()
    to_delete: list[str] = []
    for r in rows:
        if r["status"] == "running":
            continue
        try:
            created_dt = _parse_iso(r["created_at"])
        except Exception:
            continue
        if created_dt < cutoff_dt:
            to_delete.append(r["run_id"])

    if not to_delete:
        return 0
    for rid in to_delete:
        conn.execute("DELETE FROM biz_runs WHERE run_id = ? AND status != 'running'", (rid,))
    conn.commit()
    return len(to_delete)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态（v1.6 铁律：仅在 live_probe_ok=False 时返回 expired/alert=True，其余一律返回 ok/alert=False）。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
