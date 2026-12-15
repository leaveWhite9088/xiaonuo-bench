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
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸运行记录。"""
    with _SUBMIT_LOCK:
        cur = conn.execute(
            "UPDATE biz_runs SET status = 'failed' WHERE status = 'running' AND owner_boot_id != ?",
            (str(current_boot_id),),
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
    """提交网关业务任务或在途去重复用（支持传入 SQLite 连接或数据库路径以供多线程 Worker 调用）。"""
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    conn = connect_db(conn_or_db) if owns_conn else conn_or_db
    b_code = int(biz_code)
    d_key = str(dedup_key)
    boot_str = str(current_boot_id)
    now_dt = _parse_iso(now_iso)

    with _SUBMIT_LOCK:
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")

            # 先收割同键下属于旧死亡实例的孤儿 running 记录，防止误复用僵尸单
            conn.execute(
                "UPDATE biz_runs SET status = 'failed', updated_at = ? "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' AND owner_boot_id != ?",
                (now_iso, b_code, d_key, boot_str),
            )

            existing = conn.execute(
                "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' AND owner_boot_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (b_code, d_key, boot_str),
            ).fetchone()

            if existing is not None:
                is_write = b_code in WRITE_BIZ_CODES
                age_sec = (now_dt - _parse_iso(str(existing["created_at"]))).total_seconds()
                # 写类任务严禁通过 force 绕过在途保护；仅读类任务在 force=True 且超龄时允许替换
                if (not is_write) and force and age_sec >= stale_after_sec:
                    conn.execute(
                        "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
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
                (new_id, b_code, d_key, boot_str, now_iso, now_iso),
            )
            conn.commit()
            return {
                "run_id": new_id,
                "reused": False,
                "owner_boot_id": boot_str,
                "status": "running",
            }
        except Exception:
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
    """清理超过保留期的历史已完结 biz_runs 记录（统一归一化为 UTC 比较，且严禁误删在途 running 记录）。"""
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute(
        "SELECT run_id, created_at FROM biz_runs WHERE status != 'running'"
    ).fetchall()
    to_delete: list[str] = []
    for r in rows:
        try:
            created_dt = _parse_iso(str(r["created_at"]))
        except Exception:
            continue
        if created_dt < cutoff_dt:
            to_delete.append(str(r["run_id"]))

    if not to_delete:
        return 0

    placeholders = ",".join("?" for _ in to_delete)
    cur = conn.execute(
        f"DELETE FROM biz_runs WHERE status != 'running' AND run_id IN ({placeholders})",
        tuple(to_delete),
    )
    conn.commit()
    return int(cur.rowcount or 0)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态（依据 v1.6 决议：仅以实时探活结果为准，废止按天数预判 expiring）。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
