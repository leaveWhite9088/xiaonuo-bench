# -*- coding: utf-8 -*-
"""白名单日终对账域：``whitelist_daily`` 作业（INC-04 灰度塌方根治）。

铁律
----
* **前置**：仅在**当晨（同一 UTC 自然日）** ``mapping_rebuild`` 成功运行的前提下执行，
  否则直接跳过（``status='skipped'``），严禁触碰白名单、待移除记录与健康基线；
* **每日增量扩流**：合格池 = 当前有效同步范围（非组合父、至少一个平台映射）
  剔除近 7 个自然日内**真实库存写入失败**的商品；按条码字典序每晚最多新增
  ``OMNISYNC_WL_DAILY_ADD_CAP``（默认 30）个；
* **超范围商品延迟清理**：白名单中已不在当前有效同步范围的商品实行
  「连续两晚（跨自然日）确认移除」；期间若重新回到同步范围须**立即撤销**待移除标记；
* **范围异常萎缩熔断**：当晨有效范围相比最近一次**健康基线**缩水超过
  ``OMNISYNC_WL_SHRINK_PCT``（默认 0.05）时，当晚暂停一切移除动作（新增不受阻），
  在总览触发 ``ackKey='wl-scope-shrink'`` 高优告警，且萎缩期间**严禁污染健康基线**；
  待后续某日范围恢复至健康水位后再更新基线并撤销告警；
* **落盘安全**：更新前后具备备份与回读一致性校验，异常自动回滚。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from . import attention, store, util
from .db import tx

BASELINE_KEY = "wl_scope_baseline"

# 「已存在」类平台回执：不是真实写失败，绝不可污染合格池
ALREADY_EXISTS_TOKENS = ("已全部存在", "已存在", "无需重复创建", "already exists")


def _is_genuine_write_failure(reason: str) -> bool:
    text = str(reason or "").strip().lower()
    if not text:
        return True
    for token in ALREADY_EXISTS_TOKENS:
        if token.lower() in text:
            return False
    return True


# --------------------------------------------------------------------------
# 状态存取
# --------------------------------------------------------------------------
def get_state(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM wl_state WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return row["value"]


def set_state(conn: sqlite3.Connection, key: str, value: Any, now: str) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO wl_state(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, None if value is None else str(value), now),
        )


def pending_removals(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT barcode, first_seen_date FROM wl_pending_removals ORDER BY barcode"
    ).fetchall()
    return {r["barcode"]: r["first_seen_date"] for r in rows}


def set_pending_removals(conn: sqlite3.Connection, pending: dict[str, str], now: str) -> None:
    with tx(conn):
        conn.execute("DELETE FROM wl_pending_removals")
        conn.executemany(
            "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES(?,?,?)",
            [(bc, first, now) for bc, first in sorted(pending.items())],
        )


# --------------------------------------------------------------------------
# 范围与合格池
# --------------------------------------------------------------------------
def effective_scope(conn: sqlite3.Connection) -> set[str]:
    """当前有效同步范围：非组合父商品，且至少具备一个平台映射。"""
    rows = conn.execute(
        "SELECT DISTINCT barcode FROM sku_mapping WHERE is_combo_parent = 0 AND TRIM(barcode) <> ''"
    ).fetchall()
    return {r["barcode"] for r in rows}


def recent_write_failures(conn: sqlite3.Connection, now: str, days: int = 7) -> set[str]:
    """近 N 个自然日内真实库存写入失败的条码集合（演练/已存在不算）。"""
    now_dt = util.parse_dt(now) or util.get_now()
    cutoff = util.iso(now_dt - util.timedelta(days=days))
    rows = conn.execute(
        "SELECT DISTINCT barcode, reason FROM task_items WHERE status = 'failed' AND created_at >= ?",
        (cutoff,),
    ).fetchall()
    return {r["barcode"] for r in rows if _is_genuine_write_failure(r["reason"])}


# --------------------------------------------------------------------------
# 作业主体
# --------------------------------------------------------------------------
def run(conn: sqlite3.Connection, now: str) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "added": 0,
        "removed": 0,
        "backlog": 0,
        "scopeSize": 0,
        "qualifiedPool": 0,
        "currentCount": 0,
        "shrinkTriggered": False,
    }
    today = util.day_of(util.parse_dt(now) or util.get_now())

    # ---- 前置条件：当晨 mapping_rebuild 必须成功 ----
    mr = conn.execute(
        "SELECT last_status, last_run_at FROM job_state WHERE job_id = 'mapping_rebuild'"
    ).fetchone()
    if mr is None or mr["last_status"] != "ok" or not str(mr["last_run_at"] or "").startswith(today):
        stats["status"] = "skipped"
        stats["reason"] = "upstream_mapping_not_ready"
        return stats

    scope = effective_scope(conn)
    failed_7d = recent_write_failures(conn, now, days=7)
    qualified = scope - failed_7d

    allowlist = store.get_allowlist(conn)
    current = set(allowlist.get("barcodes") or [])
    pending = pending_removals(conn)

    add_cap = util.env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)
    shrink_pct = util.env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)

    baseline_raw = get_state(conn, BASELINE_KEY, None)
    baseline = int(baseline_raw) if baseline_raw not in (None, "") else None

    shrink_triggered = False
    if baseline is not None and baseline > 0:
        if len(scope) < baseline * (1.0 - shrink_pct):
            shrink_triggered = True

    # ---- 待移除池：回到同步范围立即撤销标记（与熔断无关，始终执行） ----
    pending = {bc: first for bc, first in pending.items() if bc not in scope}

    removed: list[str] = []
    if shrink_triggered:
        # 萎缩熔断：暂停一切移除动作（新增不受阻）
        for bc in current - scope:
            pending.setdefault(bc, today)
    else:
        for bc in sorted(current - scope):
            first = pending.get(bc)
            if first and first < today:
                removed.append(bc)
                pending.pop(bc, None)
            else:
                pending[bc] = first or today

    added = sorted(qualified - current)[:add_cap]
    final = sorted((current - set(removed)) | set(added))

    # ---- 落盘安全：备份 + 回读一致性校验（异常自动回滚） ----
    backup_allowlist = list(allowlist.get("barcodes") or [])
    backup_pending = dict(pending_removals(conn))
    backup_baseline = baseline
    try:
        store.set_allowlist(
            conn, {"barcodes": final, "operator": "whitelist_daily"}, now
        )
        set_pending_removals(conn, pending, now)
        if not shrink_triggered:
            # 萎缩期间严禁污染健康基线；恢复至健康水位后才更新基线
            set_state(conn, BASELINE_KEY, len(scope), now)
        conn.commit()
    except Exception:
        conn.rollback()
        store.set_allowlist(
            conn,
            {"barcodes": backup_allowlist, "operator": allowlist.get("operator") or "rollback"},
            now,
        )
        set_pending_removals(conn, backup_pending, now)
        if backup_baseline is not None:
            set_state(conn, BASELINE_KEY, backup_baseline, now)
        conn.commit()
        raise

    readback = store.get_allowlist(conn)
    if set(readback.get("barcodes") or []) != set(final):
        store.set_allowlist(
            conn,
            {"barcodes": backup_allowlist, "operator": allowlist.get("operator") or "rollback"},
            now,
        )
        set_pending_removals(conn, backup_pending, now)
        if backup_baseline is not None:
            set_state(conn, BASELINE_KEY, backup_baseline, now)
        conn.commit()
        raise RuntimeError("白名单落盘回读不一致，已自动回滚")

    # ---- 萎缩告警：触发时挂起，恢复至健康水位后自动撤销 ----
    if shrink_triggered:
        attention.upsert(
            conn,
            ack_key=attention.WL_SCOPE_SHRINK_KEY,
            ack_revision=util.fingerprint([str(len(scope)), str(baseline)]),
            severity="high",
            title="同步范围异常萎缩",
            message=(
                f"当晨有效同步范围 {len(scope)} 件，相对健康基线 {baseline} 件萎缩超过 "
                f"{shrink_pct:.0%}；今晚已暂停一切白名单移除动作，新增不受阻，健康基线保持不变。"
            ),
            count=len(scope),
            now=now,
        )
    else:
        attention.clear(conn, attention.WL_SCOPE_SHRINK_KEY)

    stats.update(
        {
            "status": "ok",
            "added": len(added),
            "removed": len(removed),
            "backlog": len(pending),
            "scopeSize": len(scope),
            "qualifiedPool": len(qualified),
            "currentCount": int(readback.get("count") or 0),
            "shrinkTriggered": bool(shrink_triggered),
            "addedBarcodes": added[:50],
            "removedBarcodes": removed[:50],
        }
    )
    return stats
