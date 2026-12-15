# -*- coding: utf-8 -*-
"""Broadcaster job, task retry, and startup/interrupted task recovery (Stage 2 hardened)."""
from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

from gateway_sdk import GatewayClient

from ..config import VALID_PLATFORMS, format_iso
from ..db import Database
from .writer import execute_task_items


def _load_task_items_raw(db: Database, task_id: str, *, where_sql: str = "", params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    sql = (
        "SELECT item_id, task_id, platform, store_code, warehouse_code, target_code, "
        "barcode, sku_id, spu_id, delta, target_qty, base_qty, snapshot_cur, pre_stock, "
        "status, write_state, intent_reason, dispatched_at, reason, dry_run, created_at, updated_at "
        "FROM task_items WHERE task_id = ?"
    )
    if where_sql:
        sql += f" AND ({where_sql})"
    sql += " ORDER BY item_id ASC"
    with db.read() as conn:
        rows = conn.execute(sql, (task_id, *params)).fetchall()
    return [dict(r) for r in rows]


def recover_interrupted_work(
    db: Database,
    gw: GatewayClient,
    now_dt: datetime,
    *,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    """Recover any crash-interrupted pending_events and inflight/pending task_items."""
    now_iso = format_iso(now_dt)
    recovered_events = 0
    recovered_tasks = 0

    with db.transaction() as conn:
        proc_tasks = conn.execute(
            "SELECT DISTINCT task_id FROM pending_events WHERE status = 'processing'"
        ).fetchall()
        for r in proc_tasks:
            tid = r["task_id"]
            if not tid:
                conn.execute("UPDATE pending_events SET status = 'queued' WHERE status = 'processing' AND task_id IS NULL")
                continue
            cnt = conn.execute("SELECT COUNT(1) AS c FROM task_items WHERE task_id = ?", (tid,)).fetchone()["c"]
            if cnt == 0:
                res = conn.execute(
                    "UPDATE pending_events SET status = 'queued', task_id = NULL WHERE status = 'processing' AND task_id = ?",
                    (tid,),
                )
                recovered_events += res.rowcount
                conn.execute("DELETE FROM tasks WHERE task_id = ?", (tid,))
            else:
                conn.execute(
                    "UPDATE pending_events SET status = 'dispatched' WHERE status = 'processing' AND task_id = ?",
                    (tid,),
                )

    with db.read() as conn:
        interrupted_tasks = conn.execute(
            """
            SELECT DISTINCT t.task_id, t.type
            FROM tasks t
            JOIN task_items ti ON ti.task_id = t.task_id
            WHERE ti.write_state IN ('inflight', 'pending') AND ti.status IN ('pending', 'queued', 'retrying')
            ORDER BY t.created_at ASC
            """
        ).fetchall()

    for r in interrupted_tasks:
        tid = str(r["task_id"])
        ttype = str(r["type"])
        items = _load_task_items_raw(
            db,
            tid,
            where_sql="write_state IN ('inflight', 'pending') AND status IN ('pending', 'queued', 'retrying')",
        )
        if not items:
            continue
        execute_task_items(db, gw, tid, ttype, items, now_dt, force_dry_run=force_dry_run)
        with db.transaction() as conn:
            db.recompute_task_summary(conn, tid, now_iso)
        recovered_tasks += 1

    return {"recovered_events": recovered_events, "recovered_tasks": recovered_tasks}


def run_broadcaster(
    db: Database,
    gw: GatewayClient,
    now_dt: datetime,
    trigger: str = "manual",
    *,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    now_iso = format_iso(now_dt)

    rec = recover_interrupted_work(db, gw, now_dt, force_dry_run=force_dry_run)

    task_id = f"bc-{uuid.uuid4().hex[:12]}"
    with db.transaction() as conn:
        queued = conn.execute(
            """
            SELECT event_id, platform, flow_id, source_target_code, barcode, delta, flow_created_at
            FROM pending_events
            WHERE status = 'queued'
            ORDER BY event_id ASC
            """
        ).fetchall()
        if not queued:
            return {
                "status": "ok",
                "message": "no queued events",
                "stats": {
                    "events": 0,
                    "written": 0,
                    "dry": 0,
                    "failed": 0,
                    "skipped": 0,
                    "batchSkipped": 0,
                    "recovered_events": rec["recovered_events"],
                    "recovered_tasks": rec["recovered_tasks"],
                },
            }

        event_ids = [int(r["event_id"]) for r in queued]
        conn.execute(
            """
            INSERT INTO tasks(
                task_id, type, trigger, platform, barcode, status,
                item_count, success_count, failed_count, skipped_count,
                dry_run, message, created_at, updated_at
            ) VALUES (?, 'broadcast', ?, NULL, NULL, 'queued', 0, 0, 0, 0, 0, '', ?, ?)
            """,
            (task_id, trigger, now_iso, now_iso),
        )
        conn.executemany(
            "UPDATE pending_events SET status = 'processing', task_id = ? WHERE event_id = ?",
            [(task_id, eid) for eid in event_ids],
        )

    cfg = db.get_config()
    global_dry_run = force_dry_run or bool(cfg["dry_run"])
    allowlist = db.get_allowlist_set()
    targets = db.get_active_targets()
    mapping = db.get_sku_mapping()
    combos = db.get_combo_relations()

    expanded: list[tuple[str, str, str, int]] = []
    for ev in queued:
        src_plat = str(ev["platform"])
        src_target = str(ev["source_target_code"])
        bc = str(ev["barcode"])
        delta = int(ev["delta"])
        if delta == 0:
            continue
        if bc in combos:
            for rel in combos[bc]:
                ch_delta = delta * int(rel["ratio"])
                if ch_delta != 0:
                    expanded.append((src_plat, src_target, str(rel["child_barcode"]), ch_delta))
        elif mapping.get(bc, {}).get("is_combo_parent"):
            continue
        else:
            expanded.append((src_plat, src_target, bc, delta))

    target_meta: dict[tuple[str, str], dict[str, Any]] = {}
    for plat in VALID_PLATFORMS:
        for t in targets[plat]:
            target_meta[(plat, t["target_code"])] = t

    net_deltas: dict[tuple[str, str, str], int] = {}
    touched_keys: set[tuple[str, str, str]] = set()
    for src_plat, src_target, bc, ch_delta in expanded:
        m = mapping.get(bc)
        if not m or m.get("is_combo_parent"):
            continue
        for plat in VALID_PLATFORMS:
            for t in targets[plat]:
                tcode = str(t["target_code"])
                if plat == src_plat and tcode == src_target:
                    continue
                key = (plat, tcode, bc)
                touched_keys.add(key)
                net_deltas[key] = net_deltas.get(key, 0) + ch_delta

    item_rows_to_insert: list[tuple[Any, ...]] = []
    for plat, tcode, bc in sorted(touched_keys):
        delta = net_deltas.get((plat, tcode, bc), 0)
        tinfo = target_meta[(plat, tcode)]
        m = mapping[bc]
        item_id = f"it-{uuid.uuid4().hex[:12]}"
        item_dry = 1 if (global_dry_run or (bc not in allowlist)) else 0

        if plat == "cloudx":
            sku_id = m.get("cloudx_sku_id")
            spu_id = None
        elif plat == "riverb":
            sku_id = m.get("riverb_sku_id")
            spu_id = None
        else:
            sku_id = m.get("swiftc_sku_id")
            spu_id = m.get("swiftc_spu_id")

        if delta == 0:
            status = "skipped"
            wstate = "skipped"
            reason = "net_zero_delta"
        elif not sku_id:
            status = "skipped"
            wstate = "skipped"
            reason = "missing_platform_mapping"
        else:
            status = "pending"
            wstate = "pending"
            reason = ""

        item_rows_to_insert.append(
            (
                item_id,
                task_id,
                plat,
                str(tinfo["store_code"]),
                tinfo["warehouse_code"],
                tcode,
                bc,
                sku_id,
                spu_id,
                delta,
                None,
                None,
                None,
                None,
                status,
                wstate,
                None,
                None,
                reason,
                item_dry,
                now_iso,
                now_iso,
            )
        )

    with db.transaction() as conn:
        if item_rows_to_insert:
            conn.executemany(
                """
                INSERT INTO task_items(
                    item_id, task_id, platform, store_code, warehouse_code, target_code,
                    barcode, sku_id, spu_id, delta, target_qty, base_qty, snapshot_cur,
                    pre_stock, status, write_state, intent_reason, dispatched_at,
                    reason, dry_run, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                item_rows_to_insert,
            )
        conn.execute(
            "UPDATE pending_events SET status = 'dispatched' WHERE status = 'processing' AND task_id = ?",
            (task_id,),
        )
        if not item_rows_to_insert:
            summary = db.recompute_task_summary(conn, task_id, now_iso, message="no actionable target items")
            return {
                "status": "ok",
                "message": "no actionable target items",
                "stats": {
                    "task_id": task_id,
                    "events": len(queued),
                    "written": 0,
                    "dry": 0,
                    "failed": 0,
                    "skipped": 0,
                    "batchSkipped": 0,
                },
            }

    pending_items = _load_task_items_raw(db, task_id, where_sql="status = 'pending'")
    execute_task_items(db, gw, task_id, "broadcast", pending_items, now_dt, force_dry_run=force_dry_run)

    with db.transaction() as conn:
        summary = db.recompute_task_summary(conn, task_id, now_iso, message=f"broadcast events={len(queued)}")
    breakdown = db.compute_task_item_breakdown(task_id)

    job_status = "ok" if summary["failed_count"] == 0 else "failed"
    return {
        "status": job_status,
        "message": f"task={task_id} status={summary['status']} written={breakdown['written']} dry={breakdown['dry']} failed={breakdown['failed']} skipped={breakdown['skipped']} batchSkipped={breakdown['batchSkipped']}",
        "stats": {
            "task_id": task_id,
            "events": len(queued),
            "item_count": summary["item_count"],
            "success_count": summary["success_count"],
            "failed_count": summary["failed_count"],
            "skipped_count": summary["skipped_count"],
            "written": breakdown["written"],
            "dry": breakdown["dry"],
            "failed": breakdown["failed"],
            "skipped": breakdown["skipped"],
            "batchSkipped": breakdown["batchSkipped"],
            "dry_run": summary["dry_run"],
        },
    }


def retry_task(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    now_dt: datetime,
    *,
    force_dry_run: bool = False,
) -> dict[str, Any] | None:
    """Retry only failed items of a task with atomic claiming and 504/unknown upstream reconciliation."""
    now_iso = format_iso(now_dt)

    with db.transaction() as conn:
        trow = conn.execute("SELECT task_id, type FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not trow:
            return None
        task_type = str(trow["type"])

        failed_rows = conn.execute(
            "SELECT item_id FROM task_items WHERE task_id = ? AND status = 'failed'",
            (task_id,),
        ).fetchall()
        if not failed_rows:
            return db.recompute_task_summary(conn, task_id, now_iso)

        failed_ids = [str(r["item_id"]) for r in failed_rows]
        conn.executemany(
            "UPDATE task_items SET status = 'retrying', updated_at = ? WHERE item_id = ?",
            [(now_iso, iid) for iid in failed_ids],
        )

    items_to_retry = _load_task_items_raw(db, task_id, where_sql="status = 'retrying'")
    execute_task_items(
        db,
        gw,
        task_id,
        task_type,
        items_to_retry,
        now_dt,
        force_dry_run=force_dry_run,
        retry_reread_transient=(task_type == "calibration"),
    )

    with db.transaction() as conn:
        summary = db.recompute_task_summary(conn, task_id, now_iso)
    return summary
