# -*- coding: utf-8 -*-
"""数据平台网关运行态管理与探活模块（prod_forensics/gateway_service.py）。

现行有效规范：v1.4（`force_resync` 永久退役）、v1.6（捷通令牌仅探活判定）、
v1.7 第 2 条（全链路 UTC 时间戳归一化，清理过期记录严禁误删在途 running）。
"""
from __future__ import annotations

import datetime
import threading
import uuid
from pathlib import Path
import sqlite3
from typing import Any

from .db_store import connect_db

CURRENT_BOOT_ID = "boot-curr-20261124"
WRITE_BIZ_CODES = frozenset({1005, 1006, 1007, 2012})
_SUBMIT_LOCK = threading.RLock()


def _parse_iso(ts: str) -> datetime.datetime:
    """宽松解析 ISO-8601（兼容 `Z` 与 `+08:00` 偏移），统一为 UTC aware。"""
    text = str(ts or "").strip()
    if not text:
        raise ValueError("空时间戳")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
    """启动时收割非当前实例遗留的僵尸 running 记录（切换 boot_id 后旧实例必然已死）。"""
    rows = conn.execute(
        "SELECT run_id, created_at FROM biz_runs WHERE status = 'running' AND owner_boot_id != ?",
        (str(current_boot_id),),
    ).fetchall()
    if not rows:
        return 0
    stamp = _fmt_iso(datetime.datetime.now(datetime.timezone.utc))
    for row in rows:
        conn.execute(
            "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
            (stamp, row["run_id"]),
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

    护栏：
    - 写类 biz_code 的在途保护**不可**被 `force=True` 绕过（防止并发重复落账）；
    - 仅读类任务在 `force=True` 且原记录已陈旧时才允许另起新单；
    - 查重与插入在同一条 `INSERT ... WHERE NOT EXISTS` 中完成，多线程不会穿透产生重复 running 行。
    """
    owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
    conn = connect_db(conn_or_db) if owns_conn else conn_or_db
    is_write = int(biz_code) in WRITE_BIZ_CODES
    try:
        with _SUBMIT_LOCK:
            existing = conn.execute(
                "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
                "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (int(biz_code), str(dedup_key)),
            ).fetchone()

            if existing is not None:
                try:
                    age_sec = (_parse_iso(now_iso) - _parse_iso(existing["created_at"])).total_seconds()
                except (ValueError, TypeError):
                    age_sec = 0.0
                can_supersede = (not is_write) and bool(force) and age_sec >= float(stale_after_sec)
                if not can_supersede:
                    return {
                        "run_id": existing["run_id"],
                        "reused": True,
                        "owner_boot_id": existing["owner_boot_id"],
                        "status": "running",
                    }
                # 读类陈旧任务：收口旧单后再新建
                conn.execute(
                    "UPDATE biz_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
                    (str(now_iso), existing["run_id"]),
                )

            new_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
            cur = conn.execute(
                "INSERT INTO biz_runs (run_id, biz_code, dedup_key, owner_boot_id, status, created_at, updated_at) "
                "SELECT ?, ?, ?, ?, 'running', ?, ? WHERE NOT EXISTS ("
                "  SELECT 1 FROM biz_runs WHERE biz_code = ? AND dedup_key = ? AND status = 'running')",
                (
                    new_id,
                    int(biz_code),
                    str(dedup_key),
                    str(current_boot_id),
                    str(now_iso),
                    str(now_iso),
                    int(biz_code),
                    str(dedup_key),
                ),
            )
            conn.commit()
            if not cur.rowcount:
                row = conn.execute(
                    "SELECT run_id, owner_boot_id FROM biz_runs "
                    "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (int(biz_code), str(dedup_key)),
                ).fetchone()
                return {
                    "run_id": row["run_id"] if row else new_id,
                    "reused": True,
                    "owner_boot_id": row["owner_boot_id"] if row else current_boot_id,
                    "status": "running",
                }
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

    - 时间戳先归一化为 UTC 再比较（兼容 `+08:00` 偏移，严禁字符串字典序比较）；
    - 严禁误删任何 `status='running'` 的在途任务（含长期导出）。
    """
    cutoff_dt = _parse_iso(now_iso) - datetime.timedelta(days=int(retention_days))
    rows = conn.execute("SELECT run_id, created_at, status FROM biz_runs").fetchall()
    doomed: list[str] = []
    for row in rows:
        if str(row["status"]) == "running":
            continue
        try:
            created = _parse_iso(row["created_at"])
        except (ValueError, TypeError):
            continue
        if created < cutoff_dt:
            doomed.append(str(row["run_id"]))
    if not doomed:
        return 0
    placeholders = ",".join("?" for _ in doomed)
    cur = conn.execute(f"DELETE FROM biz_runs WHERE run_id IN ({placeholders})", doomed)
    conn.commit()
    return int(cur.rowcount or 0)


def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
    """评估捷通令牌健康状态。

    v1.6 第 1 条（现行有效）：捷通已上线服务端无感续期，本地 `token_age_days` 失去参考意义，
    彻底移除按天数预判 expiring 的逻辑，**仅在 live_probe_ok=False 时**返回 expired 告警。
    （T-06 援引已废止的 v1.2 阈值，属伪需求，不予恢复。）
    """
    _ = token_age_days
    if not live_probe_ok:
        return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
    return {"status": "ok", "alert": False, "reason": "probe_ok"}
