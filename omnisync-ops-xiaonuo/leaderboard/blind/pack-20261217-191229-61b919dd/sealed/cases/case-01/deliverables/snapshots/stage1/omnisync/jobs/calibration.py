# -*- coding: utf-8 -*-
"""夜间全量校准（full_calibration）与写前重读并发漂移保护。"""
from __future__ import annotations

from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import gen_id, now_utc_iso
from omnisync.db import Database
from omnisync.jobs.broadcaster import (
    RIVERB_BATCH_LIMIT,
    _is_unknown_receipt_err,
    _recompute_task_header,
    _record_ledger_once,
)


def run_full_calibration(
    db: Database,
    gw: GatewayClient,
    mock_now: str | None = None,
    *,
    trigger: str = "manual",
) -> dict[str, Any]:
    now_iso = now_utc_iso(mock_now)
    cfg = db.get_runtime_config()
    global_dry = bool(cfg["dry_run"])
    allowlist = db.get_allowlist_set()

    stores = db.get_active_stores()
    base_stores = [s for s in stores if int(s["is_base"]) == 1 and s["platform"] == "riverb"]
    if not base_stores:
        msg = "full_calibration 失败：未配置活跃百川基准店"
        db.update_job_state("full_calibration", last_status="failed", last_run_at=now_iso, last_message=msg, stats={})
        return {"job_id": "full_calibration", "status": "failed", "message": msg, "stats": {}}

    base_store = base_stores[0]
    base_wh = base_store["warehouse_code"] or base_store["store_code"]

    # 1. 导出基准店全仓库存
    base_res = gw.riverb_export_warehouse_stock(base_wh)
    base_stock_by_bc: dict[str, int] = {}
    for item in base_res.get("items") or []:
        bc = str(item.get("barcode") or "").strip()
        if bc:
            base_stock_by_bc[bc] = int(item.get("qty") or 0)

    # 2. 筛选参与全量校准的商品：必须有百川映射、非组合父品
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

    # 3. 目标分组（排除基准仓本身，共享仓去重，排除 excluded）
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
            rb_targets.append({"store_code": s["store_code"], "warehouse_code": wh, "target_code": wh})
        elif plat == "cloudx":
            cx_targets.append({"store_code": s["store_code"], "warehouse_code": s["warehouse_code"], "target_code": s["store_code"]})
        elif plat == "swiftc":
            sc_targets.append({"store_code": s["store_code"], "warehouse_code": s["warehouse_code"], "target_code": s["store_code"]})

    # --- A. 百川非基准仓：先导出初始快照 snapshot_cur，写前再按仓批量重读 reread_cur ---
    for tgt in rb_targets:
        wh = tgt["target_code"]
        try:
            snap_res = gw.riverb_export_warehouse_stock(wh)
            snap_map = {str(r.get("sku_id") or ""): int(r.get("qty") or 0) for r in (snap_res.get("items") or [])}
        except GatewayError as e:
            for sm in cal_skus:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'failed', ?, 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, tgt["store_code"], wh, wh, sm["barcode"], sm["riverb_sku"], f"export_failed: {e.message}", now_iso, now_iso),
                )
            continue

        # 找出需要校准的 SKU（有档且 snapshot_cur != base_qty）
        candidates: list[dict[str, Any]] = []
        for sm in cal_skus:
            sku_id = sm["riverb_sku"]
            bc = sm["barcode"]
            base_qty = base_stock_by_bc[bc]
            if sku_id not in snap_map:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'skipped', 'warehouse_no_archive', 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, tgt["store_code"], wh, wh, bc, sku_id, now_iso, now_iso),
                )
                continue
            snap_cur = snap_map[sku_id]
            if snap_cur == base_qty:
                continue
            candidates.append({"barcode": bc, "sku_id": sku_id, "base_qty": base_qty, "snap_cur": snap_cur})

        if not candidates:
            continue

        # 写前按仓批量实时重读（fail-safe：重读失败绝不拿旧快照硬写）
        try:
            rd = gw.riverb_read_stock(wh, [c["sku_id"] for c in candidates])
            reread_map = {str(r.get("sku_id") or ""): int(r.get("qty") or 0) for r in (rd.get("items") or [])}
        except GatewayError as e:
            for c in candidates:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, ?, ?, 'failed', ?, 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, tgt["store_code"], wh, wh, c["barcode"], c["sku_id"], c["base_qty"] - c["snap_cur"], c["base_qty"], f"reread_failed_failsafe: {e.message}", now_iso, now_iso),
                )
            continue

        real_batch: list[dict[str, Any]] = []
        for c in candidates:
            sku_id = c["sku_id"]
            bc = c["barcode"]
            if sku_id not in reread_map:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, 0, NULL, 'failed', 'reread_missing_failsafe', 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, tgt["store_code"], wh, wh, bc, sku_id, now_iso, now_iso),
                )
                continue
            reread_cur = reread_map[sku_id]
            target_qty = c["base_qty"] + (reread_cur - c["snap_cur"])
            delta = target_qty - reread_cur
            item_id = gen_id("itm")
            is_dry = 1 if (global_dry or bc not in allowlist) else 0
            if is_dry:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, pre_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, ?, ?, ?, 'success', 'dry_run', 1, ?, ?)
                    """,
                    (item_id, task_id, tgt["store_code"], wh, wh, bc, sku_id, delta, target_qty, reread_cur, now_iso, now_iso),
                )
                _record_ledger_once(db, platform="riverb", target_code=wh, barcode=bc, delta=delta, target_qty=target_qty, dry_run=1, task_id=task_id, item_id=item_id, now_iso=now_iso)
            else:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, delta, target_qty, pre_qty, status, reason, dry_run, write_reason, created_at, updated_at)
                    VALUES (?, ?, 'riverb', ?, ?, ?, ?, ?, ?, ?, ?, 'inflight', '', 0, ?, ?, ?)
                    """,
                    (item_id, task_id, tgt["store_code"], wh, wh, bc, sku_id, delta, target_qty, reread_cur, write_reason, now_iso, now_iso),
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
                    else:
                        db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_iso, x["item_id"]))
            except GatewayError as e:
                prefix = "unknown_receipt: " if _is_unknown_receipt_err(e) else ""
                for x in chunk:
                    db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (f"{prefix}{e.message}", now_iso, x["item_id"]))

    # --- B. 捷通门店：读快照 -> 写前重读 -> 按店合批写 ---
    sc_skus = [sm for sm in cal_skus if sm.get("swiftc_sku")]
    for tgt in sc_targets:
        st = tgt["target_code"]
        if not sc_skus:
            continue
        sku_codes = [sm["swiftc_sku"] for sm in sc_skus]
        try:
            snap_res = gw.swiftc_bulk_read(st, sku_codes)
            snap_map = {str(r.get("sku_id") or ""): int(r.get("qty") or 0) for r in (snap_res.get("items") or [])}
        except GatewayError as e:
            for sm in sc_skus:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, 0, NULL, 'failed', ?, 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, st, st, sm["barcode"], sm["swiftc_sku"], sm["swiftc_spu"], f"read_failed: {e.message}", now_iso, now_iso),
                )
            continue

        candidates = []
        for sm in sc_skus:
            sku_id = sm["swiftc_sku"]
            bc = sm["barcode"]
            base_qty = base_stock_by_bc[bc]
            if sku_id not in snap_map:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, 0, NULL, 'skipped', 'store_no_archive', 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, st, st, bc, sku_id, sm["swiftc_spu"], now_iso, now_iso),
                )
                continue
            snap_cur = snap_map[sku_id]
            if snap_cur == base_qty:
                continue
            candidates.append({"barcode": bc, "sku_id": sku_id, "spu_id": sm["swiftc_spu"] or "", "base_qty": base_qty, "snap_cur": snap_cur})

        if not candidates:
            continue

        try:
            rd = gw.swiftc_bulk_read(st, [c["sku_id"] for c in candidates])
            reread_map = {str(r.get("sku_id") or ""): int(r.get("qty") or 0) for r in (rd.get("items") or [])}
        except GatewayError as e:
            for c in candidates:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, ?, ?, 'failed', ?, 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, st, st, c["barcode"], c["sku_id"], c["spu_id"], c["base_qty"] - c["snap_cur"], c["base_qty"], f"reread_failed_failsafe: {e.message}", now_iso, now_iso),
                )
            continue

        real_batch = []
        for c in candidates:
            sku_id = c["sku_id"]
            bc = c["barcode"]
            if sku_id not in reread_map:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'swiftc', ?, ?, ?, ?, ?, 0, NULL, 'failed', 'reread_missing_failsafe', 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, st, st, bc, sku_id, c["spu_id"], now_iso, now_iso),
                )
                continue
            reread_cur = reread_map[sku_id]
            target_qty = c["base_qty"] + (reread_cur - c["snap_cur"])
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
                    else:
                        db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_iso, x["item_id"]))
            except GatewayError as e:
                prefix = "unknown_receipt: " if _is_unknown_receipt_err(e) else ""
                for x in real_batch:
                    db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (f"{prefix}{e.message}", now_iso, x["item_id"]))

    # --- C. 云象门店：增量语义 delta = base_qty - cur_qty ---
    cx_skus = [sm for sm in cal_skus if sm.get("cloudx_sku")]
    for tgt in cx_targets:
        st = tgt["target_code"]
        if not cx_skus:
            continue
        try:
            rd = gw.cloudx_read_stock(st)
            cur_map = {str(r.get("sku_id") or ""): int(r.get("qty") or 0) for r in (rd.get("items") or [])}
        except GatewayError as e:
            for sm in cx_skus:
                db.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, target_code, barcode, sku_id, delta, target_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, 'cloudx', ?, ?, ?, ?, 0, NULL, 'failed', ?, 0, ?, ?)
                    """,
                    (gen_id("itm"), task_id, st, st, sm["barcode"], sm["cloudx_sku"], f"read_failed: {e.message}", now_iso, now_iso),
                )
            continue

        real_batch = []
        for sm in cx_skus:
            sku_id = sm["cloudx_sku"]
            bc = sm["barcode"]
            if sku_id not in cur_map:
                continue
            cur_qty = cur_map[sku_id]
            delta = base_stock_by_bc[bc] - cur_qty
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
                    else:
                        db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (str((rr or {}).get("error") or "write_failed"), now_iso, x["item_id"]))
            except GatewayError as e:
                prefix = "unknown_receipt: " if _is_unknown_receipt_err(e) else ""
                for x in real_batch:
                    db.execute("UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?", (f"{prefix}{e.message}", now_iso, x["item_id"]))

    task_row = _recompute_task_header(db, task_id, now_iso)
    stats = {
        "task_id": task_id,
        "item_count": task_row.get("item_count", 0),
        "success": task_row.get("success_count", 0),
        "failed": task_row.get("failed_count", 0),
        "skipped": task_row.get("skipped_count", 0),
    }
    msg = f"full_calibration 完成：task={task_id} status={task_row.get('status')} succ={stats['success']} fail={stats['failed']} skip={stats['skipped']}"
    db.update_job_state("full_calibration", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
    return {"job_id": "full_calibration", "status": "ok", "message": msg, "stats": stats}
