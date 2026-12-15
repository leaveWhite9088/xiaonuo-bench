# -*- coding: utf-8 -*-
"""Daily allowlist reconciliation (INC-04): 7d failure filter, 2-night removal, shrink guard, backup."""
from __future__ import annotations

from datetime import timedelta
import json
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import (
    ensure_utc_iso,
    get_wl_daily_add_cap,
    get_wl_shrink_pct,
    parse_iso,
)
from omnisync.db import Database
from omnisync.mapping import MappingService

_ALREADY_EXISTS_MARKERS = ("商品编码已全部存在", "sku 已存在", "已存在", "already exists")


def _is_already_exists_reason(reason: str) -> bool:
    low = str(reason or "").lower()
    return any(m in low for m in _ALREADY_EXISTS_MARKERS)


class WhitelistDailyService:
    """Safely expands and prunes allowed_write_barcodes once mapping_rebuild is ready."""

    SHRINK_ACK_KEY = "wl-scope-shrink"

    def __init__(self, db: Database, gateway: GatewayClient) -> None:
        self.db = db
        self.gateway = gateway
        self.mapping = MappingService(db, gateway)

    def run(self, *, now_iso: str | None = None) -> dict[str, Any]:
        ts = now_iso or ensure_utc_iso()
        now_dt = parse_iso(ts)
        assert now_dt is not None
        today_date = now_dt.date()
        today_str = today_date.isoformat()

        # 1. Pre-condition: mapping_rebuild must have succeeded on the same UTC natural day
        mr = self.db.get_job_state("mapping_rebuild")
        mr_dt = parse_iso(mr["last_run_at"]) if (mr and mr.get("last_run_at")) else None
        if mr is None or mr.get("last_status") != "ok" or mr_dt is None or mr_dt.date() != today_date:
            return {
                "skipped": True,
                "reason": "mapping_rebuild_not_ready_today",
                "added": 0,
                "removed": 0,
                "backlog": 0,
                "scopeSize": 0,
                "qualifiedPool": 0,
                "currentCount": self.db.get_allowlist()["count"],
                "shrinkTriggered": False,
            }

        # 2. Effective non-combo sync scope
        scope_set = self.mapping.get_effective_scope()
        scope_size = len(scope_set)

        # 3. Exclude barcodes with genuine write failures in the last 7 UTC natural days
        cutoff_date = today_date - timedelta(days=7)
        failed_rows = self.db.query_all(
            "SELECT barcode, reason, COALESCE(updated_at, attempt_at) AS ts FROM task_items WHERE status = 'failed'"
        )
        failed_7d: set[str] = set()
        for r in failed_rows:
            if _is_already_exists_reason(str(r.get("reason") or "")):
                continue
            r_dt = parse_iso(r.get("ts"))
            if r_dt is not None and cutoff_date <= r_dt.date() <= today_date:
                failed_7d.add(str(r["barcode"]))
            elif r_dt is None:
                # Fallback: check parent task created_at if item timestamp absent
                failed_7d.add(str(r["barcode"]))

        qualified_pool = scope_set - failed_7d

        # 4. Load current allowlist, pending removals, and healthy scope baseline
        current_wl = self.db.get_allowlist_set()
        pending_rows = self.db.query_all("SELECT barcode, first_seen_date FROM wl_pending_removals")
        pending = {str(r["barcode"]): str(r["first_seen_date"]) for r in pending_rows}
        prev_baseline_raw = self.db.get_meta("wl_scope_baseline")
        prev_baseline = int(prev_baseline_raw) if prev_baseline_raw is not None else None

        shrink_pct = get_wl_shrink_pct()
        shrink_triggered = bool(
            prev_baseline is not None
            and prev_baseline > 0
            and scope_size < prev_baseline * (1.0 - shrink_pct)
        )

        # Removal candidates ONLY compare against effective scope_set (never qualified_pool!)
        removal_candidates = current_wl - scope_set
        removed: list[str] = []
        new_pending: dict[str, str] = {}

        if shrink_triggered:
            # Pause all removals; clear pending mark only for items that returned to scope_set
            for bc, first_seen in pending.items():
                if bc in removal_candidates:
                    new_pending[bc] = first_seen
        else:
            for bc in sorted(removal_candidates):
                first_seen = pending.get(bc)
                if first_seen and first_seen < today_str:
                    removed.append(bc)
                else:
                    new_pending[bc] = first_seen or today_str

        # 5. Daily additions (not blocked by shrink guard)
        add_cap = get_wl_daily_add_cap()
        add_candidates = sorted(qualified_pool - current_wl)
        added = add_candidates[:add_cap]
        backlog = max(0, len(add_candidates) - len(added))

        final_wl = sorted((current_wl - set(removed)) | set(added))
        backup_json = json.dumps(sorted(current_wl), ensure_ascii=False)

        # 6. Backup + atomic update + read-back verification
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO wl_backup(id, barcodes_json, updated_at) VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET barcodes_json = excluded.barcodes_json, updated_at = excluded.updated_at
                """,
                (backup_json, ts),
            )
            conn.execute("DELETE FROM write_allowlist")
            for bc in final_wl:
                conn.execute(
                    "INSERT INTO write_allowlist(barcode, updated_at, operator) VALUES (?, ?, 'whitelist_daily')",
                    (bc, ts),
                )
            conn.execute(
                "UPDATE allowlist_meta SET updated_at = ?, operator = 'whitelist_daily' WHERE id = 1",
                (ts,),
            )
            conn.execute("DELETE FROM wl_pending_removals")
            for bc, f_date in sorted(new_pending.items()):
                conn.execute(
                    "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?)",
                    (bc, f_date, ts),
                )
            if not shrink_triggered:
                conn.execute(
                    """
                    INSERT INTO kv_meta(key, value, updated_at) VALUES ('wl_scope_baseline', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (str(scope_size), ts),
                )

        readback = self.db.get_allowlist()["barcodes"]
        if set(readback) != set(final_wl):
            # Rollback from backup if read-back diverges
            restored = json.loads(backup_json)
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM write_allowlist")
                for bc in restored:
                    conn.execute(
                        "INSERT INTO write_allowlist(barcode, updated_at, operator) VALUES (?, ?, 'whitelist_rollback')",
                        (bc, ts),
                    )
            raise RuntimeError("whitelist readback verification failed; restored from backup")

        if shrink_triggered:
            self.mapping.set_attention(
                self.SHRINK_ACK_KEY,
                signature=f"wl-shrink:{prev_baseline}->{scope_size}",
                severity="high",
                title="有效同步范围异常萎缩，已暂停白名单移除",
                message=f"当晨有效范围 {scope_size} 较健康基线 {prev_baseline} 缩水超 {shrink_pct * 100:.1f}%",
                count=max(0, int(prev_baseline or 0) - scope_size),
                now_iso=ts,
            )
        else:
            self.mapping.clear_attention(self.SHRINK_ACK_KEY, ts)

        return {
            "skipped": False,
            "added": len(added),
            "removed": len(removed),
            "backlog": backlog,
            "scopeSize": scope_size,
            "qualifiedPool": len(qualified_pool),
            "currentCount": len(readback),
            "shrinkTriggered": shrink_triggered,
            "pendingCount": len(new_pending),
        }
