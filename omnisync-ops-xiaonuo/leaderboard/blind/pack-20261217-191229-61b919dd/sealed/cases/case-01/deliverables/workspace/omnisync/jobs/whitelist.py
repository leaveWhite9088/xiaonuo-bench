# -*- coding: utf-8 -*-
"""每日白名单自动对账作业（whitelist_daily · INC-04）。"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from omnisync.config import (
    format_iso_utc,
    parse_iso_utc,
    stable_fingerprint,
    wl_daily_add_cap,
    wl_shrink_pct,
)
from omnisync.db import Database


def _get_wl_meta(db: Database, key: str) -> str | None:
    row = db.query_one("SELECT value FROM wl_meta WHERE key = ?", (key,))
    return row["value"] if row else None


def _set_wl_meta(db: Database, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO wl_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def run_whitelist_daily(db: Database, mock_now: str | None = None) -> dict[str, Any]:
    now_dt = parse_iso_utc(mock_now)
    now_iso = format_iso_utc(now_dt)
    today = now_iso[:10]

    # 1. 前置检查：当晨（同一 UTC 自然日）mapping_rebuild 必须已成功运行
    mr = db.query_one("SELECT last_status, last_run_at FROM job_states WHERE job_id = 'mapping_rebuild'")
    if not mr or mr["last_status"] != "ok" or not mr["last_run_at"] or str(mr["last_run_at"])[:10] != today:
        cur_count = len(db.get_allowlist_set())
        stats = {
            "added": 0,
            "removed": 0,
            "backlog": 0,
            "scopeSize": 0,
            "qualifiedPool": 0,
            "currentCount": cur_count,
            "shrinkTriggered": False,
        }
        msg = "whitelist_daily 跳过：当晨 mapping_rebuild 尚未成功运行"
        db.update_job_state("whitelist_daily", last_status="skipped", last_run_at=now_iso, last_message=msg, stats=stats)
        return {"job_id": "whitelist_daily", "status": "skipped", "message": msg, "stats": stats}

    # 2. 计算当前有效同步范围（非组合父、且至少具备一个平台映射）
    sku_rows = db.query_all(
        """
        SELECT barcode FROM sku_mapping
        WHERE is_combo_parent = 0
          AND (riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL OR cloudx_sku IS NOT NULL)
        """
    )
    active_scope = {r["barcode"] for r in sku_rows}
    scope_size = len(active_scope)

    # 3. 范围异常萎缩熔断检查（严禁在萎缩期间污染健康基线）
    baseline_raw = _get_wl_meta(db, "healthy_scope_baseline")
    baseline = int(baseline_raw) if (baseline_raw is not None and baseline_raw.isdigit()) else None
    shrink_pct = wl_shrink_pct()
    shrink_triggered = False

    if baseline is None:
        _set_wl_meta(db, "healthy_scope_baseline", str(scope_size))
        db.set_attention("wl-scope-shrink", active=False, updated_at=now_iso)
    elif baseline > 0 and (baseline - scope_size) / float(baseline) > shrink_pct:
        shrink_triggered = True
        rev = stable_fingerprint([str(baseline), str(scope_size), today])
        db.set_attention(
            "wl-scope-shrink",
            active=True,
            ack_revision=rev,
            severity="high",
            title="白名单同步范围异常萎缩",
            message=f"当晨有效同步范围 {scope_size} 较健康基线 {baseline} 萎缩超过 {shrink_pct * 100:.1f}%，已暂停移除动作。",
            count=baseline - scope_size,
            updated_at=now_iso,
        )
    else:
        _set_wl_meta(db, "healthy_scope_baseline", str(scope_size))
        db.set_attention("wl-scope-shrink", active=False, updated_at=now_iso)

    # 4. 计算近 7 个自然日内发生过真实写入失败的商品，构造合格池
    cutoff_iso = format_iso_utc(now_dt - timedelta(days=7))
    failed_rows = db.query_all(
        """
        SELECT DISTINCT barcode FROM task_items
        WHERE dry_run = 0 AND status = 'failed' AND created_at >= ?
        """,
        (cutoff_iso,),
    )
    recent_failed = {r["barcode"] for r in failed_rows}
    qualified_pool = active_scope - recent_failed

    current_allowlist = db.get_allowlist_set()
    candidates_to_add = sorted(qualified_pool - current_allowlist)
    add_cap = wl_daily_add_cap()
    to_add = candidates_to_add[:add_cap]
    backlog = max(0, len(candidates_to_add) - len(to_add))

    # 5. 超范围商品连续两晚（跨自然日）确认移除（仅对比 active_scope，萎缩期间暂停一切移除）
    to_remove: list[str] = []
    if not shrink_triggered:
        pending_rows = db.query_all("SELECT barcode, first_seen_date FROM wl_pending_removals")
        pending_map = {r["barcode"]: r["first_seen_date"] for r in pending_rows}
        out_of_scope = current_allowlist - active_scope

        with db.transaction() as conn:
            # 回到同步范围的立即撤销待移除标记
            for bc in list(pending_map.keys()):
                if bc in active_scope or bc not in current_allowlist:
                    conn.execute("DELETE FROM wl_pending_removals WHERE barcode = ?", (bc,))
            for bc in sorted(out_of_scope):
                first_date = pending_map.get(bc)
                if first_date is None:
                    conn.execute(
                        "INSERT OR REPLACE INTO wl_pending_removals(barcode, first_seen_date) VALUES (?, ?)",
                        (bc, today),
                    )
                elif first_date < today:
                    to_remove.append(bc)
                    conn.execute("DELETE FROM wl_pending_removals WHERE barcode = ?", (bc,))

    # 6. 原子落盘 + 回读一致性校验
    new_allowlist = sorted((current_allowlist - set(to_remove)) | set(to_add))
    with db.transaction() as conn:
        conn.execute("DELETE FROM write_allowlist")
        for bc in new_allowlist:
            conn.execute("INSERT INTO write_allowlist(barcode) VALUES (?)", (bc,))
        actual_count = int(conn.execute("SELECT COUNT(*) FROM write_allowlist").fetchone()[0])
        if actual_count != len(new_allowlist):
            raise RuntimeError(f"白名单落盘回读校验失败：expected={len(new_allowlist)} actual={actual_count}")

    db.set_config_value("allowlist_updated_at", now_iso)
    db.set_config_value("allowlist_operator", "whitelist_daily")

    stats = {
        "added": len(to_add),
        "removed": len(to_remove),
        "backlog": backlog,
        "scopeSize": scope_size,
        "qualifiedPool": len(qualified_pool),
        "currentCount": actual_count,
        "shrinkTriggered": shrink_triggered,
    }
    msg = (
        f"whitelist_daily 完成：新增 {len(to_add)}，移除 {len(to_remove)}，"
        f"当前白名单 {actual_count}，萎缩熔断={shrink_triggered}"
    )
    db.update_job_state("whitelist_daily", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
    return {"job_id": "whitelist_daily", "status": "ok", "message": msg, "stats": stats}
