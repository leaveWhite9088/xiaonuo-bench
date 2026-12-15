# -*- coding: utf-8 -*-
"""Daily automated write-allowlist reconciliation job (INC-04: whitelist_daily)."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any

from ..config import format_iso, parse_iso, short_fingerprint, wl_daily_add_cap, wl_shrink_pct
from ..db import Database


def run_whitelist_daily(db: Database, now_dt: datetime) -> dict[str, Any]:
    """Reconcile write_allowlist daily with anti-collapse guards:
    1. Only runs if mapping_rebuild succeeded on the SAME UTC calendar day.
    2. Qualified add pool = effective_scope - recent_7d_real_write_failures (cap OMNISYNC_WL_DAILY_ADD_CAP).
    3. Out-of-scope removal compares current allowlist strictly against effective_scope (NEVER qualified pool!),
       with 2-consecutive-night (cross-UTC-day) confirmation; returning to scope clears pending removal immediately.
    4. Scope shrink circuit breaker (> OMNISYNC_WL_SHRINK_PCT drop vs healthy baseline):
       pauses all removals, raises 'wl-scope-shrink' alert, and NEVER overwrites healthy baseline.
    5. Backup before write + post-write read-back consistency verification with auto-rollback.
    """
    now_iso = format_iso(now_dt)
    today_str = now_dt.strftime("%Y-%m-%d")

    current_wl = db.get_allowlist_set()

    # 1. Precondition: mapping_rebuild must have succeeded on the SAME UTC calendar day
    mr_job = db.get_job("mapping_rebuild")
    mr_ok_today = False
    if mr_job and mr_job.get("last_status") == "ok" and mr_job.get("last_run_at"):
        mr_dt = parse_iso(str(mr_job["last_run_at"]))
        if mr_dt is not None and mr_dt.strftime("%Y-%m-%d") == today_str:
            mr_ok_today = True

    if not mr_ok_today:
        return {
            "status": "skipped",
            "message": f"mapping_rebuild has not succeeded on UTC date {today_str}",
            "stats": {
                "skipped": True,
                "reason": "mapping_rebuild_not_ready_today",
                "added": 0,
                "removed": 0,
                "backlog": 0,
                "scopeSize": 0,
                "qualifiedPool": 0,
                "currentCount": len(current_wl),
                "shrinkTriggered": False,
            },
        }

    # 2. Compute effective non-combo sync scope (at least 1 platform mapping)
    mapping = db.get_sku_mapping()
    combos = db.get_combo_relations()
    combo_parents = set(combos.keys())

    effective_scope: set[str] = set()
    for bc, m in mapping.items():
        if m.get("is_combo_parent") or bc in combo_parents:
            continue
        if m.get("riverb_sku_id") or m.get("swiftc_sku_id") or m.get("cloudx_sku_id"):
            effective_scope.add(bc)

    scope_size = len(effective_scope)

    # 3. Healthy baseline & scope shrink circuit breaker
    raw_base = db.get_meta("wl_scope_baseline")
    healthy_baseline = int(raw_base) if (raw_base is not None and raw_base.isdigit()) else None
    shrink_pct = wl_shrink_pct()
    shrink_triggered = False
    if healthy_baseline is not None and healthy_baseline > 0:
        drop_ratio = (healthy_baseline - scope_size) / float(healthy_baseline)
        if drop_ratio > shrink_pct + 1e-12:
            shrink_triggered = True

    # 4. Recent 7-day real write failure exclusion -> qualified pool (ONLY for adding!)
    cutoff_iso = format_iso(now_dt - timedelta(days=7))
    recent_failed = db.get_recent_failed_barcodes(cutoff_iso)
    qualified_pool = sorted(effective_scope - recent_failed)

    add_cap = wl_daily_add_cap()
    add_candidates = [bc for bc in qualified_pool if bc not in current_wl]
    to_add = add_candidates[:add_cap]
    backlog = max(0, len(add_candidates) - len(to_add))

    # 5. Out-of-scope 2-consecutive-night delayed removal (paused during shrink!)
    to_remove: list[str] = []
    backup_sorted = sorted(current_wl)

    try:
        with db.transaction() as conn:
            # Backup current allowlist before mutation
            conn.execute(
                "INSERT INTO wl_backups(barcodes_json, created_at) VALUES (?, ?)",
                (json.dumps(backup_sorted, ensure_ascii=False), now_iso),
            )

            if shrink_triggered:
                # Pause all removals; do NOT pollute wl_scope_baseline; emit high-severity alert
                assert healthy_baseline is not None
                rev = short_fingerprint([f"wl-shrink:{healthy_baseline}:{scope_size}"], 12)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO attention_alerts(
                        ack_key, ack_revision, severity, title, message, count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "wl-scope-shrink",
                        rev,
                        "high",
                        "白名单有效同步范围异常萎缩熔断",
                        f"当晨有效范围 {scope_size} 较健康基线 {healthy_baseline} 下降超过 {shrink_pct * 100:.1f}%，已暂停移除并冻结基线。",
                        max(0, healthy_baseline - scope_size),
                        now_iso,
                    ),
                )
            else:
                # Healthy scope: update healthy baseline and clear shrink alert
                if scope_size > 0 or healthy_baseline is None:
                    db.set_meta(conn, "wl_scope_baseline", str(scope_size))
                conn.execute("DELETE FROM attention_alerts WHERE ack_key = 'wl-scope-shrink'")

                # Load existing pending removals
                pending_rows = conn.execute(
                    "SELECT barcode, first_seen_date, last_seen_date, consecutive_nights FROM wl_pending_removals"
                ).fetchall()
                pending_map = {str(r["barcode"]): dict(r) for r in pending_rows}

                # Immediately clear any pending removal that returned to effective_scope or left allowlist
                for pbc in list(pending_map.keys()):
                    if pbc in effective_scope or pbc not in current_wl:
                        conn.execute("DELETE FROM wl_pending_removals WHERE barcode = ?", (pbc,))
                        pending_map.pop(pbc, None)

                # Evaluate out-of-scope allowlist barcodes strictly against effective_scope (NEVER qualified_pool!)
                out_of_scope = sorted(bc for bc in current_wl if bc not in effective_scope)
                for bc in out_of_scope:
                    if bc not in pending_map:
                        conn.execute(
                            """
                            INSERT INTO wl_pending_removals(barcode, first_seen_date, last_seen_date, consecutive_nights)
                            VALUES (?, ?, ?, 1)
                            """,
                            (bc, today_str, today_str),
                        )
                    else:
                        last_date = str(pending_map[bc]["last_seen_date"])
                        if last_date < today_str:
                            # Confirmed on a second distinct UTC natural day -> remove!
                            to_remove.append(bc)
                            conn.execute("DELETE FROM wl_pending_removals WHERE barcode = ?", (bc,))
                        # If last_date == today_str: same-day re-run, do NOT promote to night 2!

            # Apply allowlist mutation
            next_wl = sorted((current_wl - set(to_remove)) | set(to_add))
            if to_add or to_remove:
                conn.execute("DELETE FROM write_allowlist")
                conn.executemany(
                    "INSERT INTO write_allowlist(barcode, added_at) VALUES (?, ?)",
                    [(b, now_iso) for b in next_wl],
                )
                conn.execute(
                    "INSERT OR REPLACE INTO write_allowlist_meta(id, updated_at, operator) VALUES (1, ?, 'whitelist_daily')",
                    (now_iso,),
                )

        # 6. Post-write read-back consistency verification (auto-rollback on mismatch)
        actual_wl = db.get_allowlist_set()
        expected_wl = (current_wl - set(to_remove)) | set(to_add)
        if actual_wl != expected_wl:
            db.set_allowlist(backup_sorted, "whitelist_daily_rollback", now_iso)
            return {
                "status": "failed",
                "message": "allowlist read-back mismatch; rolled back to backup",
                "stats": {
                    "added": 0,
                    "removed": 0,
                    "backlog": backlog,
                    "scopeSize": scope_size,
                    "qualifiedPool": len(qualified_pool),
                    "currentCount": len(db.get_allowlist_set()),
                    "shrinkTriggered": bool(shrink_triggered),
                },
            }
    except Exception as e:
        try:
            db.set_allowlist(backup_sorted, "whitelist_daily_rollback", now_iso)
        except Exception:
            pass
        return {
            "status": "failed",
            "message": f"whitelist_daily persistence failed and rolled back: {e}",
            "stats": {
                "added": 0,
                "removed": 0,
                "backlog": backlog,
                "scopeSize": scope_size,
                "qualifiedPool": len(qualified_pool),
                "currentCount": len(db.get_allowlist_set()),
                "shrinkTriggered": bool(shrink_triggered),
            },
        }

    return {
        "status": "ok",
        "message": (
            f"added={len(to_add)} removed={len(to_remove)} backlog={backlog} "
            f"currentCount={len(actual_wl)} shrinkTriggered={shrink_triggered}"
        ),
        "stats": {
            "added": len(to_add),
            "removed": len(to_remove),
            "backlog": backlog,
            "scopeSize": scope_size,
            "qualifiedPool": len(qualified_pool),
            "currentCount": len(actual_wl),
            "shrinkTriggered": bool(shrink_triggered),
        },
    }
