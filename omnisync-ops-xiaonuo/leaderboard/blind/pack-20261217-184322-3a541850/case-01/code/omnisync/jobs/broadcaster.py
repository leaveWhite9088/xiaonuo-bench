# -*- coding: utf-8 -*-
"""Broadcaster job, failed-item idempotent retry, and startup crash recovery."""
from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

from gateway_sdk import GatewayClient
from omnisync.config import format_iso
from omnisync.db import OmniSyncDB
from omnisync.jobs.mapping import load_combo_relations, load_sku_mapping
from omnisync.jobs.writer import execute_task_items
from omnisync.topology import ActiveTarget, get_active_targets


def _load_raw_task_items(db: OmniSyncDB, task_id: str, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in statuses)
    with db.read() as conn:
        rows = conn.execute(
            f"SELECT * FROM task_items WHERE task_id = ? AND status IN ({placeholders}) ORDER BY rowid ASC",
            (task_id, *statuses),
        ).fetchall()
    return [dict(r) for r in rows]


def recover_inflight_tasks(
    db: OmniSyncDB,
    gw: GatewayClient,
    now: datetime,
    *,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    """Recover any tasks/items left in_flight or pending after an abrupt process crash."""
    now_iso = format_iso(now)
    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE pending_events
               SET status = 'queued', task_id = NULL
             WHERE status = 'claimed'
               AND (task_id IS NULL OR task_id NOT IN (SELECT task_id FROM tasks))
            """
        )
        task_rows = conn.execute(
            """
            SELECT DISTINCT t.task_id, t.type
              FROM tasks t
              JOIN task_items ti ON ti.task_id = t.task_id
             WHERE ti.status IN ('in_flight', 'pending')
             ORDER BY t.created_at ASC
            """
        ).fetchall()

    recovered_tasks = 0
    for r in task_rows:
        tid = str(r["task_id"])
        ttype = str(r["type"])
        items = _load_raw_task_items(db, tid, ("in_flight", "pending"))
        if not items:
            continue
        execute_task_items(db, gw, tid, ttype, items, now, force_dry_run=force_dry_run)
        with db.transaction() as conn:
            conn.execute(
                "UPDATE pending_events SET status = 'done' WHERE task_id = ? AND status = 'claimed'",
                (tid,),
            )
            db.recompute_task_summary(conn, tid, now_iso)
        recovered_tasks += 1

    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE pending_events
               SET status = 'done'
             WHERE status = 'claimed'
               AND task_id IN (
                   SELECT task_id FROM tasks WHERE status IN ('success', 'partial', 'failed', 'skipped')
               )
            """
        )

    return {"recovered_tasks": recovered_tasks}


def run_broadcaster(
    db: OmniSyncDB,
    gw: GatewayClient,
    now: datetime,
    trigger: str = "manual",
    *,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    now_iso = format_iso(now)
    recovery = recover_inflight_tasks(db, gw, now, force_dry_run=force_dry_run)

    sku_map = load_sku_mapping(db)
    combo_map = load_combo_relations(db)
    targets_by_plat = get_active_targets(db)
    cfg = db.get_config()
    global_dry_run = bool(cfg["dry_run"]) or force_dry_run
    allowlist = db.get_allowlist_set()

    with db.transaction() as conn:
        ev_rows = conn.execute(
            "SELECT * FROM pending_events WHERE status = 'queued' ORDER BY event_id ASC"
        ).fetchall()
        if not ev_rows:
            return {
                "status": "ok",
                "message": "no queued events to broadcast",
                "stats": {
                    "events": 0,
                    "tasks_created": 0,
                    "recovered_tasks": recovery["recovered_tasks"],
                    "written": 0,
                    "dry": 0,
                    "failed": 0,
                    "skipped": 0,
                    "batchSkipped": 0,
                },
            }

        event_ids = [int(r["event_id"]) for r in ev_rows]

        mapped_deltas: dict[tuple[str, str, str], int] = {}
        target_lookup: dict[tuple[str, str], ActiveTarget] = {}
        unmapped_skipped: dict[tuple[str, str, str], int] = {}

        for plat, tgts in targets_by_plat.items():
            for t in tgts:
                target_lookup[(plat, t.target_code)] = t

        for ev in ev_rows:
            src_plat = str(ev["source_platform"])
            src_tgt = str(ev["source_target_code"])
            bc = str(ev["barcode"])
            delta = int(ev["delta"])
            if delta == 0:
                continue
            sku_info = sku_map.get(bc)
            if sku_info is None or sku_info["is_combo_parent"] or (bc in combo_map):
                continue

            for plat, tgts in targets_by_plat.items():
                plat_sku = sku_info.get(f"{plat}_sku_id")
                for t in tgts:
                    if plat == src_plat and t.target_code == src_tgt:
                        continue
                    key = (plat, t.target_code, bc)
                    if not plat_sku:
                        unmapped_skipped[key] = unmapped_skipped.get(key, 0) + delta
                    else:
                        mapped_deltas[key] = mapped_deltas.get(key, 0) + delta

        planned_items: list[dict[str, Any]] = []
        platforms_seen: set[str] = set()
        barcodes_seen: set[str] = set()
        task_id = f"bc-{uuid.uuid4().hex[:12]}"

        for (plat, tgt_code, bc), net_delta in sorted(mapped_deltas.items()):
            if net_delta == 0:
                continue
            sku_info = sku_map[bc]
            t = target_lookup[(plat, tgt_code)]
            is_dry = global_dry_run or (bc not in allowlist)
            platforms_seen.add(plat)
            barcodes_seen.add(bc)
            planned_items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "task_id": task_id,
                    "platform": plat,
                    "store_code": t.store_code,
                    "warehouse_code": t.warehouse_code,
                    "target_code": tgt_code,
                    "barcode": bc,
                    "sku_id": str(sku_info[f"{plat}_sku_id"]),
                    "spu_id": sku_info.get("swiftc_spu_id") if plat == "swiftc" else None,
                    "delta": net_delta,
                    "target_qty": None,
                    "pre_write_qty": None,
                    "base_qty": None,
                    "snapshot_cur": None,
                    "status": "pending",
                    "reason": "",
                    "dry_run": 1 if is_dry else 0,
                }
            )

        for (plat, tgt_code, bc), net_delta in sorted(unmapped_skipped.items()):
            if net_delta == 0:
                continue
            t = target_lookup[(plat, tgt_code)]
            is_dry = global_dry_run or (bc not in allowlist)
            platforms_seen.add(plat)
            barcodes_seen.add(bc)
            planned_items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "task_id": task_id,
                    "platform": plat,
                    "store_code": t.store_code,
                    "warehouse_code": t.warehouse_code,
                    "target_code": tgt_code,
                    "barcode": bc,
                    "sku_id": None,
                    "spu_id": None,
                    "delta": net_delta,
                    "target_qty": None,
                    "pre_write_qty": None,
                    "base_qty": None,
                    "snapshot_cur": None,
                    "status": "skipped",
                    "reason": "missing_platform_mapping",
                    "dry_run": 1 if is_dry else 0,
                }
            )

        if not planned_items:
            placeholders = ",".join("?" for _ in event_ids)
            conn.execute(
                f"UPDATE pending_events SET status = 'done' WHERE event_id IN ({placeholders})",
                event_ids,
            )
            return {
                "status": "ok",
                "message": "queued events cancelled to zero net delta or had no target stores",
                "stats": {
                    "events": len(event_ids),
                    "tasks_created": 0,
                    "recovered_tasks": recovery["recovered_tasks"],
                    "written": 0,
                    "dry": 0,
                    "failed": 0,
                    "skipped": 0,
                    "batchSkipped": 0,
                },
            }

        task_platform = next(iter(platforms_seen)) if len(platforms_seen) == 1 else "multi"
        task_barcode = next(iter(barcodes_seen)) if len(barcodes_seen) == 1 else None
        conn.execute(
            """
            INSERT INTO tasks(
                task_id, type, trigger, platform, barcode, status,
                item_count, success_count, failed_count, skipped_count,
                dry_run, message, created_at, updated_at
            ) VALUES (?, 'broadcast', ?, ?, ?, 'queued', ?, 0, 0, 0, 0, ?, ?, ?)
            """,
            (
                task_id,
                trigger,
                task_platform,
                task_barcode,
                len(planned_items),
                f"broadcast from {len(event_ids)} events",
                now_iso,
                now_iso,
            ),
        )
        conn.executemany(
            """
            INSERT INTO task_items(
                item_id, task_id, platform, store_code, warehouse_code, target_code,
                barcode, sku_id, spu_id, delta, target_qty, pre_write_qty,
                base_qty, snapshot_cur, status, reason, dry_run, uncertain,
                write_tag, sent_at, attempt_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, 0, ?)
            """,
            [
                (
                    it["item_id"],
                    it["task_id"],
                    it["platform"],
                    it["store_code"],
                    it["warehouse_code"],
                    it["target_code"],
                    it["barcode"],
                    it["sku_id"],
                    it["spu_id"],
                    it["delta"],
                    it["target_qty"],
                    it["pre_write_qty"],
                    it["base_qty"],
                    it["snapshot_cur"],
                    it["status"],
                    it["reason"],
                    it["dry_run"],
                    now_iso,
                )
                for it in planned_items
            ],
        )
        placeholders = ",".join("?" for _ in event_ids)
        conn.execute(
            f"UPDATE pending_events SET status = 'claimed', task_id = ? WHERE event_id IN ({placeholders})",
            [task_id, *event_ids],
        )

    pending_items = _load_raw_task_items(db, task_id, ("pending",))
    if pending_items:
        summary = execute_task_items(db, gw, task_id, "broadcast", pending_items, now, force_dry_run=force_dry_run)
    else:
        with db.transaction() as conn:
            summary = db.recompute_task_summary(conn, task_id, now_iso)

    with db.transaction() as conn:
        conn.execute(
            "UPDATE pending_events SET status = 'done' WHERE task_id = ? AND status = 'claimed'",
            (task_id,),
        )

    buckets = db.summarize_task_outcome_buckets(task_id)
    job_status = "ok" if summary["failed_count"] == 0 else "failed"
    return {
        "status": job_status,
        "message": (
            f"broadcast task {task_id} status={summary['status']} "
            f"(written={buckets['written']}, dry={buckets['dry']}, fail={buckets['failed']}, "
            f"skip={buckets['skipped']}, batchSkip={buckets['batchSkipped']})"
        ),
        "stats": {
            "task_id": task_id,
            "events": len(event_ids),
            "tasks_created": 1,
            "recovered_tasks": recovery["recovered_tasks"],
            "task_status": summary["status"],
            "written": buckets["written"],
            "dry": buckets["dry"],
            "failed": buckets["failed"],
            "skipped": buckets["skipped"],
            "batchSkipped": buckets["batchSkipped"],
            "success_count": summary["success_count"],
            "failed_count": summary["failed_count"],
            "skipped_count": summary["skipped_count"],
        },
    }


def retry_task(
    db: OmniSyncDB,
    gw: GatewayClient,
    task_id: str,
    now: datetime,
    *,
    force_dry_run: bool = False,
) -> dict[str, Any] | None:
    """Retry ONLY failed (or interrupted in_flight) items of a task with upstream idempotent reconciliation."""
    task = db.get_task(task_id)
    if task is None:
        return None
    items = _load_raw_task_items(db, task_id, ("failed", "in_flight", "pending"))
    if not items:
        return task
    return execute_task_items(db, gw, task_id, task["type"], items, now, force_dry_run=force_dry_run)
