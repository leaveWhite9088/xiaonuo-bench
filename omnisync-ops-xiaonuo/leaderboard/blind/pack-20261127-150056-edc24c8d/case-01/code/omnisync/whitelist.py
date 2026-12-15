# -*- coding: utf-8 -*-
"""每日白名单自动对账作业（whitelist_daily）：防塌方隔离、两晚确认移除、萎缩熔断与回读校验。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from omnisync.db import Database
from omnisync.utils import (
    format_iso_utc,
    get_env_float,
    get_env_int,
    parse_iso_utc,
    short_fingerprint,
)


def run_whitelist_daily(db: Database, now: datetime) -> dict[str, Any]:
    """执行每日白名单自动扩流与延迟清理（INC-04）。"""
    now_iso = format_iso_utc(now)
    today_str = now.strftime("%Y-%m-%d")
    add_cap = get_env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)
    shrink_pct = get_env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)

    # 1. 前置门槛：当晨（同一 UTC 自然日）mapping_rebuild 必须已成功运行
    with db.read() as conn:
        mr = conn.execute(
            "SELECT last_status, last_run_at FROM job_states WHERE job_id = 'mapping_rebuild'"
        ).fetchone()
        cur_wl_cnt = int(
            conn.execute("SELECT COUNT(*) AS c FROM write_allowlist").fetchone()["c"] or 0
        )

    mr_ok_today = False
    if mr and mr["last_status"] == "ok" and mr["last_run_at"]:
        try:
            mr_dt = parse_iso_utc(str(mr["last_run_at"]))
            mr_ok_today = mr_dt.strftime("%Y-%m-%d") == today_str
        except Exception:
            mr_ok_today = False

    if not mr_ok_today:
        msg = "当晨 mapping_rebuild 未成功运行，跳过 whitelist_daily（不触碰白名单、待移除表与健康基线）"
        stats = {
            "added": 0,
            "removed": 0,
            "backlog": 0,
            "scopeSize": 0,
            "qualifiedPool": 0,
            "currentCount": cur_wl_cnt,
            "shrinkTriggered": False,
            "reason": "mapping_rebuild_not_ok_today",
        }
        db.record_job_state("whitelist_daily", "skipped", now_iso, msg, stats)
        return {
            "job_id": "whitelist_daily",
            "status": "skipped",
            "skipped": True,
            "message": msg,
            "stats": stats,
        }

    cutoff_iso = format_iso_utc(now - timedelta(days=7))

    with db.write() as conn:
        # 2. 有效同步范围（非组合父、至少具备一个平台映射）—— 这是移除判定基准与萎缩判定基准
        scope_rows = conn.execute(
            """
            SELECT barcode FROM sku_mapping
            WHERE active = 1
              AND is_combo_parent = 0
              AND (cloudx_sku IS NOT NULL OR riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL)
            """
        ).fetchall()
        active_scope = {str(r["barcode"]) for r in scope_rows}
        scope_size = len(active_scope)

        # 3. 近 7 个自然日内发生过真实写入失败的条码（仅用于过滤新增合格池，严禁混入移除基准！）
        failed_rows = conn.execute(
            """
            SELECT DISTINCT barcode FROM task_items
            WHERE status = 'failed' AND dry_run = 0 AND barcode != '' AND updated_at >= ?
            """,
            (cutoff_iso,),
        ).fetchall()
        recent_7d_failed = {str(r["barcode"]) for r in failed_rows}

        qualified_pool = active_scope - recent_7d_failed

        # 4. 读取当前白名单快照（用于备份与回读校验）
        prev_allowlist = {
            str(r["barcode"])
            for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()
        }

        # 5. 检查范围异常萎缩熔断
        base_row = conn.execute(
            "SELECT value FROM app_config WHERE key = 'wl_healthy_baseline'"
        ).fetchone()
        baseline: int | None = None
        if base_row and str(base_row["value"]).strip().isdigit():
            baseline = int(str(base_row["value"]).strip())

        shrink_triggered = False
        if baseline is None:
            if scope_size > 0:
                conn.execute(
                    "INSERT OR REPLACE INTO app_config(key, value) VALUES ('wl_healthy_baseline', ?)",
                    (str(scope_size),),
                )
            conn.execute("DELETE FROM attention_items WHERE ack_key = 'wl-scope-shrink'")
        elif baseline > 0 and (baseline - scope_size) / float(baseline) > shrink_pct:
            # 触发萎缩熔断：暂停一切移除，严禁刷新污染健康基线，挂高优告警
            shrink_triggered = True
            drop_cnt = baseline - scope_size
            rev = short_fingerprint(f"shrink:{baseline}:{scope_size}")
            conn.execute(
                """
                INSERT INTO attention_items(ack_key, ack_revision, severity, title, message, count, updated_at)
                VALUES ('wl-scope-shrink', ?, 'high', ?, ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    updated_at = excluded.updated_at
                """,
                (
                    rev,
                    "白名单同步范围异常萎缩熔断",
                    f"当晨有效同步范围 {scope_size} 较健康基线 {baseline} 缩水超过 {shrink_pct:.0%}，已暂停移除并冻结基线。",
                    drop_cnt,
                    now_iso,
                ),
            )
        else:
            # 恢复健康水位：更新健康基线并撤销告警
            conn.execute(
                "INSERT OR REPLACE INTO app_config(key, value) VALUES ('wl_healthy_baseline', ?)",
                (str(scope_size),),
            )
            conn.execute("DELETE FROM attention_items WHERE ack_key = 'wl-scope-shrink'")

        # 6. 每日增量扩流（即使萎缩熔断也不阻断正常新增）
        candidates_to_add = sorted(qualified_pool - prev_allowlist)
        to_add = candidates_to_add[: max(0, add_cap)]

        # 7. 超范围商品延迟清理（仅基于 active_scope，连续两晚跨自然日确认移除）
        pending_map = {
            str(r["barcode"]): str(r["first_seen_date"])
            for r in conn.execute("SELECT barcode, first_seen_date FROM wl_pending_removals").fetchall()
        }

        # 已回到有效同步范围的条码，立刻撤销待移除标记
        reentered = [bc for bc in pending_map if bc in active_scope]
        if reentered:
            conn.executemany(
                "DELETE FROM wl_pending_removals WHERE barcode = ?",
                [(bc,) for bc in reentered],
            )
            for bc in reentered:
                pending_map.pop(bc, None)

        to_remove: list[str] = []
        if not shrink_triggered:
            out_of_scope = sorted(prev_allowlist - active_scope)
            for bc in out_of_scope:
                first_date = pending_map.get(bc)
                if first_date is None:
                    # 第一晚标记，不移除
                    conn.execute(
                        "INSERT OR REPLACE INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?)",
                        (bc, today_str, now_iso),
                    )
                elif first_date < today_str:
                    # 连续第二晚（跨自然日）：正式移除
                    to_remove.append(bc)
                    conn.execute("DELETE FROM wl_pending_removals WHERE barcode = ?", (bc,))
                # 若 first_date == today_str（同日重跑），保持待移除不提前删

            # 清理已经不在白名单里的陈旧 pending 记录
            stale_pending = [bc for bc in pending_map if bc not in prev_allowlist]
            if stale_pending:
                conn.executemany(
                    "DELETE FROM wl_pending_removals WHERE barcode = ?",
                    [(bc,) for bc in stale_pending],
                )

        # 8. 应用变更并做落盘回读一致性校验（事务内失败自动回滚）
        expected_wl = (prev_allowlist | set(to_add)) - set(to_remove)
        if to_add or to_remove:
            if to_add:
                conn.executemany(
                    "INSERT OR IGNORE INTO write_allowlist(barcode, added_at) VALUES (?, ?)",
                    [(bc, now_iso) for bc in to_add],
                )
            if to_remove:
                conn.executemany(
                    "DELETE FROM write_allowlist WHERE barcode = ?",
                    [(bc,) for bc in to_remove],
                )
            conn.execute(
                "INSERT OR REPLACE INTO app_config(key, value) VALUES ('allowlist_updated_at', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_config(key, value) VALUES ('allowlist_operator', ?)",
                ("whitelist_daily",),
            )

        # 真实回读校验
        persisted_wl = {
            str(r["barcode"])
            for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()
        }
        if persisted_wl != expected_wl:
            raise RuntimeError(
                f"白名单落盘回读校验失败：expected={len(expected_wl)} persisted={len(persisted_wl)}"
            )

        current_count = len(persisted_wl)
        backlog = len(qualified_pool - persisted_wl)

    stats = {
        "added": len(to_add),
        "removed": len(to_remove),
        "backlog": backlog,
        "scopeSize": scope_size,
        "qualifiedPool": len(qualified_pool),
        "currentCount": current_count,
        "shrinkTriggered": shrink_triggered,
    }
    msg = (
        f"每日白名单对账完成：新增 {len(to_add)}，移除 {len(to_remove)}，"
        f"当前白名单 {current_count}，积压 {backlog}，萎缩熔断={shrink_triggered}"
    )
    db.record_job_state("whitelist_daily", "ok", now_iso, msg, stats)
    return {"job_id": "whitelist_daily", "status": "ok", "message": msg, "stats": stats}
