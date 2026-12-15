# -*- coding: utf-8 -*-
"""数据平台网关运行态管理与探活模块（prod_forensics/gateway_service.py）。

修复要点
--------
* **孤儿运行收割（T-07）**：``reap_orphan_runs`` 原实现恒返回 0，网关 OOM 重启切换
  ``boot_id`` 后旧实例遗留的 ``running`` 记录永久卡死，同键读请求一直复用僵尸单。
  现按「非当前 boot 且仍在 running」精确收割并回填终态。
* **并发穿透与写任务在途保护（T-07）**：``submit_or_reuse_run`` 原实现先查后插，
  多线程并发同键提交会插入多条 running 写任务；且 ``force=True`` 连写类 biz_code
  也能绕过去重。现改为 ``BEGIN IMMEDIATE`` 事务内查-插（写事务串行化），
  且写类 biz_code 一律受在途保护约束。
* **时区归一（v1.7 §2）**：``created_at`` 可能带 ``+08:00`` 偏移，过期比较与存活期
  计算必须先归一到 UTC，严禁直接对字符串做字典序比较。
* **清理不得误删在途任务（v1.7 §2）**：``cleanup_expired_biz_runs`` 原实现按原始字符串
  比较，既漏掉了带偏移的历史记录，又误匹配并删除了 ``status='running'`` 的在途长导出。
* **捷通令牌健康（v1.6 §1，现行有效）**：彻底移除按 ``token_age_days`` 预判 ``expiring``
  的逻辑，仅在 ``live_probe_ok=False`` 时返回 ``expired``/告警。
"""
from __future__ import annotations

import datetime
from pathlib import Path
import sqlite3
import uuid
from typing import Any

from .db_store import connect_db

CURRENT_BOOT_ID = "boot-curr-20261124"
WRITE_BIZ_CODES = frozenset({1005, 1006, 1007, 2012})
TERMINAL_STATUSES = ("done", "failed", "abandoned", "cancelled")


def _parse_iso(ts: str) -> datetime.datetime:
    """把任意 ISO-8601（含 ``Z`` / ``+08:00`` 偏移）归一为带时区的 UTC 时间。"""
    text = str(ts or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸运行记录。"""
    rows = conn.execute(
        "SELECT run_id, created_at FROM biz_runs WHERE status = 'running' AND owner_boot_id <> ?",
        (str(current_boot_id),),
    ).fetchall()
    if not rows:
        return 0
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            conn.execute(
                "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ? AND status = 'running'",
                (now_iso, row["run_id"]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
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

    并发安全：查重与插入必须落在同一个 ``BEGIN IMMEDIATE`` 写事务内（SQLite 写事务串行化），
    否则多线程同键并发提交会穿透查重、插入多条 running 写任务。

    在途保护：写类 biz_code（``WRITE_BIZ_CODES``）**一律**受在途约束，
    ``force=True`` 只对只读类放行（超时后另起新 run），绝不允许写任务绕过在途保护造成双跑。
    """
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    conn = connect_db(conn_or_db) if owns_conn else conn_or_db
    try:
        biz = int(biz_code)
        is_write_biz = biz in WRITE_BIZ_CODES
        now_dt = _parse_iso(now_iso)
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (biz, str(dedup_key)),
            ).fetchone()

            if existing is not None:
                age_sec = (now_dt - _parse_iso(existing["created_at"])).total_seconds()
                stale = age_sec >= float(stale_after_sec)
                may_force = bool(force) and stale and not is_write_biz
                if not may_force:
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
                (new_id, biz, str(dedup_key), str(current_boot_id), now_iso, now_iso),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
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
    """清理超过保留期的历史已完结 biz_runs 记录。

    v1.7 §2：``created_at`` 可能带时区偏移，必须先归一到 UTC 再比较；
    且**严禁误删任何 ``status='running'`` 的在途任务**（原实现会把在途长导出一起删掉）。
    """
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute(
        "SELECT run_id, created_at, status FROM biz_runs WHERE status <> 'running'"
    ).fetchall()
    doomed = []
    for row in rows:
        try:
            created_dt = _parse_iso(row["created_at"])
        except (TypeError, ValueError):
            continue
        if created_dt < cutoff_dt:
            doomed.append(row["run_id"])
    if not doomed:
        return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for run_id in doomed:
            conn.execute("DELETE FROM biz_runs WHERE run_id = ? AND status <> 'running'", (run_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(doomed)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态。

    v1.6 §1（现行有效，废止 v1.2 §1）：捷通已上线服务端无感续期，客户端本地
    ``token_age_days`` 已失去参考意义，**彻底移除**按天数预判 ``expiring`` 的逻辑；
    仅在 ``live_probe_ok=False`` 时返回 ``status='expired', alert=True``。
    """
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
