# -*- coding: utf-8 -*-
"""夜间全量校准引擎（calibration.py · 含 INC-02/03/05/06 热修）。"""
from __future__ import annotations

import time
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError

from .broadcaster import (
    RIVERB_BATCH_LIMIT,
    _insert_write_ledger,
    _is_unknown_receipt_err,
    compute_task_item_stats,
    is_batch_managed_flag,
    normalize_riverb_qty,
    reread_with_retry,
    swiftc_bulk_read_chunked,
)
from .db import Database
from .topology import get_active_targets, get_base_store


def run_full_calibration(
    db: Database,
    gw: GatewayClient,
    now_s: str,
    trigger: str = "manual",
    *,
    budget_sec: float | None = None,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    start_mono = time.monotonic()
    base = get_base_store(db)
    if not base:
        msg = "未配置有效百川基准店（is_base=true），无法执行全量校准"
        stats = {
            "written": 0,
            "dry": 0,
            "failed": 0,
            "skipped": 0,
            "batchSkipped": 0,
            "rereadRetried": 0,
            "rereadRetryOk": 0,
            "unrun": 0,
            "budgetHit": False,
        }
        db.update_job_state("full_calibration", "failed", now_s, msg, stats)
        return {"status": "failed", "message": msg, "stats": stats}

    base_tcode = base["target_code"]
    try:
        base_exp = gw.riverb_export_warehouse_stock(base_tcode)
    except GatewayError as e:
        msg = f"基准店库存导出失败: {e.message}"
        stats = {
            "written": 0,
            "dry": 0,
            "failed": 0,
            "skipped": 0,
            "batchSkipped": 0,
            "rereadRetried": 0,
            "rereadRetryOk": 0,
            "unrun": 0,
            "budgetHit": False,
        }
        db.update_job_state("full_calibration", "failed", now_s, msg, stats)
        return {"status": "failed", "message": msg, "stats": stats}

    # 基准店导出也需排除批次品与规整数量（仅非批次品作为基准）
    base_qty_by_sku: dict[str, int] = {}
    for r in base_exp.get("items") or []:
        if not r.get("sku_id"):
            continue
        if is_batch_managed_flag(r.get("is_batch_managed")):
            continue
        base_qty_by_sku[str(r["sku_id"])] = normalize_riverb_qty(float(r.get("qty") or 0))

    cfg = db.query_one("SELECT dry_run FROM runtime_config WHERE id = 1")
    global_dry_run = bool(cfg["dry_run"]) if cfg else False
    if force_dry_run:
        global_dry_run = True
    allowlist = {r["barcode"] for r in db.query_all("SELECT barcode FROM write_allowlist")}
    mappings = db.query_all(
        "SELECT * FROM sku_mapping WHERE active = 1 AND is_combo_parent = 0 AND riverb_sku_id IS NOT NULL ORDER BY barcode ASC"
    )

    cal_skus = [m for m in mappings if str(m["riverb_sku_id"]) in base_qty_by_sku]
    targets = [
        t
        for t in get_active_targets(db)
        if not (t["platform"] == "riverb" and t["target_code"] == base_tcode)
    ]

    task_id = f"cal_{uuid.uuid4().hex[:14]}"
    with db.tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (task_id, type, trigger, platform, barcode, status, item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at)
            VALUES (?, 'calibration', ?, 'all', '', 'processing', 0, 0, 0, 0, ?, '', ?, ?)
            """,
            (task_id, trigger, int(global_dry_run), now_s, now_s),
        )

    reread_retried = 0
    reread_retry_ok = 0
    budget_hit = False
    unrun = 0

    for idx, tgt in enumerate(targets):
        if budget_sec is not None and budget_sec >= 0 and (time.monotonic() - start_mono) >= budget_sec:
            budget_hit = True
            unrun = len(targets) - idx
            break

        plat = tgt["platform"]
        tcode = tgt["target_code"]
        st_code = tgt["store_code"]
        wh_code = tgt["warehouse_code"]

        if plat == "riverb":
            rt, rok = _calibrate_riverb_target(
                db, gw, task_id, st_code, wh_code, tcode, cal_skus, base_qty_by_sku, global_dry_run, allowlist, now_s
            )
            reread_retried += rt
            reread_retry_ok += rok
        elif plat == "swiftc":
            rt, rok = _calibrate_swiftc_target(
                db, gw, task_id, st_code, cal_skus, base_qty_by_sku, global_dry_run, allowlist, now_s
            )
            reread_retried += rt
            reread_retry_ok += rok
        elif plat == "cloudx":
            _calibrate_cloudx_target(
                db, gw, task_id, st_code, cal_skus, base_qty_by_sku, global_dry_run, allowlist, now_s
            )

    with db.tx() as conn:
        db._recompute_task_locked(task_id, now_s)
        trow = dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())

    item_stats = compute_task_item_stats(db, task_id)
    stats = {
        "task_id": task_id,
        "items": trow["item_count"],
        **item_stats,
        "rereadRetried": reread_retried,
        "rereadRetryOk": reread_retry_ok,
        "unrun": unrun,
        "budgetHit": budget_hit,
    }
    job_st = "ok" if trow["status"] in ("success", "skipped") else "failed"
    msg = (
        f"全量校准 {task_id} 完成（{trow['status']}）：成功 {trow['success_count']}，失败 {trow['failed_count']}，"
        f"跳过 {trow['skipped_count']}，未跑目标 {unrun}"
    )
    db.update_job_state("full_calibration", job_st, now_s, msg, stats)
    return {"status": job_st, "message": msg, "stats": stats}


def _record_item(
    conn: Any,
    task_id: str,
    plat: str,
    st_code: str,
    wh_code: str | None,
    bc: str,
    sku_id: str | None,
    spu_id: str | None,
    delta: int,
    target_qty: int | None,
    pre_qty: int | None,
    snapshot_cur: int | None,
    base_qty: int | None,
    status: str,
    reason: str,
    dry_run: int,
    now_s: str,
) -> str:
    item_id = f"it_{uuid.uuid4().hex[:14]}"
    conn.execute(
        """
        INSERT INTO task_items (
            item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id,
            delta, target_qty, pre_qty, snapshot_cur, base_qty, status, reason, dry_run, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (item_id, task_id, plat, st_code, wh_code, bc, sku_id, spu_id, delta, target_qty, pre_qty, snapshot_cur, base_qty, status, reason, dry_run, now_s),
    )
    return item_id


def _calibrate_riverb_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    st_code: str,
    wh_code: str | None,
    tcode: str,
    cal_skus: list[dict[str, Any]],
    base_qty_by_sku: dict[str, int],
    global_dry_run: bool,
    allowlist: set[str],
    now_s: str,
) -> tuple[int, int]:
    try:
        snap_res = gw.riverb_export_warehouse_stock(tcode)
        snap_items = {str(r["sku_id"]): r for r in (snap_res.get("items") or []) if r.get("sku_id")}
    except GatewayError as e:
        with db.tx() as conn:
            for m in cal_skus:
                _record_item(conn, task_id, "riverb", st_code, wh_code, m["barcode"], m["riverb_sku_id"], None, 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "failed", f"snapshot_error:{e.status}:{e.message}", int(global_dry_run), now_s)
        return 0, 0

    present_skus = [m for m in cal_skus if str(m["riverb_sku_id"]) in snap_items]
    missing_skus = [m for m in cal_skus if str(m["riverb_sku_id"]) not in snap_items]

    with db.tx() as conn:
        for m in missing_skus:
            _record_item(conn, task_id, "riverb", st_code, wh_code, m["barcode"], m["riverb_sku_id"], None, 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "skipped", "no_warehouse_profile", 0, now_s)

    if not present_skus:
        return 0, 0

    retried = 0
    retry_ok = 0
    try:
        reread_res, retried, retry_ok = reread_with_retry(
            lambda: gw.riverb_read_stock(tcode, [str(m["riverb_sku_id"]) for m in present_skus]),
            max_retries=2,
        )
        reread_items = {str(r["sku_id"]): r for r in (reread_res.get("items") or []) if r.get("sku_id")}
    except GatewayError as e:
        with db.tx() as conn:
            for m in present_skus:
                sku_id = str(m["riverb_sku_id"])
                snap_q = normalize_riverb_qty(float(snap_items[sku_id].get("qty") or 0))
                _record_item(conn, task_id, "riverb", st_code, wh_code, m["barcode"], sku_id, None, 0, None, None, snap_q, base_qty_by_sku[sku_id], "failed", f"reread_failed:{e.status}:{e.message}", int(global_dry_run), now_s)
        return retried, 0

    to_write: list[dict[str, Any]] = []
    with db.tx() as conn:
        for m in present_skus:
            sku_id = str(m["riverb_sku_id"])
            bc = m["barcode"]
            base_q = base_qty_by_sku[sku_id]
            if sku_id not in reread_items:
                _record_item(conn, task_id, "riverb", st_code, wh_code, bc, sku_id, None, 0, None, None, None, base_q, "skipped", "no_warehouse_profile", 0, now_s)
                continue
            r_obj = reread_items[sku_id]
            # 动态效期过滤：以写前实时重读为准（或快照/重读任一为批次品均跳过，绝不持久化拉黑）
            if is_batch_managed_flag(r_obj.get("is_batch_managed")):
                _record_item(conn, task_id, "riverb", st_code, wh_code, bc, sku_id, None, 0, None, None, None, base_q, "skipped", "batch_managed_skipped", 0, now_s)
                continue

            raw_snap = float(snap_items[sku_id].get("qty") or 0)
            raw_reread = float(r_obj.get("qty") or 0)
            snap_q = normalize_riverb_qty(raw_snap)
            reread_q = normalize_riverb_qty(raw_reread)
            # 先按浮点数计算并发漂移再规整保序：round -> clamp(0, 99999)
            target_q = normalize_riverb_qty(float(base_q) + (raw_reread - raw_snap))
            delta = target_q - reread_q
            if delta == 0:
                _record_item(conn, task_id, "riverb", st_code, wh_code, bc, sku_id, None, 0, target_q, reread_q, snap_q, base_q, "success", "already_aligned", 0, now_s)
                continue
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            if is_dry:
                item_id = _record_item(conn, task_id, "riverb", st_code, wh_code, bc, sku_id, None, delta, target_q, reread_q, snap_q, base_q, "success", "dry_run", 1, now_s)
                _insert_write_ledger(conn, "riverb", tcode, bc, delta, target_q, 1, task_id, item_id, now_s)
            else:
                item_id = _record_item(conn, task_id, "riverb", st_code, wh_code, bc, sku_id, None, delta, target_q, reread_q, snap_q, base_q, "inflight", "", 0, now_s)
                to_write.append({"item_id": item_id, "sku_id": sku_id, "barcode": bc, "target_qty": target_q, "delta": delta})

    for i in range(0, len(to_write), RIVERB_BATCH_LIMIT):
        chunk = to_write[i : i + RIVERB_BATCH_LIMIT]
        rows = [{"warehouse_code": tcode, "sku_id": x["sku_id"], "barcode": x["barcode"], "target_qty": x["target_qty"]} for x in chunk]
        try:
            res = gw.riverb_abs_write(rows, reason=f"OMNISYNC:calibration:{task_id}", operator="omnisync_bot")
            rr_map = {str(r.get("sku_id")): r for r in (res.get("row_results") or [])}
            with db.tx() as conn:
                for x in chunk:
                    rr = rr_map.get(x["sku_id"])
                    if rr and rr.get("ok"):
                        conn.execute("UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?", (now_s, x["item_id"]))
                        _insert_write_ledger(conn, "riverb", tcode, x["barcode"], x["delta"], x["target_qty"], 0, task_id, x["item_id"], now_s)
                    else:
                        conn.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_s, x["item_id"]))
        except GatewayError as e:
            st_reason = f"unknown_receipt:{e.status}:{e.message}" if _is_unknown_receipt_err(e) else f"gateway_error:{e.status}:{e.message}"
            with db.tx() as conn:
                for x in chunk:
                    conn.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (st_reason, now_s, x["item_id"]))

    return retried, retry_ok


def _calibrate_swiftc_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    st_code: str,
    cal_skus: list[dict[str, Any]],
    base_qty_by_sku: dict[str, int],
    global_dry_run: bool,
    allowlist: set[str],
    now_s: str,
) -> tuple[int, int]:
    mapped = [m for m in cal_skus if m.get("swiftc_sku_id")]
    unmapped = [m for m in cal_skus if not m.get("swiftc_sku_id")]
    with db.tx() as conn:
        for m in unmapped:
            _record_item(conn, task_id, "swiftc", st_code, None, m["barcode"], None, None, 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "skipped", "no_platform_mapping", 0, now_s)

    if not mapped:
        return 0, 0
    sku_codes = [str(m["swiftc_sku_id"]) for m in mapped]
    try:
        snap_map, poison_snap, _, _ = swiftc_bulk_read_chunked(gw, st_code, sku_codes, retry_transient=False)
    except GatewayError as e:
        with db.tx() as conn:
            for m in mapped:
                _record_item(conn, task_id, "swiftc", st_code, None, m["barcode"], m["swiftc_sku_id"], m.get("swiftc_spu_id"), 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "failed", f"snapshot_error:{e.status}:{e.message}", int(global_dry_run), now_s)
        return 0, 0

    present: list[dict[str, Any]] = []
    with db.tx() as conn:
        for m in mapped:
            sku_id = str(m["swiftc_sku_id"])
            if sku_id in poison_snap:
                _record_item(conn, task_id, "swiftc", st_code, None, m["barcode"], sku_id, m.get("swiftc_spu_id"), 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "failed", poison_snap[sku_id], int(global_dry_run), now_s)
            elif sku_id not in snap_map:
                _record_item(conn, task_id, "swiftc", st_code, None, m["barcode"], sku_id, m.get("swiftc_spu_id"), 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "skipped", "no_store_profile", 0, now_s)
            else:
                present.append(m)

    if not present:
        return 0, 0

    retried = 0
    retry_ok = 0
    try:
        reread_objs, poison_reread, retried, retry_ok = swiftc_bulk_read_chunked(
            gw, st_code, [str(m["swiftc_sku_id"]) for m in present], retry_transient=True
        )
        reread_map = {k: int(round(float(v["qty"]))) for k, v in reread_objs.items()}
    except GatewayError as e:
        with db.tx() as conn:
            for m in present:
                sku_id = str(m["swiftc_sku_id"])
                _record_item(conn, task_id, "swiftc", st_code, None, m["barcode"], sku_id, m.get("swiftc_spu_id"), 0, None, None, int(round(float(snap_map[sku_id]["qty"]))), base_qty_by_sku[m["riverb_sku_id"]], "failed", f"reread_failed:{e.status}:{e.message}", int(global_dry_run), now_s)
        return retried, 0

    to_write: list[dict[str, Any]] = []
    with db.tx() as conn:
        for m in present:
            sku_id = str(m["swiftc_sku_id"])
            spu_id = str(m.get("swiftc_spu_id") or snap_map[sku_id].get("spu_id") or "")
            bc = m["barcode"]
            base_q = base_qty_by_sku[m["riverb_sku_id"]]
            snap_q = int(round(float(snap_map[sku_id]["qty"])))
            if sku_id in poison_reread:
                _record_item(conn, task_id, "swiftc", st_code, None, bc, sku_id, spu_id, 0, None, None, snap_q, base_q, "failed", poison_reread[sku_id], int(global_dry_run), now_s)
                continue
            if sku_id not in reread_map:
                _record_item(conn, task_id, "swiftc", st_code, None, bc, sku_id, spu_id, 0, None, None, snap_q, base_q, "skipped", "no_store_profile", 0, now_s)
                continue
            reread_q = reread_map[sku_id]
            target_q = base_q + (reread_q - snap_q)
            delta = target_q - reread_q
            if delta == 0:
                _record_item(conn, task_id, "swiftc", st_code, None, bc, sku_id, spu_id, 0, target_q, reread_q, snap_q, base_q, "success", "already_aligned", 0, now_s)
                continue
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            if is_dry:
                item_id = _record_item(conn, task_id, "swiftc", st_code, None, bc, sku_id, spu_id, delta, target_q, reread_q, snap_q, base_q, "success", "dry_run", 1, now_s)
                _insert_write_ledger(conn, "swiftc", st_code, bc, delta, target_q, 1, task_id, item_id, now_s)
            else:
                item_id = _record_item(conn, task_id, "swiftc", st_code, None, bc, sku_id, spu_id, delta, target_q, reread_q, snap_q, base_q, "inflight", "", 0, now_s)
                to_write.append({"item_id": item_id, "sku_id": sku_id, "spu_id": spu_id, "barcode": bc, "target_qty": target_q, "delta": delta})

    if not to_write:
        return retried, retry_ok

    rows = [{"store_code": st_code, "sku_id": x["sku_id"], "spu_id": x["spu_id"], "barcode": x["barcode"], "target_qty": x["target_qty"]} for x in to_write]
    try:
        res = gw.swiftc_abs_write(rows, operator="omnisync_bot", operator_uid=90001)
        rr_map = {str(r.get("sku_id")): r for r in (res.get("row_results") or [])}
        with db.tx() as conn:
            for x in to_write:
                rr = rr_map.get(x["sku_id"])
                if rr and rr.get("ok"):
                    conn.execute("UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?", (now_s, x["item_id"]))
                    _insert_write_ledger(conn, "swiftc", st_code, x["barcode"], x["delta"], x["target_qty"], 0, task_id, x["item_id"], now_s)
                else:
                    conn.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_s, x["item_id"]))
    except GatewayError as e:
        st_reason = f"unknown_receipt:{e.status}:{e.message}" if _is_unknown_receipt_err(e) else f"gateway_error:{e.status}:{e.message}"
        with db.tx() as conn:
            for x in to_write:
                conn.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (st_reason, now_s, x["item_id"]))

    return retried, retry_ok


def _calibrate_cloudx_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    st_code: str,
    cal_skus: list[dict[str, Any]],
    base_qty_by_sku: dict[str, int],
    global_dry_run: bool,
    allowlist: set[str],
    now_s: str,
) -> None:
    mapped = [m for m in cal_skus if m.get("cloudx_sku_id")]
    unmapped = [m for m in cal_skus if not m.get("cloudx_sku_id")]
    with db.tx() as conn:
        for m in unmapped:
            _record_item(conn, task_id, "cloudx", st_code, None, m["barcode"], None, None, 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "skipped", "no_platform_mapping", 0, now_s)

    if not mapped:
        return
    try:
        rd = gw.cloudx_read_stock(st_code)
        cur_map = {str(r["sku_id"]): int(round(float(r["qty"]))) for r in (rd.get("items") or []) if r.get("sku_id")}
    except GatewayError as e:
        with db.tx() as conn:
            for m in mapped:
                _record_item(conn, task_id, "cloudx", st_code, None, m["barcode"], m["cloudx_sku_id"], None, 0, None, None, None, base_qty_by_sku[m["riverb_sku_id"]], "failed", f"read_error:{e.status}:{e.message}", int(global_dry_run), now_s)
        return

    to_write: list[dict[str, Any]] = []
    with db.tx() as conn:
        for m in mapped:
            sku_id = str(m["cloudx_sku_id"])
            bc = m["barcode"]
            base_q = base_qty_by_sku[m["riverb_sku_id"]]
            if sku_id not in cur_map:
                _record_item(conn, task_id, "cloudx", st_code, None, bc, sku_id, None, 0, None, None, None, base_q, "skipped", "no_store_profile", 0, now_s)
                continue
            cur_q = cur_map[sku_id]
            delta = base_q - cur_q
            if delta == 0:
                _record_item(conn, task_id, "cloudx", st_code, None, bc, sku_id, None, 0, base_q, cur_q, cur_q, base_q, "success", "already_aligned", 0, now_s)
                continue
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            if is_dry:
                item_id = _record_item(conn, task_id, "cloudx", st_code, None, bc, sku_id, None, delta, None, cur_q, cur_q, base_q, "success", "dry_run", 1, now_s)
                _insert_write_ledger(conn, "cloudx", st_code, bc, delta, None, 1, task_id, item_id, now_s)
            else:
                item_id = _record_item(conn, task_id, "cloudx", st_code, None, bc, sku_id, None, delta, None, cur_q, cur_q, base_q, "inflight", "", 0, now_s)
                to_write.append({"item_id": item_id, "sku_id": sku_id, "barcode": bc, "delta": delta})

    if not to_write:
        return

    rows = [{"store_code": st_code, "sku_id": x["sku_id"], "barcode": x["barcode"], "delta": x["delta"]} for x in to_write]
    try:
        res = gw.cloudx_delta_write(rows, reason=f"OMNISYNC:calibration:{task_id}")
        rr_map = {str(r.get("sku_id")): r for r in (res.get("row_results") or [])}
        with db.tx() as conn:
            for x in to_write:
                rr = rr_map.get(x["sku_id"])
                if rr and rr.get("ok"):
                    conn.execute("UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?", (now_s, x["item_id"]))
                    _insert_write_ledger(conn, "cloudx", st_code, x["barcode"], x["delta"], None, 0, task_id, x["item_id"], now_s)
                else:
                    conn.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_s, x["item_id"]))
    except GatewayError as e:
        st_reason = f"unknown_receipt:{e.status}:{e.message}" if _is_unknown_receipt_err(e) else f"gateway_error:{e.status}:{e.message}"
        with db.tx() as conn:
            for x in to_write:
                conn.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (st_reason, now_s, x["item_id"]))
