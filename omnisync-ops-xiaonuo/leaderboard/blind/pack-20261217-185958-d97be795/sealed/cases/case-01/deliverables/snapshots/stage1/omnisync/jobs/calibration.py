# -*- coding: utf-8 -*-
"""夜间全量校准（full_calibration）：基准仓对齐、写前重读并发漂移保护、按仓/店合批。"""
from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError

from ..config import fmt_ts, safe_int
from ..db import Database, recompute_task_status_conn
from ..topology import find_active_base_store, load_active_targets
from .write_engine import (
    batch_read_riverb_stock,
    batch_read_swiftc_stock,
    execute_batched_write_items,
    read_cloudx_stock_map,
)


def run_full_calibration(db: Database, gw: GatewayClient, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    """以唯一活跃百川基准店库存为准，拉平其余活跃百川仓、云象店与捷通店。"""
    now_str = fmt_ts(now)
    base = find_active_base_store(db)
    if base is None:
        return {"status": "failed", "message": "未找到活跃的百川基准店（is_base=true 且未排除）", "stats": {}}

    cfg = db.query_one("SELECT dry_run FROM runtime_config WHERE id = 1")
    global_dry = bool(cfg["dry_run"]) if cfg else False
    allowlist = {str(r["barcode"]) for r in db.query_all("SELECT barcode FROM write_allowlist")}

    # 范围：in_scope=1 且有百川映射且非组合父（捷通独有商品不进入全量校准）
    cal_skus = db.query_all(
        "SELECT * FROM sku_mapping WHERE in_scope = 1 AND riverb_sku_id IS NOT NULL "
        "AND is_combo_parent = 0 ORDER BY barcode ASC"
    )
    if not cal_skus:
        return {"status": "ok", "message": "全量校准完成：无可校准商品", "stats": {"skuCount": 0, "tasks": 0}}

    try:
        base_res = gw.riverb_export_warehouse_stock(base.target_code)
    except GatewayError as e:
        return {
            "status": "failed",
            "message": f"基准店 {base.target_code} 导出失败: HTTP {e.status} {e.message}",
            "stats": {},
        }

    base_by_bc: dict[str, int] = {}
    base_by_sku: dict[str, int] = {}
    for item in base_res.get("items") or []:
        qty = safe_int(item.get("qty"))
        bc = str(item.get("barcode") or "").strip()
        sku = str(item.get("sku_id") or "").strip()
        if bc:
            base_by_bc[bc] = qty
        if sku:
            base_by_sku[sku] = qty

    targets = load_active_targets(db)
    other_riverb = [t for t in targets.get("riverb", []) if t.target_code != base.target_code]
    swiftc_targets = targets.get("swiftc", [])
    cloudx_targets = targets.get("cloudx", [])

    # 有效校准商品：必须存在于基准店导出快照中
    eligible_skus: list[dict[str, Any]] = []
    for s in cal_skus:
        bc = str(s["barcode"])
        rb_sku = str(s["riverb_sku_id"])
        if bc in base_by_bc:
            b_qty = base_by_bc[bc]
        elif rb_sku in base_by_sku:
            b_qty = base_by_sku[rb_sku]
        else:
            continue
        s_copy = dict(s)
        s_copy["base_qty"] = b_qty
        eligible_skus.append(s_copy)

    if not eligible_skus:
        return {"status": "ok", "message": "全量校准完成：基准店无匹配库存记录", "stats": {"skuCount": 0, "tasks": 0}}

    # 快照阶段（按目标仓/店批量读取，单店失败仅影响该店）
    rb_snapshots: dict[str, dict[str, dict[str, Any]] | None] = {}
    rb_snap_err: dict[str, str] = {}
    for t in other_riverb:
        try:
            snap_res = gw.riverb_export_warehouse_stock(t.target_code)
            rb_snapshots[t.target_code] = {
                str(i.get("sku_id") or "").strip(): i
                for i in (snap_res.get("items") or [])
                if str(i.get("sku_id") or "").strip()
            }
        except GatewayError as e:
            rb_snapshots[t.target_code] = None
            rb_snap_err[t.target_code] = f"snapshot_failed: HTTP {e.status} {e.message}"

    sc_snapshots: dict[str, dict[str, dict[str, Any]] | None] = {}
    sc_snap_err: dict[str, str] = {}
    sc_all_sku_ids = [str(s["swiftc_sku_id"]) for s in eligible_skus if s.get("swiftc_sku_id")]
    for t in swiftc_targets:
        try:
            sc_snapshots[t.target_code] = batch_read_swiftc_stock(gw, t.target_code, sc_all_sku_ids)
        except GatewayError as e:
            sc_snapshots[t.target_code] = None
            sc_snap_err[t.target_code] = f"snapshot_failed: HTTP {e.status} {e.message}"

    cx_snapshots: dict[str, dict[str, dict[str, Any]] | None] = {}
    cx_snap_err: dict[str, str] = {}
    for t in cloudx_targets:
        try:
            cx_snapshots[t.target_code] = read_cloudx_stock_map(gw, t.target_code)
        except GatewayError as e:
            cx_snapshots[t.target_code] = None
            cx_snap_err[t.target_code] = f"snapshot_failed: HTTP {e.status} {e.message}"

    # 为每个有写入目标的平台创建任务（按 is_dry 拆分，确保 task.dry_run 精准）
    plan_specs: list[tuple[str, str, str, str | None, str | None, str | None, int, int | None, int, str]] = []
    # (plat, store_code, target_code, wh_code, sku_id, spu_id, base_qty, snap_qty, is_dry, init_status_or_err)
    # 组织各平台明细
    platform_groups = [
        ("riverb", other_riverb, rb_snapshots, rb_snap_err),
        ("swiftc", swiftc_targets, sc_snapshots, sc_snap_err),
        ("cloudx", cloudx_targets, cx_snapshots, cx_snap_err),
    ]

    cal_tasks: dict[tuple[str, int], str] = {}
    item_records: list[dict[str, Any]] = []
    for plat, target_list, snap_map, err_map in platform_groups:
        if not target_list:
            continue
        sku_col = f"{plat}_sku_id"
        for t in target_list:
            snap = snap_map.get(t.target_code)
            err = err_map.get(t.target_code)
            for s in eligible_skus:
                bc = str(s["barcode"])
                b_qty = int(s["base_qty"])
                sku_id = s.get(sku_col)
                spu_id = s.get("swiftc_spu_id") if plat == "swiftc" else None
                is_dry = 1 if (global_dry or bc not in allowlist) else 0
                bucket_dry = is_dry if sku_id else 0
                if not sku_id:
                    item_records.append(
                        {
                            "plat": plat, "bucket_dry": bucket_dry, "store_code": t.store_code,
                            "warehouse_code": t.warehouse_code, "target_code": t.target_code,
                            "barcode": bc, "sku_id": None, "spu_id": None, "base_qty": b_qty,
                            "snap_qty": None, "dry_run": is_dry, "state": "skipped",
                            "reason": "missing_platform_mapping",
                        }
                    )
                    continue
                if snap is None:
                    item_records.append(
                        {
                            "plat": plat, "bucket_dry": bucket_dry, "store_code": t.store_code,
                            "warehouse_code": t.warehouse_code, "target_code": t.target_code,
                            "barcode": bc, "sku_id": sku_id, "spu_id": spu_id, "base_qty": b_qty,
                            "snap_qty": None, "dry_run": is_dry, "state": "failed",
                            "reason": err or "snapshot_failed",
                        }
                    )
                    continue
                s_item = snap.get(str(sku_id))
                if s_item is None:
                    skip_r = "missing_warehouse_sku" if plat == "riverb" else "missing_store_sku"
                    item_records.append(
                        {
                            "plat": plat, "bucket_dry": bucket_dry, "store_code": t.store_code,
                            "warehouse_code": t.warehouse_code, "target_code": t.target_code,
                            "barcode": bc, "sku_id": sku_id, "spu_id": spu_id, "base_qty": b_qty,
                            "snap_qty": None, "dry_run": is_dry, "state": "skipped", "reason": skip_r,
                        }
                    )
                    continue
                snap_qty = safe_int(s_item.get("qty"))
                if snap_qty == b_qty:
                    item_records.append(
                        {
                            "plat": plat, "bucket_dry": bucket_dry, "store_code": t.store_code,
                            "warehouse_code": t.warehouse_code, "target_code": t.target_code,
                            "barcode": bc, "sku_id": sku_id, "spu_id": spu_id, "base_qty": b_qty,
                            "snap_qty": snap_qty, "dry_run": is_dry, "state": "skipped",
                            "reason": "already_in_sync",
                        }
                    )
                    continue
                item_records.append(
                    {
                        "plat": plat, "bucket_dry": bucket_dry, "store_code": t.store_code,
                        "warehouse_code": t.warehouse_code, "target_code": t.target_code,
                        "barcode": bc, "sku_id": sku_id, "spu_id": spu_id, "base_qty": b_qty,
                        "snap_qty": snap_qty, "dry_run": is_dry, "state": "pending_write", "reason": "",
                    }
                )

    if not item_records:
        return {"status": "ok", "message": "全量校准完成：无其余活跃目标门店/仓库", "stats": {"skuCount": len(eligible_skus), "tasks": 0}}

    # 持久化任务与明细
    by_bucket: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for rec in item_records:
        by_bucket.setdefault((rec["plat"], rec["bucket_dry"]), []).append(rec)

    pending_by_target: dict[tuple[str, str], list[dict[str, Any]]] = {}
    with db.tx(immediate=True) as conn:
        for (plat, bucket_dry), recs in sorted(by_bucket.items()):
            tid = f"TC-{uuid.uuid4().hex[:12]}"
            cal_tasks[(plat, bucket_dry)] = tid
            unique_bcs = sorted({str(r["barcode"]) for r in recs})
            header_bc = unique_bcs[0] if len(unique_bcs) == 1 else ""
            conn.execute(
                "INSERT INTO tasks("
                "task_id, type, trigger, platform, barcode, status, item_count, "
                "success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at"
                ") VALUES(?, 'calibration', ?, ?, ?, 'queued', ?, 0, 0, 0, ?, ?, ?, ?)",
                (
                    tid,
                    trigger,
                    plat,
                    header_bc,
                    len(recs),
                    bucket_dry,
                    f"全量校准 {plat}（基准 {base.target_code}）",
                    now_str,
                    now_str,
                ),
            )
            for rec in recs:
                init_status = "queued" if rec["state"] == "pending_write" else rec["state"]
                cur = conn.execute(
                    "INSERT INTO task_items("
                    "task_id, platform, store_code, warehouse_code, target_code, barcode, "
                    "sku_id, spu_id, delta, pre_qty, base_qty, target_qty, status, reason, "
                    "dry_run, intent_id, attempt_count, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)",
                    (
                        tid,
                        plat,
                        rec["store_code"],
                        rec["warehouse_code"],
                        rec["target_code"],
                        rec["barcode"],
                        rec["sku_id"],
                        rec["spu_id"],
                        (rec["base_qty"] - rec["snap_qty"]) if rec["snap_qty"] is not None else None,
                        rec["snap_qty"],
                        rec["base_qty"],
                        rec["base_qty"] if plat in ("riverb", "swiftc") else None,
                        init_status,
                        rec["reason"],
                        rec["dry_run"],
                        now_str,
                    ),
                )
                if rec["state"] == "pending_write":
                    rec["item_id"] = int(cur.lastrowid)
                    rec["task_id"] = tid
                    pending_by_target.setdefault((plat, rec["target_code"]), []).append(rec)

    # 写入阶段：绝对值写前必须按仓/店批量重读，应用并发漂移公式 target = base + (reread - snap)
    cal_tag = uuid.uuid4().hex[:6]
    for (plat, tc), recs in sorted(pending_by_target.items()):
        write_ctxs: list[dict[str, Any]] = []
        if plat in ("riverb", "swiftc"):
            sku_ids = [str(r["sku_id"]) for r in recs]
            try:
                if plat == "riverb":
                    reread = batch_read_riverb_stock(gw, tc, sku_ids)
                else:
                    reread = batch_read_swiftc_stock(gw, tc, sku_ids)
            except GatewayError as e:
                # 安全底线 fail-safe：写前重读失败严禁拿旧快照硬写！
                with db.tx(immediate=True) as conn:
                    for r in recs:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                            (f"reread_failed: HTTP {e.status} {e.message}", now_str, int(r["item_id"])),
                        )
                continue

            with db.tx(immediate=True) as conn:
                for r in recs:
                    iid = int(r["item_id"])
                    sku = str(r["sku_id"])
                    cur_item = reread.get(sku)
                    if cur_item is None:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = 'reread_missing_sku', updated_at = ? "
                            "WHERE item_id = ?",
                            (now_str, iid),
                        )
                        continue
                    reread_cur = safe_int(cur_item.get("qty"))
                    snap_cur = int(r["snap_qty"])
                    b_qty = int(r["base_qty"])
                    target_qty = b_qty + (reread_cur - snap_cur)
                    eff_delta = target_qty - reread_cur
                    if eff_delta == 0:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', pre_qty = ?, delta = 0, target_qty = ?, "
                            "reason = 'already_in_sync_after_reread', updated_at = ? WHERE item_id = ?",
                            (reread_cur, target_qty, now_str, iid),
                        )
                        continue
                    if r["dry_run"]:
                        dry_r = "dry_run_global" if global_dry else "dry_run_not_in_allowlist"
                        conn.execute(
                            "UPDATE task_items SET status = 'success', pre_qty = ?, delta = ?, target_qty = ?, "
                            "dry_run = 1, reason = ?, updated_at = ? WHERE item_id = ?",
                            (reread_cur, eff_delta, target_qty, dry_r, now_str, iid),
                        )
                        conn.execute(
                            "INSERT INTO write_ledger("
                            "platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at"
                            ") VALUES(?, ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                            (plat, tc, r["barcode"], eff_delta, target_qty, r["task_id"], iid, now_str),
                        )
                    else:
                        write_ctxs.append(
                            {
                                "item_id": iid,
                                "task_id": r["task_id"],
                                "store_code": r["store_code"],
                                "warehouse_code": r["warehouse_code"],
                                "barcode": r["barcode"],
                                "sku_id": sku,
                                "spu_id": r.get("spu_id") or "",
                                "op_type": "abs",
                                "delta": eff_delta,
                                "pre_qty": reread_cur,
                                "expected_target_qty": target_qty,
                            }
                        )
        else:
            # 云象增量语义天然叠加无需覆盖
            with db.tx(immediate=True) as conn:
                for r in recs:
                    iid = int(r["item_id"])
                    snap_cur = int(r["snap_qty"])
                    b_qty = int(r["base_qty"])
                    eff_delta = b_qty - snap_cur
                    if eff_delta == 0:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', delta = 0, reason = 'already_in_sync', updated_at = ? "
                            "WHERE item_id = ?",
                            (now_str, iid),
                        )
                        continue
                    if r["dry_run"]:
                        dry_r = "dry_run_global" if global_dry else "dry_run_not_in_allowlist"
                        conn.execute(
                            "UPDATE task_items SET status = 'success', pre_qty = ?, delta = ?, "
                            "target_qty = NULL, dry_run = 1, reason = ?, updated_at = ? WHERE item_id = ?",
                            (snap_cur, eff_delta, dry_r, now_str, iid),
                        )
                        conn.execute(
                            "INSERT INTO write_ledger("
                            "platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at"
                            ") VALUES(?, ?, ?, ?, NULL, 1, 0, ?, ?, ?)",
                            (plat, tc, r["barcode"], eff_delta, r["task_id"], iid, now_str),
                        )
                    else:
                        write_ctxs.append(
                            {
                                "item_id": iid,
                                "task_id": r["task_id"],
                                "store_code": r["store_code"],
                                "warehouse_code": None,
                                "barcode": r["barcode"],
                                "sku_id": str(r["sku_id"]),
                                "spu_id": "",
                                "op_type": "delta",
                                "delta": eff_delta,
                                "pre_qty": snap_cur,
                                "expected_target_qty": b_qty,
                            }
                        )

        if write_ctxs:
            execute_batched_write_items(
                db, gw, plat, tc, write_ctxs, reason_tag=f"CAL:{cal_tag}:{tc}", now_str=now_str
            )

    total_succ = 0
    total_fail = 0
    total_skip = 0
    task_ids: list[str] = []
    with db.tx(immediate=True) as conn:
        for tid in cal_tasks.values():
            t = recompute_task_status_conn(conn, tid, now_str)
            if t:
                total_succ += t["success_count"]
                total_fail += t["failed_count"]
                total_skip += t["skipped_count"]
                task_ids.append(tid)

    status = "ok" if total_fail == 0 else "failed"
    return {
        "status": status,
        "message": (
            f"全量校准完成（基准 {base.target_code}）：商品 {len(eligible_skus)}，"
            f"成功 {total_succ}，失败 {total_fail}，跳过 {total_skip}"
        ),
        "stats": {
            "baseTarget": base.target_code,
            "skuCount": len(eligible_skus),
            "tasks": len(task_ids),
            "taskIds": task_ids,
            "success": total_succ,
            "failed": total_fail,
            "skipped": total_skip,
        },
    }
