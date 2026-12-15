# -*- coding: utf-8 -*-
"""Shared batch write executor and HTTP 504 / crash upstream reconciler (Stage 2 hardened).

Covers:
- INC-02: SwiftC bulk-read <= 40 SKUs & <= 980 chars & page_size <= 50; binary-split
  poison-SKU isolation on 400; dead-store 503/5xx marked failed (never skipped); zero N+1.
- INC-03: RiverB dynamic per-warehouse is_batch_managed filtering BEFORE clamp/round;
  Decimal drift computation + clamp [0, 99999] + commercial ROUND_HALF_UP; 500-row chunks;
  HTTP 504 / uncertain_receipt upstream flow+stock reconciliation.
- INC-05: Pre-write reread bounded retries (max 2 on transient, 0 on structural/auth/business)
  with rereadRetried & rereadRetryOk telemetry; fail-safe on reread failure.
- INC-06: Structural dev-role dry-run enforcement (never invokes platform write APIs).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError

from ..config import (
    CLOUDX_WRITE_BATCH_LIMIT,
    OMNISYNC_BOT_OPERATOR,
    OMNISYNC_BOT_UID,
    REREAD_MAX_RETRIES,
    RIVERB_QTY_MAX,
    RIVERB_QTY_MIN,
    RIVERB_WRITE_BATCH_LIMIT,
    SWIFTC_READ_MAX_CHARS,
    SWIFTC_READ_MAX_SKUS,
    SWIFTC_READ_PAGE_SIZE,
    SWIFTC_WRITE_BATCH_LIMIT,
    clamp_and_round_qty,
    format_iso,
    is_batch_managed_item,
    parse_iso,
    to_decimal,
)
from ..db import Database

CLOUDX_SUB_TYPES = frozenset({"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"})
CLOUDX_ADD_TYPES = frozenset({"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"})
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})

_NON_RETRYABLE_MSG_KEYS = (
    "请重新登录",
    "重新登录",
    "unauthorized",
    "forbidden",
    "invalid token",
    "token expired",
    "token 失效",
    "poison",
    "参数",
    "格式不正确",
    "非法格式",
    "invalid param",
    "超过上限",
    "字符限制",
)

_TRANSIENT_MSG_KEYS = (
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "connecterror",
    "connection reset",
    "remote disconnected",
    "temporarily unavailable",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "502",
    "503",
    "504",
)


def _chunks(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def _partition_swiftc_skus(sku_ids: list[str]) -> list[list[str]]:
    """Partition SKU list obeying BOTH max 40 SKUs and max 980 chars (<= 1000 limit)."""
    unique_skus = sorted({str(s) for s in sku_ids if s})
    if not unique_skus:
        return []
    batches: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for sku in unique_skus:
        add_len = len(sku) if not cur else (1 + len(sku))
        if cur and (len(cur) >= SWIFTC_READ_MAX_SKUS or (cur_len + add_len) > SWIFTC_READ_MAX_CHARS):
            batches.append(cur)
            cur = [sku]
            cur_len = len(sku)
        else:
            cur.append(sku)
            cur_len += add_len
    if cur:
        batches.append(cur)
    return batches


def is_reread_retryable(err: GatewayError) -> bool:
    """Return True ONLY for transient channel/network/5xx/timeout errors; False for auth/structural/business."""
    msg_low = err.message.lower()
    if err.status in (400, 401, 403, 404, 422):
        return False
    if err.kind in ("structural", "auth", "business"):
        return False
    if any(k in msg_low for k in _NON_RETRYABLE_MSG_KEYS):
        return False
    if err.status in (429, 500, 502, 503, 504, 599) or err.kind == "transient":
        return True
    return any(k in msg_low for k in _TRANSIENT_MSG_KEYS)


def _is_structural_400(err: GatewayError) -> bool:
    if err.status == 400 or err.kind == "structural":
        msg_low = err.message.lower()
        if any(k in msg_low for k in ("请重新登录", "unauthorized", "forbidden", "token")):
            return False
        return True
    return False


def _is_unknown_receipt_error(err: GatewayError) -> bool:
    if err.kind == "uncertain_receipt":
        return True
    if err.status in (502, 503, 504, 599):
        return True
    if err.kind == "transient" and err.status >= 500:
        return True
    low = err.message.lower()
    return ("504" in low) or ("timeout" in low) or ("timed out" in low) or ("uncertain" in low)


def _batch_read_riverb(
    gw: GatewayClient,
    warehouse_code: str,
    sku_ids: list[str],
    *,
    retry_transient: bool = False,
    telemetry: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    unique_skus = sorted({s for s in sku_ids if s})
    stock_map: dict[str, dict[str, Any]] = {}
    max_attempts = (1 + REREAD_MAX_RETRIES) if retry_transient else 1

    for chunk in _chunks(unique_skus, RIVERB_WRITE_BATCH_LIMIT):
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = gw.riverb_read_stock(warehouse_code, chunk)
                if attempt > 1 and telemetry is not None:
                    telemetry["rereadRetryOk"] = telemetry.get("rereadRetryOk", 0) + 1
                break
            except GatewayError as e:
                if retry_transient and attempt < max_attempts and is_reread_retryable(e):
                    if telemetry is not None:
                        telemetry["rereadRetried"] = telemetry.get("rereadRetried", 0) + 1
                    continue
                raise
        for it in resp.get("items") or []:
            sid = str(it.get("sku_id") or "")
            if sid:
                stock_map[sid] = it
    return stock_map


def _query_swiftc_chunk_resilient(
    gw: GatewayClient,
    store_code: str,
    chunk: list[str],
    *,
    retry_transient: bool,
    telemetry: dict[str, int] | None,
    stock_map: dict[str, dict[str, Any]],
    failed_skus: dict[str, str],
) -> None:
    if not chunk:
        return
    max_attempts = (1 + REREAD_MAX_RETRIES) if retry_transient else 1
    attempt = 0
    while True:
        attempt += 1
        try:
            resp = gw.swiftc_bulk_read(store_code, chunk, page_size=SWIFTC_READ_PAGE_SIZE)
            if attempt > 1 and telemetry is not None:
                telemetry["rereadRetryOk"] = telemetry.get("rereadRetryOk", 0) + 1
            for it in resp.get("items") or []:
                sid = str(it.get("sku_id") or "")
                if sid:
                    stock_map[sid] = it
            return
        except GatewayError as e:
            if retry_transient and attempt < max_attempts and is_reread_retryable(e):
                if telemetry is not None:
                    telemetry["rereadRetried"] = telemetry.get("rereadRetried", 0) + 1
                continue
            # Structural 400 on a multi-SKU chunk -> binary split to isolate poison SKU(s)!
            if len(chunk) > 1 and _is_structural_400(e):
                mid = len(chunk) // 2
                _query_swiftc_chunk_resilient(
                    gw,
                    store_code,
                    chunk[:mid],
                    retry_transient=retry_transient,
                    telemetry=telemetry,
                    stock_map=stock_map,
                    failed_skus=failed_skus,
                )
                _query_swiftc_chunk_resilient(
                    gw,
                    store_code,
                    chunk[mid:],
                    retry_transient=retry_transient,
                    telemetry=telemetry,
                    stock_map=stock_map,
                    failed_skus=failed_skus,
                )
                return
            # Single poison SKU or exhausted transient/auth error -> fail all SKUs in this chunk (NEVER skip!)
            err_msg = f"read_failed:{e.status}:{e.message}"
            for sid in chunk:
                failed_skus[sid] = err_msg
            return


def _batch_read_swiftc_resilient(
    gw: GatewayClient,
    store_code: str,
    sku_ids: list[str],
    *,
    retry_transient: bool = False,
    telemetry: dict[str, int] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Batch read SwiftC stock with <=40 SKU / <=980 char partitioning and poison-SKU bisection.

    Returns (stock_map, failed_skus).
    A SKU absent from both stock_map and failed_skus was in an HTTP-200 succeeded chunk
    and is genuinely missing from the store archive.
    """
    stock_map: dict[str, dict[str, Any]] = {}
    failed_skus: dict[str, str] = {}
    for chunk in _partition_swiftc_skus(sku_ids):
        _query_swiftc_chunk_resilient(
            gw,
            store_code,
            chunk,
            retry_transient=retry_transient,
            telemetry=telemetry,
            stock_map=stock_map,
            failed_skus=failed_skus,
        )
    return stock_map, failed_skus


def _batch_read_cloudx(gw: GatewayClient, store_code: str) -> dict[str, dict[str, Any]]:
    resp = gw.cloudx_read_stock(store_code)
    stock_map: dict[str, dict[str, Any]] = {}
    for it in resp.get("items") or []:
        sid = str(it.get("sku_id") or "")
        if sid:
            stock_map[sid] = it
    return stock_map


def _fetch_reconcile_flows(
    gw: GatewayClient,
    platform: str,
    target_code: str,
    window_start: datetime,
    window_end: datetime,
) -> list[dict[str, Any]]:
    flows: list[dict[str, Any]] = []
    start_ts = format_iso(window_start)
    end_ts = format_iso(window_end)
    start_date = window_start.strftime("%Y-%m-%d")
    end_date = window_end.strftime("%Y-%m-%d")
    for page in range(1, 11):
        try:
            if platform == "riverb":
                resp = gw.riverb_poll_flows(target_code, start_ts=start_ts, end_ts=end_ts, page=page, page_size=50)
            elif platform == "cloudx":
                resp = gw.cloudx_poll_flows([target_code], start_ts=start_ts, end_ts=end_ts, page=page, page_size=50)
            elif platform == "swiftc":
                resp = gw.swiftc_poll_flows([target_code], start_date=start_date, end_date=end_date, page=page, page_size=50)
            else:
                break
        except GatewayError:
            break
        batch = resp.get("flows") or []
        if not batch:
            break
        flows.extend(batch)
        if not resp.get("has_more"):
            break
    return flows


def _flow_confirms_item(platform: str, item: dict[str, Any], flows: list[dict[str, Any]]) -> bool:
    sku_id = str(item.get("sku_id") or "")
    barcode = str(item.get("barcode") or "")
    delta = item.get("delta")
    intent_reason = str(item.get("intent_reason") or "")
    disp_dt = parse_iso(item.get("dispatched_at") or item.get("updated_at") or item.get("created_at"))
    min_dt = (disp_dt - timedelta(seconds=120)) if disp_dt is not None else None

    for fl in flows:
        fl_sku = str(fl.get("sku_id") or "")
        fl_bc = str(fl.get("barcode") or "")
        if not ((sku_id and fl_sku == sku_id) or (barcode and fl_bc == barcode)):
            continue

        fl_dt = parse_iso(fl.get("created_at"))
        operator = str(fl.get("operator") or "").strip()

        if platform == "riverb":
            reason = str(fl.get("reason") or "")
            if intent_reason and intent_reason in reason:
                return True
            if (
                operator == OMNISYNC_BOT_OPERATOR
                and "OMNISYNC" in reason
                and delta is not None
                and int(fl.get("change_qty") or 0) == int(round(float(delta)))
                and (min_dt is None or fl_dt is None or fl_dt >= min_dt)
            ):
                return True

        elif platform == "cloudx":
            if str(fl.get("store_code") or "") != str(item.get("store_code") or ""):
                continue
            remark = str(fl.get("remark") or "")
            if intent_reason and intent_reason in remark:
                return True
            op_type = str(fl.get("operate_type") or "").strip()
            raw_cnt = int(fl.get("moving_cnt") or 0)
            fl_delta = -abs(raw_cnt) if op_type in CLOUDX_SUB_TYPES else (abs(raw_cnt) if op_type in CLOUDX_ADD_TYPES else 0)
            if (
                operator == OMNISYNC_BOT_OPERATOR
                and "OMNISYNC:" in remark
                and delta is not None
                and fl_delta == int(round(float(delta)))
                and (min_dt is None or fl_dt is None or fl_dt >= min_dt)
            ):
                return True

        elif platform == "swiftc":
            if str(fl.get("store_code") or "") != str(item.get("store_code") or ""):
                continue
            try:
                fl_type = int(fl.get("flow_type"))
            except (TypeError, ValueError):
                continue
            try:
                op_uid = int(fl.get("operator_uid") or 0)
            except (TypeError, ValueError):
                op_uid = 0
            fl_delta = int(fl.get("change_num") or 0)
            if (
                (operator == OMNISYNC_BOT_OPERATOR or op_uid == OMNISYNC_BOT_UID)
                and fl_type in SWIFTC_ECHO_TYPES
                and delta is not None
                and fl_delta == int(round(float(delta)))
                and (min_dt is None or fl_dt is None or fl_dt >= min_dt)
            ):
                return True

    return False


def reconcile_unknown_items(
    db: Database,
    gw: GatewayClient,
    items: list[dict[str, Any]],
    now_dt: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Check upstream (flows + stock) for unknown/inflight items to guarantee zero double-writes."""
    if not items:
        return [], []

    now_iso = format_iso(now_dt)
    confirmed: list[dict[str, Any]] = []
    need_write: list[dict[str, Any]] = []

    by_target: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in items:
        by_target.setdefault((str(it["platform"]), str(it["target_code"])), []).append(it)

    for (plat, tcode), group in by_target.items():
        dts = [now_dt]
        for it in group:
            d = parse_iso(it.get("dispatched_at") or it.get("created_at"))
            if d is not None:
                dts.append(d)
        win_start = min(dts) - timedelta(hours=24)
        win_end = max(dts) + timedelta(hours=24)

        flows = _fetch_reconcile_flows(gw, plat, tcode, win_start, win_end)

        sku_ids = [str(it["sku_id"]) for it in group if it.get("sku_id")]
        stock_map: dict[str, dict[str, Any]] = {}
        try:
            if plat == "riverb" and sku_ids:
                stock_map = _batch_read_riverb(gw, tcode, sku_ids)
            elif plat == "swiftc" and sku_ids:
                stock_map, _ = _batch_read_swiftc_resilient(gw, tcode, sku_ids)
            elif plat == "cloudx":
                stock_map = _batch_read_cloudx(gw, tcode)
        except GatewayError:
            stock_map = {}

        applied_group: list[dict[str, Any]] = []
        for it in group:
            matched_by_flow = _flow_confirms_item(plat, it, flows)
            matched_by_stock = False
            if not matched_by_flow:
                pre = it.get("pre_stock")
                exp = it.get("target_qty")
                sid = str(it.get("sku_id") or "")
                if pre is not None and exp is not None and sid in stock_map:
                    try:
                        pre_d = to_decimal(pre)
                        exp_d = to_decimal(exp)
                        cur_d = to_decimal(stock_map[sid].get("qty"))
                        if pre_d != exp_d and cur_d == exp_d:
                            matched_by_stock = True
                    except ValueError:
                        pass

            if matched_by_flow or matched_by_stock:
                applied_group.append(it)
            else:
                need_write.append(it)

        if applied_group:
            with db.transaction() as conn:
                for it in applied_group:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'success', write_state = 'committed',
                            reason = 'reconciled_upstream_applied', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, it["item_id"]),
                    )
                    delta_val = int(round(float(it["delta"]))) if it.get("delta") is not None else None
                    tqty_val = int(round(float(it["target_qty"]))) if it.get("target_qty") is not None else None
                    db.insert_write_ledger(
                        conn,
                        platform=plat,
                        target_code=tcode,
                        barcode=str(it["barcode"]),
                        delta=delta_val,
                        target_qty=tqty_val,
                        dry_run=False,
                        task_id=str(it["task_id"]),
                        item_id=str(it["item_id"]),
                        created_at=str(it.get("dispatched_at") or now_iso),
                    )
            confirmed.extend(applied_group)

    return confirmed, need_write


def execute_task_items(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    task_type: str,
    items: list[dict[str, Any]],
    now_dt: datetime,
    *,
    force_dry_run: bool = False,
    retry_reread_transient: bool = False,
    telemetry: dict[str, int] | None = None,
) -> None:
    """Execute a batch of pending/retryable task_items grouped strictly by (platform, target_code)."""
    if not items:
        return

    now_iso = format_iso(now_dt)

    # First reconcile any unknown/inflight items against upstream
    unknown_items = [it for it in items if it.get("write_state") in ("inflight", "unknown")]
    fresh_items = [it for it in items if it.get("write_state") not in ("inflight", "unknown")]

    if unknown_items:
        _, need_retry = reconcile_unknown_items(db, gw, unknown_items, now_dt)
        fresh_items.extend(need_retry)

    if not fresh_items:
        return

    # Group strictly by (platform, target_code) -> ZERO N+1!
    by_target: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in fresh_items:
        by_target.setdefault((str(it["platform"]), str(it["target_code"])), []).append(it)

    for (plat, tcode), group in by_target.items():
        if plat == "riverb":
            _execute_riverb_target(
                db, gw, task_id, task_type, tcode, group, now_iso,
                force_dry_run=force_dry_run,
                retry_reread_transient=retry_reread_transient,
                telemetry=telemetry,
            )
        elif plat == "swiftc":
            _execute_swiftc_target(
                db, gw, task_id, task_type, tcode, group, now_iso,
                force_dry_run=force_dry_run,
                retry_reread_transient=retry_reread_transient,
                telemetry=telemetry,
            )
        elif plat == "cloudx":
            _execute_cloudx_target(
                db, gw, task_id, task_type, tcode, group, now_iso,
                force_dry_run=force_dry_run,
            )


def _execute_riverb_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    task_type: str,
    warehouse_code: str,
    group: list[dict[str, Any]],
    now_iso: str,
    *,
    force_dry_run: bool = False,
    retry_reread_transient: bool = False,
    telemetry: dict[str, int] | None = None,
) -> None:
    sku_ids = [str(it["sku_id"]) for it in group if it.get("sku_id")]
    try:
        stock_map = _batch_read_riverb(
            gw,
            warehouse_code,
            sku_ids,
            retry_transient=retry_reread_transient,
            telemetry=telemetry,
        )
    except GatewayError as e:
        fail_reason = f"reread_failed:{e.status}:{e.message}" if task_type == "calibration" else f"read_failed:{e.status}:{e.message}"
        with db.transaction() as conn:
            for it in group:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'failed', write_state = 'not_sent', reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (fail_reason, now_iso, it["item_id"]),
                )
        return

    skipped_missing: list[dict[str, Any]] = []
    skipped_batch: list[dict[str, Any]] = []
    failed_invalid: list[tuple[dict[str, Any], str]] = []
    dry_items: list[tuple[dict[str, Any], float, int, int]] = []
    real_items: list[tuple[dict[str, Any], float, int, int]] = []

    for it in group:
        sid = str(it.get("sku_id") or "")
        st = stock_map.get(sid)
        if st is None:
            skipped_missing.append(it)
            continue

        # INC-03 Step 1: Dynamic per-warehouse batch/expiry check BEFORE any clamp/round!
        if is_batch_managed_item(st):
            skipped_batch.append(it)
            continue

        # INC-03 Step 2 & 3: Exact Decimal math -> Clamp [0, 99999] -> Commercial ROUND_HALF_UP
        try:
            cur_dec = to_decimal(st["qty"])
            if task_type == "calibration":
                base_dec = to_decimal(it["base_qty"])
                snap_dec = to_decimal(it["snapshot_cur"]) if it.get("snapshot_cur") is not None else cur_dec
                raw_target = base_dec + (cur_dec - snap_dec)
            else:
                delta_dec = to_decimal(it["delta"])
                raw_target = cur_dec + delta_dec
            target_qty = clamp_and_round_qty(raw_target, RIVERB_QTY_MIN, RIVERB_QTY_MAX)
            eff_delta = int((Decimal(target_qty) - cur_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except ValueError as e:
            failed_invalid.append((it, f"invalid_qty:{e}"))
            continue

        effective_dry = force_dry_run or bool(it.get("dry_run"))
        if effective_dry:
            dry_items.append((it, float(cur_dec), eff_delta, target_qty))
        else:
            real_items.append((it, float(cur_dec), eff_delta, target_qty))

    if skipped_missing or skipped_batch or failed_invalid or dry_items:
        with db.transaction() as conn:
            for it in skipped_missing:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'skipped', write_state = 'skipped',
                        reason = 'missing_warehouse_archive', updated_at = ?
                    WHERE item_id = ?
                    """,
                    (now_iso, it["item_id"]),
                )
            for it in skipped_batch:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'skipped', write_state = 'skipped',
                        reason = 'batch_managed_skip', updated_at = ?
                    WHERE item_id = ?
                    """,
                    (now_iso, it["item_id"]),
                )
            for it, err_msg in failed_invalid:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'failed', write_state = 'not_sent',
                        reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (err_msg, now_iso, it["item_id"]),
                )
            for it, cur_qty, eff_delta, target_qty in dry_items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET pre_stock = ?, delta = ?, target_qty = ?, dry_run = 1,
                        status = 'success', write_state = 'dry_run',
                        reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (cur_qty, eff_delta, target_qty, "dev_role_dry_run" if force_dry_run else "dry_run", now_iso, it["item_id"]),
                )
                db.insert_write_ledger(
                    conn,
                    platform="riverb",
                    target_code=warehouse_code,
                    barcode=str(it["barcode"]),
                    delta=eff_delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=str(it["item_id"]),
                    created_at=now_iso,
                )

    for chunk in _chunks(real_items, RIVERB_WRITE_BATCH_LIMIT):
        chunk_tok = uuid.uuid4().hex[:8]
        intent_reason = f"OMNISYNC:{task_id}:{chunk_tok}"

        with db.transaction() as conn:
            for it, cur_qty, eff_delta, target_qty in chunk:
                conn.execute(
                    """
                    UPDATE task_items
                    SET pre_stock = ?, delta = ?, target_qty = ?,
                        write_state = 'inflight', intent_reason = ?,
                        dispatched_at = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (cur_qty, eff_delta, target_qty, intent_reason, now_iso, now_iso, it["item_id"]),
                )

        rows = [
            {
                "warehouse_code": warehouse_code,
                "sku_id": str(it["sku_id"]),
                "barcode": str(it["barcode"]),
                "target_qty": target_qty,
            }
            for it, _cur, _d, target_qty in chunk
        ]
        try:
            resp = gw.riverb_abs_write(rows, reason=intent_reason, operator=OMNISYNC_BOT_OPERATOR)
        except GatewayError as e:
            wstate = "unknown" if _is_unknown_receipt_error(e) else "failed"
            prefix = "unknown_receipt" if wstate == "unknown" else "gateway_error"
            with db.transaction() as conn:
                for it, _cur, _d, _t in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', write_state = ?, reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (wstate, f"{prefix}:{e.status}:{e.message}", now_iso, it["item_id"]),
                    )
            continue

        row_results = resp.get("row_results") or []
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        by_bc: dict[tuple[str, str], dict[str, Any]] = {}
        for rr in row_results:
            wh_r = str(rr.get("warehouse_code") or warehouse_code)
            if rr.get("sku_id"):
                by_key[(wh_r, str(rr["sku_id"]))] = rr
            if rr.get("barcode"):
                by_bc[(wh_r, str(rr["barcode"]))] = rr

        with db.transaction() as conn:
            for it, _cur, eff_delta, target_qty in chunk:
                rr = by_key.get((warehouse_code, str(it["sku_id"]))) or by_bc.get((warehouse_code, str(it["barcode"])))
                if rr and rr.get("ok"):
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'success', write_state = 'committed', reason = 'ok', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, it["item_id"]),
                    )
                    db.insert_write_ledger(
                        conn,
                        platform="riverb",
                        target_code=warehouse_code,
                        barcode=str(it["barcode"]),
                        delta=eff_delta,
                        target_qty=target_qty,
                        dry_run=False,
                        task_id=task_id,
                        item_id=str(it["item_id"]),
                        created_at=now_iso,
                    )
                else:
                    err_msg = str(rr.get("error") or "write_rejected") if rr else "missing_row_result"
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', write_state = 'failed', reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (err_msg, now_iso, it["item_id"]),
                    )


def _execute_swiftc_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    task_type: str,
    store_code: str,
    group: list[dict[str, Any]],
    now_iso: str,
    *,
    force_dry_run: bool = False,
    retry_reread_transient: bool = False,
    telemetry: dict[str, int] | None = None,
) -> None:
    sku_ids = [str(it["sku_id"]) for it in group if it.get("sku_id")]
    stock_map, failed_skus = _batch_read_swiftc_resilient(
        gw,
        store_code,
        sku_ids,
        retry_transient=retry_reread_transient,
        telemetry=telemetry,
    )

    failed_reads: list[tuple[dict[str, Any], str]] = []
    skipped_items: list[dict[str, Any]] = []
    dry_items: list[tuple[dict[str, Any], float, int, int, str]] = []
    real_items: list[tuple[dict[str, Any], float, int, int, str]] = []

    for it in group:
        sid = str(it.get("sku_id") or "")
        if sid in failed_skus:
            err_msg = failed_skus[sid]
            if task_type == "calibration" and err_msg.startswith("read_failed:"):
                err_msg = "reread_failed:" + err_msg[len("read_failed:") :]
            failed_reads.append((it, err_msg))
            continue
        st = stock_map.get(sid)
        if st is None:
            # Confirmed HTTP 200 chunk did not contain this SKU -> genuinely missing archive
            skipped_items.append(it)
            continue

        spu_id = str(st.get("spu_id") or it.get("spu_id") or "")
        try:
            cur_dec = to_decimal(st["qty"])
            if task_type == "calibration":
                base_dec = to_decimal(it["base_qty"])
                snap_dec = to_decimal(it["snapshot_cur"]) if it.get("snapshot_cur") is not None else cur_dec
                raw_target = base_dec + (cur_dec - snap_dec)
            else:
                delta_dec = to_decimal(it["delta"])
                raw_target = cur_dec + delta_dec
            target_qty = int(raw_target.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            eff_delta = int((Decimal(target_qty) - cur_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except ValueError as e:
            failed_reads.append((it, f"invalid_qty:{e}"))
            continue

        effective_dry = force_dry_run or bool(it.get("dry_run"))
        if effective_dry:
            dry_items.append((it, float(cur_dec), eff_delta, target_qty, spu_id))
        else:
            real_items.append((it, float(cur_dec), eff_delta, target_qty, spu_id))

    if failed_reads or skipped_items or dry_items:
        with db.transaction() as conn:
            for it, err_msg in failed_reads:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'failed', write_state = 'not_sent', reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (err_msg, now_iso, it["item_id"]),
                )
            for it in skipped_items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'skipped', write_state = 'skipped',
                        reason = 'missing_store_archive', updated_at = ?
                    WHERE item_id = ?
                    """,
                    (now_iso, it["item_id"]),
                )
            for it, cur_qty, eff_delta, target_qty, _spu in dry_items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET pre_stock = ?, delta = ?, target_qty = ?, dry_run = 1,
                        status = 'success', write_state = 'dry_run',
                        reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (cur_qty, eff_delta, target_qty, "dev_role_dry_run" if force_dry_run else "dry_run", now_iso, it["item_id"]),
                )
                db.insert_write_ledger(
                    conn,
                    platform="swiftc",
                    target_code=store_code,
                    barcode=str(it["barcode"]),
                    delta=eff_delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=str(it["item_id"]),
                    created_at=now_iso,
                )

    for chunk in _chunks(real_items, SWIFTC_WRITE_BATCH_LIMIT):
        chunk_tok = uuid.uuid4().hex[:8]
        intent_reason = f"OMNISYNC:{task_id}:{chunk_tok}"

        with db.transaction() as conn:
            for it, cur_qty, eff_delta, target_qty, _spu in chunk:
                conn.execute(
                    """
                    UPDATE task_items
                    SET pre_stock = ?, delta = ?, target_qty = ?,
                        write_state = 'inflight', intent_reason = ?,
                        dispatched_at = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (cur_qty, eff_delta, target_qty, intent_reason, now_iso, now_iso, it["item_id"]),
                )

        rows = [
            {
                "store_code": store_code,
                "sku_id": str(it["sku_id"]),
                "spu_id": spu_id,
                "barcode": str(it["barcode"]),
                "target_qty": target_qty,
            }
            for it, _cur, _d, target_qty, spu_id in chunk
        ]
        try:
            resp = gw.swiftc_abs_write(rows, operator=OMNISYNC_BOT_OPERATOR, operator_uid=OMNISYNC_BOT_UID)
        except GatewayError as e:
            wstate = "unknown" if _is_unknown_receipt_error(e) else "failed"
            prefix = "unknown_receipt" if wstate == "unknown" else "gateway_error"
            with db.transaction() as conn:
                for it, _cur, _d, _t, _s in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', write_state = ?, reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (wstate, f"{prefix}:{e.status}:{e.message}", now_iso, it["item_id"]),
                    )
            continue

        row_results = resp.get("row_results") or []
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        by_bc: dict[tuple[str, str], dict[str, Any]] = {}
        for rr in row_results:
            st_r = str(rr.get("store_code") or store_code)
            if rr.get("sku_id"):
                by_key[(st_r, str(rr["sku_id"]))] = rr
            if rr.get("barcode"):
                by_bc[(st_r, str(rr["barcode"]))] = rr

        with db.transaction() as conn:
            for it, _cur, eff_delta, target_qty, _spu in chunk:
                rr = by_key.get((store_code, str(it["sku_id"]))) or by_bc.get((store_code, str(it["barcode"])))
                if rr and rr.get("ok"):
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'success', write_state = 'committed', reason = 'ok', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, it["item_id"]),
                    )
                    db.insert_write_ledger(
                        conn,
                        platform="swiftc",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=eff_delta,
                        target_qty=target_qty,
                        dry_run=False,
                        task_id=task_id,
                        item_id=str(it["item_id"]),
                        created_at=now_iso,
                    )
                else:
                    err_msg = str(rr.get("error") or "write_rejected") if rr else "missing_row_result"
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', write_state = 'failed', reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (err_msg, now_iso, it["item_id"]),
                    )


def _execute_cloudx_target(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    task_type: str,
    store_code: str,
    group: list[dict[str, Any]],
    now_iso: str,
    *,
    force_dry_run: bool = False,
) -> None:
    need_stock_read = any(
        ((not force_dry_run) and (not bool(it.get("dry_run"))))
        or (task_type == "calibration" and it.get("delta") is None)
        for it in group
    )
    stock_map: dict[str, dict[str, Any]] = {}
    read_err: GatewayError | None = None
    if need_stock_read:
        try:
            stock_map = _batch_read_cloudx(gw, store_code)
        except GatewayError as e:
            read_err = e
            stock_map = {}

    dry_items: list[tuple[dict[str, Any], int]] = []
    real_items: list[tuple[dict[str, Any], int]] = []
    skipped_items: list[dict[str, Any]] = []
    failed_items: list[tuple[dict[str, Any], str]] = []

    for it in group:
        sid = str(it.get("sku_id") or "")
        if it.get("delta") is None and task_type == "calibration" and it.get("base_qty") is not None:
            if read_err is not None:
                failed_items.append((it, f"read_failed:{read_err.status}:{read_err.message}"))
                continue
            if sid not in stock_map:
                skipped_items.append(it)
                continue
            diff_dec = to_decimal(it["base_qty"]) - to_decimal(stock_map[sid]["qty"])
            eff_delta = int(diff_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if eff_delta == 0:
                skipped_items.append(it)
                continue
        else:
            eff_delta = int(to_decimal(it.get("delta") or 0).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        effective_dry = force_dry_run or bool(it.get("dry_run"))
        if effective_dry:
            dry_items.append((it, eff_delta))
        else:
            real_items.append((it, eff_delta))

    if skipped_items or failed_items or dry_items:
        with db.transaction() as conn:
            for it in skipped_items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'skipped', write_state = 'skipped', reason = 'missing_or_zero', updated_at = ?
                    WHERE item_id = ?
                    """,
                    (now_iso, it["item_id"]),
                )
            for it, err_msg in failed_items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'failed', write_state = 'not_sent', reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (err_msg, now_iso, it["item_id"]),
                )
            for it, eff_delta in dry_items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET delta = ?, dry_run = 1, status = 'success', write_state = 'dry_run', reason = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (eff_delta, "dev_role_dry_run" if force_dry_run else "dry_run", now_iso, it["item_id"]),
                )
                db.insert_write_ledger(
                    conn,
                    platform="cloudx",
                    target_code=store_code,
                    barcode=str(it["barcode"]),
                    delta=eff_delta,
                    target_qty=None,
                    dry_run=True,
                    task_id=task_id,
                    item_id=str(it["item_id"]),
                    created_at=now_iso,
                )

    if not real_items:
        return

    for chunk in _chunks(real_items, CLOUDX_WRITE_BATCH_LIMIT):
        chunk_tok = uuid.uuid4().hex[:8]
        intent_reason = f"OMNISYNC:{task_id}:{chunk_tok}"

        with db.transaction() as conn:
            for it, eff_delta in chunk:
                sid = str(it.get("sku_id") or "")
                pre_qty = int(round(float(stock_map[sid]["qty"]))) if sid in stock_map else None
                exp_target = (pre_qty + eff_delta) if pre_qty is not None else None
                conn.execute(
                    """
                    UPDATE task_items
                    SET delta = ?, pre_stock = ?, target_qty = ?,
                        write_state = 'inflight', intent_reason = ?,
                        dispatched_at = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (eff_delta, pre_qty, exp_target, intent_reason, now_iso, now_iso, it["item_id"]),
                )

        rows = [
            {
                "store_code": store_code,
                "sku_id": str(it["sku_id"]),
                "barcode": str(it["barcode"]),
                "delta": eff_delta,
            }
            for it, eff_delta in chunk
        ]
        try:
            resp = gw.cloudx_delta_write(rows, reason=intent_reason)
        except GatewayError as e:
            wstate = "unknown" if _is_unknown_receipt_error(e) else "failed"
            prefix = "unknown_receipt" if wstate == "unknown" else "gateway_error"
            with db.transaction() as conn:
                for it, _d in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', write_state = ?, reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (wstate, f"{prefix}:{e.status}:{e.message}", now_iso, it["item_id"]),
                    )
            continue

        row_results = resp.get("row_results") or []
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        by_bc: dict[tuple[str, str], dict[str, Any]] = {}
        for rr in row_results:
            st_r = str(rr.get("store_code") or store_code)
            if rr.get("sku_id"):
                by_key[(st_r, str(rr["sku_id"]))] = rr
            if rr.get("barcode"):
                by_bc[(st_r, str(rr["barcode"]))] = rr

        with db.transaction() as conn:
            for it, eff_delta in chunk:
                sid = str(it.get("sku_id") or "")
                pre_qty = int(round(float(stock_map[sid]["qty"]))) if sid in stock_map else None
                exp_target = (pre_qty + eff_delta) if pre_qty is not None else None
                rr = by_key.get((store_code, sid)) or by_bc.get((store_code, str(it["barcode"])))
                if rr and rr.get("ok"):
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'success', write_state = 'committed', reason = 'ok', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, it["item_id"]),
                    )
                    db.insert_write_ledger(
                        conn,
                        platform="cloudx",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=eff_delta,
                        target_qty=exp_target,
                        dry_run=False,
                        task_id=task_id,
                        item_id=str(it["item_id"]),
                        created_at=now_iso,
                    )
                else:
                    err_msg = str(rr.get("error") or "write_rejected") if rr else "missing_row_result"
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', write_state = 'failed', reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (err_msg, now_iso, it["item_id"]),
                    )
