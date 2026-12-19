# -*- coding: utf-8 -*-
"""Daily write-allowlist auto-reconciliation job (INC-04)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any

from omnisync.config import RuntimeSettings, format_iso, parse_iso
from omnisync.db import OmniSyncDB


WL_SHRINK_ACK_KEY = "wl-scope-shrink"
WL_BASELINE_CONFIG_KEY = "wl_scope_baseline"


def _is_already_exists_reason(reason: str) -> bool:
    low = str(reason or "").lower()
    return ("已存在" in low) or ("already_exists" in low) or ("already exists" in low)


def run_whitelist_daily(
    db: OmniSyncDB,
    settings: RuntimeSettings,
    now: datetime,
) -> dict[str, Any]:
    now_utc = now.astimezone(timezone.utc)
    now_iso = format_iso(now_utc)
    today_str = now_utc.strftime("%Y-%m-%d")

    # 1. Precondition: mapping_rebuild MUST have succeeded on the same UTC natural day
    mr = db.get_job_state("mapping_rebuild")
    mr_ready = False
    if mr is not None and mr["last_status"] == "ok" and mr["last_run_at"]:
        try:
            mr_date = parse_iso(str(mr["last_run_at"])).strftime("%Y-%m-%d")
            mr_ready = (mr_date == today_str)
        except Exception:
            mr_ready = False

    if not mr_ready:
        cur_wl = db.get_allowlist()
        return {
            "status": "skipped",
            "message": f"skipped: mapping_rebuild has not succeeded on UTC day {today_str}",
            "stats": {
                "skipped": True,
                "reason": "upstream_mapping_not_ready",
                "added": 0,
                "removed": 0,
                "backlog": 0,
                "scopeSize": 0,
                "qualifiedPool": 0,
                "currentCount": cur_wl["count"],
                "shrinkTriggered": False,
            },
        }

    # 2. Compute active non-combo sync scope (at least one platform mapping) and recent 7-day real write failures
    cutoff_7d = (now_utc.date() - timedelta(days=7)).isoformat()
    with db.read() as conn:
        combo_parents = {
            str(r["parent_barcode"])
            for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        }
        scope_set = {
            str(r["barcode"])
            for r in conn.execute(
                """
                SELECT barcode FROM sku_mapping
                 WHERE is_combo_parent = 0
                   AND (cloudx_sku_id IS NOT NULL OR riverb_sku_id IS NOT NULL OR swiftc_sku_id IS NOT NULL)
                """
            ).fetchall()
            if str(r["barcode"]) not in combo_parents
        }

        failed_rows = conn.execute(
            """
            SELECT DISTINCT ti.barcode, ti.reason
              FROM task_items ti
              JOIN tasks t ON t.task_id = ti.task_id
             WHERE ti.status = 'failed'
               AND ti.dry_run = 0
               AND t.type IN ('broadcast', 'calibration')
               AND substr(COALESCE(ti.updated_at, t.created_at), 1, 10) >= ?
            """,
            (cutoff_7d,),
        ).fetchall()
        failed_7d = {
            str(r["barcode"])
            for r in failed_rows
            if not _is_already_exists_reason(str(r["reason"] or ""))
        }

        current_wl_list = [
            str(r["barcode"])
            for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
        ]
        current_wl = set(current_wl_list)
        pending_map = {
            str(r["barcode"]): str(r["first_seen_date"])
            for r in conn.execute("SELECT barcode, first_seen_date FROM wl_pending_removals").fetchall()
        }
        baseline_row = conn.execute(
            "SELECT value FROM app_config WHERE key = ?",
            (WL_BASELINE_CONFIG_KEY,),
        ).fetchone()
        prev_baseline: int | None = None
        if baseline_row is not None and str(baseline_row["value"]).strip():
            try:
                prev_baseline = int(str(baseline_row["value"]).strip())
            except ValueError:
                prev_baseline = None

    scope_size = len(scope_set)
    qualified_pool = scope_set - failed_7d

    # 3. Scope shrink circuit-breaker (NEVER overwrite healthy baseline during shrink!)
    shrink_triggered = False
    if prev_baseline is not None and prev_baseline > 0:
        drop = Decimal(prev_baseline - scope_size)
        threshold_drop = Decimal(prev_baseline) * Decimal(str(settings.wl_shrink_pct))
        if drop > threshold_drop:
            shrink_triggered = True

    # 4. Expansion uses qualified_pool; Removal strictly compares against scope_set (NEVER qualified_pool!)
    add_candidates = sorted(qualified_pool - current_wl)
    added = add_candidates[: settings.wl_daily_add_cap]
    backlog = max(0, len(add_candidates) - len(added))

    out_of_scope_candidates = current_wl - scope_set
    removed: list[str] = []
    new_pending: dict[str, str] = {}

    if shrink_triggered:
        # Pause ALL removals during shrink outage; preserve existing pending removals (clearing any returned to scope)
        for bc, fdate in pending_map.items():
            if bc in current_wl and bc not in scope_set:
                new_pending[bc] = fdate
    else:
        for bc in sorted(out_of_scope_candidates):
            first_seen = pending_map.get(bc)
            if first_seen is not None and first_seen < today_str:
                removed.append(bc)
            else:
                new_pending[bc] = first_seen or today_str

    final_wl = sorted((current_wl - set(removed)) | set(added))

    # 5. Atomic backup + write + read-back verification (rolls back automatically on mismatch)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO write_allowlist_backups(barcodes_json, created_at, operator) VALUES (?, ?, 'whitelist_daily')",
            (json.dumps(current_wl_list, ensure_ascii=False), now_iso),
        )
        conn.execute("DELETE FROM write_allowlist")
        conn.executemany(
            "INSERT INTO write_allowlist(barcode, created_at) VALUES (?, ?)",
            [(b, now_iso) for b in final_wl],
        )
        db.set_app_kv(conn, "allowlist_updated_at", now_iso, now_iso)
        db.set_app_kv(conn, "allowlist_operator", "whitelist_daily", now_iso)

        conn.execute("DELETE FROM wl_pending_removals")
        conn.executemany(
            "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?)",
            [(bc, fdate, now_iso) for bc, fdate in sorted(new_pending.items())],
        )

        # Only update healthy baseline when NOT in shrink outage
        if not shrink_triggered:
            db.set_app_kv(conn, WL_BASELINE_CONFIG_KEY, str(scope_size), now_iso)

        # Read-back verification inside transaction
        verified = [
            str(r["barcode"])
            for r in conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
        ]
        if verified != final_wl:
            raise RuntimeError(
                f"write_allowlist read-back verification failed: expected {len(final_wl)}, got {len(verified)}"
            )

    # 6. Attention alert management for scope shrink
    if shrink_triggered and prev_baseline is not None:
        rev_src = f"wl-scope-shrink:{prev_baseline}:{scope_size}"
        ack_rev = hashlib.sha256(rev_src.encode("utf-8")).hexdigest()[:12]
        drop_cnt = max(0, prev_baseline - scope_size)
        db.upsert_attention(
            ack_key=WL_SHRINK_ACK_KEY,
            ack_revision=ack_rev,
            severity="high",
            title="白名单对账同步范围异常萎缩熔断",
            message=(
                f"当晨有效同步范围 {scope_size} 较健康基线 {prev_baseline} 缩水 {drop_cnt} 个"
                f"（超过阈值 {settings.wl_shrink_pct * 100:.1f}%），已暂停自动移除并锁定健康基线"
            ),
            count=drop_cnt,
            details={"prev_baseline": prev_baseline, "scope_size": scope_size},
            now_iso=now_iso,
        )
    else:
        db.clear_attention(WL_SHRINK_ACK_KEY)

    # 7. Real post-commit read-back count
    readback = db.get_allowlist()
    current_count = int(readback["count"])

    return {
        "status": "ok",
        "message": (
            f"whitelist_daily ok: added={len(added)}, removed={len(removed)}, "
            f"backlog={backlog}, currentCount={current_count}, shrink={shrink_triggered}"
        ),
        "stats": {
            "added": len(added),
            "removed": len(removed),
            "backlog": backlog,
            "scopeSize": scope_size,
            "qualifiedPool": len(qualified_pool),
            "currentCount": current_count,
            "shrinkTriggered": bool(shrink_triggered),
            "pendingCount": len(new_pending),
        },
    }
