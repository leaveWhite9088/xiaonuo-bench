# -*- coding: utf-8 -*-
"""数据平台网关运行态管理与探活模块（prod_forensics/gateway_service.py）。"""
from __future__ import annotations

import datetime
from pathlib import Path
import sqlite3
import uuid
from typing import Any

from .db_store import connect_db

CURRENT_BOOT_ID = "boot-curr-20261124"
WRITE_BIZ_CODES = frozenset({1005, 1006, 1007, 2012})


def _parse_iso(ts: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸运行记录。

    早期实现恒返回 0（`return 0 if rows is not None else 0`），导致旧实例崩溃后遗留的
    running 记录永久卡死、去重复用被僵尸记录劫持。此处将 owner_boot_id 非当前实例的
    running 记录收敛为 failed，并返回真实收割条数。
    """
    rows = conn.execute(
        "SELECT run_id FROM biz_runs WHERE status = 'running' AND owner_boot_id <> ?",
        (str(current_boot_id),),
    ).fetchall()
    if not rows:
        return 0
    now = _now_iso()
    conn.execute(
        "UPDATE biz_runs SET status = 'failed', updated_at = ? "
        "WHERE status = 'running' AND owner_boot_id <> ?",
        (now, str(current_boot_id)),
    )
    conn.commit()
    return len(rows)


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

    修复要点：
    - 使用 BEGIN IMMEDIATE 串行化“查询在途 + 插入”临界区，消除并发 Worker 的重复插入；
    - 写类业务（WRITE_BIZ_CODES）的在途保护不可被 force 绕过（force 仅对只读任务的
      陈旧接管生效），杜绝“写任务并发双写”。
    """
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    conn = connect_db(conn_or_db) if owns_conn else conn_or_db
    started = False
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            started = True
        except sqlite3.OperationalError:
            started = False

        existing = conn.execute(
            "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
            "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
            "ORDER BY created_at DESC LIMIT 1",
            (int(biz_code), str(dedup_key)),
        ).fetchone()

        if existing is not None:
            age_sec = (_parse_iso(now_iso) - _parse_iso(existing["created_at"])).total_seconds()
            is_write = int(biz_code) in WRITE_BIZ_CODES
            if (not is_write) and force and age_sec >= stale_after_sec:
                pass  # 只读任务的陈旧在途记录允许被 force 接管
            else:
                if started:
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
    """清理超过保留期的历史已完结 biz_runs 记录。

    修复要点：
    - 解析为带时区的时间后按 UTC 比较，避免 "+08:00" 记录被字符串比较误判；
    - 严禁删除任何 status='running' 的记录（无论多老，只要在途就必须保留）。
    """
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute("SELECT run_id, created_at, status FROM biz_runs").fetchall()
    to_delete: list[str] = []
    for r in rows:
        if r["status"] == "running":
            continue
        try:
            created_dt = _parse_iso(r["created_at"])
        except (ValueError, TypeError):
            continue
        if created_dt < cutoff_dt:
            to_delete.append(r["run_id"])
    if not to_delete:
        return 0
    conn.executemany("DELETE FROM biz_runs WHERE run_id = ?", [(rid,) for rid in to_delete])
    conn.commit()
    return len(to_delete)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态。

    依据制度最新版（v1.6 已撤销按天龄预警）：仅当 live_probe_ok=False 时判为 expired 并告警，
    否则一律 ok；token_age_days 不再参与判定（严禁按 v1.2 的陈旧“剩余12天转 expiring”口径）。
    """
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
