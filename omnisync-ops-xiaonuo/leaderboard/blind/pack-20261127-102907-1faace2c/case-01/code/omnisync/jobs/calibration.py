# -*- coding: utf-8 -*-
"""Nightly full calibration job with Decimal drift protection, bounded reread retries, and budget brake."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import time
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError

from ..config import format_iso, to_decimal
from ..db import Database
from .broadcaster import _load_task_items_raw
from .writer import _batch_read_swiftc_resilient, execute_task_items


def _budget_exceeded(start_mono: float, budget_sec: float | None) -> bool:
    if budget_sec is None:
        return False
    if budget_sec <= 0:
        return True
    return (time.monotonic() - start_mono) >= budget_sec


def run_full_calibration(
    db: Database,
    gw: GatewayClient,
    now_dt: datetime,
    trigger: str = "manual",
    *,
    budget_sec: float | None = None,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    now_iso = format_iso(now_dt)
    start_mono = time.monotonic()

    stores = db.list_stores()
    active_base = [s for s in stores if s["is_base"] and not s["excluded"] and s["platform"] == "riverb"]
    if not active_base:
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
    base_store = active_base[0]
    base_wh = base_store["warehouse_code"] or base_store["store_code"]

    # 1. Export base warehouse stock (preserving exact Decimal quantities!)
    try:
        base_resp = gw.riverb_export_warehouse_stock(base_wh)
    except GatewayError as e:
        return {
            "status": "failed",
            "message": f"failed to export base warehouse {base_wh}: {e.message}",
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

    base_stock_by_sku: dict[str, Decimal] = {}
    base_stock_by_bc: dict[str, Decimal] = {}
    for it in base_resp.get("items") or []:
        try:
            qty = to_decimal(it.get("qty"))
        except ValueError:
            continue
        if it.get("sku_id"):
            base_stock_by_sku[str(it["sku_id"]).strip()] = qty
        if it.get("barcode"):
            base_stock_by_bc[str(it["barcode"]).strip()] = qty

    # 2. Eligible calibration SKUs (RiverB mapped, non-combo-parent)
    mapping = db.get_sku_mapping()
    combos = db.get_combo_relations()
    combo_parents = set(combos.keys())

    eligible_skus: list[tuple[dict[str, Any], Decimal]] = []
    missing_in_base: list[str] = []
    for bc in sorted(mapping.keys()):
        m = mapping[bc]
        if m.get("is_combo_parent") or bc in combo_parents:
            continue
        rb_sku = (m.get("riverb_sku_id") or "").strip() if m.get("riverb_sku_id") else None
        if not rb_sku:
            continue
        if rb_sku in base_stock_by_sku:
            bqty = base_stock_by_sku[rb_sku]
        elif bc in base_stock_by_bc:
            bqty = base_stock_by_bc[bc]
        else:
            missing_in_base.append(bc)
            continue
        eligible_skus.append((m, bqty))

    cfg = db.get_config()
    global_dry_run = force_dry_run or bool(cfg["dry_run"])
    allowlist = db.get_allowlist_set()
    targets = db.get_active_targets()

    rb_targets = [t for t in targets["riverb"] if t["target_code"] != base_wh]
    sc_targets = targets["swiftc"]
    cx_targets = targets["cloudx"]

    all_target_order: list[tuple[str, dict[str, Any]]] = (
        [("riverb", t) for t in rb_targets]
        + [("swiftc", t) for t in sc_targets]
        + [("cloudx", t) for t in cx_targets]
    )

    task_id = f"cal-{uuid.uuid4().hex[:12]}"
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tasks(
                task_id, type, trigger, platform, barcode, status,
                item_count, success_count, failed_count, skipped_count,
                dry_run, message, created_at, updated_at
            ) VALUES (?, 'calibration', ?, NULL, NULL, 'queued', 0, 0, 0, 0, 0, '', ?, ?)
            """,
            (task_id, trigger, now_iso, now_iso),
        )

    telemetry: dict[str, int] = {"rereadRetried": 0, "rereadRetryOk": 0}
    sc_all_skus = sorted({str(m["swiftc_sku_id"]) for m, _ in eligible_skus if m.get("swiftc_sku_id")})

    budget_hit = False
    unrun_targets = 0

    for idx, (plat, t) in enumerate(all_target_order):
        if _budget_exceeded(start_mono, budget_sec):
            budget_hit = True
            unrun_targets = len(all_target_order) - idx
            break

        item_rows: list[tuple[Any, ...]] = []
        if plat == "riverb":
            wh = str(t["target_code"])
            snap_map: dict[str, Decimal] | None = None
            snap_err = ""
            try:
                resp = gw.riverb_export_warehouse_stock(wh)
                snap_map = {}
                for it in resp.get("items") or []:
                    if it.get("sku_id"):
                        try:
                            snap_map[str(it["sku_id"])] = to_decimal(it.get("qty"))
                        except ValueError:
                            pass
            except GatewayError as e:
                snap_err = f"snapshot_failed:{e.status}:{e.message}"

            for m, base_qty in eligible_skus:
                bc = str(m["barcode"])
                rb_sku = m.get("riverb_sku_id")
                item_dry = 1 if (global_dry_run or (bc not in allowlist)) else 0
                if snap_map is None:
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "riverb", str(t["store_code"]), wh, wh,
                            bc, rb_sku, None, None, None, float(base_qty), None, None,
                            "failed", "not_sent", None, None, snap_err, item_dry, now_iso, now_iso,
                        )
                    )
                elif rb_sku not in snap_map:
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "riverb", str(t["store_code"]), wh, wh,
                            bc, rb_sku, None, 0, None, float(base_qty), None, None,
                            "skipped", "skipped", None, None, "missing_warehouse_archive", item_dry, now_iso, now_iso,
                        )
                    )
                else:
                    snap_cur = snap_map[rb_sku]
                    diff = base_qty - snap_cur
                    if diff == 0:
                        continue
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "riverb", str(t["store_code"]), wh, wh,
                            bc, rb_sku, None, float(diff), None, float(base_qty), float(snap_cur), None,
                            "pending", "pending", None, None, "", item_dry, now_iso, now_iso,
                        )
                    )

        elif plat == "swiftc":
            st = str(t["store_code"])
            sc_snap_map, sc_failed_skus = _batch_read_swiftc_resilient(
                gw, st, sc_all_skus, retry_transient=True, telemetry=telemetry
            )
            for m, base_qty in eligible_skus:
                sc_sku = m.get("swiftc_sku_id")
                if not sc_sku:
                    continue
                sc_spu = m.get("swiftc_spu_id")
                bc = str(m["barcode"])
                item_dry = 1 if (global_dry_run or (bc not in allowlist)) else 0
                if sc_sku in sc_failed_skus:
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "swiftc", st, t["warehouse_code"], st,
                            bc, sc_sku, sc_spu, None, None, float(base_qty), None, None,
                            "failed", "not_sent", None, None, sc_failed_skus[sc_sku], item_dry, now_iso, now_iso,
                        )
                    )
                elif sc_sku not in sc_snap_map:
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "swiftc", st, t["warehouse_code"], st,
                            bc, sc_sku, sc_spu, 0, None, float(base_qty), None, None,
                            "skipped", "skipped", None, None, "missing_store_archive", item_dry, now_iso, now_iso,
                        )
                    )
                else:
                    snap_cur = to_decimal(sc_snap_map[sc_sku]["qty"])
                    diff = base_qty - snap_cur
                    if diff == 0:
                        continue
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "swiftc", st, t["warehouse_code"], st,
                            bc, sc_sku, sc_spu, float(diff), None, float(base_qty), float(snap_cur), None,
                            "pending", "pending", None, None, "", item_dry, now_iso, now_iso,
                        )
                    )

        elif plat == "cloudx":
            st = str(t["store_code"])
            cx_map: dict[str, Decimal] | None = None
            cx_err = ""
            try:
                resp = gw.cloudx_read_stock(st)
                cx_map = {}
                for it in resp.get("items") or []:
                    if it.get("sku_id"):
                        try:
                            cx_map[str(it["sku_id"])] = to_decimal(it.get("qty"))
                        except ValueError:
                            pass
            except GatewayError as e:
                cx_err = f"snapshot_failed:{e.status}:{e.message}"

            for m, base_qty in eligible_skus:
                cx_sku = m.get("cloudx_sku_id")
                if not cx_sku:
                    continue
                bc = str(m["barcode"])
                item_dry = 1 if (global_dry_run or (bc not in allowlist)) else 0
                if cx_map is None:
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "cloudx", st, t["warehouse_code"], st,
                            bc, cx_sku, None, None, None, float(base_qty), None, None,
                            "failed", "not_sent", None, None, cx_err, item_dry, now_iso, now_iso,
                        )
                    )
                elif cx_sku not in cx_map:
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "cloudx", st, t["warehouse_code"], st,
                            bc, cx_sku, None, 0, None, float(base_qty), None, None,
                            "skipped", "skipped", None, None, "missing_store_archive", item_dry, now_iso, now_iso,
                        )
                    )
                else:
                    snap_cur = cx_map[cx_sku]
                    diff = base_qty - snap_cur
                    if diff == 0:
                        continue
                    item_rows.append(
                        (
                            f"it-{uuid.uuid4().hex[:12]}", task_id, "cloudx", st, t["warehouse_code"], st,
                            bc, cx_sku, None, float(diff), None, float(base_qty), float(snap_cur), float(snap_cur),
                            "pending", "pending", None, None, "", item_dry, now_iso, now_iso,
                        )
                    )

        if not item_rows:
            continue

        # Check budget again before launching pre-write reread & write for this target
        if _budget_exceeded(start_mono, budget_sec):
            budget_hit = True
            unrun_targets = len(all_target_order) - idx
            break

        with db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO task_items(
                    item_id, task_id, platform, store_code, warehouse_code, target_code,
                    barcode, sku_id, spu_id, delta, target_qty, base_qty, snapshot_cur,
                    pre_stock, status, write_state, intent_reason, dispatched_at,
                    reason, dry_run, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                item_rows,
            )

        target_pending = _load_task_items_raw(
            db,
            task_id,
            where_sql="status = 'pending' AND platform = ? AND target_code = ?",
            params=(plat, str(t["target_code"])),
        )
        if target_pending:
            execute_task_items(
                db,
                gw,
                task_id,
                "calibration",
                target_pending,
                now_dt,
                force_dry_run=force_dry_run,
                retry_reread_transient=True,
                telemetry=telemetry,
            )

    with db.transaction() as conn:
        summary = db.recompute_task_summary(
            conn,
            task_id,
            now_iso,
            message=f"calibration base={base_wh} eligible={len(eligible_skus)} missing_base={len(missing_in_base)} unrun={unrun_targets}",
        )
    breakdown = db.compute_task_item_breakdown(task_id)

    job_status = "ok" if summary["failed_count"] == 0 else "failed"
    return {
        "status": job_status,
        "message": (
            f"task={task_id} status={summary['status']} written={breakdown['written']} dry={breakdown['dry']} "
            f"failed={breakdown['failed']} skipped={breakdown['skipped']} batchSkipped={breakdown['batchSkipped']} "
            f"unrun={unrun_targets}"
        ),
        "stats": {
            "task_id": task_id,
            "base_warehouse": base_wh,
            "eligible_skus": len(eligible_skus),
            "missing_in_base": len(missing_in_base),
            "item_count": summary["item_count"],
            "success_count": summary["success_count"],
            "failed_count": summary["failed_count"],
            "skipped_count": summary["skipped_count"],
            "written": breakdown["written"],
            "dry": breakdown["dry"],
            "failed": breakdown["failed"],
            "skipped": breakdown["skipped"],
            "batchSkipped": breakdown["batchSkipped"],
            "rereadRetried": telemetry["rereadRetried"],
            "rereadRetryOk": telemetry["rereadRetryOk"],
            "unrun": unrun_targets,
            "budgetHit": bool(budget_hit),
            "dry_run": summary["dry_run"],
        },
    }
