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
    dt = datetime.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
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
    """提交网关业务任务或在途去重复用（支持传入 SQLite 连接或数据库路径以供多线程 Worker 调用）。"""
    is_write_biz = int(biz_code) in WRITE_BIZ_CODES
    with _SUBMIT_LOCK:
        owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
        conn = connect_db(conn_or_db) if owns_conn else conn_or_db
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (int(biz_code), str(dedup_key)),
            ).fetchone()

            if existing is not None:
                age_sec = (_parse_iso(now_iso) - _parse_iso(existing["created_at"])).total_seconds()
                # 写类 biz_code 严禁通过 force=True 绕过在途保护
                if (not is_write_biz) and force and age_sec >= stale_after_sec:
                    pass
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
    """清理超过保留期的历史已完结 biz_runs 记录（按 UTC 精确比较，严禁误删 status='running'）。"""
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute("SELECT run_id, created_at FROM biz_runs WHERE status != 'running'").fetchall()
    expired_ids = [r["run_id"] for r in rows if _parse_iso(r["created_at"]) < cutoff_dt]
    if not expired_ids:
        return 0
    placeholders = ",".join("?" for _ in expired_ids)
    cur = conn.execute(f"DELETE FROM biz_runs WHERE run_id IN ({placeholders})", tuple(expired_ids))
    conn.commit()
    return int(cur.rowcount or 0)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态（v1.6：仅以实时探活结果为准，不按 token_age_days 误报）。"""
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
