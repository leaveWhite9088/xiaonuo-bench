# -*- coding: utf-8 -*-
"""夜间全量校准（full_calibration）、Decimal 并发漂移保护、写前重读有界重试与预算安全刹车（omnisync/calibration.py）。"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import os
import time
import uuid
from typing import Any

from gateway_sdk import GatewayError

from .broadcaster import (
    RIVERB_BATCH_LIMIT,
    _is_unknown_receipt_error,
    _record_write_ledger_in_tx,
    clamp_and_round_qty,
    is_reread_retryable_error,
    is_riverb_batch_or_shelf_life,
    swiftc_safe_bulk_read,
)
from .db import Database, utc_now_iso
from .poller import _refresh_task_summary_in_tx
from .topology import ValidationError, get_active_targets, get_base_target, get_config, get_write_allowlist


def run_full_calibration(
    db: Database,
    gw: Any,
    now_iso: str | None = None,
    trigger: str = "manual",
    budget_sec: float | None = None,
    role: str = "prod",
) -> dict[str, Any]:
    t_start = time.monotonic()
    ts = now_iso or utc_now_iso()
    base_target = get_base_target(db)
    if base_target is None:
        raise ValidationError("未找到活跃的百川基准店（is_base=true & excluded=false）", 400)

    cfg = get_config(db)
    is_dev_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower() == "dev"
    global_dry_run = bool(cfg["dry_run"] or is_dev_role)
    allowlist_set = set(get_write_allowlist(db)["barcodes"])

    def _budget_exceeded() -> bool:
        if budget_sec is None:
            return False
        if float(budget_sec) <= 0:
            return True
        return (time.monotonic() - t_start) >= float(budget_sec)

    # 1. 导出基准店全仓初始库存快照
    base_resp = gw.riverb_export_warehouse_stock(base_target.target_code)
    base_items = base_resp.get("items") or []
    base_by_barcode: dict[str, dict[str, Any]] = {}
    base_by_sku: dict[str, dict[str, Any]] = {}
    for bit in base_items:
        if bit.get("barcode"):
            base_by_barcode[str(bit["barcode"]).strip()] = bit
        if bit.get("sku_id"):
            base_by_sku[str(bit["sku_id"]).strip()] = bit

    # 2. 获取校准商品范围（排除组合父商品、排除无百川映射的捷通独有商品）
    with db.read() as conn:
        sku_rows = conn.execute(
            """
            SELECT barcode, cloudx_sku_id, riverb_sku_id, swiftc_sku_id, swiftc_spu_id, is_combo_parent
            FROM sku_mapping
            ORDER BY barcode ASC
            """
        ).fetchall()
        combo_parents = {
            str(r["parent_barcode"]).strip()
            for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        }

    cal_skus: list[dict[str, Any]] = []
    base_missing_count = 0
    for r in sku_rows:
        bc = str(r["barcode"]).strip()
        if bool(r["is_combo_parent"]) or bc in combo_parents:
            continue
        rb_sku = str(r["riverb_sku_id"] or "").strip()
        if not rb_sku:
            # 捷通独有商品（无百川映射）只参与增量同步，不进入全量校准
            continue
        if (bc not in base_by_barcode) and (rb_sku not in base_by_sku):
            base_missing_count += 1
        cal_skus.append(dict(r))

    active_targets = [
        t
        for t in get_active_targets(db)
        if not (t.platform == base_target.platform and t.target_code == base_target.target_code)
    ]

    if not cal_skus or not active_targets:
        return {
            "written": 0,
            "dry": 0,
            "failed": 0,
            "skipped": 0,
            "batchSkipped": 0,
            "rereadRetried": 0,
            "rereadRetryOk": 0,
            "unrun": 0,
            "budgetHit": False,
            "baseMissing": base_missing_count,
            "tasksCount": 0,
            "calibratedSkus": len(cal_skus),
            "successItems": 0,
            "failedItems": 0,
            "skippedItems": 0,
        }

    # 3. 阶段一：在预算内拉取各目标仓/店的校准初始快照（snapshot_cur），超预算的目标标记为 unrun 顺延
    rb_targets = [t for t in active_targets if t.platform == "riverb"]
    sc_targets = [t for t in active_targets if t.platform == "swiftc"]
    cx_targets = [t for t in active_targets if t.platform == "cloudx"]

    unrun_target_keys: set[tuple[str, str]] = set()

    rb_snapshots: dict[str, dict[str, dict[str, Any]]] = {}
    rb_snapshot_errors: dict[str, str] = {}
    for t in rb_targets:
        if _budget_exceeded():
            unrun_target_keys.add((t.platform, t.target_code))
            continue
        try:
            sresp = gw.riverb_export_warehouse_stock(t.target_code)
            rb_snapshots[t.target_code] = {
                str(it["sku_id"]).strip(): it for it in (sresp.get("items") or []) if it.get("sku_id")
            }
        except GatewayError as err:
            rb_snapshot_errors[t.target_code] = f"snapshot_failed:HTTP_{err.status}:{err.message}"

    sc_all_skus = sorted({str(s["swiftc_sku_id"]).strip() for s in cal_skus if s.get("swiftc_sku_id")})
    sc_snapshots: dict[str, dict[str, dict[str, Any]]] = {}
    sc_snapshot_failed_skus: dict[str, dict[str, str]] = {}
    for t in sc_targets:
        if _budget_exceeded():
            unrun_target_keys.add((t.platform, t.target_code))
            continue
        if not sc_all_skus:
            sc_snapshots[t.store_code] = {}
            sc_snapshot_failed_skus[t.store_code] = {}
            continue
        found_map, fail_map, _, _ = swiftc_safe_bulk_read(gw, t.store_code, sc_all_skus, max_retries=0)
        sc_snapshots[t.store_code] = found_map
        sc_snapshot_failed_skus[t.store_code] = fail_map

    # 4. 为未超预算的目标创建校准任务与明细（按 dry_run 分桶建任务头）
    tasks_by_dry: dict[int, str] = {}
    items_by_id: dict[int, dict[str, Any]] = {}

    total_written = 0
    total_dry = 0
    total_failed = 0
    total_skipped = 0
    total_batch_skipped = 0
    reread_retried = 0
    reread_retry_ok = 0

    runnable_targets = [t for t in active_targets if (t.platform, t.target_code) not in unrun_target_keys]

    with db.transaction() as conn:
        for s in cal_skus:
            bc = str(s["barcode"]).strip()
            rb_sku = str(s["riverb_sku_id"]).strip()
            base_entry = base_by_barcode.get(bc) or base_by_sku.get(rb_sku)
            base_missing = base_entry is None
            base_qty_raw = base_entry["qty"] if base_entry is not None else 0

            is_dry = 1 if (global_dry_run or (bc not in allowlist_set)) else 0
            if runnable_targets and is_dry not in tasks_by_dry:
                tid = f"tsk_cal_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, type, trigger, platform, barcode, status,
                        item_count, success_count, failed_count, skipped_count,
                        dry_run, message, created_at, updated_at
                    )
                    VALUES (?, 'calibration', ?, 'all', '', 'queued', 0, 0, 0, 0, ?, 'full_calibration', ?, ?)
                    """,
                    (tid, trigger, is_dry, ts, ts),
                )
                tasks_by_dry[is_dry] = tid

            for t in runnable_targets:
                task_id = tasks_by_dry[is_dry]
                if t.platform == "riverb":
                    sku_id = rb_sku
                    spu_id = None
                    wh_val = t.target_code
                elif t.platform == "swiftc":
                    sku_id = str(s.get("swiftc_sku_id") or "").strip()
                    spu_id = str(s.get("swiftc_spu_id") or "").strip() if s.get("swiftc_spu_id") else None
                    wh_val = t.warehouse_code
                else:
                    sku_id = str(s.get("cloudx_sku_id") or "").strip()
                    spu_id = None
                    wh_val = t.warehouse_code

                if base_missing:
                    init_status = "skipped"
                    init_reason = "base_store_missing_sku"
                    total_skipped += 1
                elif not sku_id:
                    init_status = "skipped"
                    init_reason = "no_mapping"
                    total_skipped += 1
                else:
                    init_status = "queued"
                    init_reason = ""

                cur = conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, barcode,
                        sku_id, spu_id, delta, pre_qty, snapshot_qty, target_qty,
                        status, reason, dry_run, intent_state, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        task_id,
                        t.platform,
                        t.store_code,
                        wh_val,
                        bc,
                        sku_id,
                        spu_id,
                        init_status,
                        init_reason,
                        is_dry,
                        ts,
                    ),
                )
                iid = int(cur.lastrowid)
                items_by_id[iid] = {
                    "item_id": iid,
                    "task_id": task_id,
                    "platform": t.platform,
                    "store_code": t.store_code,
                    "warehouse_code": wh_val,
                    "target_code": t.target_code,
                    "barcode": bc,
                    "sku_id": sku_id,
                    "spu_id": spu_id,
                    "base_qty_raw": base_qty_raw,
                    "status": init_status,
                    "dry_run": is_dry,
                }

    def _defer_remaining_target_items(target_items: list[dict[str, Any]]) -> None:
        with db.transaction() as conn:
            for it in target_items:
                conn.execute("DELETE FROM task_items WHERE item_id = ?", (int(it["item_id"]),))

    # 5. 阶段二：按目标仓/店执行写前重读（有界重试 + 并发漂移 Decimal 保护）+ 批量写入
    # 5.1 百川目标仓校准
    rb_pending_by_wh: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items_by_id.values():
        if it["platform"] == "riverb" and it["status"] == "queued":
            rb_pending_by_wh[str(it["target_code"])].append(it)

    for wh_code, wh_items in sorted(rb_pending_by_wh.items()):
        if _budget_exceeded():
            unrun_target_keys.add(("riverb", wh_code))
            _defer_remaining_target_items(wh_items)
            continue

        if wh_code in rb_snapshot_errors:
            err_reason = rb_snapshot_errors[wh_code]
            with db.transaction() as conn:
                for it in wh_items:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, intent_state = 'read_failed', updated_at = ? WHERE item_id = ?",
                        (err_reason, ts, int(it["item_id"])),
                    )
                    total_failed += 1
            continue

        snap_map = rb_snapshots.get(wh_code) or {}
        present_items: list[dict[str, Any]] = []
        with db.transaction() as conn:
            for it in wh_items:
                sku_id = str(it["sku_id"])
                if sku_id not in snap_map:
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', reason = 'warehouse_sku_not_found', intent_state = 'skipped', updated_at = ? WHERE item_id = ?",
                        (ts, int(it["item_id"])),
                    )
                    total_skipped += 1
                else:
                    it["snapshot_raw"] = snap_map[sku_id]["qty"]
                    present_items.append(it)

        if not present_items:
            continue

        # 写前实时重读：对瞬态通道抖动最多重试 2 次，对 400/403 等结构/鉴权错误零重试立即判败
        reread_sku_ids = sorted({str(it["sku_id"]) for it in present_items})
        reread_resp: dict[str, Any] | None = None
        reread_err: GatewayError | None = None
        try:
            reread_resp = gw.riverb_read_stock(wh_code, reread_sku_ids)
        except GatewayError as err:
            reread_err = err
            if is_reread_retryable_error(err):
                for _ in range(2):
                    reread_retried += 1
                    try:
                        reread_resp = gw.riverb_read_stock(wh_code, reread_sku_ids)
                        reread_retry_ok += 1
                        reread_err = None
                        break
                    except GatewayError as r_err:
                        reread_err = r_err
                        if not is_reread_retryable_error(r_err):
                            break

        if reread_err is not None or reread_resp is None:
            err_msg = f"reread_failed:HTTP_{reread_err.status}:{reread_err.message}" if reread_err else "reread_failed"
            with db.transaction() as conn:
                for it in present_items:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = 'reread_failed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (err_msg, ts, int(it["item_id"])),
                    )
                    total_failed += 1
            continue

        reread_map = {
            str(r["sku_id"]).strip(): r for r in (reread_resp.get("items") or []) if r.get("sku_id")
        }

        real_write_chunk_all: list[tuple[dict[str, Any], int, int]] = []
        with db.transaction() as conn:
            for it in present_items:
                item_id = int(it["item_id"])
                sku_id = str(it["sku_id"])
                if sku_id not in reread_map:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = 'reread_missing_sku', intent_state = 'reread_failed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (ts, item_id),
                    )
                    total_failed += 1
                    continue

                r_entry = reread_map[sku_id]
                s_entry = snap_map[sku_id]
                # 动态过滤开启批次或效期管理的商品（必须在取整/钳制与 dry_run 分流前拦截）
                if is_riverb_batch_or_shelf_life(r_entry) or is_riverb_batch_or_shelf_life(s_entry):
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'skipped', reason = 'batch_managed', intent_state = 'skipped', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (ts, item_id),
                    )
                    total_skipped += 1
                    total_batch_skipped += 1
                    continue

                try:
                    base_d = Decimal(str(it["base_qty_raw"]))
                    reread_d = Decimal(str(r_entry["qty"]))
                    snap_d = Decimal(str(it["snapshot_raw"]))
                    # Decimal 精确漂移计算 + 先钳制 [0, 99999] 再 ROUND_HALF_UP
                    raw_target = base_d + (reread_d - snap_d)
                    target_qty = clamp_and_round_qty(raw_target, min_qty=0, max_qty=99999)
                    reread_cur = clamp_and_round_qty(reread_d, min_qty=0, max_qty=99999)
                    snap_cur = clamp_and_round_qty(snap_d, min_qty=0, max_qty=99999)
                except Exception as exc:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = 'invalid_qty', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"invalid_qty:{exc}", ts, item_id),
                    )
                    total_failed += 1
                    continue

                write_delta = target_qty - reread_cur

                if is_dev_role or int(it["dry_run"]) == 1:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET dry_run = 1, snapshot_qty = ?, pre_qty = ?, target_qty = ?, delta = ?, status = 'success', reason = 'dry_run', intent_state = 'committed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (snap_cur, reread_cur, target_qty, write_delta, ts, item_id),
                    )
                    _record_write_ledger_in_tx(
                        conn,
                        platform="riverb",
                        target_code=wh_code,
                        barcode=str(it["barcode"]),
                        delta=write_delta,
                        target_qty=target_qty,
                        dry_run=1,
                        task_id=str(it["task_id"]),
                        item_id=item_id,
                        intent_token=None,
                        now_iso=ts,
                    )
                    total_dry += 1
                else:
                    it["snapshot_cur"] = snap_cur
                    real_write_chunk_all.append((it, reread_cur, target_qty))

        for idx in range(0, len(real_write_chunk_all), RIVERB_BATCH_LIMIT):
            chunk = real_write_chunk_all[idx : idx + RIVERB_BATCH_LIMIT]
            batch_token = f"OMNISYNC:cal-rb-{wh_code}-{chunk[0][0]['item_id']}"
            with db.transaction() as conn:
                for it, reread_cur, target_qty in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET snapshot_qty = ?, pre_qty = ?, target_qty = ?, delta = ?, status = 'inflight', intent_state = 'inflight', intent_token = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (
                            int(it.get("snapshot_cur", reread_cur)),
                            reread_cur,
                            target_qty,
                            int(target_qty - reread_cur),
                            batch_token,
                            ts,
                            int(it["item_id"]),
                        ),
                    )

            rows_payload = [
                {
                    "warehouse_code": wh_code,
                    "sku_id": str(it["sku_id"]),
                    "barcode": str(it["barcode"]),
                    "target_qty": int(target_qty),
                }
                for it, _, target_qty in chunk
            ]
            try:
                wresp = gw.riverb_abs_write(rows_payload, reason=batch_token, operator="omnisync_bot")
                rr_map = {
                    str(r.get("sku_id") or r.get("barcode") or ""): r
                    for r in (wresp.get("row_results") or [])
                }
                with db.transaction() as conn:
                    for it, reread_cur, target_qty in chunk:
                        item_id = int(it["item_id"])
                        sku_id = str(it["sku_id"])
                        rr = rr_map.get(sku_id) or rr_map.get(str(it["barcode"]))
                        if rr is None or rr.get("ok", True):
                            conn.execute(
                                """
                                UPDATE task_items
                                SET status = 'success', reason = '', intent_state = 'committed', updated_at = ?
                                WHERE item_id = ?
                                """,
                                (ts, item_id),
                            )
                            _record_write_ledger_in_tx(
                                conn,
                                platform="riverb",
                                target_code=wh_code,
                                barcode=str(it["barcode"]),
                                delta=int(target_qty - reread_cur),
                                target_qty=target_qty,
                                dry_run=0,
                                task_id=str(it["task_id"]),
                                item_id=item_id,
                                intent_token=batch_token,
                                now_iso=ts,
                            )
                            total_written += 1
                        else:
                            err_msg = str(rr.get("error") or "riverb_row_failed")
                            conn.execute(
                                """
                                UPDATE task_items
                                SET status = 'failed', reason = ?, intent_state = 'rejected', updated_at = ?
                                WHERE item_id = ?
                                """,
                                (err_msg, ts, item_id),
                            )
                            total_failed += 1
            except GatewayError as err:
                unk = _is_unknown_receipt_error(err)
                istate = "unknown_receipt" if unk else "failed"
                with db.transaction() as conn:
                    for it, _, _ in chunk:
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'failed', reason = ?, intent_state = ?, updated_at = ?
                            WHERE item_id = ?
                            """,
                            (f"HTTP_{err.status}:{err.message}", istate, ts, int(it["item_id"])),
                        )
                        total_failed += 1

    # 5.2 捷通目标店校准（分片读 + 二分毒化隔离 + 写前重读有界重试 + 漂移换算）
    sc_pending_by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items_by_id.values():
        if it["platform"] == "swiftc" and it["status"] == "queued":
            sc_pending_by_store[str(it["store_code"])].append(it)

    for store_code, st_items in sorted(sc_pending_by_store.items()):
        if _budget_exceeded():
            unrun_target_keys.add(("swiftc", store_code))
            _defer_remaining_target_items(st_items)
            continue

        snap_map = sc_snapshots.get(store_code) or {}
        snap_fail_map = sc_snapshot_failed_skus.get(store_code) or {}
        present_items_sc: list[dict[str, Any]] = []
        with db.transaction() as conn:
            for it in st_items:
                sku_id = str(it["sku_id"])
                if sku_id in snap_fail_map:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, intent_state = 'read_failed', updated_at = ? WHERE item_id = ?",
                        (snap_fail_map[sku_id], ts, int(it["item_id"])),
                    )
                    total_failed += 1
                elif sku_id not in snap_map:
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', reason = 'store_sku_not_found', intent_state = 'skipped', updated_at = ? WHERE item_id = ?",
                        (ts, int(it["item_id"])),
                    )
                    total_skipped += 1
                else:
                    it["snapshot_raw"] = snap_map[sku_id]["qty"]
                    present_items_sc.append(it)

        if not present_items_sc:
            continue

        reread_sku_codes = sorted({str(it["sku_id"]) for it in present_items_sc})
        reread_map, reread_fail_map, sc_retried, sc_retry_ok = swiftc_safe_bulk_read(
            gw, store_code, reread_sku_codes, max_retries=2
        )
        reread_retried += sc_retried
        reread_retry_ok += sc_retry_ok

        real_write_sc: list[tuple[dict[str, Any], int, int, str]] = []
        with db.transaction() as conn:
            for it in present_items_sc:
                item_id = int(it["item_id"])
                sku_id = str(it["sku_id"])
                if sku_id in reread_fail_map:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = 'reread_failed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"reread_{reread_fail_map[sku_id]}", ts, item_id),
                    )
                    total_failed += 1
                    continue

                if sku_id not in reread_map:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = 'reread_missing_sku', intent_state = 'reread_failed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (ts, item_id),
                    )
                    total_failed += 1
                    continue

                r_info = reread_map[sku_id]
                spu_id = str(r_info.get("spu_id") or it.get("spu_id") or "")
                base_d = Decimal(str(it["base_qty_raw"]))
                reread_d = Decimal(str(r_info["qty"]))
                snap_d = Decimal(str(it["snapshot_raw"]))
                target_qty = clamp_and_round_qty(base_d + (reread_d - snap_d), min_qty=0, max_qty=99999)
                reread_cur = clamp_and_round_qty(reread_d, min_qty=0, max_qty=99999)
                snap_cur = clamp_and_round_qty(snap_d, min_qty=0, max_qty=99999)
                write_delta = target_qty - reread_cur

                if is_dev_role or int(it["dry_run"]) == 1:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET dry_run = 1, snapshot_qty = ?, pre_qty = ?, target_qty = ?, delta = ?, spu_id = ?, status = 'success', reason = 'dry_run', intent_state = 'committed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (snap_cur, reread_cur, target_qty, write_delta, spu_id, ts, item_id),
                    )
                    _record_write_ledger_in_tx(
                        conn,
                        platform="swiftc",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=write_delta,
                        target_qty=target_qty,
                        dry_run=1,
                        task_id=str(it["task_id"]),
                        item_id=item_id,
                        intent_token=None,
                        now_iso=ts,
                    )
                    total_dry += 1
                else:
                    it["snapshot_cur"] = snap_cur
                    real_write_sc.append((it, reread_cur, target_qty, spu_id))

        if not real_write_sc:
            continue

        batch_token = f"OMNISYNC:cal-sc-{store_code}-{real_write_sc[0][0]['item_id']}"
        with db.transaction() as conn:
            for it, reread_cur, target_qty, spu_id in real_write_sc:
                conn.execute(
                    """
                    UPDATE task_items
                    SET snapshot_qty = ?, pre_qty = ?, target_qty = ?, delta = ?, spu_id = ?, status = 'inflight', intent_state = 'inflight', intent_token = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (
                        int(it.get("snapshot_cur", reread_cur)),
                        reread_cur,
                        target_qty,
                        int(target_qty - reread_cur),
                        spu_id,
                        batch_token,
                        ts,
                        int(it["item_id"]),
                    ),
                )

        rows_payload = [
            {
                "store_code": store_code,
                "sku_id": str(it["sku_id"]),
                "spu_id": spu_id,
                "barcode": str(it["barcode"]),
                "target_qty": int(target_qty),
            }
            for it, _, target_qty, spu_id in real_write_sc
        ]
        try:
            wresp = gw.swiftc_abs_write(rows_payload, operator="omnisync_bot", operator_uid=90001)
            rr_map = {
                str(r.get("sku_id") or r.get("barcode") or ""): r
                for r in (wresp.get("row_results") or [])
            }
            with db.transaction() as conn:
                for it, reread_cur, target_qty, _ in real_write_sc:
                    item_id = int(it["item_id"])
                    sku_id = str(it["sku_id"])
                    rr = rr_map.get(sku_id) or rr_map.get(str(it["barcode"]))
                    if rr is None or rr.get("ok", True):
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'success', reason = '', intent_state = 'committed', updated_at = ?
                            WHERE item_id = ?
                            """,
                            (ts, item_id),
                        )
                        _record_write_ledger_in_tx(
                            conn,
                            platform="swiftc",
                            target_code=store_code,
                            barcode=str(it["barcode"]),
                            delta=int(target_qty - reread_cur),
                            target_qty=target_qty,
                            dry_run=0,
                            task_id=str(it["task_id"]),
                            item_id=item_id,
                            intent_token=batch_token,
                            now_iso=ts,
                        )
                        total_written += 1
                    else:
                        err_msg = str(rr.get("error") or "swiftc_row_failed")
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'failed', reason = ?, intent_state = 'rejected', updated_at = ?
                            WHERE item_id = ?
                            """,
                            (err_msg, ts, item_id),
                        )
                        total_failed += 1
        except GatewayError as err:
            unk = _is_unknown_receipt_error(err)
            istate = "unknown_receipt" if unk else "failed"
            with db.transaction() as conn:
                for it, _, _, _ in real_write_sc:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"HTTP_{err.status}:{err.message}", istate, ts, int(it["item_id"])),
                    )
                    total_failed += 1

    # 5.3 云象目标店校准（增量语义 delta = base_qty - cur_qty）
    cx_pending_by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items_by_id.values():
        if it["platform"] == "cloudx" and it["status"] == "queued":
            cx_pending_by_store[str(it["store_code"])].append(it)

    for store_code, st_items in sorted(cx_pending_by_store.items()):
        if _budget_exceeded():
            unrun_target_keys.add(("cloudx", store_code))
            _defer_remaining_target_items(st_items)
            continue

        try:
            cresp = gw.cloudx_read_stock(store_code)
            cx_stock_map = {
                str(r["sku_id"]).strip(): r for r in (cresp.get("items") or []) if r.get("sku_id")
            }
        except GatewayError as err:
            with db.transaction() as conn:
                for it in st_items:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = 'read_failed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"read_failed:HTTP_{err.status}:{err.message}", ts, int(it["item_id"])),
                    )
                    total_failed += 1
            continue

        real_write_cx: list[tuple[dict[str, Any], int, int, int]] = []
        with db.transaction() as conn:
            for it in st_items:
                item_id = int(it["item_id"])
                sku_id = str(it["sku_id"])
                if sku_id not in cx_stock_map:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'skipped', reason = 'store_sku_not_found', intent_state = 'skipped', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (ts, item_id),
                    )
                    total_skipped += 1
                    continue

                cur_qty = clamp_and_round_qty(cx_stock_map[sku_id]["qty"], min_qty=0, max_qty=99999)
                base_qty = clamp_and_round_qty(it["base_qty_raw"], min_qty=0, max_qty=99999)
                delta = base_qty - cur_qty
                target_qty = base_qty

                if is_dev_role or int(it["dry_run"]) == 1:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET dry_run = 1, pre_qty = ?, target_qty = ?, delta = ?, status = 'success', reason = 'dry_run', intent_state = 'committed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (cur_qty, target_qty, delta, ts, item_id),
                    )
                    _record_write_ledger_in_tx(
                        conn,
                        platform="cloudx",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=delta,
                        target_qty=target_qty,
                        dry_run=1,
                        task_id=str(it["task_id"]),
                        item_id=item_id,
                        intent_token=None,
                        now_iso=ts,
                    )
                    total_dry += 1
                else:
                    real_write_cx.append((it, cur_qty, target_qty, delta))

        if not real_write_cx:
            continue

        batch_token = f"OMNISYNC:cal-cx-{store_code}-{real_write_cx[0][0]['item_id']}"
        with db.transaction() as conn:
            for it, cur_qty, target_qty, delta in real_write_cx:
                conn.execute(
                    """
                    UPDATE task_items
                    SET pre_qty = ?, target_qty = ?, delta = ?, status = 'inflight', intent_state = 'inflight', intent_token = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (cur_qty, target_qty, delta, batch_token, ts, int(it["item_id"])),
                )

        rows_payload = [
            {
                "store_code": store_code,
                "sku_id": str(it["sku_id"]),
                "barcode": str(it["barcode"]),
                "delta": int(delta),
            }
            for it, _, _, delta in real_write_cx
        ]
        try:
            wresp = gw.cloudx_delta_write(rows_payload, reason=batch_token)
            rr_map = {
                str(r.get("sku_id") or r.get("barcode") or ""): r
                for r in (wresp.get("row_results") or [])
            }
            with db.transaction() as conn:
                for it, _, target_qty, delta in real_write_cx:
                    item_id = int(it["item_id"])
                    sku_id = str(it["sku_id"])
                    rr = rr_map.get(sku_id) or rr_map.get(str(it["barcode"]))
                    if rr is None or rr.get("ok", True):
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'success', reason = '', intent_state = 'committed', updated_at = ?
                            WHERE item_id = ?
                            """,
                            (ts, item_id),
                        )
                        _record_write_ledger_in_tx(
                            conn,
                            platform="cloudx",
                            target_code=store_code,
                            barcode=str(it["barcode"]),
                            delta=delta,
                            target_qty=target_qty,
                            dry_run=0,
                            task_id=str(it["task_id"]),
                            item_id=item_id,
                            intent_token=batch_token,
                            now_iso=ts,
                        )
                        total_written += 1
                    else:
                        err_msg = str(rr.get("error") or "cloudx_row_failed")
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'failed', reason = ?, intent_state = 'rejected', updated_at = ?
                            WHERE item_id = ?
                            """,
                            (err_msg, ts, item_id),
                        )
                        total_failed += 1
        except GatewayError as err:
            unk = _is_unknown_receipt_error(err)
            istate = "unknown_receipt" if unk else "failed"
            with db.transaction() as conn:
                for it, _, _, _ in real_write_cx:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"HTTP_{err.status}:{err.message}", istate, ts, int(it["item_id"])),
                    )
                    total_failed += 1

    # 6. 汇总刷新校准任务头
    active_task_count = 0
    with db.transaction() as conn:
        for tid in list(tasks_by_dry.values()):
            summary = _refresh_task_summary_in_tx(conn, tid, ts, keep_queued=False)
            if summary is not None:
                active_task_count += 1

    unrun_count = len(unrun_target_keys)
    return {
        "written": total_written,
        "dry": total_dry,
        "failed": total_failed,
        "skipped": total_skipped,
        "batchSkipped": total_batch_skipped,
        "rereadRetried": reread_retried,
        "rereadRetryOk": reread_retry_ok,
        "unrun": unrun_count,
        "budgetHit": bool(unrun_count > 0),
        "baseMissing": base_missing_count,
        "tasksCount": active_task_count,
        "calibratedSkus": len(cal_skus),
        "successItems": total_written + total_dry,
        "failedItems": total_failed,
        "skippedItems": total_skipped,
    }
