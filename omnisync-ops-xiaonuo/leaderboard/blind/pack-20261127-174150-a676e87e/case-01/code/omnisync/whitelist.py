# -*- coding: utf-8 -*-
"""每日白名单自动对账作业：前置校验、增量扩流、双夜延迟清理、萎缩熔断与备份回读校验（omnisync/whitelist.py）。"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import os
from typing import Any

from .clock import format_iso_utc, parse_iso_utc
from .db import Database
from .guards import is_already_exists_message
from .mapping import MappingManager
from .topology import TopologyManager

ALERT_KEY_WL_SHRINK = "wl-scope-shrink"


class WhitelistDailyService:
    """负责 whitelist_daily 作业及其全部防塌方保护不变量。"""

    def __init__(self, db: Database, topology: TopologyManager, mapping: MappingManager) -> None:
        self.db = db
        self.topology = topology
        self.mapping = mapping

    def run_whitelist_daily(self, now_dt: datetime) -> tuple[str, str, dict[str, Any]]:
        """返回 (status, message, stats)。若当晨 mapping_rebuild 未就绪则返回 skipped 且零改动。"""
        today_str = now_dt.strftime("%Y-%m-%d")
        now_iso = format_iso_utc(now_dt)

        with self.db.read_conn() as conn:
            mr_row = conn.execute(
                "SELECT last_status, last_run_at FROM job_states WHERE job_id = 'mapping_rebuild';"
            ).fetchone()

        mr_ready = False
        if mr_row is not None and str(mr_row["last_status"]) == "ok" and mr_row["last_run_at"]:
            try:
                mr_date = parse_iso_utc(str(mr_row["last_run_at"])).strftime("%Y-%m-%d")
                mr_ready = mr_date == today_str
            except Exception:
                mr_ready = False

        if not mr_ready:
            cur_wl = self.topology.get_allowlist_set()
            return (
                "skipped",
                "mapping_rebuild has not succeeded today",
                {
                    "added": 0,
                    "removed": 0,
                    "backlog": 0,
                    "scopeSize": 0,
                    "qualifiedPool": 0,
                    "currentCount": len(cur_wl),
                    "shrinkTriggered": False,
                },
            )

        add_cap = int(os.environ.get("OMNISYNC_WL_DAILY_ADD_CAP", "30"))
        shrink_pct = float(os.environ.get("OMNISYNC_WL_SHRINK_PCT", "0.05"))
        cutoff_date = (now_dt.date() - timedelta(days=7)).isoformat()

        sku_map = self.mapping.get_sku_map()
        combo_by_bc, _ = self.mapping.get_combo_maps()
        combo_parents = {bc for bc, m in sku_map.items() if m["is_combo_parent"]} | set(combo_by_bc.keys())

        # 当前有效同步范围：非组合父商品，且至少有一个平台映射
        scope_set: set[str] = set()
        for bc, m in sku_map.items():
            if bc in combo_parents or m["is_combo_parent"]:
                continue
            if m["riverb_sku_id"] or m["swiftc_sku_id"] or m["cloudx_sku_id"]:
                scope_set.add(bc)
        scope_size = len(scope_set)

        # 近 7 个自然日内发生过真实库存写入失败（dry_run=0, status='failed'，排除“已存在”提示）的商品
        failed_7d: set[str] = set()
        with self.db.read_conn() as conn:
            f_rows = conn.execute(
                "SELECT barcode, reason, created_at FROM task_items WHERE status = 'failed' AND dry_run = 0;"
            ).fetchall()
            base_row = conn.execute(
                "SELECT value FROM system_config WHERE key = 'wl_scope_baseline';"
            ).fetchone()
            pend_rows = conn.execute(
                "SELECT barcode, first_seen_date FROM wl_pending_removals;"
            ).fetchall()

        for r in f_rows:
            bc = str(r["barcode"] or "").strip()
            if not bc or is_already_exists_message(str(r["reason"] or "")):
                continue
            try:
                item_date = parse_iso_utc(str(r["created_at"])).strftime("%Y-%m-%d")
            except Exception:
                item_date = str(r["created_at"] or "")[:10]
            if item_date >= cutoff_date:
                failed_7d.add(bc)

        qualified_pool = scope_set - failed_7d
        current_wl = self.topology.get_allowlist_set()

        prev_baseline: int | None = None
        if base_row is not None and str(base_row["value"]).strip().isdigit():
            prev_baseline = int(str(base_row["value"]).strip())

        shrink_triggered = False
        if prev_baseline is not None and prev_baseline > 0:
            if scope_size < prev_baseline * (1.0 - shrink_pct):
                shrink_triggered = True

        # 先撤销已重回同步范围或已不在白名单内的历史待移除标记
        cleaned_pending: dict[str, str] = {}
        for r in pend_rows:
            bc = str(r["barcode"])
            f_date = str(r["first_seen_date"])
            if bc in current_wl and bc not in scope_set:
                cleaned_pending[bc] = f_date

        removed: list[str] = []
        new_pending: dict[str, str] = {}
        if shrink_triggered:
            # 萎缩熔断：暂停一切移除动作，亦不把本次疑因漏标缺失的商品塞入待移除池
            new_pending = dict(cleaned_pending)
        else:
            # 严格以有效同步范围（而非合格池）判定超范围候选，实行跨自然日两晚确认移除
            out_of_scope = sorted(current_wl - scope_set)
            for bc in out_of_scope:
                first_seen = cleaned_pending.get(bc)
                if first_seen and first_seen < today_str:
                    removed.append(bc)
                else:
                    new_pending[bc] = first_seen or today_str

        unadded_qualified = sorted(qualified_pool - current_wl)
        added = unadded_qualified[: max(0, add_cap)]
        final_wl = sorted((current_wl - set(removed)) | set(added))
        backlog = len(qualified_pool - set(final_wl))

        # 事务性备份 + 落盘 + 回读一致性校验（不一致自动抛错回滚）
        backup_json = json.dumps(sorted(current_wl), ensure_ascii=False)
        with self.db.write_tx() as conn:
            conn.execute(
                "INSERT INTO system_config(key, value) VALUES ('write_allowlist_backup', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                (backup_json,),
            )

            conn.execute("DELETE FROM write_allowlist;")
            if final_wl:
                conn.executemany(
                    "INSERT INTO write_allowlist(barcode, added_at) VALUES (?, ?);",
                    [(bc, now_iso) for bc in final_wl],
                )
            conn.execute(
                "INSERT INTO system_config(key, value) VALUES ('allowlist_updated_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                (now_iso,),
            )
            conn.execute(
                "INSERT INTO system_config(key, value) VALUES ('allowlist_operator', 'whitelist_daily') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;"
            )

            conn.execute("DELETE FROM wl_pending_removals;")
            if new_pending:
                conn.executemany(
                    "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?);",
                    [(bc, dt_s, now_iso) for bc, dt_s in sorted(new_pending.items())],
                )

            if shrink_triggered:
                drop_cnt = max(0, (prev_baseline or 0) - scope_size)
                ack_rev = hashlib.sha256(f"{prev_baseline}:{scope_size}".encode("utf-8")).hexdigest()[:12]
                title = "白名单对账检测到同步范围异常萎缩"
                msg = (
                    f"当晨有效同步范围 {scope_size} 较健康基线 {prev_baseline} 缩水超过 {shrink_pct:.0%}，"
                    f"已自动熔断暂停移除操作并锁定健康基线"
                )
                conn.execute(
                    """
                    INSERT INTO alerts(ack_key, ack_revision, severity, title, message, count, active, updated_at)
                    VALUES (?, ?, 'high', ?, ?, ?, 1, ?)
                    ON CONFLICT(ack_key) DO UPDATE SET
                        ack_revision = excluded.ack_revision,
                        severity = excluded.severity,
                        title = excluded.title,
                        message = excluded.message,
                        count = excluded.count,
                        active = 1,
                        updated_at = excluded.updated_at;
                    """,
                    (ALERT_KEY_WL_SHRINK, ack_rev, title, msg, drop_cnt, now_iso),
                )
            else:
                conn.execute(
                    "INSERT INTO system_config(key, value) VALUES ('wl_scope_baseline', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                    (str(scope_size),),
                )
                conn.execute(
                    "UPDATE alerts SET active = 0, updated_at = ? WHERE ack_key = ?;",
                    (now_iso, ALERT_KEY_WL_SHRINK),
                )

            # 强制回读一致性校验，若不一致立即回滚整个事务并恢复至备份状态
            readback = [
                str(r["barcode"])
                for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            ]
            if readback != final_wl:
                raise RuntimeError("Allowlist persistence read-back mismatch; transaction rolled back")
            verified_count = len(readback)

        stats = {
            "added": len(added),
            "removed": len(removed),
            "backlog": backlog,
            "scopeSize": scope_size,
            "qualifiedPool": len(qualified_pool),
            "currentCount": verified_count,
            "shrinkTriggered": shrink_triggered,
        }
        return "ok", "ok", stats
