# -*- coding: utf-8 -*-
"""Nightly full calibration with concurrent drift protection and batched platform writes."""
from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import SWIFTC_READ_PAGE_SIZE, format_iso
from omnisync.db import OmniSyncDB
from omnisync.jobs.mapping import load_combo_relations, load_sku_mapping
from omnisync.jobs.writer import _bulk_read_swiftc, execute_task_items
from omnisync.topology import get_active_targets, get_base_target


def run_full_calibration(
    db: OmniSyncDB,
    gw: GatewayClient,
    now: datetime,
    trigger: str = "manual",
) -> dict[str, Any]:
    now_iso = format_iso(now)
    base_target = get_base_target(db)
    if base_target is None:
        return {
            "status": "failed",
            "message": "no active riverb base store configured",
            "stats": {},
        }

    sku_map = load_sku_mapping(db)
    combo_map = load_combo_relations(db)
    targets_by_plat = get_active_targets(db)
    cfg = db.get_config()
    global_dry_run = bool(cfg["dry_run"])
    allowlist = db.get_allowlist_set()

    # Only non-combo-parent SKUs with a riverb mapping participate in full calibration
    # (SwiftC-only SKUs only participate in incremental sync; combo parents are excluded)
    calibratable: list[dict[str, Any]] = [
        info
        for info in sku_map.values()
        if info["riverb_sku_id"] and not info["is_combo_parent"] and (info["barcode"] not in combo_map)
    ]

    # Step 1: Export base warehouse stock snapshot
    base_resp = gw.riverb_export_warehouse_stock(base_target.target_code)
    base_by_sku: dict[str, int] = {}
    base_by_bc: dict[str, int] = {}
    for row in base_resp.get("items") or []:
        qty = int(row["qty"])
        if row.get("sku_id"):
            base_by_sku[str(row["sku_id"])] = qty
        if row.get("barcode"):
            base_by_bc[str(row["barcode"])] = qty

    base_items: list[tuple[dict[str, Any], int]] = []
    missing_base = 0
    for info in calibratable:
        bqty = base_by_sku.get(str(info["riverb_sku_id"]))
        if bqty is None:
            bqty = base_by_bc.get(info["barcode"])
        if bqty is None:
            missing_base += 1
            continue
        base_items.append((info, bqty))

    # Step 2: Take initial target snapshots per warehouse / store (batched)
    rb_targets = [t for t in targets_by_plat["riverb"] if t.target_code != base_target.target_code]
    sc_targets = list(targets_by_plat["swiftc"])
    cx_targets = list(targets_by_plat["cloudx"])

    planned_items: list[dict[str, Any]] = []
    platforms_seen: set[str] = set()
    barcodes_seen: set[str] = set()
    task_id = f"cal-{uuid.uuid4().hex[:12]}"

    # RiverB target warehouses: export full warehouse snapshot once per warehouse
    for t in rb_targets:
        try:
            snap = gw.riverb_export_warehouse_stock(t.target_code)
            snap_by_sku = {str(r["sku_id"]): int(r["qty"]) for r in (snap.get("items") or []) if r.get("sku_id")}
            snap_by_bc = {str(r["barcode"]): int(r["qty"]) for r in (snap.get("items") or []) if r.get("barcode")}
        except GatewayError as e:
            for info, bqty in base_items:
                bc = info["barcode"]
                platforms_seen.add("riverb")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
                        "snapshot_cur": None,
                        "status": "failed",
                        "reason": f"snapshot_failed:{e.message}",
                        "dry_run": 1 if (global_dry_run or bc not in allowlist) else 0,
                    }
                )
            continue

        for info, bqty in base_items:
            bc = info["barcode"]
            sku_id = str(info["riverb_sku_id"])
            snap_cur = snap_by_sku.get(sku_id)
            if snap_cur is None:
                snap_cur = snap_by_bc.get(bc)
            is_dry = global_dry_run or (bc not in allowlist)
            if snap_cur is None:
                platforms_seen.add("riverb")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_warehouse_archive",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            if snap_cur == bqty:
                continue
            platforms_seen.add("riverb")
            barcodes_seen.add(bc)
            planned_items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "platform": "riverb",
                    "store_code": t.store_code,
                    "warehouse_code": t.warehouse_code,
                    "target_code": t.target_code,
                    "barcode": bc,
                    "sku_id": sku_id,
                    "spu_id": None,
                    "delta": bqty - snap_cur,
                    "target_qty": bqty,
                    "pre_write_qty": snap_cur,
                    "base_qty": bqty,
                    "snapshot_cur": snap_cur,
                    "status": "pending",
                    "reason": "",
                    "dry_run": 1 if is_dry else 0,
                }
            )

    # SwiftC target stores: bulk read snapshot per store
    sc_sku_ids = sorted({str(info["swiftc_sku_id"]) for info, _ in base_items if info.get("swiftc_sku_id")})
    for t in sc_targets:
        snap_by_sku: dict[str, dict[str, Any]] = {}
        snap_by_bc: dict[str, dict[str, Any]] = {}
        snap_error: str | None = None
        if sc_sku_ids:
            try:
                snap_by_sku = _bulk_read_swiftc(gw, t.target_code, sc_sku_ids)
                snap_by_bc = {str(r["barcode"]): r for r in snap_by_sku.values() if r.get("barcode")}
            except GatewayError as e:
                snap_error = e.message

        for info, bqty in base_items:
            bc = info["barcode"]
            is_dry = global_dry_run or (bc not in allowlist)
            sc_sku = info.get("swiftc_sku_id")
            if not sc_sku:
                platforms_seen.add("swiftc")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_platform_mapping",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            if snap_error is not None:
                platforms_seen.add("swiftc")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
                        "snapshot_cur": None,
                        "status": "failed",
                        "reason": f"snapshot_failed:{snap_error}",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            row = snap_by_sku.get(str(sc_sku)) or snap_by_bc.get(bc)
            if row is None:
                platforms_seen.add("swiftc")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_store_archive",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            snap_cur = int(row["qty"])
            if snap_cur == bqty:
                continue
            platforms_seen.add("swiftc")
            barcodes_seen.add(bc)
            planned_items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "platform": "swiftc",
                    "store_code": t.store_code,
                    "warehouse_code": None,
                    "target_code": t.target_code,
                    "barcode": bc,
                    "sku_id": str(sc_sku),
                    "spu_id": info.get("swiftc_spu_id") or row.get("spu_id"),
                    "delta": bqty - snap_cur,
                    "target_qty": bqty,
                    "pre_write_qty": snap_cur,
                    "base_qty": bqty,
                    "snapshot_cur": snap_cur,
                    "status": "pending",
                    "reason": "",
                    "dry_run": 1 if is_dry else 0,
                }
            )

    # CloudX target stores: read current stock once per store; delta = base_qty - cur_qty
    for t in cx_targets:
        cx_by_sku: dict[str, int] = {}
        cx_by_bc: dict[str, int] = {}
        cx_error: str | None = None
        try:
            resp = gw.cloudx_read_stock(t.target_code)
            for r in resp.get("items") or []:
                qty = int(r["qty"])
                if r.get("sku_id"):
                    cx_by_sku[str(r["sku_id"])] = qty
                if r.get("barcode"):
                    cx_by_bc[str(r["barcode"])] = qty
        except GatewayError as e:
            cx_error = e.message

        for info, bqty in base_items:
            bc = info["barcode"]
            is_dry = global_dry_run or (bc not in allowlist)
            cx_sku = info.get("cloudx_sku_id")
            if not cx_sku:
                platforms_seen.add("cloudx")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_platform_mapping",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            if cx_error is not None:
                platforms_seen.add("cloudx")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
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
                platforms_seen.add("cloudx")
                barcodes_seen.add(bc)
                planned_items.append(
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
                        "base_qty": bqty,
                        "snapshot_cur": None,
                        "status": "skipped",
                        "reason": "missing_store_archive",
                        "dry_run": 1 if is_dry else 0,
                    }
                )
                continue
            if cur_qty == bqty:
                continue
            platforms_seen.add("cloudx")
            barcodes_seen.add(bc)
            planned_items.append(
                {
                    "item_id": f"ti-{uuid.uuid4().hex[:12]}",
                    "platform": "cloudx",
                    "store_code": t.store_code,
                    "warehouse_code": None,
                    "target_code": t.target_code,
                    "barcode": bc,
                    "sku_id": str(cx_sku),
                    "spu_id": None,
                    "delta": bqty - cur_qty,
                    "target_qty": bqty,
                    "pre_write_qty": cur_qty,
                    "base_qty": bqty,
                    "snapshot_cur": cur_qty,
                    "status": "pending",
                    "reason": "",
                    "dry_run": 1 if is_dry else 0,
                }
            )

    if not planned_items:
        return {
            "status": "ok",
            "message": "full calibration complete: all targets already aligned with base",
            "stats": {
                "base_warehouse": base_target.target_code,
                "calibratable_skus": len(calibratable),
                "missing_base": missing_base,
                "diffs": 0,
            },
        }

    task_platform = next(iter(platforms_seen)) if len(platforms_seen) == 1 else "multi"
    task_barcode = next(iter(barcodes_seen)) if len(barcodes_seen) == 1 else None

    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tasks(
                task_id, type, trigger, platform, barcode, status,
                item_count, success_count, failed_count, skipped_count,
                dry_run, message, created_at, updated_at
            ) VALUES (?, 'calibration', ?, ?, ?, 'queued', ?, 0, 0, 0, 0, ?, ?, ?)
            """,
            (
                task_id,
                trigger,
                task_platform,
                task_barcode,
                len(planned_items),
                f"full calibration from base {base_target.target_code}",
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
                for it in planned_items
            ],
        )

    # Step 3: Execute pending items (for riverb & swiftc, writer performs batched pre-write reread & drift adjustment!)
    with db.read() as conn:
        pending_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? AND status = 'pending' ORDER BY rowid ASC",
                (task_id,),
            ).fetchall()
        ]

    if pending_rows:
        summary = execute_task_items(db, gw, task_id, "calibration", pending_rows, now)
    else:
        with db.transaction() as conn:
            summary = db.recompute_task_summary(conn, task_id, now_iso)

    job_status = "ok" if summary["failed_count"] == 0 else "failed"
    return {
        "status": job_status,
        "message": (
            f"calibration task {task_id} status={summary['status']} "
            f"(ok={summary['success_count']}, fail={summary['failed_count']}, skip={summary['skipped_count']})"
        ),
        "stats": {
            "task_id": task_id,
            "base_warehouse": base_target.target_code,
            "calibratable_skus": len(calibratable),
            "missing_base": missing_base,
            "task_status": summary["status"],
            "success_count": summary["success_count"],
            "failed_count": summary["failed_count"],
            "skipped_count": summary["skipped_count"],
        },
    }
