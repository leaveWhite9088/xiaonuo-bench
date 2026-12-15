# -*- coding: utf-8 -*-
"""每日白名单自动对账作业（whitelist_daily）与范围萎缩熔断保护（omnisync/whitelist.py）。"""
from __future__ import annotations

import datetime
import json
import os
from typing import Any

from .db import Database, utc_now_iso
from .mapping import compute_ack_revision

WL_SHRINK_ACK_KEY = "wl-scope-shrink"

ALREADY_EXISTS_MARKERS = (
    "商品编码已全部存在",
    "sku 已存在",
    "无需重复创建",
    "已全部存在",
    "already exists",
    "already_exists",
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except Exception:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except Exception:
        return default


def _is_already_exists_reason(reason: str) -> bool:
    r = str(reason or "").strip().lower()
    return any(m in r for m in ALREADY_EXISTS_MARKERS)


def run_whitelist_daily(db: Database, now_iso: str | None = None) -> dict[str, Any]:
    """执行每日白名单自动对账：
    1. 校验当晨（同 UTC 自然日）mapping_rebuild 已成功运行，否则直接 skipped；
    2. 每日增量扩流：从非组合有效映射商品中剔除近 7 日真写失败商品，按字典序最多新增 OMNISYNC_WL_DAILY_ADD_CAP；
    3. 超范围延迟移除：仅对不在当前有效同步范围内的白名单商品执行跨自然日连续两晚确认移除（回归范围立即撤销待移除标记）；
    4. 萎缩熔断保护：有效范围较最近健康基线缩水超 OMNISYNC_WL_SHRINK_PCT 时暂停一切移除、触发 wl-scope-shrink 告警且严禁污染健康基线；
    5. 落盘备份与回读一致性校验。
    """
    ts = now_iso or utc_now_iso()
    today_str = ts[:10]
    add_cap = _env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)
    shrink_pct = _env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)

    with db.read() as conn:
        mr = conn.execute(
            "SELECT last_status, last_run_at FROM jobs WHERE job_id = 'mapping_rebuild'"
        ).fetchone()
        wl_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
        current_wl_list = [str(r["barcode"]) for r in wl_rows]

    if (
        mr is None
        or str(mr["last_status"] or "") != "ok"
        or not str(mr["last_run_at"] or "").startswith(today_str)
    ):
        return {
            "skipped": True,
            "reason": "upstream_mapping_not_ready",
            "added": 0,
            "removed": 0,
            "backlog": 0,
            "scopeSize": 0,
            "qualifiedPool": 0,
            "currentCount": len(current_wl_list),
            "shrinkTriggered": False,
        }

    with db.read() as conn:
        combo_parents = {
            str(r["parent_barcode"])
            for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        }
        sku_rows = conn.execute(
            """
            SELECT barcode, cloudx_sku_id, riverb_sku_id, swiftc_sku_id, is_combo_parent
            FROM sku_mapping
            """
        ).fetchall()

        scope_set: set[str] = set()
        for r in sku_rows:
            bc = str(r["barcode"]).strip()
            if not bc or bool(r["is_combo_parent"]) or bc in combo_parents:
                continue
            has_map = bool(
                (r["cloudx_sku_id"] and str(r["cloudx_sku_id"]).strip())
                or (r["riverb_sku_id"] and str(r["riverb_sku_id"]).strip())
                or (r["swiftc_sku_id"] and str(r["swiftc_sku_id"]).strip())
            )
            if has_map:
                scope_set.add(bc)

        cutoff_7d = (datetime.date.fromisoformat(today_str) - datetime.timedelta(days=7)).isoformat()
        failed_rows = conn.execute(
            """
            SELECT ti.barcode, ti.reason, COALESCE(ti.updated_at, t.created_at) AS ts_val
            FROM task_items ti
            LEFT JOIN tasks t ON ti.task_id = t.task_id
            WHERE ti.status = 'failed' AND ti.dry_run = 0
            """
        ).fetchall()

        failed_7d: set[str] = set()
        for fr in failed_rows:
            ts_val = str(fr["ts_val"] or "")[:10]
            if ts_val >= cutoff_7d and not _is_already_exists_reason(str(fr["reason"] or "")):
                failed_7d.add(str(fr["barcode"]))

    qualified_pool = scope_set - failed_7d
    current_wl = set(current_wl_list)

    raw_pending = db.get_meta("wl_pending_removals", "{}")
    try:
        pending: dict[str, str] = dict(json.loads(raw_pending or "{}") or {})
    except Exception:
        pending = {}

    raw_baseline = db.get_meta("wl_scope_baseline", None)
    prev_baseline: int | None = None
    if raw_baseline is not None:
        try:
            prev_baseline = int(raw_baseline)
        except Exception:
            prev_baseline = None

    shrink_triggered = False
    if prev_baseline is not None and prev_baseline > 0:
        if len(scope_set) < prev_baseline * (1.0 - shrink_pct):
            shrink_triggered = True

    # 超范围候选仅对比当前白名单与当晨有效同步范围（不得把近 7 日写失败但在范围内的正常品当作待移除）
    out_of_scope_candidates = current_wl - scope_set
    # 重新回到有效同步范围的商品立即清除待移除标记
    cleaned_pending = {bc: str(dt) for bc, dt in pending.items() if bc in out_of_scope_candidates}

    removed: list[str] = []
    new_pending: dict[str, str] = {}
    if not shrink_triggered:
        for bc in sorted(out_of_scope_candidates):
            first_seen = cleaned_pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)
            else:
                new_pending[bc] = first_seen or today_str
    else:
        new_pending = cleaned_pending

    add_candidates = sorted(qualified_pool - current_wl)
    added = add_candidates[: max(0, add_cap)]
    backlog = max(0, len(add_candidates) - len(added))

    target_wl = sorted((current_wl - set(removed)) | set(added))

    # 落盘前备份、事务更新与落盘后回读一致性校验（不一致自动抛错回滚）
    backup_payload = json.dumps(
        {"barcodes": current_wl_list, "pending": pending, "backed_up_at": ts},
        ensure_ascii=False,
    )
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('wl_backup_state', ?)",
            (backup_payload,),
        )
        conn.execute("DELETE FROM write_allowlist")
        for bc in target_wl:
            conn.execute(
                "INSERT INTO write_allowlist (barcode, added_at, operator) VALUES (?, ?, 'whitelist_daily')",
                (bc, ts),
            )
        conn.execute("INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('allowlist_updated_at', ?)", (ts,))
        conn.execute("INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('allowlist_operator', 'whitelist_daily')")
        conn.execute(
            "INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('wl_pending_removals', ?)",
            (json.dumps(new_pending, ensure_ascii=False, sort_keys=True),),
        )

        if shrink_triggered:
            # 萎缩熔断期间严禁改写健康基线，并触发高优告警
            base_val = prev_baseline if prev_baseline is not None else len(scope_set)
            ack_rev = compute_ack_revision([f"baseline:{base_val}", f"scope:{len(scope_set)}"])
            drop_cnt = max(1, int(base_val) - len(scope_set))
            conn.execute(
                """
                INSERT OR REPLACE INTO attention_alerts (
                    ack_key, ack_revision, severity, title, message, count, updated_at
                )
                VALUES (?, ?, 'high', ?, ?, ?, ?)
                """,
                (
                    WL_SHRINK_ACK_KEY,
                    ack_rev,
                    "白名单对账有效同步范围异常萎缩熔断",
                    f"当晨有效范围 {len(scope_set)} 较健康基线 {base_val} 萎缩超 {shrink_pct * 100:.1f}%，已熔断暂停移除并锁定基线。",
                    drop_cnt,
                    ts,
                ),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('wl_scope_baseline', ?)",
                (str(len(scope_set)),),
            )
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = ?", (WL_SHRINK_ACK_KEY,))

        # 落盘后真实回读校验
        verify_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
        readback_wl = [str(r["barcode"]) for r in verify_rows]
        if readback_wl != target_wl:
            raise RuntimeError(
                f"whitelist_daily readback verification failed: expected {len(target_wl)}, got {len(readback_wl)}"
            )

    return {
        "added": len(added),
        "removed": len(removed),
        "backlog": backlog,
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "currentCount": len(readback_wl),
        "shrinkTriggered": bool(shrink_triggered),
    }
