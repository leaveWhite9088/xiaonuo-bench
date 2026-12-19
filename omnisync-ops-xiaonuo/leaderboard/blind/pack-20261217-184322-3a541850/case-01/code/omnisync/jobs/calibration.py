# -*- coding: utf-8 -*-
"""Nightly full calibration with per-target budget braking, concurrent drift protection, and bounded reread retries."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import time
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import format_iso
from omnisync.db import OmniSyncDB
from omnisync.jobs.mapping import load_combo_relations, load_sku_mapping
from omnisync.jobs.writer import (
    _to_decimal,
    bulk_read_swiftc_safe,
    clamp_and_round_qty,
    execute_task_items,
    is_batch_managed_flag,
)
from omnisync.topology import ActiveTarget, get_active_targets, get_base_target


def _store_num(d: Decimal) -> int | float:
    return int(d) if d == d.to_integral_value() else float(d)


def run_full_calibration(
    db: OmniSyncDB,
    gw: GatewayClient,
    now: datetime,
    trigger: str = "manual",
    *,
    budget_sec: float | None = None,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    now_iso = format_iso(now)
    start_mono = time.monotonic()
    deadline: float | None = (start_mono + budget_sec) if budget_sec is not None else None
    reread_metrics = {"rereadRetried": 0, "rereadRetryOk": 0}

    base_target = get_base_target(db)
    if base_target is None:
        return {
            "status": "failed",
            "message": "no active riverb base store configured",
            "stats": {
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
                "rereadRetried": 0,
                "rereadRetryOk": 0,
                "unrun": 0,
                "budgetHit": False,
            },
        }

    sku_map = load_sku_mapping(db)
    combo_map = load_combo_relations(db)
    targets_by_plat = get_active_targets(db)
    cfg = db.get_config()
    global_dry_run = bool(cfg["dry_run"]) or force_dry_run
    allowlist = db.get_allowlist_set()

    calibratable: list[dict[str, Any]] = [
        info
        for info in sku_map.values()
        if info["riverb_sku_id"] and not info["is_combo_parent"] and (info["barcode"] not in combo_map)
    ]

    rb_targets = [t for t in targets_by_plat["riverb"] if t.target_code != base_target.target_code]
    sc_targets = list(targets_by_plat["swiftc"])
    cx_targets = list(targets_by_plat["cloudx"])

    # Step 1: Export base warehouse stock snapshot
    base_resp = gw.riverb_export_warehouse_stock(base_target.target_code)
    base_by_sku: dict[str, Decimal] = {}
    base_by_bc: dict[str, Decimal] = {}
    for row in base_resp.get("items") or []:
        try:
            qty = _to_decimal(row["qty"])
        except ValueError:
            continue
        if row.get("sku_id"):
            base_by_sku[str(row["sku_id"])] = qty
        if row.get("barcode"):
            base_by_bc[str(row["barcode"])] = qty

    base_items: list[tuple[dict[str, Any], Decimal]] = []
    missing_base = 0
    for info in calibratable:
        bqty = base_by_sku.get(str(info["riverb_sku_id"]))
        if bqty is None:
            bqty = base_by_bc.get(info["barcode"])
        if bqty is None:
            missing_base += 1
            continue
        base_items.append((info, bqty))

    task_id = f"cal-{uuid.uuid4().hex[:12]}"
    task_created = False
    platforms_seen: set[str] = set()
    barcodes_seen: set[str] = set()
    unrun_targets = 0
    budget_hit = False

    def _over_budget() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    def _persist_and_execute_target(target_items: list[dict[str, Any]]) -> None:
        nonlocal task_created
        if not target_items:
            return
        for it in target_items:
            platforms_seen.add(str(it["platform"]))
            barcodes_seen.add(str(it["barcode"]))

        task_platform = next(iter(platforms_seen)) if len(platforms_seen) == 1 else "multi"
        task_barcode = next(iter(barcodes_seen)) if len(barcodes_seen) == 1 else None

        with db.transaction() as conn:
            if not task_created:
                conn.execute(
                    """
                    INSERT INTO tasks(
                        task_id, type, trigger, platform, barcode, status,
                        item_count, success_count, failed_count, skipped_count,
                        dry_run, message, created_at, updated_at
                    ) VALUES (?, 'calibration', ?, ?, ?, 'queued', 0, 0, 0, 0, 0, ?, ?, ?)
                    """,
                    (
                        task_id,
                        trigger,
                        task_platform,
                        task_barcode,
                        f"full calibration from base {base_target.target_code}",
                        now_iso,
                        now_iso,
                    ),
                )
                task_created = True
            else:
                conn.execute(
                    "UPDATE tasks SET platform = ?, barcode = ?, updated_at = ? WHERE task_id = ?",
                    (task_platform, task_barcode, now_iso, task_id),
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
                        task_id,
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
                    for it in target_items
                ],
            )

        pending_ids = [it["item_id"] for it in target_items if it["status"] == "pending"]
        if pending_ids:
            placeholders = ",".join("?" for _ in pending_ids)
            with db.read() as conn:
                pending_rows = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM task_items WHERE item_id IN ({placeholders}) ORDER BY rowid ASC",
                        pending_ids,
                    ).fetchall()
                ]
            execute_task_items(
                db,
                gw,
                task_id,
                "calibration",
                pending_rows,
                now,
                force_dry_run=force_dry_run,
                reread_metrics=reread_metrics,
            )
        else:
            with db.transaction() as conn:
                db.recompute_task_summary(conn, task_id, now_iso)

    def _plan_riverb_target(t: ActiveTarget) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        try:
            snap = gw.riverb_export_warehouse_stock(t.target_code)
            snap_rows_by_sku = {str(r["sku_id"]): r for r in (snap.get("items") or []) if r.get("sku_id")}
            snap_rows_by_bc = {str(r["barcode"]): r for r in (snap.get("items") or []) if r.get("barcode")}
        except GatewayError as e:
            for info, bqty in base_items:
                bc = info["barcode"]
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "riverb",
                        "store_code": t.store_code,
                        "warehouse_code": t.warehouse_code,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": str(info["riverb_sku_id"]),
                        "spu_id": None,
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "failed",
                        "reason": f"snapshot_failed:{e.message}",
                        "dry_run": 1 if (global_dry_run or bc not in allowlist) else 0,
                    }
                )
            return items

        for info, bqty in base_items:
            bc = info["barcode"]
            sku_id = str(info["riverb_sku_id"])
            snap_row = snap_rows_by_sku.get(sku_id) or snap_rows_by_bc.get(bc)
            is_dry = global_dry_run or (bc not in allowlist)
            if snap_row is None:
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "riverb",
                        "store_code": t.store_code,
                        "warehouse_code": t.warehouse_code,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": sku_id,
                        "spu_id": None,
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_warehouse_archive",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            try:
                snap_cur = _to_decimal(snap_row["qty"])
            except ValueError:
                snap_cur = Decimal(0)
            est_target = clamp_and_round_qty(bqty)
            if (
                snap_cur == Decimal(est_target)
                and snap_cur == snap_cur.to_integral_value()
                and not is_batch_managed_flag(snap_row.get("is_batch_managed"))
            ):
                continue
            est_delta = int((Decimal(est_target) - snap_cur).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "platform": "riverb",
                    "store_code": t.store_code,
                    "warehouse_code": t.warehouse_code,
                    "target_code": t.target_code,
                    "barcode": bc,
                    "sku_id": sku_id,
                    "spu_id": None,
                    "delta": est_delta,
                    "target_qty": est_target,
                    "pre_write_qty": _store_num(snap_cur),
                    "base_qty": _store_num(bqty),
                    "snapshot_cur": _store_num(snap_cur),
                    "status": "pending",
                    "reason": "",
                    "dry_run": 1 if is_dry else 0,
                }
            )
        return items

    sc_sku_ids = sorted({str(info["swiftc_sku_id"]) for info, _ in base_items if info.get("swiftc_sku_id")})

    def _plan_swiftc_target(t: ActiveTarget) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        snap_by_sku: dict[str, dict[str, Any]] = {}
        snap_by_bc: dict[str, dict[str, Any]] = {}
        failed_skus: dict[str, str] = {}
        if sc_sku_ids:
            snap_by_sku, failed_skus = bulk_read_swiftc_safe(
                gw, t.target_code, sc_sku_ids, reread_metrics=reread_metrics
            )
            snap_by_bc = {str(r["barcode"]): r for r in snap_by_sku.values() if r.get("barcode")}

        for info, bqty in base_items:
            bc = info["barcode"]
            is_dry = global_dry_run or (bc not in allowlist)
            sc_sku = info.get("swiftc_sku_id")
            if not sc_sku:
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "swiftc",
                        "store_code": t.store_code,
                        "warehouse_code": None,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": None,
                        "spu_id": None,
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_platform_mapping",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            if str(sc_sku) in failed_skus:
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "swiftc",
                        "store_code": t.store_code,
                        "warehouse_code": None,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": str(sc_sku),
                        "spu_id": info.get("swiftc_spu_id"),
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "failed",
                        "reason": f"snapshot_failed:{failed_skus[str(sc_sku)]}",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            row = snap_by_sku.get(str(sc_sku)) or snap_by_bc.get(bc)
            if row is None:
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "swiftc",
                        "store_code": t.store_code,
                        "warehouse_code": None,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": str(sc_sku),
                        "spu_id": info.get("swiftc_spu_id"),
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_store_archive",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            snap_cur = _to_decimal(row["qty"])
            if snap_cur == bqty:
                continue
            bqty_int = int(bqty.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            snap_int = int(snap_cur.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "platform": "swiftc",
                    "store_code": t.store_code,
                    "warehouse_code": None,
                    "target_code": t.target_code,
                    "barcode": bc,
                    "sku_id": str(sc_sku),
                    "spu_id": info.get("swiftc_spu_id") or row.get("spu_id"),
                    "delta": bqty_int - snap_int,
                    "target_qty": bqty_int,
                    "pre_write_qty": _store_num(snap_cur),
                    "base_qty": _store_num(bqty),
                    "snapshot_cur": _store_num(snap_cur),
                    "status": "pending",
                    "reason": "",
                    "dry_run": 1 if is_dry else 0,
                }
            )
        return items

    def _plan_cloudx_target(t: ActiveTarget) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cx_by_sku: dict[str, Decimal] = {}
        cx_by_bc: dict[str, Decimal] = {}
        cx_error: str | None = None
        try:
            resp = gw.cloudx_read_stock(t.target_code)
            for r in resp.get("items") or []:
                qty = _to_decimal(r["qty"])
                if r.get("sku_id"):
                    cx_by_sku[str(r["sku_id"])] = qty
                if r.get("barcode"):
                    cx_by_bc[str(r["barcode"])] = qty
        except (GatewayError, ValueError) as e:
            cx_error = str(e)

        for info, bqty in base_items:
            bc = info["barcode"]
            is_dry = global_dry_run or (bc not in allowlist)
            cx_sku = info.get("cloudx_sku_id")
            if not cx_sku:
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "cloudx",
                        "store_code": t.store_code,
                        "warehouse_code": None,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": None,
                        "spu_id": None,
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_platform_mapping",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            if cx_error is not None:
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "cloudx",
                        "store_code": t.store_code,
                        "warehouse_code": None,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": str(cx_sku),
                        "spu_id": None,
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "failed",
                        "reason": f"snapshot_failed:{cx_error}",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            cur_qty = cx_by_sku.get(str(cx_sku))
            if cur_qty is None:
                cur_qty = cx_by_bc.get(bc)
            if cur_qty is None:
                items.append(
                    {
                        "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                        "platform": "cloudx",
                        "store_code": t.store_code,
                        "warehouse_code": None,
                        "target_code": t.target_code,
                        "barcode": bc,
                        "sku_id": str(cx_sku),
                        "spu_id": None,
                        "delta": None,
                        "target_qty": None,
                        "pre_write_qty": None,
                        "base_qty": _store_num(bqty),
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_store_archive",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            if cur_qty == bqty:
                continue
            delta_int = int((bqty - cur_qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            bqty_int = int(bqty.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "platform": "cloudx",
                    "store_code": t.store_code,
                    "warehouse_code": None,
                    "target_code": t.target_code,
                    "barcode": bc,
                    "sku_id": str(cx_sku),
                    "spu_id": None,
                    "delta": delta_int,
                    "target_qty": bqty_int,
                    "pre_write_qty": _store_num(cur_qty),
                    "base_qty": _store_num(bqty),
                    "snapshot_cur": _store_num(cur_qty),
                    "status": "pending",
                    "reason": "",
                    "dry_run": 1 if is_dry else 0,
                }
            )
        return items

    # Execute per target warehouse/store with budget braking before each target
    all_target_jobs: list[tuple[ActiveTarget, Any]] = (
        [(t, _plan_riverb_target) for t in rb_targets]
        + [(t, _plan_swiftc_target) for t in sc_targets]
        + [(t, _plan_cloudx_target) for t in cx_targets]
    )

    for target, planner in all_target_jobs:
        if _over_budget():
            budget_hit = True
            unrun_targets += 1
            continue
        target_items = planner(target)
        _persist_and_execute_target(target_items)

    if not task_created:
        return {
            "status": "ok",
            "message": f"full calibration complete: aligned (unrun={unrun_targets}, budgetHit={budget_hit})",
            "stats": {
                "base_warehouse": base_target.target_code,
                "calibratable_skus": len(calibratable),
                "missing_base": missing_base,
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
                "rereadRetried": reread_metrics["rereadRetried"],
                "rereadRetryOk": reread_metrics["rereadRetryOk"],
                "unrun": unrun_targets,
                "budgetHit": bool(budget_hit or unrun_targets > 0),
            },
        }

    with db.transaction() as conn:
        summary = db.recompute_task_summary(conn, task_id, now_iso)

    buckets = db.summarize_task_outcome_buckets(task_id)
    job_status = "ok" if summary["failed_count"] == 0 else "failed"
    return {
        "status": job_status,
        "message": (
            f"calibration task {task_id} status={summary['status']} "
            f"(written={buckets['written']}, dry={buckets['dry']}, fail={buckets['failed']}, "
            f"skip={buckets['skipped']}, batchSkip={buckets['batchSkipped']}, unrun={unrun_targets})"
        ),
        "stats": {
            "task_id": task_id,
            "base_warehouse": base_target.target_code,
            "calibratable_skus": len(calibratable),
            "missing_base": missing_base,
            "task_status": summary["status"],
            "written": buckets["written"],
            "dry": buckets["dry"],
            "failed": buckets["failed"],
            "skipped": buckets["skipped"],
            "batchSkipped": buckets["batchSkipped"],
            "rereadRetried": reread_metrics["rereadRetried"],
            "rereadRetryOk": reread_metrics["rereadRetryOk"],
            "unrun": unrun_targets,
            "budgetHit": bool(budget_hit or unrun_targets > 0),
            "success_count": summary["success_count"],
            "failed_count": summary["failed_count"],
            "skipped_count": summary["skipped_count"],
        },
    }
