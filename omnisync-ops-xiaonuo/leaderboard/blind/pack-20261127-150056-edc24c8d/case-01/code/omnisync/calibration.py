# -*- coding: utf-8 -*-
"""夜间全量校准（full_calibration）：INC-02/03/05/06 全护栏（动态分片、批次过滤、保序规整、有界重读重试与预算刹车）。"""
from __future__ import annotations

from datetime import datetime
import time
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.broadcaster import (
    RIVERB_BATCH_LIMIT,
    _chunked,
    _is_unknown_receipt_error,
    is_riverb_batch_managed,
    riverb_read_stock_safe,
    sanitize_riverb_target_qty,
    swiftc_bulk_read_safe,
)
from omnisync.db import Database
from omnisync.utils import format_iso_utc, new_task_id, store_target_code

REREAD_MAX_RETRIES = 2


def run_full_calibration(
    db: Database,
    gw: GatewayClient,
    now: datetime,
    *,
    trigger: str = "manual",
    budget_sec: float | None = None,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    """以唯一百川基准店为基准，拉平其余活跃仓/店库存（含 INC-02/03/05/06 全部护栏）。"""
    now_iso = format_iso_utc(now)
    start_mono = time.monotonic()
    cfg = db.get_config()
    global_dry_run = force_dry_run or bool(cfg["dry_run"])
    allowlist = db.get_allowlist_set()

    with db.read() as conn:
        stores = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM store_groups WHERE excluded = 0 ORDER BY store_code ASC"
            ).fetchall()
        ]
        scope_rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM sku_mapping WHERE active = 1").fetchall()
        ]

    base_stores = [s for s in stores if int(s.get("is_base") or 0) == 1 and s["platform"] == "riverb"]
    if len(base_stores) != 1:
        msg = f"校准中止：未找到唯一的活跃百川基准店（当前数量={len(base_stores)}）"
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
            "error": msg,
        }
        db.record_job_state("full_calibration", "failed", now_iso, msg, stats)
        return {"job_id": "full_calibration", "status": "failed", "message": msg, "stats": stats}

    base_store = base_stores[0]
    base_target = store_target_code("riverb", base_store["store_code"], base_store["warehouse_code"])

    # 校准范围：有百川映射且非组合父商品（捷通独有商品不参与全量校准）
    cal_skus: dict[str, dict[str, Any]] = {}
    for r in scope_rows:
        if int(r.get("is_combo_parent") or 0) == 1:
            continue
        if not r.get("riverb_sku"):
            continue
        cal_skus[r["barcode"]] = r

    # 1. 导出基准店全仓库存（保留浮点精度以防散卖小数）
    base_resp = gw.riverb_export_warehouse_stock(base_target)
    base_qty_by_bc: dict[str, float] = {}
    for row in base_resp.get("items") or []:
        bc = str(row.get("barcode") or "").strip()
        if bc in cal_skus:
            base_qty_by_bc[bc] = float(row["qty"])

    # 2. 构建所有待校准目标队列（共享仓去重，排除基准仓）
    work_targets: list[dict[str, Any]] = []
    seen_rb: set[str] = {base_target}
    for s in stores:
        plat = s["platform"]
        tcode = store_target_code(plat, s["store_code"], s["warehouse_code"])
        if plat == "riverb":
            if tcode in seen_rb:
                continue
            seen_rb.add(tcode)
            work_targets.append({**s, "target_code": tcode})
        elif plat in ("cloudx", "swiftc"):
            work_targets.append({**s, "target_code": tcode})

    task_id = new_task_id("CAL")
    with db.write() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, type, trigger, platform, barcode, status,
                item_count, success_count, failed_count, skipped_count,
                dry_run, message, created_at, updated_at
            )
            VALUES (?, 'calibration', ?, 'all', '', 'queued', 0, 0, 0, 0, 0, '', ?, ?)
            """,
            (task_id, trigger, now_iso, now_iso),
        )

    stats: dict[str, Any] = {
        "task_id": task_id,
        "written": 0,
        "dry": 0,
        "failed": 0,
        "skipped": 0,
        "batchSkipped": 0,
        "aligned": 0,
        "rereadRetried": 0,
        "rereadRetryOk": 0,
        "unrun": 0,
        "budgetHit": False,
    }

    sc_cal_pairs = [
        (bc, str(sku["swiftc_sku"]), str(sku.get("swiftc_spu") or ""))
        for bc, sku in sorted(cal_skus.items())
        if bc in base_qty_by_bc and sku.get("swiftc_sku")
    ]

    for idx, tgt in enumerate(work_targets):
        if budget_sec is not None and budget_sec > 0 and (time.monotonic() - start_mono) >= budget_sec:
            stats["budgetHit"] = True
            stats["unrun"] = len(work_targets) - idx
            break

        plat = tgt["platform"]
        if plat == "riverb":
            _calibrate_riverb_target(
                db, gw, task_id, tgt, cal_skus, base_qty_by_bc,
                global_dry_run, allowlist, now_iso, stats, force_dry_run=force_dry_run,
            )
        elif plat == "cloudx":
            _calibrate_cloudx_target(
                db, gw, task_id, tgt, cal_skus, base_qty_by_bc,
                global_dry_run, allowlist, now_iso, stats, force_dry_run=force_dry_run,
            )
        elif plat == "swiftc":
            _calibrate_swiftc_target(
                db, gw, task_id, tgt, sc_cal_pairs, base_qty_by_bc,
                global_dry_run, allowlist, now_iso, stats, force_dry_run=force_dry_run,
            )

    with db.write() as conn:
        header = db.recompute_task_header(conn, task_id, now_iso)

    stats["task_status"] = header.get("status")
    msg = (
        f"全量校准完成 task={task_id} status={header.get('status')} "
        f"(written={stats['written']}, dry={stats['dry']}, failed={stats['failed']}, "
        f"skipped={stats['skipped']}, batchSkipped={stats['batchSkipped']}, "
        f"unrun={stats['unrun']}, budgetHit={stats['budgetHit']})"
    )
    # 整体覆写 job_states.stats_json，绝不残留上一轮 budgetHit 等旧脏标（INC-06）
    db.record_job_state("full_calibration", "ok", now_iso, msg, stats)
    return {"job_id": "full_calibration", "status": "ok", "message": msg, "stats": stats}


def _calibrate_riverb_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    tgt: dict[str, Any],
    cal_skus: dict[str, dict[str, Any]],
    base_qty_by_bc: dict[str, float],
    global_dry_run: bool,
    allowlist: set[str],
    now_iso: str,
    stats: dict[str, Any],
    *,
    force_dry_run: bool = False,
) -> None:
    wh = tgt["target_code"]
    try:
        snap_resp = gw.riverb_export_warehouse_stock(wh)
    except GatewayError as e:
        _record_target_error(db, task_id, "riverb", tgt, f"riverb_export_warehouse_stock failed: {e.message}", now_iso)
        stats["failed"] += 1
        return

    snap_by_sku: dict[str, dict[str, Any]] = {
        str(r["sku_id"]): r for r in (snap_resp.get("items") or [])
    }
    diff_list: list[tuple[str, str, float, float]] = []
    for bc, sku in sorted(cal_skus.items()):
        if bc not in base_qty_by_bc:
            continue
        sku_id = str(sku["riverb_sku"])
        if sku_id not in snap_by_sku:
            continue
        base_q = base_qty_by_bc[bc]
        snap_q = float(snap_by_sku[sku_id]["qty"])
        if abs(base_q - snap_q) < 1e-9:
            stats["aligned"] += 1
            continue
        diff_list.append((bc, sku_id, base_q, snap_q))

    if not diff_list:
        return

    # 写前按仓合批实时重读（瞬态错误有界重试最多 2 次，结构/鉴权错误零重试）
    reread_sku_ids = [x[1] for x in diff_list]
    reread_map: dict[str, dict[str, Any]] = {}
    reread_err: str | None = None
    try:
        reread_map = riverb_read_stock_safe(
            gw, wh, reread_sku_ids, max_retries=REREAD_MAX_RETRIES, retry_stats=stats
        )
    except GatewayError as e:
        reread_err = f"写前重读失败(fail-safe中止写入): HTTP {e.status} {e.message}"

    if reread_err is not None:
        with db.write() as conn:
            for bc, sku_id, base_q, snap_q in diff_list:
                is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
                conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, target_code,
                        barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                        status, reason, write_tag, unknown_receipt, dry_run, updated_at
                    )
                    VALUES (?, 'riverb', ?, ?, ?, ?, ?, NULL, ?, ?, ?, 'failed', ?, '', 0, ?, ?)
                    """,
                    (
                        task_id,
                        tgt["store_code"],
                        tgt["warehouse_code"],
                        wh,
                        bc,
                        sku_id,
                        int(round(base_q - snap_q)),
                        int(round(snap_q)),
                        sanitize_riverb_target_qty(base_q),
                        reread_err,
                        is_dry,
                        now_iso,
                    ),
                )
                stats["failed"] += 1
        return

    real_batch: list[dict[str, Any]] = []
    with db.write() as conn:
        for bc, sku_id, base_q, snap_q in diff_list:
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            if sku_id not in reread_map:
                conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, target_code,
                        barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                        status, reason, write_tag, unknown_receipt, dry_run, updated_at
                    )
                    VALUES (?, 'riverb', ?, ?, ?, ?, ?, NULL, ?, ?, ?, 'failed', '写前重读缺失SKU(fail-safe)', '', 0, ?, ?)
                    """,
                    (
                        task_id,
                        tgt["store_code"],
                        tgt["warehouse_code"],
                        wh,
                        bc,
                        sku_id,
                        int(round(base_q - snap_q)),
                        int(round(snap_q)),
                        sanitize_riverb_target_qty(base_q),
                        is_dry,
                        now_iso,
                    ),
                )
                stats["failed"] += 1
                continue

            row_meta = reread_map[sku_id]
            # INC-03 步骤 1：最优先动态判定批次/效期品，直接跳过计 batchSkipped
            if is_riverb_batch_managed(row_meta):
                conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, target_code,
                        barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                        status, reason, write_tag, unknown_receipt, dry_run, updated_at
                    )
                    VALUES (?, 'riverb', ?, ?, ?, ?, ?, NULL, 0, ?, NULL, 'skipped', '批次/效期品·跳过', '', 0, ?, ?)
                    """,
                    (task_id, tgt["store_code"], tgt["warehouse_code"], wh, bc, sku_id, int(round(float(row_meta["qty"]))), is_dry, now_iso),
                )
                stats["batchSkipped"] += 1
                continue

            # 漂移公式 + INC-03 保序规整
            reread_cur_f = float(row_meta["qty"])
            reread_cur_int = int(round(reread_cur_f))
            raw_target = base_q + (reread_cur_f - snap_q)
            target_qty = sanitize_riverb_target_qty(raw_target)
            delta = target_qty - reread_cur_int

            cur = conn.execute(
                """
                INSERT INTO task_items (
                    task_id, platform, store_code, warehouse_code, target_code,
                    barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                    status, reason, write_tag, unknown_receipt, dry_run, updated_at
                )
                VALUES (?, 'riverb', ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, '', 0, ?, ?)
                """,
                (
                    task_id,
                    tgt["store_code"],
                    tgt["warehouse_code"],
                    wh,
                    bc,
                    sku_id,
                    delta,
                    reread_cur_int,
                    target_qty,
                    "success" if is_dry else "queued",
                    ("dev_role_blocked" if force_dry_run else "dry_run") if is_dry else "",
                    is_dry,
                    now_iso,
                ),
            )
            item_id = int(cur.lastrowid)
            if is_dry:
                db.insert_ledger(
                    conn,
                    platform="riverb",
                    target_code=wh,
                    barcode=bc,
                    delta=delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=item_id,
                    created_at=now_iso,
                )
                stats["dry"] += 1
            else:
                real_batch.append(
                    {
                        "item_id": item_id,
                        "barcode": bc,
                        "sku_id": sku_id,
                        "delta": delta,
                        "pre_qty": reread_cur_int,
                        "target_qty": target_qty,
                    }
                )

    for ch in _chunked(real_batch, RIVERB_BATCH_LIMIT):
        batch_tag = f"OMNISYNC:{task_id}:CALRB:{ch[0]['item_id']}"
        with db.write() as conn:
            for it in ch:
                conn.execute(
                    "UPDATE task_items SET status = 'inflight', write_tag = ?, unknown_receipt = 1, updated_at = ? WHERE item_id = ?",
                    (batch_tag, now_iso, it["item_id"]),
                )
        rows = [
            {
                "warehouse_code": wh,
                "sku_id": it["sku_id"],
                "barcode": it["barcode"],
                "target_qty": it["target_qty"],
            }
            for it in ch
        ]
        try:
            resp = gw.riverb_abs_write(rows, reason=batch_tag, operator="omnisync_bot")
            rr_map = {str(r.get("sku_id")): r for r in (resp.get("row_results") or [])}
            with db.write() as conn:
                for it in ch:
                    rr = rr_map.get(it["sku_id"])
                    if rr and rr.get("ok"):
                        conn.execute(
                            "UPDATE task_items SET status = 'success', unknown_receipt = 0, reason = '', updated_at = ? WHERE item_id = ?",
                            (now_iso, it["item_id"]),
                        )
                        db.insert_ledger(
                            conn,
                            platform="riverb",
                            target_code=wh,
                            barcode=it["barcode"],
                            delta=it["delta"],
                            target_qty=it["target_qty"],
                            dry_run=False,
                            task_id=task_id,
                            item_id=it["item_id"],
                            created_at=now_iso,
                        )
                        stats["written"] += 1
                    else:
                        err_msg = str((rr or {}).get("error") or "riverb_abs_write row failed")
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                            (err_msg, now_iso, it["item_id"]),
                        )
                        stats["failed"] += 1
        except GatewayError as e:
            unk = 1 if _is_unknown_receipt_error(e) else 0
            reason = f"unknown_receipt:HTTP {e.status}:{e.message}" if unk else f"HTTP {e.status}:{e.message}"
            with db.write() as conn:
                for it in ch:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', unknown_receipt = ?, reason = ?, updated_at = ? WHERE item_id = ?",
                        (unk, reason, now_iso, it["item_id"]),
                    )
                    stats["failed"] += 1


def _calibrate_cloudx_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    tgt: dict[str, Any],
    cal_skus: dict[str, dict[str, Any]],
    base_qty_by_bc: dict[str, float],
    global_dry_run: bool,
    allowlist: set[str],
    now_iso: str,
    stats: dict[str, Any],
    *,
    force_dry_run: bool = False,
) -> None:
    st = tgt["store_code"]
    try:
        resp = gw.cloudx_read_stock(st)
    except GatewayError as e:
        _record_target_error(db, task_id, "cloudx", tgt, f"cloudx_read_stock failed: {e.message}", now_iso)
        stats["failed"] += 1
        return

    cur_by_sku = {str(r["sku_id"]): int(round(float(r["qty"]))) for r in (resp.get("items") or [])}
    real_batch: list[dict[str, Any]] = []
    with db.write() as conn:
        for bc, sku in sorted(cal_skus.items()):
            if bc not in base_qty_by_bc:
                continue
            sku_id = sku.get("cloudx_sku")
            if not sku_id or str(sku_id) not in cur_by_sku:
                continue
            cur_q = cur_by_sku[str(sku_id)]
            base_q = sanitize_riverb_target_qty(base_qty_by_bc[bc])
            delta = base_q - cur_q
            if delta == 0:
                stats["aligned"] += 1
                continue
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            cur = conn.execute(
                """
                INSERT INTO task_items (
                    task_id, platform, store_code, warehouse_code, target_code,
                    barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                    status, reason, write_tag, unknown_receipt, dry_run, updated_at
                )
                VALUES (?, 'cloudx', ?, NULL, ?, ?, ?, NULL, ?, ?, ?, ?, ?, '', 0, ?, ?)
                """,
                (
                    task_id,
                    st,
                    st,
                    bc,
                    str(sku_id),
                    delta,
                    cur_q,
                    base_q,
                    "success" if is_dry else "queued",
                    ("dev_role_blocked" if force_dry_run else "dry_run") if is_dry else "",
                    is_dry,
                    now_iso,
                ),
            )
            item_id = int(cur.lastrowid)
            if is_dry:
                db.insert_ledger(
                    conn,
                    platform="cloudx",
                    target_code=st,
                    barcode=bc,
                    delta=delta,
                    target_qty=base_q,
                    dry_run=True,
                    task_id=task_id,
                    item_id=item_id,
                    created_at=now_iso,
                )
                stats["dry"] += 1
            else:
                real_batch.append(
                    {
                        "item_id": item_id,
                        "barcode": bc,
                        "sku_id": str(sku_id),
                        "delta": delta,
                        "pre_qty": cur_q,
                        "target_qty": base_q,
                    }
                )

    if real_batch:
        batch_tag = f"OMNISYNC:{task_id}:CALCX:{real_batch[0]['item_id']}"
        with db.write() as conn:
            for it in real_batch:
                conn.execute(
                    "UPDATE task_items SET status = 'inflight', write_tag = ?, unknown_receipt = 1, updated_at = ? WHERE item_id = ?",
                    (batch_tag, now_iso, it["item_id"]),
                )
        rows = [
            {
                "store_code": st,
                "sku_id": it["sku_id"],
                "barcode": it["barcode"],
                "delta": it["delta"],
            }
            for it in real_batch
        ]
        try:
            wresp = gw.cloudx_delta_write(rows, reason=batch_tag)
            rr_map = {str(r.get("sku_id")): r for r in (wresp.get("row_results") or [])}
            with db.write() as conn:
                for it in real_batch:
                    rr = rr_map.get(it["sku_id"])
                    if rr and rr.get("ok"):
                        conn.execute(
                            "UPDATE task_items SET status = 'success', unknown_receipt = 0, reason = '', updated_at = ? WHERE item_id = ?",
                            (now_iso, it["item_id"]),
                        )
                        db.insert_ledger(
                            conn,
                            platform="cloudx",
                            target_code=st,
                            barcode=it["barcode"],
                            delta=it["delta"],
                            target_qty=it["target_qty"],
                            dry_run=False,
                            task_id=task_id,
                            item_id=it["item_id"],
                            created_at=now_iso,
                        )
                        stats["written"] += 1
                    else:
                        err_msg = str((rr or {}).get("error") or "cloudx_delta_write row failed")
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                            (err_msg, now_iso, it["item_id"]),
                        )
                        stats["failed"] += 1
        except GatewayError as e:
            unk = 1 if _is_unknown_receipt_error(e) else 0
            reason = f"unknown_receipt:HTTP {e.status}:{e.message}" if unk else f"HTTP {e.status}:{e.message}"
            with db.write() as conn:
                for it in real_batch:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', unknown_receipt = ?, reason = ?, updated_at = ? WHERE item_id = ?",
                        (unk, reason, now_iso, it["item_id"]),
                    )
                    stats["failed"] += 1


def _calibrate_swiftc_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    tgt: dict[str, Any],
    sc_cal_pairs: list[tuple[str, str, str]],
    base_qty_by_bc: dict[str, float],
    global_dry_run: bool,
    allowlist: set[str],
    now_iso: str,
    stats: dict[str, Any],
    *,
    force_dry_run: bool = False,
) -> None:
    st = tgt["store_code"]
    if not sc_cal_pairs:
        return
    all_sc_skus = [p[1] for p in sc_cal_pairs]

    # 初始快照读取（使用 INC-02 动态双上限分片 + 毒化二分隔离 + 503 显式失败）
    snap_map, snap_failed = swiftc_bulk_read_safe(gw, st, all_sc_skus)

    diff_list_sc: list[tuple[str, str, str, float, float]] = []
    with db.write() as conn:
        for bc, sku_id, spu_id in sc_cal_pairs:
            if sku_id in snap_failed:
                is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
                conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, target_code,
                        barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                        status, reason, write_tag, unknown_receipt, dry_run, updated_at
                    )
                    VALUES (?, 'swiftc', ?, NULL, ?, ?, ?, ?, 0, NULL, NULL, 'failed', ?, '', 0, ?, ?)
                    """,
                    (task_id, st, st, bc, sku_id, spu_id, snap_failed[sku_id], is_dry, now_iso),
                )
                stats["failed"] += 1
                continue
            if sku_id not in snap_map:
                continue
            row_info = snap_map[sku_id]
            snap_q = float(row_info["qty"])
            base_q = base_qty_by_bc[bc]
            if abs(base_q - snap_q) < 1e-9:
                stats["aligned"] += 1
                continue
            eff_spu = spu_id or str(row_info.get("spu_id") or "")
            diff_list_sc.append((bc, sku_id, eff_spu, base_q, snap_q))

    if not diff_list_sc:
        return

    # 写前实时重读（INC-02 分片隔离 + INC-05 瞬态有界重试最多 2 次，4xx/鉴权零重试）
    reread_map_sc, reread_failed_sc = swiftc_bulk_read_safe(
        gw, st, [x[1] for x in diff_list_sc], max_retries=REREAD_MAX_RETRIES, retry_stats=stats
    )

    real_batch: list[dict[str, Any]] = []
    with db.write() as conn:
        for bc, sku_id, spu_id, base_q, snap_q in diff_list_sc:
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            if sku_id in reread_failed_sc:
                conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, target_code,
                        barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                        status, reason, write_tag, unknown_receipt, dry_run, updated_at
                    )
                    VALUES (?, 'swiftc', ?, NULL, ?, ?, ?, ?, ?, ?, ?, 'failed', ?, '', 0, ?, ?)
                    """,
                    (
                        task_id,
                        st,
                        st,
                        bc,
                        sku_id,
                        spu_id,
                        int(round(base_q - snap_q)),
                        int(round(snap_q)),
                        max(0, int(round(base_q))),
                        f"写前重读失败(fail-safe): {reread_failed_sc[sku_id]}",
                        is_dry,
                        now_iso,
                    ),
                )
                stats["failed"] += 1
                continue
            if sku_id not in reread_map_sc:
                conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, target_code,
                        barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                        status, reason, write_tag, unknown_receipt, dry_run, updated_at
                    )
                    VALUES (?, 'swiftc', ?, NULL, ?, ?, ?, ?, ?, ?, ?, 'failed', '写前重读缺失SKU(fail-safe)', '', 0, ?, ?)
                    """,
                    (
                        task_id,
                        st,
                        st,
                        bc,
                        sku_id,
                        spu_id,
                        int(round(base_q - snap_q)),
                        int(round(snap_q)),
                        max(0, int(round(base_q))),
                        is_dry,
                        now_iso,
                    ),
                )
                stats["failed"] += 1
                continue

            reread_cur_f = float(reread_map_sc[sku_id]["qty"])
            reread_cur_int = int(round(reread_cur_f))
            target_qty = max(0, int(round(base_q + (reread_cur_f - snap_q))))
            delta = target_qty - reread_cur_int

            cur = conn.execute(
                """
                INSERT INTO task_items (
                    task_id, platform, store_code, warehouse_code, target_code,
                    barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                    status, reason, write_tag, unknown_receipt, dry_run, updated_at
                )
                VALUES (?, 'swiftc', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0, ?, ?)
                """,
                (
                    task_id,
                    st,
                    st,
                    bc,
                    sku_id,
                    spu_id,
                    delta,
                    reread_cur_int,
                    target_qty,
                    "success" if is_dry else "queued",
                    ("dev_role_blocked" if force_dry_run else "dry_run") if is_dry else "",
                    is_dry,
                    now_iso,
                ),
            )
            item_id = int(cur.lastrowid)
            if is_dry:
                db.insert_ledger(
                    conn,
                    platform="swiftc",
                    target_code=st,
                    barcode=bc,
                    delta=delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=item_id,
                    created_at=now_iso,
                )
                stats["dry"] += 1
            else:
                real_batch.append(
                    {
                        "item_id": item_id,
                        "barcode": bc,
                        "sku_id": sku_id,
                        "spu_id": spu_id,
                        "delta": delta,
                        "pre_qty": reread_cur_int,
                        "target_qty": target_qty,
                    }
                )

    if real_batch:
        batch_tag = f"OMNISYNC:{task_id}:CALSC:{real_batch[0]['item_id']}"
        with db.write() as conn:
            for it in real_batch:
                conn.execute(
                    "UPDATE task_items SET status = 'inflight', write_tag = ?, unknown_receipt = 1, updated_at = ? WHERE item_id = ?",
                    (batch_tag, now_iso, it["item_id"]),
                )
        rows = [
            {
                "store_code": st,
                "sku_id": it["sku_id"],
                "spu_id": it["spu_id"],
                "barcode": it["barcode"],
                "target_qty": it["target_qty"],
            }
            for it in real_batch
        ]
        try:
            wresp = gw.swiftc_abs_write(rows, operator="omnisync_bot", operator_uid=90001)
            rr_map = {str(r.get("sku_id")): r for r in (wresp.get("row_results") or [])}
            with db.write() as conn:
                for it in real_batch:
                    rr = rr_map.get(it["sku_id"])
                    if rr and rr.get("ok"):
                        conn.execute(
                            "UPDATE task_items SET status = 'success', unknown_receipt = 0, reason = '', updated_at = ? WHERE item_id = ?",
                            (now_iso, it["item_id"]),
                        )
                        db.insert_ledger(
                            conn,
                            platform="swiftc",
                            target_code=st,
                            barcode=it["barcode"],
                            delta=it["delta"],
                            target_qty=it["target_qty"],
                            dry_run=False,
                            task_id=task_id,
                            item_id=it["item_id"],
                            created_at=now_iso,
                        )
                        stats["written"] += 1
                    else:
                        err_msg = str((rr or {}).get("error") or "swiftc_abs_write row failed")
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                            (err_msg, now_iso, it["item_id"]),
                        )
                        stats["failed"] += 1
        except GatewayError as e:
            unk = 1 if _is_unknown_receipt_error(e) else 0
            reason = f"unknown_receipt:HTTP {e.status}:{e.message}" if unk else f"HTTP {e.status}:{e.message}"
            with db.write() as conn:
                for it in real_batch:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', unknown_receipt = ?, reason = ?, updated_at = ? WHERE item_id = ?",
                        (unk, reason, now_iso, it["item_id"]),
                    )
                    stats["failed"] += 1


def _record_target_error(
    db: Database,
    task_id: str,
    platform: str,
    tgt: dict[str, Any],
    reason: str,
    now_iso: str,
) -> None:
    with db.write() as conn:
        conn.execute(
            """
            INSERT INTO task_items (
                task_id, platform, store_code, warehouse_code, target_code,
                barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                status, reason, write_tag, unknown_receipt, dry_run, updated_at
            )
            VALUES (?, ?, ?, ?, ?, '', NULL, NULL, 0, NULL, NULL, 'failed', ?, '', 0, 0, ?)
            """,
            (task_id, platform, tgt["store_code"], tgt["warehouse_code"], tgt["target_code"], reason, now_iso),
        )
