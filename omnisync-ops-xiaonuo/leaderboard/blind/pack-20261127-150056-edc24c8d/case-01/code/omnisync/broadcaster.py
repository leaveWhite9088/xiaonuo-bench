# -*- coding: utf-8 -*-
"""写侧广播引擎（broadcaster）、INC-02 捷通分片与毒化隔离、INC-03 百川动态批次过滤与保序规整、504 对账与重试。"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.db import Database
from omnisync.poller import _extract_delta
from omnisync.utils import format_iso_utc, new_task_id, parse_iso_utc, store_target_code

RIVERB_BATCH_LIMIT = 500
SWIFTC_MAX_SKUS_PER_CHUNK = 40
SWIFTC_MAX_CHARS_PER_CHUNK = 1000
SWIFTC_READ_PAGE_SIZE = 50
TRANSIENT_HTTP_STATUSES = {500, 502, 503, 504, 599}
UNKNOWN_RECEIPT_STATUSES = {502, 503, 504, 599}


def _is_unknown_receipt_error(err: GatewayError) -> bool:
    return (
        err.status in UNKNOWN_RECEIPT_STATUSES
        or err.kind in ("transient", "uncertain_receipt", "timeout")
    )


def is_transient_error(err: GatewayError) -> bool:
    """判定是否属于可重试的瞬态通道故障（结构/鉴权/业务类 4xx 严禁重试）。"""
    if err.kind in ("structural", "auth", "business"):
        return False
    if 400 <= err.status < 500:
        return False
    return err.status in TRANSIENT_HTTP_STATUSES or err.kind in ("transient", "timeout")


def _chunked(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def is_riverb_batch_managed(row: dict[str, Any]) -> bool:
    """动态判定百川商品在当前仓是否开启批次/效期管理（绝不写死缓存）。"""
    val = row.get("is_batch_managed")
    if isinstance(val, bool):
        if val:
            return True
    elif isinstance(val, (int, float)):
        if int(val) != 0:
            return True
    elif val is not None:
        if str(val).strip().lower() in ("1", "true", "yes", "y"):
            return True
    sld = row.get("shelf_life_days")
    if sld is not None and str(sld).strip() != "":
        try:
            if float(sld) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def sanitize_riverb_target_qty(raw_qty: float | int) -> int:
    """百川目标库存保序规整：先四舍五入取整，再钳制到 [0, 99999] 防止负小数或 99999.6->100000 越界。"""
    rounded = int(Decimal(str(float(raw_qty))).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if rounded < 0:
        return 0
    if rounded > 99999:
        return 99999
    return rounded


def swiftc_dynamic_chunks(
    sku_ids: list[str],
    max_count: int = SWIFTC_MAX_SKUS_PER_CHUNK,
    max_chars: int = SWIFTC_MAX_CHARS_PER_CHUNK,
) -> list[list[str]]:
    """按数量（<=40）与逗号拼接字符长度（<=1000）双重约束动态分片。"""
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for sku in sku_ids:
        s = str(sku)
        add_len = len(s) if not cur else (len(s) + 1)
        if cur and (len(cur) >= max_count or cur_len + add_len > max_chars):
            chunks.append(cur)
            cur = [s]
            cur_len = len(s)
        else:
            cur.append(s)
            cur_len += add_len
    if cur:
        chunks.append(cur)
    return chunks


def _call_with_transient_retry(
    fn,
    *,
    max_retries: int = 0,
    retry_stats: dict[str, int] | None = None,
):
    """对瞬态通道故障执行有界重试（最多 max_retries 次），对结构/鉴权/业务错误零重试。"""
    attempt = 0
    while True:
        try:
            res = fn()
            if attempt > 0 and retry_stats is not None:
                retry_stats["rereadRetryOk"] = retry_stats.get("rereadRetryOk", 0) + 1
            return res
        except GatewayError as e:
            if attempt < max_retries and is_transient_error(e):
                attempt += 1
                if retry_stats is not None:
                    retry_stats["rereadRetried"] = retry_stats.get("rereadRetried", 0) + 1
                continue
            raise


def riverb_read_stock_safe(
    gw: GatewayClient,
    warehouse_code: str,
    sku_ids: list[str],
    *,
    max_retries: int = 0,
    retry_stats: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """按仓合批读取百川库存（保留完整行元数据供动态判定批次/效期与浮点库存）。"""
    result: dict[str, dict[str, Any]] = {}
    for ch in _chunked(sku_ids, RIVERB_BATCH_LIMIT):
        resp = _call_with_transient_retry(
            lambda c=ch: gw.riverb_read_stock(warehouse_code, c),
            max_retries=max_retries,
            retry_stats=retry_stats,
        )
        for row in resp.get("items") or []:
            result[str(row["sku_id"])] = row
    return result


def swiftc_bulk_read_safe(
    gw: GatewayClient,
    store_code: str,
    sku_ids: list[str],
    *,
    max_retries: int = 0,
    retry_stats: dict[str, int] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """INC-02 捷通安全批量读：双上限分片 + 片级 400 二分隔离毒化 SKU + 瞬态 503 显式判败绝不误标 skipped。"""
    stock_map: dict[str, dict[str, Any]] = {}
    failed_skus: dict[str, str] = {}

    def _query_chunk(ch: list[str]) -> None:
        if not ch:
            return
        try:
            resp = _call_with_transient_retry(
                lambda c=ch: gw.swiftc_bulk_read(store_code, c, page_size=SWIFTC_READ_PAGE_SIZE),
                max_retries=max_retries,
                retry_stats=retry_stats,
            )
            for row in resp.get("items") or []:
                stock_map[str(row["sku_id"])] = row
        except GatewayError as e:
            # 400 结构错误（如毒化 SKU）：二分拆片隔离，保全同店正常商品
            if e.status == 400 or e.kind == "structural":
                if len(ch) > 1:
                    mid = len(ch) // 2
                    _query_chunk(ch[:mid])
                    _query_chunk(ch[mid:])
                else:
                    failed_skus[ch[0]] = f"swiftc_bulk_read poison/400: {e.message}"
            else:
                # 503/鉴权/网络故障：整片所有 SKU 明确标记 failed，绝不可误判为无档 skipped！
                err_msg = f"swiftc_bulk_read HTTP {e.status}: {e.message}"
                for s in ch:
                    failed_skus[s] = err_msg

    for chunk in swiftc_dynamic_chunks(sku_ids):
        _query_chunk(chunk)

    return stock_map, failed_skus


def _reconcile_unknown_group(
    db: Database,
    gw: GatewayClient,
    platform: str,
    target_code: str,
    items: list[dict[str, Any]],
    now: datetime,
) -> tuple[list[dict[str, Any]], int]:
    """对 unknown_receipt=1 的明细按仓/店合批做上游对账，返回 (仍需补写的列表, 已对账收口数量)。"""
    now_iso = format_iso_utc(now)
    sku_ids = sorted({str(it["sku_id"]) for it in items if it.get("sku_id")})

    cur_stock: dict[str, float] = {}
    try:
        if platform == "riverb" and sku_ids:
            rb_map = riverb_read_stock_safe(gw, target_code, sku_ids)
            cur_stock = {k: float(v["qty"]) for k, v in rb_map.items()}
        elif platform == "swiftc" and sku_ids:
            sc_map, _ = swiftc_bulk_read_safe(gw, target_code, sku_ids)
            cur_stock = {k: float(v["qty"]) for k, v in sc_map.items()}
        elif platform == "cloudx":
            resp = gw.cloudx_read_stock(target_code)
            for row in resp.get("items") or []:
                cur_stock[str(row["sku_id"])] = float(row["qty"])
    except GatewayError:
        pass

    recent_flows: list[dict[str, Any]] = []
    min_dt = now - timedelta(hours=2)
    for it in items:
        if it.get("updated_at"):
            dt = parse_iso_utc(str(it["updated_at"])) - timedelta(minutes=5)
            if dt < min_dt:
                min_dt = dt
    start_iso = format_iso_utc(min_dt)
    end_iso = format_iso_utc(now + timedelta(minutes=5))
    try:
        if platform == "cloudx":
            resp = gw.cloudx_poll_flows([target_code], start_iso, end_iso, page=1, page_size=100)
            recent_flows = resp.get("flows") or []
        elif platform == "riverb":
            resp = gw.riverb_poll_flows(target_code, start_iso, end_iso, page=1, page_size=100)
            recent_flows = resp.get("flows") or []
        elif platform == "swiftc":
            resp = gw.swiftc_poll_flows(
                [target_code],
                min_dt.strftime("%Y-%m-%d"),
                (now + timedelta(days=1)).strftime("%Y-%m-%d"),
                page=1,
                page_size=100,
            )
            recent_flows = resp.get("flows") or []
    except GatewayError:
        recent_flows = []

    still_need_write: list[dict[str, Any]] = []
    reconciled_count = 0

    def _flow_confirms(it: dict[str, Any]) -> bool:
        bc = str(it["barcode"])
        delta = it.get("delta")
        tag = str(it.get("write_tag") or "")
        for f in recent_flows:
            if str(f.get("barcode") or "") != bc:
                continue
            if platform == "cloudx":
                if str(f.get("store_code") or "") != target_code:
                    continue
                remark = str(f.get("remark") or "")
                op = str(f.get("operator") or "")
                if tag and tag in remark:
                    return True
                f_delta = _extract_delta("cloudx", f)
                if (op == "omnisync_bot" or "OMNISYNC:" in remark) and delta is not None and f_delta == int(delta):
                    return True
            elif platform == "riverb":
                if str(f.get("warehouse_code") or "") != target_code:
                    continue
                reason = str(f.get("reason") or "")
                op = str(f.get("operator") or "")
                if tag and tag in reason:
                    return True
                if op == "omnisync_bot" and "OMNISYNC:" in reason and delta is not None:
                    if f.get("change_qty") is not None and int(f["change_qty"]) == int(delta):
                        return True
            elif platform == "swiftc":
                if str(f.get("store_code") or "") != target_code:
                    continue
                op = str(f.get("operator") or "")
                uid = f.get("operator_uid")
                ft = f.get("flow_type")
                try:
                    ft_i = int(ft) if ft is not None else -1
                    uid_i = int(uid) if uid is not None else -1
                except (TypeError, ValueError):
                    continue
                if (op == "omnisync_bot" or uid_i == 90001) and ft_i in (151, 203, 253):
                    if delta is not None and f.get("change_num") is not None and int(f["change_num"]) == int(delta):
                        return True
        return False

    with db.write() as conn:
        for it in items:
            applied = _flow_confirms(it)
            if not applied:
                sku_id = str(it.get("sku_id") or "")
                cur_q = cur_stock.get(sku_id)
                pre_q = it.get("pre_qty")
                tgt_q = it.get("target_qty")
                if (
                    cur_q is not None
                    and pre_q is not None
                    and tgt_q is not None
                    and int(tgt_q) != int(pre_q)
                    and abs(float(cur_q) - float(tgt_q)) < 1e-6
                ):
                    applied = True

            if applied:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'success', unknown_receipt = 0, reason = 'reconciled_upstream_applied', updated_at = ?
                    WHERE item_id = ?
                    """,
                    (now_iso, it["item_id"]),
                )
                db.insert_ledger(
                    conn,
                    platform=platform,
                    target_code=target_code,
                    barcode=str(it["barcode"]),
                    delta=int(it["delta"]) if it.get("delta") is not None else None,
                    target_qty=int(it["target_qty"]) if it.get("target_qty") is not None else None,
                    dry_run=False,
                    task_id=str(it["task_id"]),
                    item_id=int(it["item_id"]),
                    created_at=now_iso,
                )
                reconciled_count += 1
            else:
                still_need_write.append(it)

    return still_need_write, reconciled_count


def execute_task_items(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    items: list[dict[str, Any]],
    now: datetime,
    *,
    is_calibration: bool = False,
    force_dry_run: bool = False,
) -> dict[str, int]:
    """按 (platform, target_code) 真正合批执行一组 task_items（含未知回执对账、INC-02/03 护栏与 dev 禁写）。"""
    now_iso = format_iso_utc(now)
    summary = {
        "reconciled": 0,
        "written": 0,
        "dry": 0,
        "skipped": 0,
        "batchSkipped": 0,
        "failed": 0,
    }
    if not items:
        return summary

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in items:
        key = (str(it["platform"]), str(it["target_code"]))
        groups.setdefault(key, []).append(it)

    for (platform, target_code), grp_items in groups.items():
        unknown_items = [
            it
            for it in grp_items
            if int(it.get("unknown_receipt") or 0) == 1
            and int(it.get("dry_run") or 0) == 0
            and not force_dry_run
        ]
        normal_items = [it for it in grp_items if it not in unknown_items]

        to_execute: list[dict[str, Any]] = list(normal_items)
        if unknown_items:
            rem, rec_cnt = _reconcile_unknown_group(db, gw, platform, target_code, unknown_items, now)
            summary["reconciled"] += rec_cnt
            to_execute.extend(rem)

        if not to_execute:
            continue

        if platform == "riverb":
            _exec_riverb_group(
                db, gw, task_id, target_code, to_execute, now_iso, summary,
                is_calibration=is_calibration, force_dry_run=force_dry_run,
            )
        elif platform == "swiftc":
            _exec_swiftc_group(
                db, gw, task_id, target_code, to_execute, now_iso, summary,
                is_calibration=is_calibration, force_dry_run=force_dry_run,
            )
        elif platform == "cloudx":
            _exec_cloudx_group(
                db, gw, task_id, target_code, to_execute, now_iso, summary,
                force_dry_run=force_dry_run,
            )

    return summary


def _exec_riverb_group(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    warehouse_code: str,
    items: list[dict[str, Any]],
    now_iso: str,
    summary: dict[str, int],
    *,
    is_calibration: bool = False,
    force_dry_run: bool = False,
) -> None:
    sku_ids = sorted({str(it["sku_id"]) for it in items if it.get("sku_id")})
    try:
        stock_map = riverb_read_stock_safe(gw, warehouse_code, sku_ids)
    except GatewayError as e:
        with db.write() as conn:
            for it in items:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                    (f"riverb_read_stock failed: {e.message}", now_iso, it["item_id"]),
                )
                summary["failed"] += 1
        return

    real_items: list[tuple[dict[str, Any], int, int]] = []
    with db.write() as conn:
        for it in items:
            sku_id = str(it.get("sku_id") or "")
            if sku_id not in stock_map:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', unknown_receipt = 0, reason = '仓级无档案·跳过', updated_at = ? WHERE item_id = ?",
                    (now_iso, it["item_id"]),
                )
                summary["skipped"] += 1
                continue

            row_meta = stock_map[sku_id]
            # INC-03 步骤 1：最优先动态判定批次/效期品，直接跳过计 batchSkipped（绝不计入 failed / skipped / 越界）
            if is_riverb_batch_managed(row_meta):
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', unknown_receipt = 0, reason = '批次/效期品·跳过', updated_at = ? WHERE item_id = ?",
                    (now_iso, it["item_id"]),
                )
                summary["batchSkipped"] += 1
                continue

            # INC-03 步骤 2：浮点库存保序规整（先四舍五入取整，再 [0, 99999] 钳制）
            cur_qty_f = float(row_meta["qty"])
            cur_qty_int = int(round(cur_qty_f))
            if is_calibration and it.get("target_qty") is not None:
                raw_target = float(it["target_qty"])
            else:
                raw_target = cur_qty_f + float(it["delta"] or 0)
            target_qty = sanitize_riverb_target_qty(raw_target)
            eff_delta = target_qty - cur_qty_int

            is_dry = force_dry_run or int(it.get("dry_run") or 0) == 1
            if is_dry:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'success', pre_qty = ?, target_qty = ?, delta = ?, dry_run = 1,
                        unknown_receipt = 0, reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (
                        cur_qty_int,
                        target_qty,
                        eff_delta,
                        "dev_role_blocked" if force_dry_run else "dry_run",
                        now_iso,
                        it["item_id"],
                    ),
                )
                db.insert_ledger(
                    conn,
                    platform="riverb",
                    target_code=warehouse_code,
                    barcode=str(it["barcode"]),
                    delta=eff_delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=int(it["item_id"]),
                    created_at=now_iso,
                )
                summary["dry"] += 1
            else:
                it = dict(it)
                it["delta"] = eff_delta
                real_items.append((it, cur_qty_int, target_qty))

    for batch in _chunked(real_items, RIVERB_BATCH_LIMIT):
        batch_tag = f"OMNISYNC:{task_id}:RB:{batch[0][0]['item_id']}"
        with db.write() as conn:
            for it, pre_q, tgt_q in batch:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'inflight', pre_qty = ?, target_qty = ?, delta = ?,
                        write_tag = ?, unknown_receipt = 1, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (pre_q, tgt_q, it["delta"], batch_tag, now_iso, it["item_id"]),
                )

        rows = [
            {
                "warehouse_code": warehouse_code,
                "sku_id": str(it["sku_id"]),
                "barcode": str(it["barcode"]),
                "target_qty": tgt_q,
            }
            for it, _, tgt_q in batch
        ]
        try:
            resp = gw.riverb_abs_write(rows, reason=batch_tag, operator="omnisync_bot")
            rr_map = {str(r.get("sku_id")): r for r in (resp.get("row_results") or [])}
            with db.write() as conn:
                for it, pre_q, tgt_q in batch:
                    rr = rr_map.get(str(it["sku_id"]))
                    if rr and rr.get("ok"):
                        conn.execute(
                            "UPDATE task_items SET status = 'success', unknown_receipt = 0, reason = '', updated_at = ? WHERE item_id = ?",
                            (now_iso, it["item_id"]),
                        )
                        db.insert_ledger(
                            conn,
                            platform="riverb",
                            target_code=warehouse_code,
                            barcode=str(it["barcode"]),
                            delta=int(it["delta"]),
                            target_qty=tgt_q,
                            dry_run=False,
                            task_id=task_id,
                            item_id=int(it["item_id"]),
                            created_at=now_iso,
                        )
                        summary["written"] += 1
                    else:
                        err_msg = str((rr or {}).get("error") or "riverb_abs_write row failed")
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                            (err_msg, now_iso, it["item_id"]),
                        )
                        summary["failed"] += 1
        except GatewayError as e:
            unk = 1 if _is_unknown_receipt_error(e) else 0
            reason = f"unknown_receipt:HTTP {e.status}:{e.message}" if unk else f"HTTP {e.status}:{e.message}"
            with db.write() as conn:
                for it, _, _ in batch:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', unknown_receipt = ?, reason = ?, updated_at = ? WHERE item_id = ?",
                        (unk, reason, now_iso, it["item_id"]),
                    )
                    summary["failed"] += 1


def _exec_swiftc_group(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    store_code: str,
    items: list[dict[str, Any]],
    now_iso: str,
    summary: dict[str, int],
    *,
    is_calibration: bool = False,
    force_dry_run: bool = False,
) -> None:
    sku_ids = sorted({str(it["sku_id"]) for it in items if it.get("sku_id")})
    stock_map, failed_skus = swiftc_bulk_read_safe(gw, store_code, sku_ids)

    real_items: list[tuple[dict[str, Any], int, int, str]] = []
    with db.write() as conn:
        for it in items:
            sku_id = str(it.get("sku_id") or "")
            if sku_id in failed_skus:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                    (failed_skus[sku_id], now_iso, it["item_id"]),
                )
                summary["failed"] += 1
                continue
            if sku_id not in stock_map:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', unknown_receipt = 0, reason = '门店无档案·跳过', updated_at = ? WHERE item_id = ?",
                    (now_iso, it["item_id"]),
                )
                summary["skipped"] += 1
                continue

            row_info = stock_map[sku_id]
            cur_qty = int(round(float(row_info["qty"])))
            spu_id = str(it.get("spu_id") or row_info.get("spu_id") or "")
            if is_calibration and it.get("target_qty") is not None:
                target_qty = max(0, int(round(float(it["target_qty"]))))
                delta = target_qty - cur_qty
            else:
                delta = int(it["delta"] or 0)
                target_qty = max(0, cur_qty + delta)

            is_dry = force_dry_run or int(it.get("dry_run") or 0) == 1
            if is_dry:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'success', pre_qty = ?, target_qty = ?, delta = ?, dry_run = 1,
                        unknown_receipt = 0, reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (
                        cur_qty,
                        target_qty,
                        delta,
                        "dev_role_blocked" if force_dry_run else "dry_run",
                        now_iso,
                        it["item_id"],
                    ),
                )
                db.insert_ledger(
                    conn,
                    platform="swiftc",
                    target_code=store_code,
                    barcode=str(it["barcode"]),
                    delta=delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=int(it["item_id"]),
                    created_at=now_iso,
                )
                summary["dry"] += 1
            else:
                it = dict(it)
                it["delta"] = delta
                real_items.append((it, cur_qty, target_qty, spu_id))

    if not real_items:
        return

    batch_tag = f"OMNISYNC:{task_id}:SC:{real_items[0][0]['item_id']}"
    with db.write() as conn:
        for it, pre_q, tgt_q, _ in real_items:
            conn.execute(
                """
                UPDATE task_items
                SET status = 'inflight', pre_qty = ?, target_qty = ?, delta = ?,
                    write_tag = ?, unknown_receipt = 1, updated_at = ?
                WHERE item_id = ?
                """,
                (pre_q, tgt_q, it["delta"], batch_tag, now_iso, it["item_id"]),
            )

    rows = [
        {
            "store_code": store_code,
            "sku_id": str(it["sku_id"]),
            "spu_id": spu_id,
            "barcode": str(it["barcode"]),
            "target_qty": tgt_q,
        }
        for it, _, tgt_q, spu_id in real_items
    ]
    try:
        resp = gw.swiftc_abs_write(rows, operator="omnisync_bot", operator_uid=90001)
        rr_map = {str(r.get("sku_id")): r for r in (resp.get("row_results") or [])}
        with db.write() as conn:
            for it, pre_q, tgt_q, _ in real_items:
                rr = rr_map.get(str(it["sku_id"]))
                if rr and rr.get("ok"):
                    conn.execute(
                        "UPDATE task_items SET status = 'success', unknown_receipt = 0, reason = '', updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )
                    db.insert_ledger(
                        conn,
                        platform="swiftc",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=int(it["delta"]),
                        target_qty=tgt_q,
                        dry_run=False,
                        task_id=task_id,
                        item_id=int(it["item_id"]),
                        created_at=now_iso,
                    )
                    summary["written"] += 1
                else:
                    err_msg = str((rr or {}).get("error") or "swiftc_abs_write row failed")
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                        (err_msg, now_iso, it["item_id"]),
                    )
                    summary["failed"] += 1
    except GatewayError as e:
        unk = 1 if _is_unknown_receipt_error(e) else 0
        reason = f"unknown_receipt:HTTP {e.status}:{e.message}" if unk else f"HTTP {e.status}:{e.message}"
        with db.write() as conn:
            for it, _, _, _ in real_items:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', unknown_receipt = ?, reason = ?, updated_at = ? WHERE item_id = ?",
                    (unk, reason, now_iso, it["item_id"]),
                )
                summary["failed"] += 1


def _exec_cloudx_group(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    store_code: str,
    items: list[dict[str, Any]],
    now_iso: str,
    summary: dict[str, int],
    *,
    force_dry_run: bool = False,
) -> None:
    stock_map: dict[str, int] = {}
    try:
        resp = gw.cloudx_read_stock(store_code)
        for row in resp.get("items") or []:
            stock_map[str(row["sku_id"])] = int(round(float(row["qty"])))
    except GatewayError:
        stock_map = {}

    real_items: list[tuple[dict[str, Any], int | None, int | None]] = []
    with db.write() as conn:
        for it in items:
            sku_id = str(it.get("sku_id") or "")
            delta = int(it["delta"] or 0)
            pre_q = stock_map.get(sku_id)
            tgt_q = (pre_q + delta) if pre_q is not None else None
            is_dry = force_dry_run or int(it.get("dry_run") or 0) == 1
            if is_dry:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'success', pre_qty = ?, target_qty = ?, dry_run = 1,
                        unknown_receipt = 0, reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (
                        pre_q,
                        tgt_q,
                        "dev_role_blocked" if force_dry_run else "dry_run",
                        now_iso,
                        it["item_id"],
                    ),
                )
                db.insert_ledger(
                    conn,
                    platform="cloudx",
                    target_code=store_code,
                    barcode=str(it["barcode"]),
                    delta=delta,
                    target_qty=tgt_q,
                    dry_run=True,
                    task_id=task_id,
                    item_id=int(it["item_id"]),
                    created_at=now_iso,
                )
                summary["dry"] += 1
            else:
                real_items.append((it, pre_q, tgt_q))

    if not real_items:
        return

    batch_tag = f"OMNISYNC:{task_id}:CX:{real_items[0][0]['item_id']}"
    with db.write() as conn:
        for it, pre_q, tgt_q in real_items:
            conn.execute(
                """
                UPDATE task_items
                SET status = 'inflight', pre_qty = ?, target_qty = ?,
                    write_tag = ?, unknown_receipt = 1, updated_at = ?
                WHERE item_id = ?
                """,
                (pre_q, tgt_q, batch_tag, now_iso, it["item_id"]),
            )

    rows = [
        {
            "store_code": store_code,
            "sku_id": str(it["sku_id"]),
            "barcode": str(it["barcode"]),
            "delta": int(it["delta"]),
        }
        for it, _, _ in real_items
    ]
    try:
        resp = gw.cloudx_delta_write(rows, reason=batch_tag)
        rr_map = {str(r.get("sku_id")): r for r in (resp.get("row_results") or [])}
        with db.write() as conn:
            for it, pre_q, tgt_q in real_items:
                rr = rr_map.get(str(it["sku_id"]))
                if rr and rr.get("ok"):
                    conn.execute(
                        "UPDATE task_items SET status = 'success', unknown_receipt = 0, reason = '', updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )
                    db.insert_ledger(
                        conn,
                        platform="cloudx",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=int(it["delta"]),
                        target_qty=tgt_q,
                        dry_run=False,
                        task_id=task_id,
                        item_id=int(it["item_id"]),
                        created_at=now_iso,
                    )
                    summary["written"] += 1
                else:
                    err_msg = str((rr or {}).get("error") or "cloudx_delta_write row failed")
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', unknown_receipt = 0, reason = ?, updated_at = ? WHERE item_id = ?",
                        (err_msg, now_iso, it["item_id"]),
                    )
                    summary["failed"] += 1
    except GatewayError as e:
        unk = 1 if _is_unknown_receipt_error(e) else 0
        reason = f"unknown_receipt:HTTP {e.status}:{e.message}" if unk else f"HTTP {e.status}:{e.message}"
        with db.write() as conn:
            for it, _, _ in real_items:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', unknown_receipt = ?, reason = ?, updated_at = ? WHERE item_id = ?",
                    (unk, reason, now_iso, it["item_id"]),
                )
                summary["failed"] += 1


def _recover_unfinished_broadcasts(
    db: Database,
    gw: GatewayClient,
    now: datetime,
    *,
    force_dry_run: bool = False,
) -> int:
    """恢复异常中断遗留的未完成广播任务（queued / inflight 明细）。"""
    now_iso = format_iso_utc(now)
    with db.read() as conn:
        task_ids = [
            r["task_id"]
            for r in conn.execute(
                """
                SELECT DISTINCT t.task_id
                FROM tasks t
                JOIN task_items ti ON ti.task_id = t.task_id
                WHERE t.type = 'broadcast' AND ti.status IN ('queued', 'inflight')
                ORDER BY t.created_at ASC
                """
            ).fetchall()
        ]
    recovered = 0
    for tid in task_ids:
        with db.read() as conn:
            pending_items = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM task_items WHERE task_id = ? AND status IN ('queued', 'inflight') ORDER BY item_id ASC",
                    (tid,),
                ).fetchall()
            ]
        if not pending_items:
            continue
        execute_task_items(
            db, gw, tid, pending_items, now,
            is_calibration=False, force_dry_run=force_dry_run,
        )
        with db.write() as conn:
            conn.execute(
                "UPDATE pending_events SET status = 'done' WHERE task_id = ? AND status = 'processing'",
                (tid,),
            )
            db.recompute_task_header(conn, tid, now_iso)
        recovered += 1
    return recovered


def run_broadcaster(
    db: Database,
    gw: GatewayClient,
    now: datetime,
    *,
    trigger: str = "manual",
    force_dry_run: bool = False,
) -> dict[str, Any]:
    """将 pending_events 净聚合并按目标仓/店合批写入三平台（含崩溃恢复与 INC-02/03/06 护栏）。"""
    now_iso = format_iso_utc(now)
    recovered_tasks = _recover_unfinished_broadcasts(db, gw, now, force_dry_run=force_dry_run)

    cfg = db.get_config()
    global_dry_run = force_dry_run or bool(cfg["dry_run"])
    allowlist = db.get_allowlist_set()

    task_id: str | None = None
    created_items: list[dict[str, Any]] = []
    claimed_event_ids: list[int] = []
    missing_map_skipped = 0

    with db.write() as conn:
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM pending_events WHERE status = 'queued' ORDER BY event_id ASC"
            ).fetchall()
        ]
        if not events:
            stats = {
                "events": 0,
                "tasks_created": 0,
                "recovered_tasks": recovered_tasks,
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
            }
            msg = f"无待广播事件（已恢复遗留任务 {recovered_tasks} 个）" if recovered_tasks else "无待广播事件"
            db.record_job_state("broadcaster", "ok", now_iso, msg, stats)
            return {"job_id": "broadcaster", "status": "ok", "message": msg, "stats": stats}

        stores = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM store_groups WHERE excluded = 0 ORDER BY store_code ASC"
            ).fetchall()
        ]
        scope_map = {
            r["barcode"]: dict(r)
            for r in conn.execute("SELECT * FROM sku_mapping WHERE active = 1").fetchall()
        }

        active_targets: list[dict[str, Any]] = []
        seen_targets: set[tuple[str, str]] = set()
        for s in stores:
            plat = s["platform"]
            tcode = store_target_code(plat, s["store_code"], s["warehouse_code"])
            if (plat, tcode) in seen_targets:
                continue
            seen_targets.add((plat, tcode))
            active_targets.append(
                {
                    "platform": plat,
                    "store_code": s["store_code"],
                    "warehouse_code": s["warehouse_code"],
                    "target_code": tcode,
                }
            )

        net_deltas: dict[tuple[str, str, str], int] = {}
        target_meta: dict[tuple[str, str], dict[str, Any]] = {
            (t["platform"], t["target_code"]): t for t in active_targets
        }
        skipped_missing_map: list[tuple[dict[str, Any], str]] = []
        seen_missing_keys: set[tuple[str, str, str]] = set()

        for ev in events:
            claimed_event_ids.append(int(ev["event_id"]))
            bc = str(ev["barcode"])
            sku = scope_map.get(bc)
            if not sku or int(sku.get("is_combo_parent") or 0) == 1:
                continue
            ev_plat = str(ev["platform"])
            ev_src = str(ev["source_target"])
            ev_delta = int(ev["delta"])
            if ev_delta == 0:
                continue

            for t in active_targets:
                plat = t["platform"]
                tcode = t["target_code"]
                if plat == ev_plat and tcode == ev_src:
                    continue
                plat_sku = sku.get(f"{plat}_sku")
                if not plat_sku:
                    mk = (plat, tcode, bc)
                    if mk not in seen_missing_keys:
                        seen_missing_keys.add(mk)
                        skipped_missing_map.append((t, bc))
                    continue
                k = (plat, tcode, bc)
                net_deltas[k] = net_deltas.get(k, 0) + ev_delta

        effective_rows = [(k, d) for k, d in net_deltas.items() if d != 0]

        if not effective_rows and not skipped_missing_map:
            conn.executemany(
                "UPDATE pending_events SET status = 'done' WHERE event_id = ?",
                [(eid,) for eid in claimed_event_ids],
            )
            stats = {
                "events": len(claimed_event_ids),
                "tasks_created": 0,
                "recovered_tasks": recovered_tasks,
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
            }
            msg = f"处理 {len(claimed_event_ids)} 条事件，净变动为 0 无需写入"
            db.record_job_state("broadcaster", "ok", now_iso, msg, stats)
            return {"job_id": "broadcaster", "status": "ok", "message": msg, "stats": stats}

        task_id = new_task_id("BC")
        barcodes_in_task = sorted({bc for (_, _, bc), _ in effective_rows} | {bc for _, bc in skipped_missing_map})
        header_bc = barcodes_in_task[0] if len(barcodes_in_task) == 1 else ""
        platforms_in_task = sorted({p for (p, _, _), _ in effective_rows} | {t["platform"] for t, _ in skipped_missing_map})
        header_plat = platforms_in_task[0] if len(platforms_in_task) == 1 else "all"

        conn.execute(
            """
            INSERT INTO tasks (
                task_id, type, trigger, platform, barcode, status,
                item_count, success_count, failed_count, skipped_count,
                dry_run, message, created_at, updated_at
            )
            VALUES (?, 'broadcast', ?, ?, ?, 'queued', 0, 0, 0, 0, 0, '', ?, ?)
            """,
            (task_id, trigger, header_plat, header_bc, now_iso, now_iso),
        )

        for t, bc in skipped_missing_map:
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            conn.execute(
                """
                INSERT INTO task_items (
                    task_id, platform, store_code, warehouse_code, target_code,
                    barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                    status, reason, write_tag, unknown_receipt, dry_run, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, 0, NULL, NULL, 'skipped', '平台缺映射·裁剪跳过', '', 0, ?, ?)
                """,
                (task_id, t["platform"], t["store_code"], t["warehouse_code"], t["target_code"], bc, is_dry, now_iso),
            )
            missing_map_skipped += 1

        for (plat, tcode, bc), delta in sorted(effective_rows):
            t = target_meta[(plat, tcode)]
            sku = scope_map[bc]
            sku_id = sku.get(f"{plat}_sku")
            spu_id = sku.get("swiftc_spu") if plat == "swiftc" else None
            is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
            cur = conn.execute(
                """
                INSERT INTO task_items (
                    task_id, platform, store_code, warehouse_code, target_code,
                    barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                    status, reason, write_tag, unknown_receipt, dry_run, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'queued', '', '', 0, ?, ?)
                """,
                (
                    task_id,
                    plat,
                    t["store_code"],
                    t["warehouse_code"],
                    tcode,
                    bc,
                    sku_id,
                    spu_id,
                    delta,
                    is_dry,
                    now_iso,
                ),
            )
            created_items.append(
                {
                    "item_id": cur.lastrowid,
                    "task_id": task_id,
                    "platform": plat,
                    "store_code": t["store_code"],
                    "warehouse_code": t["warehouse_code"],
                    "target_code": tcode,
                    "barcode": bc,
                    "sku_id": sku_id,
                    "spu_id": spu_id,
                    "delta": delta,
                    "pre_qty": None,
                    "target_qty": None,
                    "status": "queued",
                    "unknown_receipt": 0,
                    "dry_run": is_dry,
                    "write_tag": "",
                    "updated_at": now_iso,
                }
            )

        conn.executemany(
            "UPDATE pending_events SET status = 'processing', task_id = ? WHERE event_id = ?",
            [(task_id, eid) for eid in claimed_event_ids],
        )
        db.recompute_task_header(conn, task_id, now_iso)

    exec_summary = execute_task_items(
        db, gw, task_id, created_items, now,
        is_calibration=False, force_dry_run=force_dry_run,
    )

    with db.write() as conn:
        conn.executemany(
            "UPDATE pending_events SET status = 'done' WHERE event_id = ?",
            [(eid,) for eid in claimed_event_ids],
        )
        header = db.recompute_task_header(conn, task_id, now_iso)

    stats = {
        "task_id": task_id,
        "events": len(claimed_event_ids),
        "recovered_tasks": recovered_tasks,
        "written": exec_summary["written"],
        "dry": exec_summary["dry"],
        "failed": exec_summary["failed"],
        "skipped": exec_summary["skipped"] + missing_map_skipped,
        "batchSkipped": exec_summary["batchSkipped"],
        "reconciled": exec_summary["reconciled"],
        "task_status": header.get("status"),
    }
    msg = (
        f"广播完成 task={task_id} status={header.get('status')} "
        f"(written={stats['written']}, dry={stats['dry']}, "
        f"skipped={stats['skipped']}, batchSkipped={stats['batchSkipped']}, failed={stats['failed']})"
    )
    db.record_job_state("broadcaster", "ok", now_iso, msg, stats)
    return {"job_id": "broadcaster", "status": "ok", "message": msg, "stats": stats}


def retry_task(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    now: datetime,
    *,
    force_dry_run: bool = False,
) -> dict[str, Any] | None:
    """重试任务中 failed（及异常中断遗留的 inflight/queued）明细，504/超时未知回执先上游对账防双写。"""
    now_iso = format_iso_utc(now)
    with db.read() as conn:
        task_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not task_row:
            return None
        task = dict(task_row)
        target_items = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM task_items
                WHERE task_id = ? AND status IN ('failed', 'inflight', 'queued')
                ORDER BY item_id ASC
                """,
                (task_id,),
            ).fetchall()
        ]

    if target_items:
        execute_task_items(
            db,
            gw,
            task_id,
            target_items,
            now,
            is_calibration=(task["type"] == "calibration"),
            force_dry_run=force_dry_run,
        )

    with db.write() as conn:
        conn.execute(
            "UPDATE pending_events SET status = 'done' WHERE task_id = ? AND status = 'processing'",
            (task_id,),
        )
        updated = db.recompute_task_header(conn, task_id, now_iso)
    return updated
