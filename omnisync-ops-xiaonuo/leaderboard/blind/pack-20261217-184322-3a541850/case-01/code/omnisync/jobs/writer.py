# -*- coding: utf-8 -*-
"""Shared batched platform writer, SwiftC safe chunker/poison isolation, RiverB guard, and 504 reconciliation."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import time
from typing import Any, Callable

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import (
    CLOUDX_MAX_WRITE_BATCH,
    POLL_PAGE_SIZE,
    REREAD_MAX_RETRIES,
    RIVERB_MAX_QTY,
    RIVERB_MAX_WRITE_BATCH,
    RIVERB_MIN_QTY,
    SWIFTC_MAX_READ_CHARS,
    SWIFTC_MAX_READ_SKUS,
    SWIFTC_MAX_WRITE_BATCH,
    SWIFTC_READ_PAGE_SIZE,
    format_iso,
    parse_iso,
)
from omnisync.db import OmniSyncDB


TRANSIENT_UNKNOWN_STATUSES = frozenset({502, 503, 504, 599})

REREAD_NON_RETRY_KEYWORDS = (
    "请重新登录",
    "数据格式不正确",
    "库存不足",
    "批次品",
    "forbidden",
    "unauthorized",
    "403",
    "400",
    "poison_chunk",
    "超过上限",
    "字符限制",
    "不能超过",
)

REREAD_RETRY_KEYWORDS = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "connection reset",
    "temporarily",
    "502",
    "503",
    "504",
)


def is_batch_managed_flag(value: Any) -> bool:
    """Dynamically determine whether a warehouse-level SKU record has batch/shelf-life management enabled."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "是")
    return False


def clamp_and_round_qty(
    raw_value: Any,
    *,
    min_qty: int = RIVERB_MIN_QTY,
    max_qty: int = RIVERB_MAX_QTY,
) -> int:
    """Strictly reject bool/NaN/Inf, clamp to [min_qty, max_qty] FIRST, then ROUND_HALF_UP to int."""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"invalid quantity value: {raw_value!r}")
    try:
        d = raw_value if isinstance(raw_value, Decimal) else Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"invalid decimal quantity: {raw_value!r}") from e
    if not d.is_finite():
        raise ValueError(f"non-finite quantity: {raw_value!r}")
    lo = Decimal(min_qty)
    hi = Decimal(max_qty)
    if d < lo:
        d = lo
    elif d > hi:
        d = hi
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _to_decimal(val: Any) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid numeric value: {val!r}")
    d = val if isinstance(val, Decimal) else Decimal(str(val).strip())
    if not d.is_finite():
        raise ValueError(f"non-finite numeric value: {val!r}")
    return d


def _is_unknown_receipt_error(err: GatewayError) -> bool:
    if err.status in TRANSIENT_UNKNOWN_STATUSES:
        return True
    if err.kind in ("transient", "uncertain_receipt"):
        return True
    msg = err.message.lower()
    return ("timeout" in msg) or ("504" in msg) or ("connecterror" in msg) or ("reset" in msg) or ("uncertain" in msg)


def is_reread_retryable_error(err: GatewayError) -> bool:
    """Return True ONLY for transient channel jitter on read-only reread calls; False for auth/structural/business errors."""
    if err.status in (400, 401, 403, 404, 422):
        return False
    if err.kind in ("structural", "auth", "business"):
        return False
    msg = err.message.lower()
    for kw in REREAD_NON_RETRY_KEYWORDS:
        if kw in msg:
            return False
    if err.status in (429, 500, 502, 503, 504, 599):
        return True
    if err.kind in ("transient", "uncertain_receipt"):
        return True
    return any(kw in msg for kw in REREAD_RETRY_KEYWORDS)


def call_with_reread_retry(
    fn: Callable[[], Any],
    reread_metrics: dict[str, int] | None = None,
    *,
    max_retries: int = REREAD_MAX_RETRIES,
) -> Any:
    """Execute a read-only reread call with bounded retries (max 2) on transient errors ONLY."""
    retried_this_call = False
    attempt = 0
    while True:
        try:
            res = fn()
            if retried_this_call and reread_metrics is not None:
                reread_metrics["rereadRetryOk"] = reread_metrics.get("rereadRetryOk", 0) + 1
            return res
        except GatewayError as e:
            if attempt < max_retries and is_reread_retryable_error(e):
                attempt += 1
                retried_this_call = True
                if reread_metrics is not None:
                    reread_metrics["rereadRetried"] = reread_metrics.get("rereadRetried", 0) + 1
                time.sleep(0.02 * attempt)
                continue
            raise


def _chunked(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def pack_swiftc_read_chunks(
    sku_ids: list[str],
    *,
    max_count: int = SWIFTC_MAX_READ_SKUS,
    max_chars: int = SWIFTC_MAX_READ_CHARS,
) -> list[list[str]]:
    """Pack unique SKU codes into chunks satisfying count <= 40 AND len(','.join(chunk)) <= 1000."""
    unique = sorted({str(s).strip() for s in sku_ids if str(s).strip()})
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for sku in unique:
        add_len = len(sku) + (1 if cur else 0)
        if cur and (len(cur) >= max_count or cur_len + add_len > max_chars):
            chunks.append(cur)
            cur = [sku]
            cur_len = len(sku)
        else:
            cur.append(sku)
            cur_len += add_len
    if cur:
        chunks.append(cur)
    return chunks


def bulk_read_swiftc_safe(
    gw: GatewayClient,
    store_code: str,
    sku_ids: list[str],
    *,
    reread_metrics: dict[str, int] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Safely bulk-read SwiftC stock with 40-SKU / 1000-char / page_size<=50 chunking,
    binary-split poison SKU isolation on 400 structural errors, and bounded transient retries.

    Returns (by_sku_map, failed_sku_errors). Any SKU in failed_sku_errors MUST be treated
    as failed (NEVER misclassified as missing archive / skipped).
    """
    by_sku: dict[str, dict[str, Any]] = {}
    failed_skus: dict[str, str] = {}
    chunks = pack_swiftc_read_chunks(sku_ids)

    def _query_chunk(chunk: list[str]) -> None:
        if not chunk:
            return
        try:
            resp = call_with_reread_retry(
                lambda: gw.swiftc_bulk_read(store_code, chunk, page_size=SWIFTC_READ_PAGE_SIZE),
                reread_metrics,
            )
            for row in resp.get("items") or []:
                sid = str(row.get("sku_id") or "").strip()
                if sid:
                    by_sku[sid] = row
        except GatewayError as e:
            is_structural = (e.status == 400) or (e.kind == "structural")
            if is_structural and len(chunk) > 1:
                mid = len(chunk) // 2
                _query_chunk(chunk[:mid])
                _query_chunk(chunk[mid:])
            else:
                for sid in chunk:
                    failed_skus[sid] = e.message

    for ch in chunks:
        _query_chunk(ch)
    return by_sku, failed_skus


def _cloudx_flow_delta(flow: dict[str, Any]) -> int | None:
    op = str(flow.get("operate_type") or "").strip().upper()
    try:
        cnt = abs(int(flow.get("moving_cnt") or 0))
    except (TypeError, ValueError):
        return None
    if cnt == 0:
        return None
    if op in {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}:
        return -cnt
    if op in {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}:
        return cnt
    return None


def _reconcile_group_upstream(
    db: OmniSyncDB,
    gw: GatewayClient,
    platform: str,
    target_code: str,
    items: list[dict[str, Any]],
    now: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Reconcile uncertain/in-flight items for one (platform, target_code) via upstream flows + stock."""
    now_iso = format_iso(now)
    sent_times = [parse_iso(str(it["sent_at"])) for it in items if it.get("sent_at")]
    min_dt = min(sent_times + [now]) - timedelta(hours=24)
    max_dt = max(sent_times + [now]) + timedelta(hours=24)

    with db.read() as conn:
        used_flows = {
            str(r["fid"])
            for r in conn.execute(
                """
                SELECT reconciled_flow_id AS fid FROM write_ledger
                 WHERE platform = ? AND reconciled_flow_id IS NOT NULL
                UNION
                SELECT consumed_flow_id AS fid FROM write_ledger
                 WHERE platform = ? AND consumed_flow_id IS NOT NULL
                """,
                (platform, platform),
            ).fetchall()
        }

    # --- Signal A: Upstream flow inspection ---
    flows: list[dict[str, Any]] = []
    flow_query_ok = False
    try:
        if platform == "cloudx":
            for page in range(1, 21):
                resp = gw.cloudx_poll_flows(
                    store_codes=[target_code],
                    start_ts=format_iso(min_dt),
                    end_ts=format_iso(max_dt),
                    page=page,
                    page_size=POLL_PAGE_SIZE,
                )
                batch = resp.get("flows") or []
                flows.extend(batch)
                if not resp.get("has_more") or not batch:
                    break
            flow_query_ok = True
        elif platform == "riverb":
            for page in range(1, 21):
                resp = gw.riverb_poll_flows(
                    warehouse_code=target_code,
                    start_ts=format_iso(min_dt),
                    end_ts=format_iso(max_dt),
                    page=page,
                    page_size=POLL_PAGE_SIZE,
                )
                batch = resp.get("flows") or []
                flows.extend(batch)
                if not resp.get("has_more") or not batch:
                    break
            flow_query_ok = True
        elif platform == "swiftc":
            for page in range(1, 21):
                resp = gw.swiftc_poll_flows(
                    store_codes=[target_code],
                    start_date=min_dt.strftime("%Y-%m-%d"),
                    end_date=max_dt.strftime("%Y-%m-%d"),
                    page=page,
                    page_size=POLL_PAGE_SIZE,
                )
                batch = resp.get("flows") or []
                flows.extend(batch)
                if not resp.get("has_more") or not batch:
                    break
            flow_query_ok = True
    except GatewayError:
        flow_query_ok = False

    confirmed: list[tuple[dict[str, Any], str | None]] = []
    unresolved: list[dict[str, Any]] = []
    claimed_in_pass: set[str] = set()

    for it in items:
        expected_delta = it.get("delta")
        if it.get("target_qty") is not None and it.get("pre_write_qty") is not None:
            try:
                expected_delta = int(
                    (_to_decimal(it["target_qty"]) - _to_decimal(it["pre_write_qty"])).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
            except Exception:
                pass
        tag = str(it.get("write_tag") or "").strip()
        bc = str(it["barcode"])
        sku_id = str(it.get("sku_id") or "")
        matched_fid: str | None = None

        if flow_query_ok:
            if tag and platform in ("cloudx", "riverb"):
                for f in flows:
                    fid = str(f.get("flow_id") or "")
                    if not fid or fid in claimed_in_pass:
                        continue
                    f_tgt = str(f.get("store_code" if platform == "cloudx" else "warehouse_code") or "")
                    if f_tgt and f_tgt != target_code:
                        continue
                    f_bc = str(f.get("barcode") or "")
                    f_sku = str(f.get("sku_id") or "")
                    if f_bc != bc and (not sku_id or f_sku != sku_id):
                        continue
                    text = str(f.get("remark" if platform == "cloudx" else "reason") or "")
                    if tag in text:
                        matched_fid = fid
                        break

            if matched_fid is None and expected_delta is not None:
                for f in flows:
                    fid = str(f.get("flow_id") or "")
                    if not fid or fid in used_flows or fid in claimed_in_pass:
                        continue
                    f_tgt = str(f.get("warehouse_code" if platform == "riverb" else "store_code") or "")
                    if f_tgt and f_tgt != target_code:
                        continue
                    f_bc = str(f.get("barcode") or "")
                    f_sku = str(f.get("sku_id") or "")
                    if f_bc != bc and (not sku_id or f_sku != sku_id):
                        continue

                    if platform == "cloudx":
                        op = str(f.get("operator") or "").strip()
                        rem = str(f.get("remark") or "")
                        if op != "omnisync_bot" and "OMNISYNC:" not in rem.upper():
                            continue
                        if _cloudx_flow_delta(f) == int(expected_delta):
                            matched_fid = fid
                            break
                    elif platform == "riverb":
                        op = str(f.get("operator") or "").strip()
                        reas = str(f.get("reason") or "")
                        if op != "omnisync_bot" and "OMNISYNC:" not in reas.upper():
                            continue
                        try:
                            fdelta = int(f.get("change_qty") or 0)
                        except (TypeError, ValueError):
                            continue
                        if fdelta == int(expected_delta):
                            matched_fid = fid
                            break
                    elif platform == "swiftc":
                        op = str(f.get("operator") or "").strip()
                        try:
                            uid = int(f.get("operator_uid")) if f.get("operator_uid") is not None else -1
                            ftype = int(f.get("flow_type") or -1)
                            fdelta = int(f.get("change_num") or 0)
                        except (TypeError, ValueError):
                            continue
                        if (op == "omnisync_bot" or uid == 90001) and ftype in {151, 203, 253} and fdelta == int(expected_delta):
                            matched_fid = fid
                            break

        if matched_fid is not None:
            claimed_in_pass.add(matched_fid)
            confirmed.append((it, matched_fid))
        else:
            unresolved.append(it)

    # --- Signal B: Upstream stock state comparison ---
    not_applied: list[dict[str, Any]] = []
    still_unknown: list[dict[str, Any]] = []
    if unresolved:
        stock_by_sku: dict[str, Decimal] = {}
        stock_by_bc: dict[str, Decimal] = {}
        stock_read_ok = False
        try:
            if platform == "cloudx":
                resp = gw.cloudx_read_stock(target_code)
                for r in resp.get("items") or []:
                    qty = _to_decimal(r["qty"])
                    if r.get("sku_id"):
                        stock_by_sku[str(r["sku_id"])] = qty
                    if r.get("barcode"):
                        stock_by_bc[str(r["barcode"])] = qty
                stock_read_ok = True
            elif platform == "riverb":
                sku_ids = sorted({str(it["sku_id"]) for it in unresolved if it.get("sku_id")})
                if sku_ids:
                    resp = gw.riverb_read_stock(target_code, sku_ids)
                    for r in resp.get("items") or []:
                        qty = _to_decimal(r["qty"])
                        if r.get("sku_id"):
                            stock_by_sku[str(r["sku_id"])] = qty
                        if r.get("barcode"):
                            stock_by_bc[str(r["barcode"])] = qty
                stock_read_ok = True
            elif platform == "swiftc":
                sku_ids = sorted({str(it["sku_id"]) for it in unresolved if it.get("sku_id")})
                if sku_ids:
                    rows_map, failed_map = bulk_read_swiftc_safe(gw, target_code, sku_ids)
                    for sid, r in rows_map.items():
                        qty = _to_decimal(r["qty"])
                        stock_by_sku[sid] = qty
                        if r.get("barcode"):
                            stock_by_bc[str(r["barcode"])] = qty
                    stock_read_ok = len(failed_map) < len(sku_ids)
                else:
                    stock_read_ok = True
        except (GatewayError, ValueError):
            stock_read_ok = False

        for it in unresolved:
            if not stock_read_ok and not flow_query_ok:
                still_unknown.append(it)
                continue
            cur_qty: Decimal | None = None
            if stock_read_ok:
                sid = str(it.get("sku_id") or "")
                if sid and sid in stock_by_sku:
                    cur_qty = stock_by_sku[sid]
                elif str(it["barcode"]) in stock_by_bc:
                    cur_qty = stock_by_bc[str(it["barcode"])]
            pre_qty = it.get("pre_write_qty")
            tgt_qty = it.get("target_qty")
            if (
                cur_qty is not None
                and pre_qty is not None
                and tgt_qty is not None
                and _to_decimal(tgt_qty) != _to_decimal(pre_qty)
                and cur_qty == _to_decimal(tgt_qty)
            ):
                confirmed.append((it, None))
            else:
                not_applied.append(it)

    if confirmed:
        with db.transaction() as conn:
            for it, matched_fid in confirmed:
                actual_delta = it.get("delta")
                if it.get("target_qty") is not None and it.get("pre_write_qty") is not None:
                    try:
                        actual_delta = int(
                            (_to_decimal(it["target_qty"]) - _to_decimal(it["pre_write_qty"])).quantize(
                                Decimal("1"), rounding=ROUND_HALF_UP
                            )
                        )
                    except Exception:
                        pass
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'success',
                           uncertain = 0,
                           reason = 'reconciled_already_applied',
                           updated_at = ?
                     WHERE item_id = ?
                    """,
                    (now_iso, it["item_id"]),
                )
                db.record_write_ledger(
                    conn,
                    platform=platform,
                    target_code=target_code,
                    barcode=str(it["barcode"]),
                    delta=actual_delta,
                    target_qty=it.get("target_qty"),
                    dry_run=False,
                    task_id=str(it["task_id"]),
                    item_id=str(it["item_id"]),
                    now_iso=now_iso,
                    reconciled_flow_id=matched_fid,
                )
                if matched_fid is not None:
                    already_seen = conn.execute(
                        "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?",
                        (platform, matched_fid),
                    ).fetchone()
                    if already_seen is not None:
                        conn.execute(
                            """
                            UPDATE write_ledger
                               SET consumed = 1, consumed_flow_id = ?
                             WHERE task_id = ? AND item_id = ? AND consumed = 0
                            """,
                            (matched_fid, str(it["task_id"]), str(it["item_id"])),
                        )

    return [it for it, _ in confirmed], not_applied, still_unknown


def _execute_riverb_target(
    db: OmniSyncDB,
    gw: GatewayClient,
    task_id: str,
    task_type: str,
    target_code: str,
    items: list[dict[str, Any]],
    allowlist: set[str],
    global_dry_run: bool,
    force_dry_run: bool,
    now_iso: str,
    reread_metrics: dict[str, int] | None,
) -> None:
    sku_ids = sorted({str(it["sku_id"]) for it in items if it.get("sku_id")})
    try:
        resp = call_with_reread_retry(
            lambda: gw.riverb_read_stock(target_code, sku_ids),
            reread_metrics,
        )
    except GatewayError as e:
        with db.transaction() as conn:
            for it in items:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'failed', uncertain = 0, reason = ?, updated_at = ?
                     WHERE item_id = ?
                    """,
                    (f"reread_failed:{e.message}", now_iso, it["item_id"]),
                )
        return

    by_sku: dict[str, dict[str, Any]] = {}
    by_bc: dict[str, dict[str, Any]] = {}
    for row in resp.get("items") or []:
        if row.get("sku_id"):
            by_sku[str(row["sku_id"])] = row
        if row.get("barcode"):
            by_bc[str(row["barcode"])] = row

    to_real_write: list[tuple[dict[str, Any], str, int, int]] = []  # (item, cur_str, actual_delta, target_qty)
    dry_records: list[tuple[dict[str, Any], str, int, int]] = []
    terminal_records: list[tuple[dict[str, Any], str, str]] = []  # (item, status, reason)

    for it in items:
        cur_row = by_sku.get(str(it.get("sku_id") or "")) or by_bc.get(str(it["barcode"]))
        if cur_row is None:
            if task_type == "calibration":
                terminal_records.append((it, "failed", "reread_missing_sku"))
            else:
                terminal_records.append((it, "skipped", "missing_warehouse_archive"))
            continue

        # INC-03 RULE 1: Check per-warehouse is_batch_managed DYNAMICALLY FIRST before any qty rounding/clamping!
        # NEVER persist/blacklist locally so turning off batch management restores sync immediately.
        if is_batch_managed_flag(cur_row.get("is_batch_managed")):
            terminal_records.append((it, "skipped", "batch_managed_skipped"))
            continue

        # INC-03 RULE 2: Decimal drift math + clamp [0, 99999] FIRST + commercial ROUND_HALF_UP to int
        try:
            cur_dec = _to_decimal(cur_row["qty"])
            if task_type == "calibration" and it.get("base_qty") is not None:
                if it.get("snapshot_cur") is not None:
                    raw_target = _to_decimal(it["base_qty"]) + (cur_dec - _to_decimal(it["snapshot_cur"]))
                else:
                    raw_target = _to_decimal(it["base_qty"])
            else:
                raw_target = cur_dec + _to_decimal(it["delta"] or 0)
            target_qty = clamp_and_round_qty(raw_target, min_qty=RIVERB_MIN_QTY, max_qty=RIVERB_MAX_QTY)
        except ValueError as e:
            terminal_records.append((it, "failed", f"invalid_qty:{e}"))
            continue

        if Decimal(target_qty) == cur_dec:
            terminal_records.append((it, "skipped", "no_change_needed"))
            continue

        actual_delta = int((Decimal(target_qty) - cur_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        cur_val_stored = int(cur_dec) if cur_dec == cur_dec.to_integral_value() else float(cur_dec)
        is_dry = force_dry_run or global_dry_run or (str(it["barcode"]) not in allowlist)
        if is_dry:
            dry_records.append((it, cur_val_stored, actual_delta, target_qty))
        else:
            to_real_write.append((it, cur_val_stored, actual_delta, target_qty))

    if terminal_records or dry_records:
        with db.transaction() as conn:
            for it, st, reas in terminal_records:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = ?, uncertain = 0, reason = ?, updated_at = ?
                     WHERE item_id = ?
                    """,
                    (st, reas, now_iso, it["item_id"]),
                )
            for it, cur_stored, actual_delta, target_qty in dry_records:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'success',
                           dry_run = 1,
                           uncertain = 0,
                           delta = ?,
                           pre_write_qty = ?,
                           target_qty = ?,
                           reason = ?,
                           updated_at = ?
                     WHERE item_id = ?
                    """,
                    (
                        actual_delta,
                        cur_stored,
                        target_qty,
                        "dev_role_dry_run" if force_dry_run else "dry_run",
                        now_iso,
                        it["item_id"],
                    ),
                )
                db.record_write_ledger(
                    conn,
                    platform="riverb",
                    target_code=target_code,
                    barcode=str(it["barcode"]),
                    delta=actual_delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=str(it["item_id"]),
                    now_iso=now_iso,
                )

    for chunk_idx, chunk in enumerate(_chunked(to_real_write, RIVERB_MAX_WRITE_BATCH)):
        attempt = max(int(it.get("attempt_count") or 0) for it, _, _, _ in chunk) + 1
        write_tag = f"OMNISYNC:{task_id}:rb:{target_code}:{attempt}:{chunk_idx}"
        with db.transaction() as conn:
            for it, cur_stored, actual_delta, target_qty in chunk:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'in_flight',
                           dry_run = 0,
                           uncertain = 1,
                           delta = ?,
                           pre_write_qty = ?,
                           target_qty = ?,
                           write_tag = ?,
                           sent_at = ?,
                           attempt_count = attempt_count + 1,
                           updated_at = ?
                     WHERE item_id = ?
                    """,
                    (actual_delta, cur_stored, target_qty, write_tag, now_iso, now_iso, it["item_id"]),
                )

        rows_payload = [
            {
                "warehouse_code": target_code,
                "sku_id": str(it["sku_id"]),
                "barcode": str(it["barcode"]),
                "target_qty": target_qty,
            }
            for it, _, _, target_qty in chunk
        ]
        try:
            resp = gw.riverb_abs_write(rows_payload, reason=write_tag, operator="omnisync_bot")
        except GatewayError as e:
            unk = _is_unknown_receipt_error(e)
            prefix = "unknown_receipt" if unk else "gateway_error"
            with db.transaction() as conn:
                for it, _, _, _ in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'failed',
                               uncertain = ?,
                               reason = ?,
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (1 if unk else 0, f"{prefix}:{e.status}:{e.message}", now_iso, it["item_id"]),
                    )
            continue

        rr_by_sku: dict[tuple[str, str], dict[str, Any]] = {}
        rr_by_bc: dict[tuple[str, str], dict[str, Any]] = {}
        for r in resp.get("row_results") or []:
            wh = str(r.get("warehouse_code") or target_code)
            if r.get("sku_id"):
                rr_by_sku[(wh, str(r["sku_id"]))] = r
            if r.get("barcode"):
                rr_by_bc[(wh, str(r["barcode"]))] = r

        with db.transaction() as conn:
            for it, _, actual_delta, target_qty in chunk:
                res_row = rr_by_sku.get((target_code, str(it["sku_id"]))) or rr_by_bc.get((target_code, str(it["barcode"])))
                if res_row is not None and res_row.get("ok"):
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'success',
                               uncertain = 0,
                               reason = 'ok',
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (now_iso, it["item_id"]),
                    )
                    db.record_write_ledger(
                        conn,
                        platform="riverb",
                        target_code=target_code,
                        barcode=str(it["barcode"]),
                        delta=actual_delta,
                        target_qty=target_qty,
                        dry_run=False,
                        task_id=task_id,
                        item_id=str(it["item_id"]),
                        now_iso=now_iso,
                    )
                else:
                    err_msg = str(res_row.get("error")) if res_row and res_row.get("error") else "row_write_failed"
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'failed',
                               uncertain = 0,
                               reason = ?,
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (err_msg, now_iso, it["item_id"]),
                    )


def _execute_swiftc_target(
    db: OmniSyncDB,
    gw: GatewayClient,
    task_id: str,
    task_type: str,
    target_code: str,
    items: list[dict[str, Any]],
    allowlist: set[str],
    global_dry_run: bool,
    force_dry_run: bool,
    now_iso: str,
    reread_metrics: dict[str, int] | None,
) -> None:
    sku_ids = sorted({str(it["sku_id"]) for it in items if it.get("sku_id")})
    by_sku, failed_skus = bulk_read_swiftc_safe(
        gw, target_code, sku_ids, reread_metrics=reread_metrics
    )
    by_bc = {str(r["barcode"]): r for r in by_sku.values() if r.get("barcode")}

    to_real_write: list[tuple[dict[str, Any], int, int, int, str]] = []
    dry_records: list[tuple[dict[str, Any], int, int, int]] = []
    terminal_records: list[tuple[dict[str, Any], str, str]] = []

    for it in items:
        sid = str(it.get("sku_id") or "")
        # INC-02: Any SKU whose bulk-read chunk failed (poison 400 or dead-store 503) MUST be marked failed, NEVER skipped!
        if sid in failed_skus:
            terminal_records.append((it, "failed", f"reread_failed:{failed_skus[sid]}"))
            continue

        cur_row = by_sku.get(sid) or by_bc.get(str(it["barcode"]))
        if cur_row is None:
            if task_type == "calibration":
                terminal_records.append((it, "failed", "reread_missing_sku"))
            else:
                terminal_records.append((it, "skipped", "missing_store_archive"))
            continue

        try:
            cur_dec = _to_decimal(cur_row["qty"])
            spu_id = str(it.get("spu_id") or cur_row.get("spu_id") or "")
            if task_type == "calibration" and it.get("base_qty") is not None:
                if it.get("snapshot_cur") is not None:
                    raw_target = _to_decimal(it["base_qty"]) + (cur_dec - _to_decimal(it["snapshot_cur"]))
                else:
                    raw_target = _to_decimal(it["base_qty"])
            else:
                raw_target = cur_dec + _to_decimal(it["delta"] or 0)
            target_qty = int(raw_target.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except ValueError as e:
            terminal_records.append((it, "failed", f"invalid_qty:{e}"))
            continue

        cur_qty = int(cur_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        actual_delta = target_qty - cur_qty
        if actual_delta == 0 and Decimal(target_qty) == cur_dec:
            terminal_records.append((it, "skipped", "no_change_needed"))
            continue

        is_dry = force_dry_run or global_dry_run or (str(it["barcode"]) not in allowlist)
        if is_dry:
            dry_records.append((it, cur_qty, actual_delta, target_qty))
        else:
            to_real_write.append((it, cur_qty, actual_delta, target_qty, spu_id))

    if terminal_records or dry_records:
        with db.transaction() as conn:
            for it, st, reas in terminal_records:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = ?, uncertain = 0, reason = ?, updated_at = ?
                     WHERE item_id = ?
                    """,
                    (st, reas, now_iso, it["item_id"]),
                )
            for it, cur_qty, actual_delta, target_qty in dry_records:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'success',
                           dry_run = 1,
                           uncertain = 0,
                           delta = ?,
                           pre_write_qty = ?,
                           target_qty = ?,
                           reason = ?,
                           updated_at = ?
                     WHERE item_id = ?
                    """,
                    (
                        actual_delta,
                        cur_qty,
                        target_qty,
                        "dev_role_dry_run" if force_dry_run else "dry_run",
                        now_iso,
                        it["item_id"],
                    ),
                )
                db.record_write_ledger(
                    conn,
                    platform="swiftc",
                    target_code=target_code,
                    barcode=str(it["barcode"]),
                    delta=actual_delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=str(it["item_id"]),
                    now_iso=now_iso,
                )

    for chunk_idx, chunk in enumerate(_chunked(to_real_write, SWIFTC_MAX_WRITE_BATCH)):
        attempt = max(int(it.get("attempt_count") or 0) for it, _, _, _, _ in chunk) + 1
        write_tag = f"OMNISYNC:{task_id}:sc:{target_code}:{attempt}:{chunk_idx}"
        with db.transaction() as conn:
            for it, cur_qty, actual_delta, target_qty, spu_id in chunk:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'in_flight',
                           dry_run = 0,
                           uncertain = 1,
                           delta = ?,
                           pre_write_qty = ?,
                           target_qty = ?,
                           spu_id = ?,
                           write_tag = ?,
                           sent_at = ?,
                           attempt_count = attempt_count + 1,
                           updated_at = ?
                     WHERE item_id = ?
                    """,
                    (actual_delta, cur_qty, target_qty, spu_id, write_tag, now_iso, now_iso, it["item_id"]),
                )

        rows_payload = [
            {
                "store_code": target_code,
                "sku_id": str(it["sku_id"]),
                "spu_id": spu_id,
                "barcode": str(it["barcode"]),
                "target_qty": target_qty,
            }
            for it, _, _, target_qty, spu_id in chunk
        ]
        try:
            resp = gw.swiftc_abs_write(rows_payload, operator="omnisync_bot", operator_uid=90001)
        except GatewayError as e:
            unk = _is_unknown_receipt_error(e)
            prefix = "unknown_receipt" if unk else "gateway_error"
            with db.transaction() as conn:
                for it, _, _, _, _ in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'failed',
                               uncertain = ?,
                               reason = ?,
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (1 if unk else 0, f"{prefix}:{e.status}:{e.message}", now_iso, it["item_id"]),
                    )
            continue

        rr_by_sku: dict[tuple[str, str], dict[str, Any]] = {}
        rr_by_bc: dict[tuple[str, str], dict[str, Any]] = {}
        for r in resp.get("row_results") or []:
            st = str(r.get("store_code") or target_code)
            if r.get("sku_id"):
                rr_by_sku[(st, str(r["sku_id"]))] = r
            if r.get("barcode"):
                rr_by_bc[(st, str(r["barcode"]))] = r

        with db.transaction() as conn:
            for it, _, actual_delta, target_qty, _ in chunk:
                res_row = rr_by_sku.get((target_code, str(it["sku_id"]))) or rr_by_bc.get((target_code, str(it["barcode"])))
                if res_row is not None and res_row.get("ok"):
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'success',
                               uncertain = 0,
                               reason = 'ok',
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (now_iso, it["item_id"]),
                    )
                    db.record_write_ledger(
                        conn,
                        platform="swiftc",
                        target_code=target_code,
                        barcode=str(it["barcode"]),
                        delta=actual_delta,
                        target_qty=target_qty,
                        dry_run=False,
                        task_id=task_id,
                        item_id=str(it["item_id"]),
                        now_iso=now_iso,
                    )
                else:
                    err_msg = str(res_row.get("error")) if res_row and res_row.get("error") else "row_write_failed"
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'failed',
                               uncertain = 0,
                               reason = ?,
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (err_msg, now_iso, it["item_id"]),
                    )


def _execute_cloudx_target(
    db: OmniSyncDB,
    gw: GatewayClient,
    task_id: str,
    target_code: str,
    items: list[dict[str, Any]],
    allowlist: set[str],
    global_dry_run: bool,
    force_dry_run: bool,
    now_iso: str,
) -> None:
    pre_by_sku: dict[str, int] = {}
    pre_by_bc: dict[str, int] = {}
    try:
        resp = gw.cloudx_read_stock(target_code)
        for r in resp.get("items") or []:
            qty = int(_to_decimal(r["qty"]).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if r.get("sku_id"):
                pre_by_sku[str(r["sku_id"])] = qty
            if r.get("barcode"):
                pre_by_bc[str(r["barcode"])] = qty
    except (GatewayError, ValueError):
        pass

    to_real_write: list[tuple[dict[str, Any], int | None, int, int | None]] = []
    dry_records: list[tuple[dict[str, Any], int | None, int, int | None]] = []
    skipped_records: list[tuple[dict[str, Any], str]] = []

    for it in items:
        cur_qty: int | None = pre_by_sku.get(str(it.get("sku_id") or ""))
        if cur_qty is None:
            cur_qty = pre_by_bc.get(str(it["barcode"]))
        if cur_qty is None and it.get("pre_write_qty") is not None:
            cur_qty = int(it["pre_write_qty"])
        if it.get("delta") is not None:
            actual_delta = int(it["delta"])
        elif it.get("base_qty") is not None and cur_qty is not None:
            actual_delta = int(_to_decimal(it["base_qty"]).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) - cur_qty
        else:
            actual_delta = 0
        if actual_delta == 0:
            skipped_records.append((it, "no_change_needed"))
            continue
        target_qty = (cur_qty + actual_delta) if cur_qty is not None else it.get("target_qty")

        is_dry = force_dry_run or global_dry_run or (str(it["barcode"]) not in allowlist)
        if is_dry:
            dry_records.append((it, cur_qty, actual_delta, target_qty))
        else:
            to_real_write.append((it, cur_qty, actual_delta, target_qty))

    if skipped_records or dry_records:
        with db.transaction() as conn:
            for it, reas in skipped_records:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'skipped', uncertain = 0, reason = ?, updated_at = ?
                     WHERE item_id = ?
                    """,
                    (reas, now_iso, it["item_id"]),
                )
            for it, cur_qty, actual_delta, target_qty in dry_records:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'success',
                           dry_run = 1,
                           uncertain = 0,
                           delta = ?,
                           pre_write_qty = ?,
                           target_qty = ?,
                           reason = ?,
                           updated_at = ?
                     WHERE item_id = ?
                    """,
                    (
                        actual_delta,
                        cur_qty,
                        target_qty,
                        "dev_role_dry_run" if force_dry_run else "dry_run",
                        now_iso,
                        it["item_id"],
                    ),
                )
                db.record_write_ledger(
                    conn,
                    platform="cloudx",
                    target_code=target_code,
                    barcode=str(it["barcode"]),
                    delta=actual_delta,
                    target_qty=target_qty,
                    dry_run=True,
                    task_id=task_id,
                    item_id=str(it["item_id"]),
                    now_iso=now_iso,
                )

    for chunk_idx, chunk in enumerate(_chunked(to_real_write, CLOUDX_MAX_WRITE_BATCH)):
        attempt = max(int(it.get("attempt_count") or 0) for it, _, _, _ in chunk) + 1
        write_tag = f"OMNISYNC:{task_id}:cx:{target_code}:{attempt}:{chunk_idx}"
        with db.transaction() as conn:
            for it, cur_qty, actual_delta, target_qty in chunk:
                conn.execute(
                    """
                    UPDATE task_items
                       SET status = 'in_flight',
                           dry_run = 0,
                           uncertain = 1,
                           delta = ?,
                           pre_write_qty = ?,
                           target_qty = ?,
                           write_tag = ?,
                           sent_at = ?,
                           attempt_count = attempt_count + 1,
                           updated_at = ?
                     WHERE item_id = ?
                    """,
                    (actual_delta, cur_qty, target_qty, write_tag, now_iso, now_iso, it["item_id"]),
                )

        rows_payload = [
            {
                "store_code": target_code,
                "sku_id": str(it["sku_id"]),
                "barcode": str(it["barcode"]),
                "delta": actual_delta,
            }
            for it, _, actual_delta, _ in chunk
        ]
        try:
            resp = gw.cloudx_delta_write(rows_payload, reason=write_tag)
        except GatewayError as e:
            unk = _is_unknown_receipt_error(e)
            prefix = "unknown_receipt" if unk else "gateway_error"
            with db.transaction() as conn:
                for it, _, _, _ in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'failed',
                               uncertain = ?,
                               reason = ?,
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (1 if unk else 0, f"{prefix}:{e.status}:{e.message}", now_iso, it["item_id"]),
                    )
            continue

        rr_by_sku: dict[tuple[str, str], dict[str, Any]] = {}
        rr_by_bc: dict[tuple[str, str], dict[str, Any]] = {}
        for r in resp.get("row_results") or []:
            st = str(r.get("store_code") or target_code)
            if r.get("sku_id"):
                rr_by_sku[(st, str(r["sku_id"]))] = r
            if r.get("barcode"):
                rr_by_bc[(st, str(r["barcode"]))] = r

        with db.transaction() as conn:
            for it, _, actual_delta, target_qty in chunk:
                res_row = rr_by_sku.get((target_code, str(it["sku_id"]))) or rr_by_bc.get((target_code, str(it["barcode"])))
                if res_row is not None and res_row.get("ok"):
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'success',
                               uncertain = 0,
                               reason = 'ok',
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (now_iso, it["item_id"]),
                    )
                    db.record_write_ledger(
                        conn,
                        platform="cloudx",
                        target_code=target_code,
                        barcode=str(it["barcode"]),
                        delta=actual_delta,
                        target_qty=target_qty,
                        dry_run=False,
                        task_id=task_id,
                        item_id=str(it["item_id"]),
                        now_iso=now_iso,
                    )
                else:
                    err_msg = str(res_row.get("error")) if res_row and res_row.get("error") else "row_write_failed"
                    conn.execute(
                        """
                        UPDATE task_items
                           SET status = 'failed',
                               uncertain = 0,
                               reason = ?,
                               updated_at = ?
                         WHERE item_id = ?
                        """,
                        (err_msg, now_iso, it["item_id"]),
                    )


def execute_task_items(
    db: OmniSyncDB,
    gw: GatewayClient,
    task_id: str,
    task_type: str,
    items: list[dict[str, Any]],
    now: datetime,
    *,
    force_dry_run: bool = False,
    reread_metrics: dict[str, int] | None = None,
    deadline: float | None = None,
    deferred_targets_out: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Reconcile any uncertain/in-flight items and batch-execute ready items grouped by (platform, target_code)."""
    now_iso = format_iso(now)
    cfg = db.get_config()
    global_dry_run = bool(cfg["dry_run"])
    allowlist = db.get_allowlist_set()

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in items:
        key = (str(it["platform"]), str(it["target_code"]))
        grouped.setdefault(key, []).append(it)

    for (platform, target_code), group_items in grouped.items():
        if deadline is not None and time.monotonic() >= deadline:
            if deferred_targets_out is not None:
                deferred_targets_out.append((platform, target_code))
            with db.transaction() as conn:
                for it in group_items:
                    if it["status"] == "pending":
                        conn.execute(
                            """
                            UPDATE task_items
                               SET status = 'skipped', uncertain = 0, reason = 'budget_deferred', updated_at = ?
                             WHERE item_id = ?
                            """,
                            (now_iso, it["item_id"]),
                        )
            continue

        uncertain_items = [
            it for it in group_items
            if it["status"] == "in_flight" or (it["status"] == "failed" and bool(it.get("uncertain")))
        ]
        normal_items = [
            it for it in group_items
            if it not in uncertain_items and it["status"] in ("pending", "failed")
        ]

        if uncertain_items:
            _, not_applied, still_unknown = _reconcile_group_upstream(
                db, gw, platform, target_code, uncertain_items, now
            )
            if still_unknown:
                with db.transaction() as conn:
                    for it in still_unknown:
                        conn.execute(
                            """
                            UPDATE task_items
                               SET status = 'failed',
                                   uncertain = 1,
                                   reason = 'reconcile_upstream_unreachable',
                                   updated_at = ?
                             WHERE item_id = ?
                            """,
                            (now_iso, it["item_id"]),
                        )
            normal_items.extend(not_applied)

        if not normal_items:
            continue

        if platform == "riverb":
            _execute_riverb_target(
                db, gw, task_id, task_type, target_code, normal_items,
                allowlist, global_dry_run, force_dry_run, now_iso, reread_metrics,
            )
        elif platform == "swiftc":
            _execute_swiftc_target(
                db, gw, task_id, task_type, target_code, normal_items,
                allowlist, global_dry_run, force_dry_run, now_iso, reread_metrics,
            )
        elif platform == "cloudx":
            _execute_cloudx_target(
                db, gw, task_id, target_code, normal_items,
                allowlist, global_dry_run, force_dry_run, now_iso,
            )

    with db.transaction() as conn:
        return db.recompute_task_summary(conn, task_id, now_iso)
