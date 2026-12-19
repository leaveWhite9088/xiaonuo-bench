# -*- coding: utf-8 -*-
"""每日白名单自动对账作业（whitelist_daily · INC-04）。"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
from typing import Any

from ..config import Settings, fmt_date, fmt_ts, is_already_exists_error
from ..db import Database


def _compute_shrink_revision(baseline: int, scope_size: int) -> str:
    payload = f"{baseline}:{scope_size}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def run_whitelist_daily(db: Database, now: datetime) -> dict[str, Any]:
    """每日白名单自动对账：前置依赖校验、真失败排除、scope_set 移除基准、两晚确认、萎缩熔断、回读校验。"""
    settings = Settings.from_env()
    now_str = fmt_ts(now)
    today_str = fmt_date(now)

    # 1. 前置校验：仅当当晨（同一 UTC 自然日）mapping_rebuild 已成功运行才允许执行
    mr = db.query_one(
        "SELECT last_status, last_run_at FROM jobs WHERE job_id = 'mapping_rebuild'"
    )
    if (
        mr is None
        or str(mr.get("last_status") or "") != "ok"
        or not str(mr.get("last_run_at") or "").startswith(today_str)
    ):
        wl_cnt_row = db.query_one("SELECT COUNT(*) AS cnt FROM write_allowlist")
        cur_cnt = int((wl_cnt_row or {}).get("cnt") or 0)
        return {
            "status": "skipped",
            "message": "当日 mapping_rebuild 尚未成功执行，已跳过白名单对账",
            "stats": {
                "added": 0,
                "removed": 0,
                "backlog": 0,
                "scopeSize": 0,
                "qualifiedPool": 0,
                "currentCount": cur_cnt,
                "shrinkTriggered": False,
                "skippedReason": "upstream_mapping_not_ready",
            },
        }

    cutoff_7d = (now.date() - timedelta(days=7)).isoformat()

    with db.tx(immediate=True) as conn:
        # 2. 有效同步范围：in_scope=1、非组合父、且至少具备一个平台映射
        scope_rows = conn.execute(
            "SELECT barcode FROM sku_mapping "
            "WHERE in_scope = 1 AND is_combo_parent = 0 "
            "AND (cloudx_sku_id IS NOT NULL OR riverb_sku_id IS NOT NULL OR swiftc_sku_id IS NOT NULL)"
        ).fetchall()
        scope_set = {str(r[0]) for r in scope_rows}

        # 3. 合格扩流池：剔除近 7 个自然日内发生过真实库存写入失败的商品（排除 dry_run / already_exists / product_push）
        fail_rows = conn.execute(
            "SELECT DISTINCT ti.barcode, ti.reason "
            "FROM task_items ti "
            "JOIN tasks t ON t.task_id = ti.task_id "
            "WHERE ti.status = 'failed' AND ti.dry_run = 0 "
            "AND t.type IN ('broadcast', 'calibration') "
            "AND substr(ti.updated_at, 1, 10) >= ?",
            (cutoff_7d,),
        ).fetchall()
        failed_7d = {
            str(r[0]) for r in fail_rows if not is_already_exists_error(str(r[1] or ""))
        }
        qualified_pool = scope_set - failed_7d

        # 4. 读取当前白名单、待移除池与健康基线
        current_wl = {
            str(r[0])
            for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()
        }
        pend_row = conn.execute(
            "SELECT value FROM meta WHERE key = 'wl_pending_removals'"
        ).fetchone()
        pending: dict[str, str] = {}
        if pend_row is not None:
            try:
                loaded = json.loads(str(pend_row[0]))
                if isinstance(loaded, dict):
                    pending = {str(k): str(v) for k, v in loaded.items()}
            except Exception:
                pending = {}

        base_row = conn.execute(
            "SELECT value FROM meta WHERE key = 'wl_scope_baseline'"
        ).fetchone()
        prev_baseline: int | None = None
        if base_row is not None:
            try:
                prev_baseline = int(json.loads(str(base_row[0])))
            except Exception:
                prev_baseline = None

        # 5. 范围萎缩熔断保护（萎缩时严禁覆写健康基线，暂停一切移除，新增不受阻）
        shrink_triggered = False
        if prev_baseline is not None and prev_baseline > 0:
            if len(scope_set) < prev_baseline * (1.0 - settings.wl_shrink_pct):
                shrink_triggered = True

        if shrink_triggered:
            rev = _compute_shrink_revision(prev_baseline or 0, len(scope_set))
            db.set_meta(
                conn,
                "wl_scope_shrink_alert",
                json.dumps(
                    {
                        "triggered": True,
                        "baseline": prev_baseline,
                        "scopeSize": len(scope_set),
                        "shrinkPct": round(1.0 - (len(scope_set) / float(prev_baseline)), 4) if prev_baseline else 0.0,
                        "revision": rev,
                        "updated_at": now_str,
                    },
                    ensure_ascii=False,
                ),
            )
            effective_baseline = prev_baseline
        else:
            db.set_meta(conn, "wl_scope_baseline", json.dumps(len(scope_set)))
            db.set_meta(
                conn,
                "wl_scope_shrink_alert",
                json.dumps({"triggered": False, "baseline": len(scope_set), "scopeSize": len(scope_set)}, ensure_ascii=False),
            )
            conn.execute("DELETE FROM attention_acks WHERE ack_key = 'wl-scope-shrink'")
            effective_baseline = len(scope_set)

        # 6. 超范围延迟清理：严格基于 scope_set（绝不可混淆为 qualified_pool！）
        removal_candidates = current_wl - scope_set
        removed: list[str] = []
        new_pending: dict[str, str] = {}
        if not shrink_triggered:
            for bc in sorted(removal_candidates):
                first_seen = pending.get(bc)
                if first_seen and first_seen < today_str:
                    removed.append(bc)
                else:
                    new_pending[bc] = first_seen or today_str
        else:
            # 萎缩保护期间保留既有超范围待移除记录不误删，已明确回归同步范围的条目立即撤销待移除标记
            new_pending = {k: v for k, v in pending.items() if k not in scope_set}

        # 7. 每日增量扩流（萎缩期间新增不受阻）
        add_candidates = sorted(qualified_pool - current_wl)
        added = add_candidates[: settings.wl_daily_add_cap]
        backlog = max(0, len(add_candidates) - len(added))

        final_wl = sorted((current_wl - set(removed)) | set(added))

        # 8. 备份 + 事务写入 + 落盘回读一致性校验（异常自动回滚）
        db.set_meta(
            conn,
            "wl_allowlist_backup",
            json.dumps(
                {"barcodes": sorted(current_wl), "saved_at": now_str, "run_date": today_str},
                ensure_ascii=False,
            ),
        )
        conn.execute("DELETE FROM write_allowlist")
        for bc in final_wl:
            conn.execute(
                "INSERT INTO write_allowlist(barcode, updated_at, operator) VALUES(?, ?, 'whitelist_daily')",
                (bc, now_str),
            )
        readback = [
            str(r[0])
            for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
        ]
        if readback != final_wl:
            raise RuntimeError(
                f"whitelist readback mismatch: expected {len(final_wl)}, got {len(readback)}"
            )

        db.set_meta(conn, "allowlist_updated_at", now_str)
        db.set_meta(conn, "allowlist_operator", "whitelist_daily")
        db.set_meta(conn, "wl_pending_removals", json.dumps(new_pending, ensure_ascii=False))

    stats = {
        "added": len(added),
        "removed": len(removed),
        "backlog": backlog,
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "currentCount": len(readback),
        "shrinkTriggered": shrink_triggered,
        "pendingCount": len(new_pending),
        "baseline": effective_baseline,
    }
    msg = (
        f"白名单对账完成：范围 {len(scope_set)}，合格池 {len(qualified_pool)}，"
        f"新增 {len(added)}，移除 {len(removed)}，积压 {backlog}，当前 {len(readback)}"
        + ("（触发萎缩保护，暂停移除）" if shrink_triggered else "")
    )
    return {"status": "ok", "message": msg, "stats": stats}
