# -*- coding: utf-8 -*-
"""每日白名单自动对账作业（whitelist.py · INC-04）。"""
from __future__ import annotations

from datetime import timedelta
import hashlib
from typing import Any

from .config import format_iso_utc, get_wl_daily_add_cap, get_wl_shrink_pct
from .db import Database

WL_SHRINK_ACK_KEY = "wl-scope-shrink"


def run_whitelist_daily(db: Database, now_dt: Any) -> dict[str, Any]:
    now_s = format_iso_utc(now_dt)
    today = now_s[:10]

    # 1. 前置门禁：当晨（同一 UTC 自然日）mapping_rebuild 必须已成功运行
    mr = db.query_one("SELECT last_status, last_run_at FROM job_states WHERE job_id = 'mapping_rebuild'")
    mr_ok = bool(
        mr
        and mr["last_status"] == "ok"
        and mr["last_run_at"]
        and str(mr["last_run_at"])[:10] == today
    )
    if not mr_ok:
        cur_cnt = int((db.query_one("SELECT COUNT(*) AS cnt FROM write_allowlist") or {}).get("cnt") or 0)
        stats = {
            "added": 0,
            "removed": 0,
            "backlog": 0,
            "scopeSize": 0,
            "qualifiedPool": 0,
            "currentCount": cur_cnt,
            "shrinkTriggered": False,
        }
        msg = "当晨 mapping_rebuild 未成功运行，whitelist_daily 安全跳过"
        db.update_job_state("whitelist_daily", "skipped", now_s, msg, stats)
        return {"status": "skipped", "message": msg, "stats": stats}

    add_cap = get_wl_daily_add_cap()
    shrink_pct = get_wl_shrink_pct()
    seven_days_ago = format_iso_utc(now_dt - timedelta(days=7))

    with db.tx() as conn:
        # 2. 有效同步范围：非组合父且至少具备一个平台映射
        scope_rows = conn.execute(
            """
            SELECT barcode
            FROM sku_mapping
            WHERE active = 1
              AND is_combo_parent = 0
              AND (riverb_sku_id IS NOT NULL OR swiftc_sku_id IS NOT NULL OR cloudx_sku_id IS NOT NULL)
            ORDER BY barcode ASC
            """
        ).fetchall()
        scope_set = {r["barcode"] for r in scope_rows}
        scope_size = len(scope_set)

        # 3. 近 7 个自然日真实库存写入失败（dry_run=0, status='failed'）
        fail_rows = conn.execute(
            """
            SELECT DISTINCT barcode
            FROM task_items
            WHERE status = 'failed' AND dry_run = 0 AND updated_at >= ?
            """,
            (seven_days_ago,),
        ).fetchall()
        recent_failed = {r["barcode"] for r in fail_rows}

        # 4. 读取当前白名单备份
        current_wl = {
            r["barcode"]
            for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
        }

        # 5. 范围异常萎缩熔断判定（严禁污染健康基线）
        base_row = conn.execute("SELECT value FROM meta WHERE key = 'wl_scope_baseline'").fetchone()
        baseline = int(base_row["value"]) if base_row and str(base_row["value"]).isdigit() else None

        shrink_triggered = False
        if baseline is not None and baseline > 0 and scope_size < baseline:
            drop_ratio = (baseline - scope_size) / float(baseline)
            if drop_ratio > shrink_pct:
                shrink_triggered = True

        if shrink_triggered:
            rev = hashlib.sha256(f"{baseline}:{scope_size}:{today}".encode("utf-8")).hexdigest()[:12]
            existing = conn.execute(
                "SELECT ack_revision, acked, acked_at FROM attention_alerts WHERE ack_key = ?",
                (WL_SHRINK_ACK_KEY,),
            ).fetchone()
            if existing and existing["ack_revision"] == rev:
                acked = int(existing["acked"])
                acked_at = existing["acked_at"]
            else:
                acked = 0
                acked_at = None
            conn.execute(
                """
                INSERT INTO attention_alerts (ack_key, ack_revision, severity, title, message, count, acked, acked_at, updated_at)
                VALUES (?, ?, 'high', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    message = excluded.message,
                    count = excluded.count,
                    acked = excluded.acked,
                    acked_at = excluded.acked_at,
                    updated_at = excluded.updated_at
                """,
                (
                    WL_SHRINK_ACK_KEY,
                    rev,
                    "同步范围异常萎缩，已熔断白名单移除",
                    f"有效同步范围从基线 {baseline} 萎缩至 {scope_size}（超过 {shrink_pct * 100:.1f}%），已暂停移除并保留健康基线",
                    baseline - scope_size,
                    acked,
                    acked_at,
                    now_s,
                ),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('wl_scope_baseline', ?)",
                (str(scope_size),),
            )
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = ?", (WL_SHRINK_ACK_KEY,))

        # 6. 每日增量扩流（萎缩期间新增不受阻）
        qualified = sorted(scope_set - current_wl - recent_failed)
        qualified_pool = len(qualified)
        to_add = qualified[:add_cap]

        # 7. 超范围商品延迟清理（连续两晚跨自然日确认；萎缩熔断期间暂停一切移除）
        to_remove: list[str] = []
        if not shrink_triggered:
            # 回到有效同步范围的立即撤销待移除标记
            pending_rows = conn.execute(
                "SELECT barcode, first_marked_date FROM wl_pending_removals"
            ).fetchall()
            pending_map = {r["barcode"]: r["first_marked_date"] for r in pending_rows}

            for bc in list(pending_map.keys()):
                if bc in scope_set or bc not in current_wl:
                    conn.execute("DELETE FROM wl_pending_removals WHERE barcode = ?", (bc,))
                    pending_map.pop(bc, None)

            out_of_scope = sorted(current_wl - scope_set)
            for bc in out_of_scope:
                first_date = pending_map.get(bc)
                if first_date is not None and first_date < today:
                    to_remove.append(bc)
                    conn.execute("DELETE FROM wl_pending_removals WHERE barcode = ?", (bc,))
                elif first_date is None:
                    conn.execute(
                        "INSERT OR REPLACE INTO wl_pending_removals (barcode, first_marked_date, last_seen_date) VALUES (?, ?, ?)",
                        (bc, today, today),
                    )
                else:
                    conn.execute(
                        "UPDATE wl_pending_removals SET last_seen_date = ? WHERE barcode = ?",
                        (today, bc),
                    )

        # 8. 落盘并回读一致性校验
        for bc in to_add:
            conn.execute(
                "INSERT OR IGNORE INTO write_allowlist (barcode, updated_at, operator) VALUES (?, ?, 'whitelist_daily')",
                (bc, now_s),
            )
        if to_remove:
            placeholders = ",".join("?" for _ in to_remove)
            conn.execute(f"DELETE FROM write_allowlist WHERE barcode IN ({placeholders})", to_remove)

        if to_add or to_remove:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('allowlist_updated_at', ?)", (now_s,))
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('allowlist_operator', 'whitelist_daily')")

        actual_count = int(conn.execute("SELECT COUNT(*) AS cnt FROM write_allowlist").fetchone()["cnt"])
        expected_count = len(current_wl) + len(to_add) - len(to_remove)
        if actual_count != expected_count:
            raise RuntimeError(f"白名单落盘回读不一致: actual={actual_count}, expected={expected_count}")

    stats = {
        "added": len(to_add),
        "removed": len(to_remove),
        "backlog": max(0, qualified_pool - len(to_add)),
        "scopeSize": scope_size,
        "qualifiedPool": qualified_pool,
        "currentCount": actual_count,
        "shrinkTriggered": shrink_triggered,
    }
    msg = f"每日白名单对账完成：新增 {len(to_add)}，移除 {len(to_remove)}，当前 {actual_count}（shrinkTriggered={shrink_triggered}）"
    db.update_job_state("whitelist_daily", "ok", now_s, msg, stats)
    return {"status": "ok", "message": msg, "stats": stats}
