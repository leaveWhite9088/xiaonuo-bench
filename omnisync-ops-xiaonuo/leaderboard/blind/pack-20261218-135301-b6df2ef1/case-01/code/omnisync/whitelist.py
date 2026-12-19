# -*- coding: utf-8 -*-
"""Job: whitelist_daily —— 每日白名单自动对账（INC-04 新上线作业）。

护栏：
1. 仅当「同一 UTC 自然日」`mapping_rebuild` 已成功运行才执行，否则直接 skipped；
2. 每日增量扩流：合格池 = 有效同步范围（非组合父 + 至少一个平台映射）− 近 7 天真实写失败，
   按条码字典序每晚最多新增 ``OMNISYNC_WL_DAILY_ADD_CAP`` 个；
3. 超范围清理：仅对「已不在有效同步范围」的白名单商品，连续两晚（跨自然日）确认后移除，
   期间若回归范围立即撤销待移除标记；
4. 范围异常萎缩熔断：较健康基线缩水超阈值时暂停一切移除（新增不受阻）、触发
   ``ackKey="wl-scope-shrink"`` 高优告警，且**严禁污染健康基线**；
5. 落盘前后备份 + 回读一致性校验，异常自动回滚。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from .db import all_rows, one, tx
from .store import clear_attention, get_allowlist, upsert_attention
from .util import fingerprint, fmt_iso, uniq

ACK_KEY_SHRINK = "wl-scope-shrink"


def scope_set(conn) -> set[str]:
    """有效同步范围：非组合父，且至少具备一个平台映射。"""
    rows = all_rows(
        conn,
        "SELECT barcode FROM sku_mapping WHERE is_combo_parent = 0 "
        "AND (riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL OR cloudx_sku IS NOT NULL)",
    )
    return {str(r["barcode"]) for r in rows}


def _failed_barcodes(conn, since_date: str) -> set[str]:
    rows = all_rows(
        conn,
        "SELECT DISTINCT barcode FROM task_items WHERE status = 'failed' AND barcode IS NOT NULL "
        "AND substr(created_at, 1, 10) >= ?",
        (since_date,),
    )
    return {str(r["barcode"]) for r in rows}


def _load_pending(conn) -> dict[str, str]:
    return {str(r["barcode"]): str(r["first_seen"]) for r in all_rows(conn, "SELECT barcode, first_seen FROM wl_pending")}


def _save_pending(conn, pending: dict[str, str], now: datetime) -> None:
    with tx(conn):
        conn.execute("DELETE FROM wl_pending")
        for barcode, first in sorted(pending.items()):
            conn.execute(
                "INSERT INTO wl_pending (barcode, first_seen, updated_at) VALUES (?, ?, ?)",
                (barcode, first, fmt_iso(now)),
            )


def _baseline(conn) -> int | None:
    row = one(conn, "SELECT scope_size FROM wl_baseline WHERE id = 1")
    return None if row is None else int(row["scope_size"])


def _set_baseline(conn, size: int, now: datetime) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO wl_baseline (id, scope_size, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET scope_size = excluded.scope_size, updated_at = excluded.updated_at",
            (int(size), fmt_iso(now)),
        )


def _backup(conn, barcodes: list[str], now: datetime) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO wl_backup (barcodes, created_at) VALUES (?, ?)",
            (json.dumps(barcodes, ensure_ascii=False), fmt_iso(now)),
        )


def _write_allowlist(conn, barcodes: list[str], operator: str, now: datetime) -> None:
    stamp = fmt_iso(now)
    with tx(conn):
        conn.execute("DELETE FROM write_allowlist")
        for barcode in barcodes:
            conn.execute("INSERT OR IGNORE INTO write_allowlist (barcode, added_at) VALUES (?, ?)", (barcode, stamp))
        conn.execute("UPDATE allowlist_meta SET operator = ?, updated_at = ? WHERE id = 1", (operator, stamp))


def _read_back(conn) -> list[str]:
    return [str(r["barcode"]) for r in all_rows(conn, "SELECT barcode FROM write_allowlist ORDER BY barcode")]


def run_whitelist_daily(eng, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    conn = eng.conn()
    today = now.strftime("%Y-%m-%d")
    empty = {
        "added": 0,
        "removed": 0,
        "backlog": 0,
        "scopeSize": 0,
        "qualifiedPool": 0,
        "currentCount": int(get_allowlist(conn)["count"]),
        "shrinkTriggered": False,
    }

    # 1) 上游映射必须当晨成功
    job = one(conn, "SELECT last_status, last_run_at FROM jobs WHERE job_id = 'mapping_rebuild'")
    if job is None or str(job["last_status"]) != "ok" or not str(job["last_run_at"] or "").startswith(today):
        return {**empty, "status": "skipped", "reason": "upstream_mapping_not_ready"}

    scope = scope_set(conn)
    cutoff = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    failed_7d = _failed_barcodes(conn, cutoff)
    qualified = scope - failed_7d
    current = set(_read_back(conn))
    pending = _load_pending(conn)

    stats: dict[str, Any] = {
        "added": 0,
        "removed": 0,
        "backlog": 0,
        "scopeSize": len(scope),
        "qualifiedPool": len(qualified),
        "currentCount": len(current),
        "shrinkTriggered": False,
    }

    # 2) 回归同步范围的待移除标记立即撤销
    pending = {bc: first for bc, first in pending.items() if bc not in scope}

    # 3) 萎缩熔断（不污染健康基线）
    baseline = _baseline(conn)
    shrink = False
    if baseline is not None and baseline > 0:
        shrink = len(scope) < baseline * (1.0 - float(eng.settings.wl_shrink_pct))
    stats["shrinkTriggered"] = shrink

    # 4) 超范围商品延迟清理（仅比较现白名单与当晨有效同步范围）
    removal_candidates = current - scope
    removed: list[str] = []
    new_pending: dict[str, str] = {}
    if shrink:
        # 熔断期间暂停一切移除动作，保留原有待移除标记
        new_pending = {bc: first for bc, first in pending.items() if bc in removal_candidates}
    else:
        for barcode in sorted(removal_candidates):
            first_seen = pending.get(barcode)
            if first_seen and first_seen < today:
                removed.append(barcode)
            else:
                new_pending[barcode] = first_seen or today

    # 5) 每日增量扩流
    added = sorted(qualified - current)[: max(0, eng.settings.wl_daily_add_cap)]
    final = sorted((current - set(removed)) | set(added))

    # 6) 备份 + 落盘 + 回读一致性校验（异常回滚）
    _backup(conn, sorted(current), now)
    _write_allowlist(conn, final, "whitelist_daily", now)
    read_back = _read_back(conn)
    if read_back != final:
        _write_allowlist(conn, sorted(current), "whitelist_daily_rollback", now)
        stats["currentCount"] = len(_read_back(conn))
        return {**stats, "status": "failed", "reason": "allowlist_readback_mismatch_rollback"}

    _save_pending(conn, new_pending, now)
    stats["added"] = len(added)
    stats["removed"] = len(removed)
    stats["backlog"] = len(new_pending)
    stats["currentCount"] = len(read_back)

    # 7) 健康基线：仅在不萎缩时更新；萎缩期间保持原基线并告警
    if not shrink:
        _set_baseline(conn, len(scope), now)
        clear_attention(conn, ACK_KEY_SHRINK)
    else:
        upsert_attention(
            conn,
            ACK_KEY_SHRINK,
            fingerprint("wl-scope-shrink", len(scope), baseline),
            "high",
            "同步范围异常萎缩·白名单移除已熔断",
            f"当晨有效同步范围 {len(scope)} 相比健康基线 {baseline} 缩水超过 "
            f"{float(eng.settings.wl_shrink_pct) * 100:.1f}%，今晚暂停一切移除动作，基线保持不变。",
            int(baseline - len(scope)),
            {"scopeSize": len(scope), "baseline": baseline, "pausedRemovals": len(removal_candidates)},
            now,
        )
    stats["status"] = "ok"
    stats["pendingCount"] = len(new_pending)
    return stats


__all__ = ["run_whitelist_daily", "scope_set", "ACK_KEY_SHRINK", "uniq"]
