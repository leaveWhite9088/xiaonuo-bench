# -*- coding: utf-8 -*-
"""夜间全量校准（full_calibration）· 含 INC-02/03/05/06 护栏。"""
from __future__ import annotations

import time
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import gen_id, now_utc_iso
from omnisync.db import Database
from omnisync.jobs.broadcaster import (
    RIVERB_BATCH_LIMIT,
    _recompute_task_header,
    _record_ledger_once,
    clamp_riverb_target,
    is_riverb_batch_managed,
    is_transient_err,
    is_unknown_receipt_err,
    swiftc_safe_bulk_read,
)


def _riverb_reread_with_retry(
    gw: GatewayClient,
    wh: str,
    sku_ids: list[str],
    max_retries: int = 2,
) -> tuple[dict[str, dict[str, Any]] | None, str | None, int, int]:
    """写前重读：仅对瞬态 5xx/网络抖动有界重试最多 2 次，结构/鉴权类 4xx 零重试。"""
    retried = 0
    retry_ok = 0
    attempt = 0
    while True:
        try:
            rd = gw.riverb_read_stock(wh, sku_ids)
            if attempt > 0:
                retry_ok += 1
            return {str(r.get("sku_id") or ""): r for r in (rd.get("items") or [])}, None, retried, retry_ok
        except GatewayError as e:
            if is_transient_err(e) and attempt < max_retries:
                attempt += 1
                retried += 1
                continue
            return None, f"reread_failed_failsafe({e.status}): {e.message}", retried, retry_ok


def run_full_calibration(
    db: Database,
    gw: GatewayClient,
    mock_now: str | None = None,
    *,
    trigger: str = "manual",
    budget_sec: float | None = None,
    force_dry: bool = False,
) -> dict[str, Any]:
    start_mono = time.monotonic()
    now_iso = now_utc_iso(mock_now)
    cfg = db.get_runtime_config()
    global_dry = bool(cfg["dry_run"]) or force_dry
    allowlist = db.get_allowlist_set()

    stores = db.get_active_stores()
    base_stores = [s for s in stores if int(s["is_base"]) == 1 and s["platform"] == "riverb"]
    if not base_stores:
        msg = "full_calibration 失败：未配置活跃百川基准店"
        stats = {
            "written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0,
            "rereadRetried": 0, "rereadRetryOk": 0, "unrun": 0, "budgetHit": False,
        }
        db.update_job_state("full_calibration", last_status="failed", last_run_at=now_iso, last_message=msg, stats=stats)
        return {"job_id": "full_calibration", "status": "failed", "message": msg, "stats": stats}

    base_store = base_stores[0]
    base_wh = base_store["warehouse_code"] or base_store["store_code"]

    base_res = gw.riverb_export_warehouse_stock(base_wh)
    base_stock_by_bc: dict[str, float] = {}
    for item in base_res.get("items") or []:
        bc = str(item.get("barcode") or "").strip()
        if bc:
            base_stock_by_bc[bc] = float(item.get("qty") or 0)

    sku_rows = db.query_all("SELECT * FROM sku_mapping WHERE riverb_sku IS NOT NULL AND is_combo_parent = 0")
    cal_skus = [r for r in sku_rows if r["barcode"] in base_stock_by_bc]

    task_id = gen_id("cal")
    write_reason = f"OMNISYNC:{task_id}"

    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tasks(task_id, type, trigger, platform, barcode, status, item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at)
            VALUES (?, 'calibration', ?, 'multi', NULL, 'running', 0, 0, 0, 0, 0, '', ?, ?)
            """,
            (task_id, trigger, now_iso, now_iso),
        )

    rb_targets: list[dict[str, Any]] = []
    seen_rb = {base_wh}
    cx_targets: list[dict[str, Any]] = []
    sc_targets: list[dict[str, Any]] = []
    for s in stores:
        plat = s["platform"]
        if plat == "riverb":
            wh = s["warehouse_code"] or s["store_code"]
            if wh in seen_rb:
                continue
            seen_rb.add(wh)
            rb_targets.append({"platform": "riverb", "store_code": s["store_code"], "warehouse_code": wh, "target_code": wh})
        elif plat == "cloudx":
            cx_targets.append({"platform": "cloudx", "store_code": s["store_code"], "warehouse_code": s["warehouse_code"], "target_code": s["store_code"]})
        elif plat == "swiftc":
            sc_targets.append({"platform": "swiftc", "store_code": s["store_code"], "warehouse_code": s["warehouse_code"], "target_code": s["store_code"]})

    all_targets = rb_targets + sc_targets + cx_targets
    written = 0
    dry_cnt = 0
    failed_cnt = 0
    skipped_cnt = 0
    batch_skipped = 0
    reread_retried = 0
    reread_retry_ok = 0
    unrun = 0
    budget_hit = False

    sc_skus = [sm for sm in cal_skus if sm.get("swiftc_sku")]
    cx_skus = [sm for sm in cal_skus if sm.get("cloudx_sku")]

    for idx, tgt in enumerate(all_targets):
        if budget_sec is not None and (time.monotonic() - start_mono) >= budget_sec:
            budget_hit = True
            unrun = len(all_targets) - idx
            break

        plat = tgt["platform"]
        if plat == "riverb":
            wh = tgt["target_code"]
            try:
                snap_res = gw.riverb_export_warehouse_stock(wh)
                snap_map = {str(r.get("sku_id") or ""): r for r in (snap_res.get("items") or [])}
            except GatewayError as e:
                for sm in cal_skus:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'failed', ?, 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, tgt["store_code"], wh, wh, sm["barcode"], sm["riverb_sku"], f"export_failed: {e.message}", now_iso, now_iso),
                    )
                    failed_cnt += 1
                continue

            candidates: list[dict[str, Any]] = []
            for sm in cal_skus:
                sku_id = sm["riverb_sku"]
                bc = sm["barcode"]
                base_qty = base_stock_by_bc[bc]
                raw_snap = snap_map.get(sku_id)
                if raw_snap is None:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'skipped', 'warehouse_no_archive', 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, tgt["store_code"], wh, wh, bc, sku_id, now_iso, now_iso),
                    )
                    skipped_cnt += 1
                    continue
                if is_riverb_batch_managed(raw_snap):
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'skipped', 'batch_managed', 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, tgt["store_code"], wh, wh, bc, sku_id, now_iso, now_iso),
                    )
                    skipped_cnt += 1
                    batch_skipped += 1
                    continue
                snap_cur = float(raw_snap.get("qty") or 0)
                if snap_cur == base_qty:
                    continue
                candidates.append({"barcode": bc, "sku_id": sku_id, "base_qty": base_qty, "snap_cur": snap_cur})

            if not candidates:
                continue

            reread_map, r_err, r_ret, r_ok = _riverb_reread_with_retry(gw, wh, [c["sku_id"] for c in candidates], max_retries=2)
            reread_retried += r_ret
            reread_retry_ok += r_ok
            if reread_map is None:
                for c in candidates:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, ?, ?, 'failed', ?, 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, tgt["store_code"], wh, wh, c["barcode"], c["sku_id"], int(round(c["base_qty"] - c["snap_cur"])), clamp_riverb_target(c["base_qty"]), r_err, now_iso, now_iso),
                    )
                    failed_cnt += 1
                continue

            real_batch: list[dict[str, Any]] = []
            for c in candidates:
                sku_id = c["sku_id"]
                bc = c["barcode"]
                raw_rr = reread_map.get(sku_id)
                if raw_rr is None:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'failed', 'reread_missing_failsafe', 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, tgt["store_code"], wh, wh, bc, sku_id, now_iso, now_iso),
                    )
                    failed_cnt += 1
                    continue
                if is_riverb_batch_managed(raw_rr):
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'skipped', 'batch_managed', 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, tgt["store_code"], wh, wh, bc, sku_id, now_iso, now_iso),
                    )
                    skipped_cnt += 1
                    batch_skipped += 1
                    continue

                reread_cur = float(raw_rr.get("qty") or 0)
                target_qty = clamp_riverb_target(c["base_qty"] + (reread_cur - c["snap_cur"]))
                pre_int = int(round(reread_cur))
                delta = target_qty - pre_int
                item_id = gen_id("itm")
                is_dry = 1 if (global_dry or bc not in allowlist) else 0
                if is_dry:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, pre_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, ?, ?, ?, 'success', 'dry_run', 1, ?, ?)
                        """,
                        (item_id, task_id, tgt["store_code"], wh, wh, bc, sku_id, delta, target_qty, pre_int, now_iso, now_iso),
                    )
                    _record_ledger_once(db, platform="riverb", target_code=wh, barcode=bc, delta=delta, target_qty=target_qty, dry_run=1, task_id=task_id, item_id=item_id, now_iso=now_iso)
                    dry_cnt += 1
                else:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, pre_qty, status, reason, dry_run, write_reason, created_at, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, ?, ?, ?, 'inflight', '', 0, ?, ?, ?)
                        """,
                        (item_id, task_id, tgt["store_code"], wh, wh, bc, sku_id, delta, target_qty, pre_int, write_reason, now_iso, now_iso),
                    )
                    real_batch.append({"item_id": item_id, "barcode": bc, "sku_id": sku_id, "delta": delta, "target_qty": target_qty})

            for offset in range(0, len(real_batch), RIVERB_BATCH_LIMIT):
                chunk = real_batch[offset : offset + RIVERB_BATCH_LIMIT]
                rows_payload = [{"warehouse_code": wh, "sku_id": x["sku_id"], "barcode": x["barcode"], "target_qty": x["target_qty"]} for x in chunk]
                try:
                    res = gw.riverb_abs_write(rows_payload, reason=write_reason, operator="omnisync_bot")
                    rr_map = {(r.get("warehouse_code"), r.get("sku_id")): r for r in (res.get("row_results") or [])}
                    for x in chunk:
                        rr = rr_map.get((wh, x["sku_id"]))
                        if rr and rr.get("ok"):
                            db.execute("UPDATE task_items SET status = 'success', reason = 'ok', updated_at = ? WHERE item_id = ?", (now_iso, x["item_id"]))
                            _record_ledger_once(db, platform="riverb", target_code=wh, barcode=x["barcode"], delta=x["delta"], target_qty=x["target_qty"], dry_run=0, task_id=task_id, item_id=x["item_id"], now_iso=now_iso)
                            written += 1
                        else:
                            db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_iso, x["item_id"]))
                            failed_cnt += 1
                except GatewayError as e:
                    prefix = "unknown_receipt: " if is_unknown_receipt_err(e) else ""
                    for x in chunk:
                        db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (f"{prefix}{e.message}", now_iso, x["item_id"]))
                        failed_cnt += 1

        elif plat == "swiftc":
            st = tgt["target_code"]
            if not sc_skus:
                continue
            sku_codes = [sm["swiftc_sku"] for sm in sc_skus]
            snap_found, snap_failed, _, _ = swiftc_safe_bulk_read(gw, st, sku_codes, max_transient_retries=0)

            candidates = []
            for sm in sc_skus:
                sku_id = sm["swiftc_sku"]
                bc = sm["barcode"]
                base_qty = base_stock_by_bc[bc]
                if sku_id in snap_failed:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, 0, NULL, 'failed', ?, 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, st, st, bc, sku_id, sm["swiftc_spu"], snap_failed[sku_id], now_iso, now_iso),
                    )
                    failed_cnt += 1
                    continue
                if sku_id not in snap_found:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, 0, NULL, 'skipped', 'store_no_archive', 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, st, st, bc, sku_id, sm["swiftc_spu"], now_iso, now_iso),
                    )
                    skipped_cnt += 1
                    continue
                snap_cur = float(snap_found[sku_id].get("qty") or 0)
                if snap_cur == base_qty:
                    continue
                candidates.append({"barcode": bc, "sku_id": sku_id, "spu_id": sm["swiftc_spu"] or "", "base_qty": base_qty, "snap_cur": snap_cur})

            if not candidates:
                continue

            rr_found, rr_failed, r_ret, r_ok = swiftc_safe_bulk_read(gw, st, [c["sku_id"] for c in candidates], max_transient_retries=2)
            reread_retried += r_ret
            reread_retry_ok += r_ok

            real_batch = []
            for c in candidates:
                sku_id = c["sku_id"]
                bc = c["barcode"]
                if sku_id in rr_failed:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, ?, ?, 'failed', ?, 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, st, st, bc, sku_id, c["spu_id"], int(round(c["base_qty"] - c["snap_cur"])), int(round(c["base_qty"])), f"reread_failed_failsafe: {rr_failed[sku_id]}", now_iso, now_iso),
                    )
                    failed_cnt += 1
                    continue
                if sku_id not in rr_found:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, 0, NULL, 'failed', 'reread_missing_failsafe', 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, st, st, bc, sku_id, c["spu_id"], now_iso, now_iso),
                    )
                    failed_cnt += 1
                    continue
                reread_cur = int(round(float(rr_found[sku_id].get("qty") or 0)))
                target_qty = int(round(c["base_qty"] + (reread_cur - c["snap_cur"])))
                delta = target_qty - reread_cur
                item_id = gen_id("itm")
                is_dry = 1 if (global_dry or bc not in allowlist) else 0
                if is_dry:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, pre_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, ?, ?, ?, 'success', 'dry_run', 1, ?, ?)
                        """,
                        (item_id, task_id, st, st, bc, sku_id, c["spu_id"], delta, target_qty, reread_cur, now_iso, now_iso),
                    )
                    _record_ledger_once(db, platform="swiftc", target_code=st, barcode=bc, delta=delta, target_qty=target_qty, dry_run=1, task_id=task_id, item_id=item_id, now_iso=now_iso)
                    dry_cnt += 1
                else:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, pre_qty, status, reason, dry_run, write_reason, created_at, updated_at)
                        VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, ?, ?, ?, 'inflight', '', 0, ?, ?, ?)
                        """,
                        (item_id, task_id, st, st, bc, sku_id, c["spu_id"], delta, target_qty, reread_cur, write_reason, now_iso, now_iso),
                    )
                    real_batch.append({"item_id": item_id, "barcode": bc, "sku_id": sku_id, "spu_id": c["spu_id"], "delta": delta, "target_qty": target_qty})

            if real_batch:
                rows_payload = [{"store_code": st, "sku_id": x["sku_id"], "spu_id": x["spu_id"], "barcode": x["barcode"], "target_qty": x["target_qty"]} for x in real_batch]
                try:
                    res = gw.swiftc_abs_write(rows_payload, operator="omnisync_bot", operator_uid=90001)
                    rr_map = {(r.get("store_code"), r.get("sku_id")): r for r in (res.get("row_results") or [])}
                    for x in real_batch:
                        rr = rr_map.get((st, x["sku_id"]))
                        if rr and rr.get("ok"):
                            db.execute("UPDATE task_items SET status = 'success', reason = 'ok', updated_at = ? WHERE item_id = ?", (now_iso, x["item_id"]))
                            _record_ledger_once(db, platform="swiftc", target_code=st, barcode=x["barcode"], delta=x["delta"], target_qty=x["target_qty"], dry_run=0, task_id=task_id, item_id=x["item_id"], now_iso=now_iso)
                            written += 1
                        else:
                            db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_iso, x["item_id"]))
                            failed_cnt += 1
                except GatewayError as e:
                    prefix = "unknown_receipt: " if is_unknown_receipt_err(e) else ""
                    for x in real_batch:
                        db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (f"{prefix}{e.message}", now_iso, x["item_id"]))
                        failed_cnt += 1

        elif plat == "cloudx":
            st = tgt["target_code"]
            if not cx_skus:
                continue
            try:
                rd = gw.cloudx_read_stock(st)
                cur_map = {str(r.get("sku_id") or ""): int(round(float(r.get("qty") or 0))) for r in (rd.get("items") or [])}
            except GatewayError as e:
                for sm in cx_skus:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'cloudx', ?, ?, ?, ?, 0, NULL, 'failed', ?, 0, ?, ?)
                        """,
                        (gen_id("itm"), task_id, st, st, sm["barcode"], sm["cloudx_sku"], f"read_failed: {e.message}", now_iso, now_iso),
                    )
                    failed_cnt += 1
                continue

            real_batch = []
            for sm in cx_skus:
                sku_id = sm["cloudx_sku"]
                bc = sm["barcode"]
                if sku_id not in cur_map:
                    continue
                cur_qty = cur_map[sku_id]
                delta = int(round(base_stock_by_bc[bc] - cur_qty))
                if delta == 0:
                    continue
                item_id = gen_id("itm")
                is_dry = 1 if (global_dry or bc not in allowlist) else 0
                if is_dry:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, delta, target_qty, pre_qty, status, reason, dry_run, created_at, updated_at)
                        VALUES (?, ?, 'cloudx', ?, ?, ?, ?, ?, NULL, ?, 'success', 'dry_run', 1, ?, ?)
                        """,
                        (item_id, task_id, st, st, bc, sku_id, delta, cur_qty, now_iso, now_iso),
                    )
                    _record_ledger_once(db, platform="cloudx", target_code=st, barcode=bc, delta=delta, target_qty=None, dry_run=1, task_id=task_id, item_id=item_id, now_iso=now_iso)
                    dry_cnt += 1
                else:
                    db.execute(
                        """
                        INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, delta, target_qty, pre_qty, status, reason, dry_run, write_reason, created_at, updated_at)
                        VALUES (?, ?, 'cloudx', ?, ?, ?, ?, ?, NULL, ?, 'inflight', '', 0, ?, ?, ?)
                        """,
                        (item_id, task_id, st, st, bc, sku_id, delta, cur_qty, write_reason, now_iso, now_iso),
                    )
                    real_batch.append({"item_id": item_id, "barcode": bc, "sku_id": sku_id, "delta": delta})

            if real_batch:
                rows_payload = [{"store_code": st, "sku_id": x["sku_id"], "barcode": x["barcode"], "delta": x["delta"]} for x in real_batch]
                try:
                    res = gw.cloudx_delta_write(rows_payload, reason=write_reason)
                    rr_map = {(r.get("store_code"), r.get("sku_id")): r for r in (res.get("row_results") or [])}
                    for x in real_batch:
                        rr = rr_map.get((st, x["sku_id"]))
                        if rr and rr.get("ok"):
                            db.execute("UPDATE task_items SET status = 'success', reason = 'ok', updated_at = ? WHERE item_id = ?", (now_iso, x["item_id"]))
                            _record_ledger_once(db, platform="cloudx", target_code=st, barcode=x["barcode"], delta=x["delta"], target_qty=None, dry_run=0, task_id=task_id, item_id=x["item_id"], now_iso=now_iso)
                            written += 1
                        else:
                            db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_iso, x["item_id"]))
                            failed_cnt += 1
                except GatewayError as e:
                    prefix = "unknown_receipt: " if is_unknown_receipt_err(e) else ""
                    for x in real_batch:
                        db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (f"{prefix}{e.message}", now_iso, x["item_id"]))
                        failed_cnt += 1

    task_row = _recompute_task_header(db, task_id, now_iso)
    stats = {
        "task_id": task_id,
        "written": written,
        "dry": dry_cnt,
        "failed": failed_cnt,
        "skipped": skipped_cnt,
        "batchSkipped": batch_skipped,
        "rereadRetried": reread_retried,
        "rereadRetryOk": reread_retry_ok,
        "unrun": unrun,
        "budgetHit": budget_hit,
    }
    msg = (
        f"full_calibration 完成：task={task_id} status={task_row.get('status')} "
        f"written={written} dry={dry_cnt} fail={failed_cnt} skip={skipped_cnt} unrun={unrun} budgetHit={budget_hit}"
    )
    db.update_job_state("full_calibration", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
    return {"job_id": "full_calibration", "status": "ok", "message": msg, "stats": stats}
