# -*- coding: utf-8 -*-
"""写侧批量广播（broadcaster）、504/未知回执幂等重试、启动恢复与 INC-02/03/06 护栏。"""
from __future__ import annotations

from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import gen_id, now_utc_iso
from omnisync.db import Database


RIVERB_BATCH_LIMIT = 500
SWIFTC_CHUNK_MAX_SKUS = 40
SWIFTC_CHUNK_MAX_CHARS = 1000
SWIFTC_PAGE_SIZE = 50


def is_unknown_receipt_err(err: GatewayError) -> bool:
    return err.status in (502, 503, 504, 599) or err.kind in ("transient", "uncertain_receipt")


def is_transient_err(err: GatewayError) -> bool:
    return err.status >= 500 or err.kind in ("transient", "uncertain_receipt")


def is_riverb_batch_managed(item: dict[str, Any]) -> bool:
    """动态判定百川单仓商品是否为批次/效期品（严禁写死本地表）。"""
    flag = item.get("is_batch_managed")
    if isinstance(flag, bool) and flag:
        return True
    if isinstance(flag, (int, float)) and flag != 0:
        return True
    if isinstance(flag, str) and flag.strip().lower() in ("1", "true", "yes"):
        return True
    sld = item.get("shelf_life_days")
    if sld is not None:
        try:
            if float(sld) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def clamp_riverb_target(raw_val: float) -> int:
    """百川 1005 规整顺序：先四舍五入取整，再钳制到 [0, 99999]。"""
    rounded = int(round(raw_val))
    return max(0, min(99999, rounded))


def chunk_swiftc_skus(sku_codes: list[str]) -> list[list[str]]:
    """按单片 <= 40 个 SKU 且逗号拼接 <= 1000 字符安全切片。"""
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_chars = 0
    for code in sku_codes:
        add_len = len(code) + (1 if cur else 0)
        if cur and (len(cur) >= SWIFTC_CHUNK_MAX_SKUS or cur_chars + add_len > SWIFTC_CHUNK_MAX_CHARS):
            chunks.append(cur)
            cur = [code]
            cur_chars = len(code)
        else:
            cur.append(code)
            cur_chars += add_len
    if cur:
        chunks.append(cur)
    return chunks


def swiftc_safe_bulk_read(
    gw: GatewayClient,
    store_code: str,
    sku_codes: list[str],
    *,
    max_transient_retries: int = 0,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], int, int]:
    """
    安全切片读捷通库存：
    - 返回 (found_map, failed_sku_errors, retried_count, retry_ok_count)
    - 遇到 400 结构错误（如 POISON_CHUNK）自动二分隔离毒化 SKU，正常 SKU 照常返回；
    - 遇到 5xx/瞬态错误（如 503 死店）按需有界重试，仍失败则记入 failed_sku_errors（绝不误判 skipped）。
    """
    found: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {}
    retried = 0
    retry_ok = 0

    def _query_slice(codes: list[str]) -> None:
        nonlocal retried, retry_ok
        if not codes:
            return
        attempt = 0
        while True:
            try:
                res = gw.swiftc_bulk_read(store_code, codes, page_size=SWIFTC_PAGE_SIZE)
                if attempt > 0:
                    retry_ok += 1
                for item in res.get("items") or []:
                    sid = str(item.get("sku_id") or "")
                    if sid:
                        found[sid] = item
                return
            except GatewayError as e:
                if is_transient_err(e) and attempt < max_transient_retries:
                    attempt += 1
                    retried += 1
                    continue
                if e.status == 400 or e.kind == "structural":
                    if len(codes) > 1:
                        mid = len(codes) // 2
                        _query_slice(codes[:mid])
                        _query_slice(codes[mid:])
                        return
                    failed[codes[0]] = f"structural_error: {e.message}"
                    return
                for c in codes:
                    failed[c] = f"read_failed({e.status}): {e.message}"
                return

    for ch in chunk_swiftc_skus(sku_codes):
        _query_slice(ch)
    return found, failed, retried, retry_ok


def _record_ledger_once(
    db: Database,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int | None,
    target_qty: int | None,
    dry_run: int,
    task_id: str,
    item_id: str,
    now_iso: str,
) -> None:
    with db.transaction() as conn:
        exists = conn.execute(
            "SELECT 1 FROM write_ledger WHERE item_id = ? LIMIT 1",
            (item_id,),
        ).fetchone()
        if exists:
            return
        conn.execute(
            """
            INSERT INTO write_ledger(platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (platform, target_code, barcode, delta, target_qty, dry_run, task_id, item_id, now_iso),
        )


def _recompute_task_header(db: Database, task_id: str, now_iso: str) -> dict[str, Any]:
    items = db.query_all("SELECT status, dry_run FROM task_items WHERE task_id = ?", (task_id,))
    total = len(items)
    succ = sum(1 for i in items if i["status"] == "success")
    fail = sum(1 for i in items if i["status"] in ("failed", "inflight"))
    skip = sum(1 for i in items if i["status"] == "skipped")
    all_dry = 1 if (total > 0 and all(int(i["dry_run"]) == 1 for i in items)) else 0

    if total == 0:
        status = "skipped"
    elif fail == 0 and succ > 0:
        status = "success"
    elif fail == 0 and succ == 0 and skip == total:
        status = "skipped"
    elif fail > 0 and succ > 0:
        status = "partial"
    else:
        status = "failed"

    db.execute(
        """
        UPDATE tasks
        SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?,
            dry_run = ?, updated_at = ?
        WHERE task_id = ?
        """,
        (status, total, succ, fail, skip, all_dry, now_iso, task_id),
    )
    row = db.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    return row or {}


def _execute_real_write_items(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    items: list[dict[str, Any]],
    now_iso: str,
    *,
    is_calibration: bool = False,
) -> dict[str, int]:
    """按 (platform, target_code) 真正合批执行写入（严禁 N+1 单品循环）。"""
    counters = {"written": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
    by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in items:
        by_group.setdefault((it["platform"], it["target_code"]), []).append(it)

    write_reason = f"OMNISYNC:{task_id}"

    for (platform, target_code), group in by_group.items():
        if platform == "cloudx":
            cur_map: dict[str, int] = {}
            try:
                rd = gw.cloudx_read_stock(target_code)
                for row in rd.get("items") or []:
                    cur_map[str(row.get("sku_id") or "")] = int(round(float(row.get("qty") or 0)))
            except GatewayError:
                pass

            rows_payload = []
            with db.transaction() as conn:
                for it in group:
                    pre_qty = cur_map.get(it["sku_id"])
                    conn.execute(
                        "UPDATE task_items SET status = 'inflight', pre_qty = ?, write_reason = ?, updated_at = ? WHERE item_id = ?",
                        (pre_qty, write_reason, now_iso, it["item_id"]),
                    )
                    it["pre_qty"] = pre_qty
                    rows_payload.append(
                        {
                            "store_code": target_code,
                            "sku_id": it["sku_id"],
                            "barcode": it["barcode"],
                            "delta": int(it["delta"]),
                        }
                    )
            try:
                res = gw.cloudx_delta_write(rows_payload, reason=write_reason)
                rr_map = {(r.get("store_code"), r.get("sku_id")): r for r in (res.get("row_results") or [])}
                for it in group:
                    rr = rr_map.get((target_code, it["sku_id"]))
                    if rr and rr.get("ok"):
                        db.execute(
                            "UPDATE task_items SET status = 'success', reason = 'ok', updated_at = ? WHERE item_id = ?",
                            (now_iso, it["item_id"]),
                        )
                        _record_ledger_once(
                            db,
                            platform="cloudx",
                            target_code=target_code,
                            barcode=it["barcode"],
                            delta=int(it["delta"]),
                            target_qty=None,
                            dry_run=0,
                            task_id=task_id,
                            item_id=it["item_id"],
                            now_iso=now_iso,
                        )
                        counters["written"] += 1
                    else:
                        err_msg = str((rr or {}).get("error") or "write_failed")
                        db.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                            (err_msg, now_iso, it["item_id"]),
                        )
                        counters["failed"] += 1
            except GatewayError as e:
                prefix = "unknown_receipt: " if is_unknown_receipt_err(e) else ""
                for it in group:
                    db.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (f"{prefix}{e.message}", now_iso, it["item_id"]),
                    )
                    counters["failed"] += 1

        elif platform == "riverb":
            sku_ids = sorted({it["sku_id"] for it in group if it.get("sku_id")})
            try:
                rd = gw.riverb_read_stock(target_code, sku_ids)
                item_map = {str(r.get("sku_id") or ""): r for r in (rd.get("items") or [])}
            except GatewayError as e:
                for it in group:
                    db.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (f"read_stock_failed: {e.message}", now_iso, it["item_id"]),
                    )
                    counters["failed"] += 1
                continue

            writable: list[dict[str, Any]] = []
            for it in group:
                raw_item = item_map.get(it["sku_id"])
                if raw_item is None:
                    db.execute(
                        "UPDATE task_items SET status = 'skipped', reason = 'warehouse_no_archive', updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )
                    counters["skipped"] += 1
                    continue
                # INC-03: 先动态判定批次/效期品，跳过不计入 failed
                if is_riverb_batch_managed(raw_item):
                    db.execute(
                        "UPDATE task_items SET status = 'skipped', reason = 'batch_managed', updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )
                    counters["skipped"] += 1
                    counters["batchSkipped"] += 1
                    continue

                cur_qty_f = float(raw_item.get("qty") or 0)
                if is_calibration and it.get("target_qty") is not None:
                    target_qty = clamp_riverb_target(float(it["target_qty"]))
                else:
                    delta_f = float(it["delta"] or 0)
                    target_qty = clamp_riverb_target(cur_qty_f + delta_f)
                pre_qty_int = int(round(cur_qty_f))
                delta_int = target_qty - pre_qty_int
                it["pre_qty"] = pre_qty_int
                it["target_qty"] = target_qty
                it["delta"] = delta_int
                writable.append(it)

            for offset in range(0, len(writable), RIVERB_BATCH_LIMIT):
                batch = writable[offset : offset + RIVERB_BATCH_LIMIT]
                rows_payload = []
                with db.transaction() as conn:
                    for it in batch:
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'inflight', pre_qty = ?, target_qty = ?, delta = ?, write_reason = ?, updated_at = ?
                            WHERE item_id = ?
                            """,
                            (it["pre_qty"], it["target_qty"], it["delta"], write_reason, now_iso, it["item_id"]),
                        )
                        rows_payload.append(
                            {
                                "warehouse_code": target_code,
                                "sku_id": it["sku_id"],
                                "barcode": it["barcode"],
                                "target_qty": it["target_qty"],
                            }
                        )
                try:
                    res = gw.riverb_abs_write(rows_payload, reason=write_reason, operator="omnisync_bot")
                    rr_map = {(r.get("warehouse_code"), r.get("sku_id")): r for r in (res.get("row_results") or [])}
                    for it in batch:
                        rr = rr_map.get((target_code, it["sku_id"]))
                        if rr and rr.get("ok"):
                            db.execute(
                                "UPDATE task_items SET status = 'success', reason = 'ok', updated_at = ? WHERE item_id = ?",
                                (now_iso, it["item_id"]),
                            )
                            _record_ledger_once(
                                db,
                                platform="riverb",
                                target_code=target_code,
                                barcode=it["barcode"],
                                delta=it["delta"],
                                target_qty=it["target_qty"],
                                dry_run=0,
                                task_id=task_id,
                                item_id=it["item_id"],
                                now_iso=now_iso,
                            )
                            counters["written"] += 1
                        else:
                            err_msg = str((rr or {}).get("error") or "write_failed")
                            db.execute(
                                "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                                (err_msg, now_iso, it["item_id"]),
                            )
                            counters["failed"] += 1
                except GatewayError as e:
                    prefix = "unknown_receipt: " if is_unknown_receipt_err(e) else ""
                    for it in batch:
                        db.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                            (f"{prefix}{e.message}", now_iso, it["item_id"]),
                        )
                        counters["failed"] += 1

        elif platform == "swiftc":
            sku_ids = sorted({it["sku_id"] for it in group if it.get("sku_id")})
            found_map, failed_map, _, _ = swiftc_safe_bulk_read(gw, target_code, sku_ids)

            writable = []
            for it in group:
                sid = it["sku_id"]
                if sid in failed_map:
                    db.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (failed_map[sid], now_iso, it["item_id"]),
                    )
                    counters["failed"] += 1
                    continue
                if sid not in found_map:
                    db.execute(
                        "UPDATE task_items SET status = 'skipped', reason = 'store_no_archive', updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )
                    counters["skipped"] += 1
                    continue
                cur_qty = int(round(float(found_map[sid].get("qty") or 0)))
                if is_calibration and it.get("target_qty") is not None:
                    target_qty = int(it["target_qty"])
                    delta = target_qty - cur_qty
                else:
                    delta = int(it["delta"] or 0)
                    target_qty = cur_qty + delta
                it["pre_qty"] = cur_qty
                it["target_qty"] = target_qty
                it["delta"] = delta
                writable.append(it)

            if not writable:
                continue

            rows_payload = []
            with db.transaction() as conn:
                for it in writable:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'inflight', pre_qty = ?, target_qty = ?, delta = ?, write_reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (it["pre_qty"], it["target_qty"], it["delta"], write_reason, now_iso, it["item_id"]),
                    )
                    rows_payload.append(
                        {
                            "store_code": target_code,
                            "sku_id": it["sku_id"],
                            "spu_id": it.get("spu_id") or "",
                            "barcode": it["barcode"],
                            "target_qty": it["target_qty"],
                        }
                    )
            try:
                res = gw.swiftc_abs_write(rows_payload, operator="omnisync_bot", operator_uid=90001)
                rr_map = {(r.get("store_code"), r.get("sku_id")): r for r in (res.get("row_results") or [])}
                for it in writable:
                    rr = rr_map.get((target_code, it["sku_id"]))
                    if rr and rr.get("ok"):
                        db.execute(
                            "UPDATE task_items SET status = 'success', reason = 'ok', updated_at = ? WHERE item_id = ?",
                            (now_iso, it["item_id"]),
                        )
                        _record_ledger_once(
                            db,
                            platform="swiftc",
                            target_code=target_code,
                            barcode=it["barcode"],
                            delta=it["delta"],
                            target_qty=it["target_qty"],
                            dry_run=0,
                            task_id=task_id,
                            item_id=it["item_id"],
                            now_iso=now_iso,
                        )
                        counters["written"] += 1
                    else:
                        err_msg = str((rr or {}).get("error") or "write_failed")
                        db.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                            (err_msg, now_iso, it["item_id"]),
                        )
                        counters["failed"] += 1
            except GatewayError as e:
                prefix = "unknown_receipt: " if is_unknown_receipt_err(e) else ""
                for it in writable:
                    db.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (f"{prefix}{e.message}", now_iso, it["item_id"]),
                    )
                    counters["failed"] += 1
    return counters


def _reconcile_unknown_items(
    db: Database,
    gw: GatewayClient,
    items: list[dict[str, Any]],
    now_iso: str,
) -> list[dict[str, Any]]:
    """核对上游库存是否已生效：已生效的幂等收口为 success 并补 write_ledger，返回仍需补写的条目。"""
    still_need_write: list[dict[str, Any]] = []
    by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in items:
        if it["status"] == "inflight" or "unknown_receipt" in str(it.get("reason") or ""):
            by_group.setdefault((it["platform"], it["target_code"]), []).append(it)
        else:
            still_need_write.append(it)

    for (platform, target_code), group in by_group.items():
        cur_map: dict[str, int] = {}
        try:
            if platform == "riverb":
                sku_ids = sorted({it["sku_id"] for it in group if it.get("sku_id")})
                rd = gw.riverb_read_stock(target_code, sku_ids)
                cur_map = {str(r.get("sku_id") or ""): int(round(float(r.get("qty") or 0))) for r in (rd.get("items") or [])}
            elif platform == "swiftc":
                sku_ids = sorted({it["sku_id"] for it in group if it.get("sku_id")})
                found, _, _, _ = swiftc_safe_bulk_read(gw, target_code, sku_ids)
                cur_map = {sid: int(round(float(r.get("qty") or 0))) for sid, r in found.items()}
            elif platform == "cloudx":
                rd = gw.cloudx_read_stock(target_code)
                cur_map = {str(r.get("sku_id") or ""): int(round(float(r.get("qty") or 0))) for r in (rd.get("items") or [])}
        except GatewayError:
            still_need_write.extend(group)
            continue

        for it in group:
            sku_id = it.get("sku_id")
            if sku_id not in cur_map:
                still_need_write.append(it)
                continue
            cur_qty = cur_map[sku_id]
            pre_qty = it.get("pre_qty")
            applied = False
            if platform in ("riverb", "swiftc"):
                tgt = it.get("target_qty")
                if tgt is not None and cur_qty == int(tgt) and (pre_qty is None or int(tgt) != int(pre_qty)):
                    applied = True
            elif platform == "cloudx":
                delta = it.get("delta")
                if pre_qty is not None and delta is not None and int(delta) != 0 and cur_qty == int(pre_qty) + int(delta):
                    applied = True

            if applied:
                db.execute(
                    "UPDATE task_items SET status = 'success', reason = 'reconciled_after_unknown_receipt', updated_at = ? WHERE item_id = ?",
                    (now_iso, it["item_id"]),
                )
                _record_ledger_once(
                    db,
                    platform=platform,
                    target_code=target_code,
                    barcode=it["barcode"],
                    delta=it.get("delta"),
                    target_qty=it.get("target_qty"),
                    dry_run=0,
                    task_id=it["task_id"],
                    item_id=it["item_id"],
                    now_iso=now_iso,
                )
            else:
                still_need_write.append(it)

    return still_need_write


def recover_inflight(
    db: Database,
    gw: GatewayClient,
    mock_now: str | None = None,
    *,
    force_dry: bool = False,
) -> dict[str, Any]:
    now_iso = now_utc_iso(mock_now)
    reset_events = db.execute(
        """
        UPDATE pending_events
        SET status = 'queued', task_id = NULL
        WHERE status = 'processing'
          AND (task_id IS NULL OR NOT EXISTS (SELECT 1 FROM task_items WHERE task_items.task_id = pending_events.task_id))
        """
    )

    inflight_items = db.query_all("SELECT * FROM task_items WHERE status = 'inflight' ORDER BY created_at ASC")
    reconciled_tasks: set[str] = set()
    if inflight_items and not force_dry:
        need_write = _reconcile_unknown_items(db, gw, inflight_items, now_iso)
        by_task: dict[str, list[dict[str, Any]]] = {}
        for it in inflight_items:
            reconciled_tasks.add(it["task_id"])
        for it in need_write:
            by_task.setdefault(it["task_id"], []).append(it)
        for tid, t_items in by_task.items():
            task_row = db.query_one("SELECT type FROM tasks WHERE task_id = ?", (tid,))
            is_cal = bool(task_row and task_row["type"] == "calibration")
            _execute_real_write_items(db, gw, tid, t_items, now_iso, is_calibration=is_cal)
        for tid in reconciled_tasks:
            _recompute_task_header(db, tid, now_iso)

    return {"reset_events": reset_events, "recovered_tasks": len(reconciled_tasks)}


def run_broadcaster(
    db: Database,
    gw: GatewayClient,
    mock_now: str | None = None,
    *,
    trigger: str = "manual",
    force_dry: bool = False,
) -> dict[str, Any]:
    now_iso = now_utc_iso(mock_now)
    cfg = db.get_runtime_config()
    global_dry = bool(cfg["dry_run"]) or force_dry
    allowlist = db.get_allowlist_set()

    with db.transaction() as conn:
        events = [dict(r) for r in conn.execute("SELECT * FROM pending_events WHERE status = 'queued' ORDER BY created_at ASC").fetchall()]
        if not events:
            msg = "broadcaster 完成：无待广播事件"
            stats = {"events": 0, "written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
            db.update_job_state("broadcaster", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
            return {"job_id": "broadcaster", "status": "ok", "message": msg, "stats": stats}

        task_id = gen_id("tsk")
        event_ids = [e["event_id"] for e in events]
        placeholders = ",".join("?" for _ in event_ids)
        conn.execute(
            f"UPDATE pending_events SET status = 'processing', task_id = ? WHERE event_id IN ({placeholders})",
            (task_id, *event_ids),
        )

    stores = db.get_active_stores()
    targets: list[dict[str, Any]] = []
    seen_rb_wh: set[str] = set()
    for s in stores:
        plat = s["platform"]
        if plat == "riverb":
            wh = s["warehouse_code"] or s["store_code"]
            if wh in seen_rb_wh:
                continue
            seen_rb_wh.add(wh)
            targets.append({"platform": "riverb", "target_code": wh, "store_code": s["store_code"], "warehouse_code": wh})
        else:
            targets.append({"platform": plat, "target_code": s["store_code"], "store_code": s["store_code"], "warehouse_code": s["warehouse_code"]})

    net_delta: dict[tuple[str, str, str], int] = {}
    target_meta: dict[tuple[str, str], dict[str, Any]] = {(t["platform"], t["target_code"]): t for t in targets}
    barcodes_involved: set[str] = set()
    for ev in events:
        bc = ev["barcode"]
        barcodes_involved.add(bc)
        src_plat = ev["platform"]
        src_tgt = ev["source_target"]
        delta = int(ev["delta"])
        for t in targets:
            if t["platform"] == src_plat and t["target_code"] == src_tgt:
                continue
            key = (t["platform"], t["target_code"], bc)
            net_delta[key] = net_delta.get(key, 0) + delta

    sku_rows = db.query_all("SELECT * FROM sku_mapping")
    sku_map = {r["barcode"]: r for r in sku_rows}

    task_barcode = next(iter(barcodes_involved)) if len(barcodes_involved) == 1 else None
    platforms_involved = sorted({k[0] for k, v in net_delta.items() if v != 0})
    task_platform = platforms_involved[0] if len(platforms_involved) == 1 else ("multi" if platforms_involved else None)

    real_write_items: list[dict[str, Any]] = []
    dry_count = 0
    pre_skipped = 0

    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO tasks(task_id, type, trigger, platform, barcode, status, item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at)
            VALUES (?, 'broadcast', ?, ?, ?, 'running', 0, 0, 0, 0, 0, '', ?, ?)
            """,
            (task_id, trigger, task_platform, task_barcode, now_iso, now_iso),
        )
        for (plat, tgt, bc), delta in sorted(net_delta.items()):
            if delta == 0:
                continue
            tmeta = target_meta[(plat, tgt)]
            smap = sku_map.get(bc) or {}
            sku_id = smap.get(f"{plat}_sku")
            spu_id = smap.get("swiftc_spu") if plat == "swiftc" else None
            item_id = gen_id("itm")

            if not sku_id:
                conn.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, spu_id, delta, target_qty, pre_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL, 'skipped', 'no_platform_mapping', 0, ?, ?)
                    """,
                    (item_id, task_id, plat, tmeta["store_code"], tmeta["warehouse_code"], tgt, bc, delta, now_iso, now_iso),
                )
                pre_skipped += 1
                continue

            is_dry = 1 if (global_dry or bc not in allowlist) else 0
            if is_dry:
                conn.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, spu_id, delta, target_qty, pre_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'success', 'dry_run', 1, ?, ?)
                    """,
                    (item_id, task_id, plat, tmeta["store_code"], tmeta["warehouse_code"], tgt, bc, sku_id, spu_id, delta, now_iso, now_iso),
                )
                conn.execute(
                    """
                    INSERT INTO write_ledger(platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at)
                    VALUES (?, ?, ?, ?, NULL, 1, 0, ?, ?, ?)
                    """,
                    (plat, tgt, bc, delta, task_id, item_id, now_iso),
                )
                dry_count += 1
            else:
                conn.execute(
                    """
                    INSERT INTO task_items(item_id, task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, spu_id, delta, target_qty, pre_qty, status, reason, dry_run, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'queued', '', 0, ?, ?)
                    """,
                    (item_id, task_id, plat, tmeta["store_code"], tmeta["warehouse_code"], tgt, bc, sku_id, spu_id, delta, now_iso, now_iso),
                )
                real_write_items.append(
                    {
                        "item_id": item_id,
                        "task_id": task_id,
                        "platform": plat,
                        "store_code": tmeta["store_code"],
                        "warehouse_code": tmeta["warehouse_code"],
                        "target_code": tgt,
                        "barcode": bc,
                        "sku_id": sku_id,
                        "spu_id": spu_id,
                        "delta": delta,
                        "target_qty": None,
                        "pre_qty": None,
                    }
                )

    w_counts = {"written": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
    if real_write_items:
        w_counts = _execute_real_write_items(db, gw, task_id, real_write_items, now_iso, is_calibration=False)

    with db.transaction() as conn:
        placeholders = ",".join("?" for _ in event_ids)
        conn.execute(f"UPDATE pending_events SET status = 'done' WHERE event_id IN ({placeholders})", tuple(event_ids))

    task_row = _recompute_task_header(db, task_id, now_iso)
    stats = {
        "task_id": task_id,
        "events": len(events),
        "written": w_counts["written"],
        "dry": dry_count,
        "failed": w_counts["failed"],
        "skipped": pre_skipped + w_counts["skipped"],
        "batchSkipped": w_counts["batchSkipped"],
    }
    msg = (
        f"broadcaster 完成：task={task_id} status={task_row.get('status')} "
        f"written={stats['written']} dry={stats['dry']} fail={stats['failed']} skip={stats['skipped']}"
    )
    db.update_job_state("broadcaster", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
    return {"job_id": "broadcaster", "status": "ok", "message": msg, "stats": stats}


def retry_task(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    mock_now: str | None = None,
    *,
    force_dry: bool = False,
) -> dict[str, Any] | None:
    now_iso = now_utc_iso(mock_now)
    task = db.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    if task is None:
        return None
    failed_items = db.query_all(
        "SELECT * FROM task_items WHERE task_id = ? AND status IN ('failed', 'inflight') ORDER BY created_at ASC",
        (task_id,),
    )
    if not failed_items:
        return _recompute_task_header(db, task_id, now_iso)

    if force_dry:
        for it in failed_items:
            db.execute(
                "UPDATE task_items SET status = 'success', reason = 'dev_role_dry_run', dry_run = 1, updated_at = ? WHERE item_id = ?",
                (now_iso, it["item_id"]),
            )
            _record_ledger_once(
                db,
                platform=it["platform"],
                target_code=it["target_code"],
                barcode=it["barcode"],
                delta=it.get("delta"),
                target_qty=it.get("target_qty"),
                dry_run=1,
                task_id=task_id,
                item_id=it["item_id"],
                now_iso=now_iso,
            )
        return _recompute_task_header(db, task_id, now_iso)

    still_need = _reconcile_unknown_items(db, gw, failed_items, now_iso)
    if still_need:
        is_cal = task["type"] == "calibration"
        _execute_real_write_items(db, gw, task_id, still_need, now_iso, is_calibration=is_cal)
    return _recompute_task_header(db, task_id, now_iso)
