# -*- coding: utf-8 -*-
"""公共合批读写、在途写意图（write_intents）与 504/中断幂等对账引擎。"""
from __future__ import annotations

from datetime import datetime, timedelta
import time
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError

from ..config import (
    BOT_OPERATOR,
    BOT_UID,
    ECHO_PREFIX,
    RIVERB_MAX_BATCH,
    SWIFTC_ECHO_TYPES,
    SWIFTC_MAX_CHUNK_CHARS,
    SWIFTC_MAX_CHUNK_SKUS,
    SWIFTC_READ_PAGE_SIZE,
    fmt_date,
    fmt_ts,
    parse_ts,
    safe_int,
    shift_sec,
)
from ..db import Database
from .poll import _normalize_cloudx_flow, _normalize_riverb_flow, _normalize_swiftc_flow

NON_RETRYABLE_TOKENS: tuple[str, ...] = (
    "请重新登录",
    "数据格式不正确",
    "库存不足",
    "批次品",
    "forbidden",
    "unauthorized",
    "403",
    "401",
    "400",
    "dev_role_write_blocked",
)

REREAD_RETRY_TOKENS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "disconnect",
    "reset",
)


def chunked(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def split_swiftc_chunks(
    sku_ids: list[str],
    *,
    max_skus: int = SWIFTC_MAX_CHUNK_SKUS,
    max_chars: int = SWIFTC_MAX_CHUNK_CHARS,
) -> list[list[str]]:
    """按数量 (<=40) 与逗号拼接总字符数 (<=1000) 双重约束切分捷通批量读分片。"""
    unique_skus = list(dict.fromkeys([s for s in sku_ids if s]))
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_chars = 0
    for sku in unique_skus:
        add_len = len(sku) if not cur else (len(sku) + 1)
        if cur and (len(cur) >= max_skus or cur_chars + add_len > max_chars):
            chunks.append(cur)
            cur = [sku]
            cur_chars = len(sku)
        else:
            cur.append(sku)
            cur_chars += add_len
    if cur:
        chunks.append(cur)
    return chunks


def is_auth_or_non_retryable_error(exc: GatewayError) -> bool:
    if exc.status in (400, 401, 403, 404, 422):
        return True
    if exc.kind in ("structural", "auth", "business"):
        return True
    msg = exc.message.lower()
    return any(tok in msg for tok in NON_RETRYABLE_TOKENS)


def is_reread_retryable(exc: GatewayError) -> bool:
    """判定只读重读异常是否属于可退避重试的瞬态通道抖动（400/401/403 零重试）。"""
    if is_auth_or_non_retryable_error(exc):
        return False
    if exc.status >= 500 or exc.kind == "transient":
        return True
    msg = exc.message.lower()
    return any(tok in msg for tok in REREAD_RETRY_TOKENS)


def _is_poison_chunk_error(exc: GatewayError) -> bool:
    """判定是否为单分片结构性拒收（如含非法格式 SKU 的 400），而非鉴权失败或 5xx 断连。"""
    if exc.status in (401, 403):
        return False
    msg = exc.message.lower()
    if any(k in msg for k in ("请重新登录", "forbidden", "unauthorized")):
        return False
    return exc.status == 400 or "poison" in msg or "非法格式" in msg


def is_unknown_outcome_error(exc: GatewayError) -> bool:
    """判定网关写异常是否属于回执未知（上游可能已完成落账，须先对账严禁盲重发）。"""
    if exc.status in (400, 401, 403, 404, 422):
        return False
    if exc.kind == "uncertain_receipt" or exc.status >= 500:
        return True
    msg = exc.message.lower()
    if any(k in msg for k in ("timeout", "504", "502", "503", "disconnect", "reset", "connecterror", "readerror", "remoteprotocolerror", "结果文件无法下载")):
        return True
    return exc.kind == "transient"


def _call_with_transient_retry(
    fn: Any,
    *,
    max_retries: int = 2,
    retry_stats: dict[str, int] | None = None,
) -> Any:
    """对只读重读执行有界瞬态重试（最多 2 次），结构/鉴权错误零重试立即抛出。"""
    retried = False
    for attempt in range(max_retries + 1):
        try:
            val = fn()
            if retried and retry_stats is not None:
                retry_stats["retry_ok"] = retry_stats.get("retry_ok", 0) + 1
            return val
        except GatewayError as e:
            if attempt < max_retries and is_reread_retryable(e):
                if not retried:
                    retried = True
                    if retry_stats is not None:
                        retry_stats["retried"] = retry_stats.get("retried", 0) + 1
                time.sleep(0.05 * (attempt + 1))
                continue
            raise


def batch_read_riverb_stock(
    gw: GatewayClient,
    warehouse_code: str,
    sku_ids: list[str],
    *,
    retry_stats: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """按仓批量实时读百川库存（单批 <= 500，瞬态故障最多重试 2 次），返回 {sku_id: item}。"""
    unique_skus = list(dict.fromkeys([s for s in sku_ids if s]))
    result: dict[str, dict[str, Any]] = {}
    if not unique_skus:
        return result
    for batch in chunked(unique_skus, RIVERB_MAX_BATCH):
        res = _call_with_transient_retry(
            lambda b=batch: gw.riverb_read_stock(warehouse_code, b),
            max_retries=2,
            retry_stats=retry_stats,
        )
        for item in res.get("items") or []:
            sku = str(item.get("sku_id") or "").strip()
            if sku:
                result[sku] = item
    return result


def batch_read_swiftc_stock(
    gw: GatewayClient,
    store_code: str,
    sku_ids: list[str],
    *,
    retry_stats: dict[str, int] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """按店批量读捷通库存（<=40 SKU、<=1000 字符、page_size<=50），支持毒片二分隔离与瞬态重试。"""
    items_map: dict[str, dict[str, Any]] = {}
    failed_skus: dict[str, str] = {}
    chunks = split_swiftc_chunks(sku_ids)
    if not chunks:
        return items_map, failed_skus

    def _read_chunk(chunk: list[str]) -> bool:
        if not chunk:
            return True
        ps = min(SWIFTC_READ_PAGE_SIZE, max(1, len(chunk)))
        try:
            res = _call_with_transient_retry(
                lambda c=chunk, p=ps: gw.swiftc_bulk_read(store_code, c, page_size=p),
                max_retries=2,
                retry_stats=retry_stats,
            )
            for item in res.get("items") or []:
                sku = str(item.get("sku_id") or "").strip()
                if sku:
                    items_map[sku] = item
            return True
        except GatewayError as e:
            if e.status in (401, 403) or any(k in e.message.lower() for k in ("请重新登录", "forbidden", "unauthorized")):
                err = f"auth_failed: HTTP {e.status} {e.message}"
                for s in chunk:
                    failed_skus[s] = err
                return False
            if _is_poison_chunk_error(e):
                if len(chunk) == 1:
                    failed_skus[chunk[0]] = f"poison_sku: HTTP {e.status} {e.message}"
                    return True
                mid = len(chunk) // 2
                ok_left = _read_chunk(chunk[:mid])
                if not ok_left:
                    for s in chunk[mid:]:
                        failed_skus[s] = "auth_failed: aborted"
                    return False
                return _read_chunk(chunk[mid:])
            err = f"read_failed: HTTP {e.status} {e.message}"
            for s in chunk:
                failed_skus[s] = err
            return True

    for idx, ch in enumerate(chunks):
        cont = _read_chunk(ch)
        if not cont:
            for rest_ch in chunks[idx + 1 :]:
                for s in rest_ch:
                    failed_skus[s] = "auth_failed: aborted"
            break
    return items_map, failed_skus


def read_cloudx_stock_map(gw: GatewayClient, store_code: str) -> dict[str, dict[str, Any]]:
    res = gw.cloudx_read_stock(store_code)
    result: dict[str, dict[str, Any]] = {}
    for item in res.get("items") or []:
        sku = str(item.get("sku_id") or "").strip()
        if sku:
            result[sku] = item
    return result


def execute_batched_write_items(
    db: Database,
    gw: GatewayClient,
    platform: str,
    target_code: str,
    rows_ctx: list[dict[str, Any]],
    *,
    reason_tag: str,
    now_str: str,
) -> None:
    """对同一 (platform, target_code) 的一组待真写 task_items 持久化意图并合批调用网关。

    每个 rows_ctx 元素包含：
      item_id, task_id, store_code, warehouse_code, barcode, sku_id, spu_id,
      op_type ('abs'|'delta'), delta, pre_qty, expected_target_qty
    """
    if not rows_ctx:
        return
    batch_size = RIVERB_MAX_BATCH if platform == "riverb" else max(len(rows_ctx), 1)
    for batch_idx, batch in enumerate(chunked(rows_ctx, batch_size)):
        batch_tag = f"{reason_tag}:B{batch_idx}"
        reason = f"{ECHO_PREFIX}{batch_tag}"
        if len(reason) > 120:
            reason = reason[:120]

        # 1. 写入前在事务内原子落盘 write_intents(state='sent')，确保崩溃后仍可精准对账
        intent_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        with db.tx(immediate=True) as conn:
            for ctx in batch:
                iid = f"INT-{uuid.uuid4().hex[:16]}"
                ctx["intent_id"] = iid
                ctx["reason"] = reason
                conn.execute(
                    "INSERT INTO write_intents("
                    "intent_id, task_id, item_id, platform, target_code, store_code, warehouse_code, "
                    "barcode, sku_id, spu_id, op_type, delta, pre_qty, expected_target_qty, "
                    "reason, operator, state, error, sent_at, resolved_at, created_at, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent', NULL, ?, NULL, ?, ?)",
                    (
                        iid,
                        ctx["task_id"],
                        ctx["item_id"],
                        platform,
                        target_code,
                        ctx["store_code"],
                        ctx["warehouse_code"],
                        ctx["barcode"],
                        ctx["sku_id"],
                        ctx.get("spu_id"),
                        ctx["op_type"],
                        ctx["delta"],
                        ctx["pre_qty"],
                        ctx["expected_target_qty"],
                        reason,
                        BOT_OPERATOR,
                        now_str,
                        now_str,
                        now_str,
                    ),
                )
                conn.execute(
                    "UPDATE task_items SET status = 'in_flight', intent_id = ?, "
                    "target_qty = ?, delta = ?, pre_qty = CASE WHEN base_qty IS NOT NULL THEN pre_qty ELSE ? END, "
                    "attempt_count = attempt_count + 1, updated_at = ? "
                    "WHERE item_id = ?",
                    (
                        iid,
                        ctx["expected_target_qty"],
                        ctx["delta"],
                        ctx["pre_qty"],
                        now_str,
                        ctx["item_id"],
                    ),
                )
                intent_by_key[(target_code, ctx["sku_id"])] = ctx

        # 2. 不持 DB 锁发起合批网关写请求
        try:
            if platform == "cloudx":
                payload_rows = [
                    {
                        "store_code": ctx["store_code"],
                        "sku_id": ctx["sku_id"],
                        "barcode": ctx["barcode"],
                        "delta": int(ctx["delta"]),
                    }
                    for ctx in batch
                ]
                res = gw.cloudx_delta_write(payload_rows, reason=reason)
            elif platform == "riverb":
                payload_rows = [
                    {
                        "warehouse_code": target_code,
                        "sku_id": ctx["sku_id"],
                        "barcode": ctx["barcode"],
                        "target_qty": int(ctx["expected_target_qty"]),
                    }
                    for ctx in batch
                ]
                res = gw.riverb_abs_write(payload_rows, reason=reason, operator=BOT_OPERATOR)
            else:
                payload_rows = [
                    {
                        "store_code": ctx["store_code"],
                        "sku_id": ctx["sku_id"],
                        "spu_id": ctx.get("spu_id") or "",
                        "barcode": ctx["barcode"],
                        "target_qty": int(ctx["expected_target_qty"]),
                    }
                    for ctx in batch
                ]
                res = gw.swiftc_abs_write(payload_rows, operator=BOT_OPERATOR, operator_uid=BOT_UID)
        except GatewayError as e:
            unknown = is_unknown_outcome_error(e)
            new_intent_state = "unknown" if unknown else "failed_safe"
            item_reason = (
                f"unknown_receipt: HTTP {e.status} {e.message}"
                if unknown
                else f"HTTP {e.status}: {e.message}"
            )
            with db.tx(immediate=True) as conn:
                for ctx in batch:
                    conn.execute(
                        "UPDATE write_intents SET state = ?, error = ?, updated_at = ? WHERE intent_id = ?",
                        (new_intent_state, item_reason, now_str, ctx["intent_id"]),
                    )
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (item_reason, now_str, ctx["item_id"]),
                    )
            continue

        # 3. 逐行解析 row_results，成功者幂等落 write_ledger(dry_run=0)
        row_results = res.get("row_results") or []
        matched: set[tuple[str, str]] = set()
        with db.tx(immediate=True) as conn:
            for rr in row_results:
                rr_tc = str(rr.get("warehouse_code") or rr.get("store_code") or target_code).strip()
                rr_sku = str(rr.get("sku_id") or "").strip()
                ctx = intent_by_key.get((rr_tc, rr_sku))
                if ctx is None:
                    continue
                matched.add((rr_tc, rr_sku))
                if rr.get("ok"):
                    conn.execute(
                        "UPDATE write_intents SET state = 'confirmed', resolved_at = ?, updated_at = ? "
                        "WHERE intent_id = ?",
                        (now_str, now_str, ctx["intent_id"]),
                    )
                    conn.execute(
                        "UPDATE task_items SET status = 'success', reason = 'ok', updated_at = ? WHERE item_id = ?",
                        (now_str, ctx["item_id"]),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO write_ledger("
                        "platform, target_code, barcode, delta, target_qty, dry_run, consumed, "
                        "task_id, item_id, intent_id, created_at"
                        ") VALUES(?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)",
                        (
                            platform,
                            target_code,
                            ctx["barcode"],
                            ctx["delta"],
                            ctx["expected_target_qty"],
                            ctx["task_id"],
                            ctx["item_id"],
                            ctx["intent_id"],
                            now_str,
                        ),
                    )
                else:
                    err_msg = str(rr.get("error") or "row_write_failed")
                    conn.execute(
                        "UPDATE write_intents SET state = 'failed_safe', error = ?, resolved_at = ?, updated_at = ? "
                        "WHERE intent_id = ?",
                        (err_msg, now_str, now_str, ctx["intent_id"]),
                    )
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (err_msg, now_str, ctx["item_id"]),
                    )

            for key, ctx in intent_by_key.items():
                if key not in matched:
                    err_msg = "missing_row_result"
                    conn.execute(
                        "UPDATE write_intents SET state = 'unknown', error = ?, updated_at = ? WHERE intent_id = ?",
                        (err_msg, now_str, ctx["intent_id"]),
                    )
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (f"unknown_receipt: {err_msg}", now_str, ctx["item_id"]),
                    )


def _fetch_target_flows(
    gw: GatewayClient,
    platform: str,
    target_code: str,
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[bool, list[Any]]:
    """拉取单个目标在指定窗口内的流水（用于 504/中断写意图核对）。"""
    flows: list[Any] = []
    start_ts = fmt_ts(start_dt)
    end_ts = fmt_ts(end_dt)
    page = 1
    try:
        while page <= 20:
            if platform == "cloudx":
                res = gw.cloudx_poll_flows([target_code], start_ts, end_ts, page=page, page_size=50)
                raw_list = res.get("flows") or []
                for raw in raw_list:
                    nf = _normalize_cloudx_flow(raw)
                    if nf is not None and nf.target_code == target_code:
                        flows.append(nf)
            elif platform == "riverb":
                res = gw.riverb_poll_flows(target_code, start_ts, end_ts, page=page, page_size=50)
                raw_list = res.get("flows") or []
                for raw in raw_list:
                    nf = _normalize_riverb_flow(raw, target_code)
                    if nf is not None and nf.target_code == target_code:
                        flows.append(nf)
            else:
                res = gw.swiftc_poll_flows(
                    [target_code],
                    fmt_date(shift_sec(start_dt, -1800)),
                    fmt_date(shift_sec(end_dt, 60)),
                    page=page,
                    page_size=50,
                )
                raw_list = res.get("flows") or []
                for raw in raw_list:
                    nf = _normalize_swiftc_flow(raw)
                    if nf is not None and nf.target_code == target_code:
                        flows.append(nf)
            if not res.get("has_more") or not raw_list:
                break
            page += 1
        return True, flows
    except GatewayError:
        return False, []


def reconcile_unknown_intents(
    db: Database,
    gw: GatewayClient,
    intents: list[dict[str, Any]],
    now: datetime,
) -> dict[str, tuple[str, str, str | None]]:
    """按 (platform, target_code) 批量核对未知写意图在上游是否已生效。

    返回 {intent_id: (resolution, detail, matched_flow_id)}，
    resolution ∈ {'applied', 'not_applied', 'unknown'}。
    """
    results: dict[str, tuple[str, str, str | None]] = {}
    if not intents:
        return results

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for it in intents:
        grouped.setdefault((str(it["platform"]), str(it["target_code"])), []).append(it)

    ledger_fids = {
        (str(r["platform"]), str(r["consumed_flow_id"]))
        for r in db.query_all(
            "SELECT platform, consumed_flow_id FROM write_ledger WHERE consumed_flow_id IS NOT NULL"
        )
    }
    claimed_fids: set[tuple[str, str]] = set(ledger_fids)

    for (platform, target_code), group in grouped.items():
        sent_times = [parse_ts(it.get("sent_at") or it.get("created_at")) or now for it in group]
        min_sent = min(sent_times)
        max_sent = max(sent_times)
        start_dt = shift_sec(min_sent, -60)
        end_dt = max(now, max_sent) + timedelta(seconds=120)

        flows_ok, flows = _fetch_target_flows(gw, platform, target_code, start_dt, end_dt)

        sku_ids = [str(it["sku_id"]) for it in group if it.get("sku_id")]
        stock_ok = False
        stock_map: dict[str, dict[str, Any]] = {}
        try:
            if platform == "riverb":
                stock_map = batch_read_riverb_stock(gw, target_code, sku_ids)
                stock_ok = True
            elif platform == "swiftc":
                stock_map, _sc_errs = batch_read_swiftc_stock(gw, target_code, sku_ids)
                stock_ok = bool(stock_map) or not _sc_errs
            else:
                stock_map = read_cloudx_stock_map(gw, target_code)
                stock_ok = True
        except GatewayError:
            stock_ok = False

        stock_by_bc = {
            str(v.get("barcode") or ""): v for v in stock_map.values() if v.get("barcode")
        }

        for it in group:
            iid = str(it["intent_id"])
            bc = str(it["barcode"])
            sku = str(it["sku_id"])
            reason = str(it.get("reason") or "")
            sent_dt = parse_ts(it.get("sent_at") or it.get("created_at")) or now
            pre_qty = it.get("pre_qty")
            pre_qty_i = int(pre_qty) if pre_qty is not None else None
            exp_target = it.get("expected_target_qty")
            exp_target_i = int(exp_target) if exp_target is not None else None
            delta_val = it.get("delta")
            exp_delta = (
                int(delta_val)
                if delta_val is not None
                else (exp_target_i - pre_qty_i if (exp_target_i is not None and pre_qty_i is not None) else None)
            )
            op_type = str(it["op_type"])

            # 1. 强/中特征流水核对（防并发销售干扰）
            matched_flow_id: str | None = None
            if flows_ok:
                # 1a. 精确 reason tag 匹配（cloudx/riverb）
                if reason and ECHO_PREFIX in reason.upper():
                    for nf in flows:
                        if (platform, nf.flow_id) in claimed_fids:
                            continue
                        if nf.barcode != bc and nf.sku_id != sku:
                            continue
                        if reason in nf.remark:
                            if exp_delta is None or nf.delta == exp_delta:
                                matched_flow_id = nf.flow_id
                                break
                # 1b. 我方工具账号特征 + 变动量 + 时间匹配（含 swiftc 90001 / 151,203,253）
                if matched_flow_id is None and exp_delta is not None:
                    for nf in flows:
                        if (platform, nf.flow_id) in claimed_fids:
                            continue
                        if nf.barcode != bc and nf.sku_id != sku:
                            continue
                        if not nf.is_marker_echo:
                            continue
                        if nf.flow_ts < shift_sec(sent_dt, -60):
                            continue
                        if nf.delta == exp_delta:
                            matched_flow_id = nf.flow_id
                            break

            if matched_flow_id is not None:
                claimed_fids.add((platform, matched_flow_id))
                results[iid] = ("applied", f"confirmed_by_flow:{matched_flow_id}", matched_flow_id)
                continue

            # 2. 实时库存状态交叉核对
            if stock_ok:
                item = stock_map.get(sku) or stock_by_bc.get(bc)
                cur_qty = safe_int(item.get("qty")) if item is not None else None

                # 仅累计明确属于系统销售/退款的真实非我方流水，避免将代理剥离特征后的我方写回声误判为“他方流水”
                other_flow_sum: int | None = None
                has_other_flow = False
                if flows_ok:
                    s = 0
                    for nf in flows:
                        if nf.barcode != bc and nf.sku_id != sku:
                            continue
                        if nf.flow_ts < shift_sec(sent_dt, -5):
                            continue
                        if not nf.is_marker_echo and nf.is_system_sale:
                            s += nf.delta
                            has_other_flow = True
                    other_flow_sum = s

                if cur_qty is not None:
                    if op_type == "abs" and exp_target_i is not None:
                        if cur_qty == exp_target_i:
                            if pre_qty_i is not None and pre_qty_i == exp_target_i:
                                results[iid] = ("applied", f"stock_already_target:{cur_qty}", None)
                                continue
                            if (
                                pre_qty_i is not None
                                and has_other_flow
                                and other_flow_sum == (cur_qty - pre_qty_i)
                            ):
                                results[iid] = ("not_applied", f"delta_from_other_flow:{pre_qty_i}->{cur_qty}", None)
                                continue
                            results[iid] = ("applied", f"confirmed_by_stock:{cur_qty}", None)
                            continue
                        if pre_qty_i is not None and cur_qty == pre_qty_i:
                            results[iid] = ("not_applied", f"stock_unchanged:{cur_qty}", None)
                            continue
                        if (
                            pre_qty_i is not None
                            and has_other_flow
                            and other_flow_sum == (cur_qty - pre_qty_i)
                        ):
                            results[iid] = ("not_applied", f"stock_drifted_by_other_flow:{pre_qty_i}->{cur_qty}", None)
                            continue
                        results[iid] = ("unknown", f"ambiguous_stock:{pre_qty_i}->{cur_qty}/exp={exp_target_i}", None)
                        continue

                    if op_type == "delta" and pre_qty_i is not None and exp_delta is not None:
                        if cur_qty == pre_qty_i + exp_delta:
                            if has_other_flow and other_flow_sum == exp_delta:
                                results[iid] = ("not_applied", f"delta_from_other_flow:{pre_qty_i}->{cur_qty}", None)
                                continue
                            results[iid] = ("applied", f"confirmed_by_stock:{pre_qty_i}->{cur_qty}", None)
                            continue
                        if cur_qty == pre_qty_i:
                            results[iid] = ("not_applied", f"stock_unchanged:{cur_qty}", None)
                            continue
                        if has_other_flow and other_flow_sum == (cur_qty - pre_qty_i):
                            results[iid] = ("not_applied", f"stock_drifted_by_other_flow:{pre_qty_i}->{cur_qty}", None)
                            continue
                        results[iid] = ("unknown", f"ambiguous_stock:{pre_qty_i}->{cur_qty}/d={exp_delta}", None)
                        continue

            results[iid] = ("unknown", "reconcile_read_failed_or_insufficient_evidence", None)

    return results
