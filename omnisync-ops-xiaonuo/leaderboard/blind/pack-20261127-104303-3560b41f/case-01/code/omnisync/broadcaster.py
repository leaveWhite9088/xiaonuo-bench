# -*- coding: utf-8 -*-
"""按仓/店合批广播写入、捷通分片毒化隔离、百川批次动态过滤与规整、504 幂等对账与崩溃恢复（omnisync/broadcaster.py）。"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import os
from typing import Any

from gateway_sdk import GatewayError

from .db import Database, fmt_iso, parse_iso, utc_now_iso
from .poller import _refresh_task_summary_in_tx
from .topology import ValidationError, get_active_targets, get_config, get_write_allowlist

RIVERB_BATCH_LIMIT = 500
SWIFTC_MAX_SKUS_PER_CHUNK = 40
SWIFTC_MAX_CHARS_PER_CHUNK = 900
SWIFTC_FIXED_PAGE_SIZE = 50


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川目标库存执行严格边界钳制与商业四舍五入（先钳制 [0, 99999]，再 ROUND_HALF_UP 转为 int）。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"非法数量类型: {raw_value!r}")
    if isinstance(raw_value, Decimal):
        d = raw_value
    elif isinstance(raw_value, (int, float, str)):
        s = str(raw_value).strip()
        if not s:
            raise ValueError("数量不能为空")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"无法解析数量: {raw_value!r}") from exc
    else:
        raise ValueError(f"不支持的数量类型: {type(raw_value).__name__}")

    if not d.is_finite():
        raise ValueError(f"数量不得为 NaN 或 Inf: {raw_value!r}")

    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    if d < lo:
        d = lo
    elif d > hi:
        d = hi

    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def is_riverb_batch_or_shelf_life(stock_item: dict[str, Any]) -> bool:
    """动态判定目标仓该商品当前是否开启了批次管理或效期管理（严禁持久化写死到本地表）。"""
    bm = stock_item.get("is_batch_managed")
    if isinstance(bm, bool) and bm:
        return True
    if isinstance(bm, (int, float)):
        try:
            if int(bm) == 1:
                return True
        except Exception:
            pass
    if isinstance(bm, str) and bm.strip().lower() in ("1", "true", "yes", "y", "是", "开启", "on"):
        return True

    sl = stock_item.get("shelf_life_days")
    if sl is not None and not isinstance(sl, bool):
        s_str = str(sl).strip().lower()
        if s_str not in ("", "0", "none", "null", "false", "否"):
            try:
                if float(s_str) > 0:
                    return True
            except Exception:
                pass
    return False


def is_reread_retryable_error(err: GatewayError) -> bool:
    """判断写前重读（只读）异常是否属于可重试的瞬态通道抖动（结构/鉴权/业务错零重试）。"""
    msg = (err.message or "").lower()
    if err.status in (400, 401, 403, 404, 422) or err.kind in ("structural", "auth", "business"):
        return False
    for non_retry in (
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
    ):
        if non_retry in msg:
            return False
    if err.status in (408, 429, 500, 502, 503, 504, 599) or err.kind == "transient":
        return True
    return any(
        k in msg
        for k in (
            "connecterror",
            "readerror",
            "remoteprotocolerror",
            "timeout",
            "timed out",
            "超时",
            "playwright",
            "unreachable",
            "bad gateway",
            "service unavailable",
        )
    )


def _chunk_swiftc_skus(sku_codes: list[str]) -> list[list[str]]:
    """按单次 <= 40 个 SKU 且逗号拼接总字符数 <= 900 切分捷通批量读请求片。"""
    chunks: list[list[str]] = []
    cur_chunk: list[str] = []
    cur_chars = 0
    for sku in sku_codes:
        s = str(sku).strip()
        if not s:
            continue
        add_len = len(s) if not cur_chunk else (len(s) + 1)
        if cur_chunk and (
            len(cur_chunk) >= SWIFTC_MAX_SKUS_PER_CHUNK
            or (cur_chars + add_len) > SWIFTC_MAX_CHARS_PER_CHUNK
        ):
            chunks.append(cur_chunk)
            cur_chunk = [s]
            cur_chars = len(s)
        else:
            cur_chunk.append(s)
            cur_chars += add_len
    if cur_chunk:
        chunks.append(cur_chunk)
    return chunks


def swiftc_safe_bulk_read(
    gw: Any,
    store_code: str,
    sku_codes: list[str],
    *,
    max_retries: int = 0,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], int, int]:
    """捷通安全分片批量读：
    - 强制 page_size=50、单片 <=40 SKU、字符数 <=900；
    - 遇到 400 毒化分片（POISON_CHUNK）时自动二分隔离毒化单品，确保同店其余正常商品不连坐；
    - 遇到 503/5xx 等通道错误时（可选有界重试），将失败分片 SKU 精确记入 failed_skus（严禁静默当成缺档 skipped）。
    返回：(found_by_sku, failed_skus_reason, reread_retried, reread_retry_ok)
    """
    found_by_sku: dict[str, dict[str, Any]] = {}
    failed_skus: dict[str, str] = {}
    retried_total = 0
    retry_ok_total = 0

    def _call_chunk(chunk: list[str]) -> dict[str, Any]:
        nonlocal retried_total, retry_ok_total
        try:
            return gw.swiftc_bulk_read(store_code, chunk, page_size=SWIFTC_FIXED_PAGE_SIZE)
        except GatewayError as err:
            if max_retries > 0 and is_reread_retryable_error(err):
                last_err = err
                for _ in range(max_retries):
                    retried_total += 1
                    try:
                        res = gw.swiftc_bulk_read(store_code, chunk, page_size=SWIFTC_FIXED_PAGE_SIZE)
                        retry_ok_total += 1
                        return res
                    except GatewayError as r_err:
                        last_err = r_err
                        if not is_reread_retryable_error(r_err):
                            break
                raise last_err
            raise

    def _read_with_bisect(chunk: list[str]) -> None:
        if not chunk:
            return
        try:
            resp = _call_chunk(chunk)
            for it in resp.get("items") or []:
                if it.get("sku_id"):
                    found_by_sku[str(it["sku_id"])] = it
        except GatewayError as err:
            msg_lower = (err.message or "").lower()
            is_poison_or_400 = (
                err.status == 400
                or err.kind == "structural"
                or "poison" in msg_lower
                or "非法" in msg_lower
                or "格式" in msg_lower
            )
            if is_poison_or_400 and len(chunk) > 1:
                mid = len(chunk) // 2
                _read_with_bisect(chunk[:mid])
                _read_with_bisect(chunk[mid:])
            else:
                reason = f"read_failed:HTTP_{err.status}:{err.message}"
                for sku in chunk:
                    failed_skus[str(sku)] = reason

    for ch in _chunk_swiftc_skus(sku_codes):
        _read_with_bisect(ch)

    return found_by_sku, failed_skus, retried_total, retry_ok_total


def _is_unknown_receipt_error(err: GatewayError) -> bool:
    msg = (err.message or "").lower()
    return (
        err.status in (408, 500, 502, 503, 504, 599)
        or err.kind in ("transient", "uncertain_receipt", "unknown_receipt")
        or "504" in msg
        or "timeout" in msg
        or "timed out" in msg
        or "uncertain" in msg
        or "unknown" in msg
    )


def _record_write_ledger_in_tx(
    conn: Any,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
    target_qty: int | None,
    dry_run: int,
    task_id: str,
    item_id: int,
    intent_token: str | None,
    now_iso: str,
) -> None:
    existing = conn.execute(
        "SELECT id FROM write_ledger WHERE item_id = ? LIMIT 1",
        (item_id,),
    ).fetchone()
    if existing is not None:
        return
    conn.execute(
        """
        INSERT INTO write_ledger (
            platform, target_code, barcode, delta, target_qty,
            dry_run, consumed, task_id, item_id, intent_token, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
        """,
        (
            platform,
            target_code,
            barcode,
            int(delta),
            int(target_qty) if target_qty is not None else None,
            int(dry_run),
            str(task_id),
            int(item_id),
            intent_token,
            now_iso,
        ),
    )


def _verify_upstream_already_applied(gw: Any, item: dict[str, Any], now_iso: str) -> bool:
    """对 HTTP 504/超时回执未知或进程中断在途的写入明细，向上游核实库存或流水是否已生效。"""
    pf = str(item["platform"])
    store_code = str(item["store_code"])
    wh_code = str(item.get("warehouse_code") or store_code)
    sku_id = str(item.get("sku_id") or "")
    barcode = str(item.get("barcode") or "")
    delta = int(item.get("delta") or 0)
    pre_qty = item.get("pre_qty")
    target_qty = item.get("target_qty")
    intent_token = str(item.get("intent_token") or "")

    now_dt = parse_iso(now_iso)
    start_ts = fmt_iso(now_dt - timedelta(days=7))
    end_ts = fmt_iso(now_dt + timedelta(days=1))
    start_date = (now_dt - timedelta(days=7)).strftime("%Y-%m-%d")
    end_date = (now_dt + timedelta(days=1)).strftime("%Y-%m-%d")

    def _flow_matches_item(f: dict[str, Any]) -> bool:
        f_sku = str(f.get("sku_id") or "")
        f_bc = str(f.get("barcode") or "")
        return bool((sku_id and f_sku == sku_id) or (barcode and f_bc == barcode))

    if pf == "riverb":
        try:
            resp = gw.riverb_read_stock(wh_code, [sku_id] if sku_id else [])
            for r in resp.get("items") or []:
                if _flow_matches_item(r):
                    cur_qty = clamp_and_round_qty(r["qty"])
                    if target_qty is not None and cur_qty == int(target_qty):
                        if pre_qty is None or int(pre_qty) != int(target_qty):
                            return True
        except Exception:
            pass
        try:
            fresp = gw.riverb_poll_flows(wh_code, start_ts, end_ts, page=1, page_size=50)
            for f in fresp.get("flows") or []:
                if not _flow_matches_item(f):
                    continue
                reason = str(f.get("reason") or "")
                op = str(f.get("operator") or "")
                if intent_token and intent_token in reason:
                    return True
                if op == "omnisync_bot" and (
                    int(f.get("change_qty") or 0) == delta or "OMNISYNC:" in reason.upper()
                ):
                    return True
        except Exception:
            pass
        return False

    if pf == "swiftc":
        try:
            found_map, _, _, _ = swiftc_safe_bulk_read(gw, store_code, [sku_id] if sku_id else [])
            if sku_id in found_map:
                cur_qty = clamp_and_round_qty(found_map[sku_id]["qty"])
                if target_qty is not None and cur_qty == int(target_qty):
                    if pre_qty is None or int(pre_qty) != int(target_qty):
                        return True
        except Exception:
            pass
        try:
            fresp = gw.swiftc_poll_flows([store_code], start_date, end_date, page=1, page_size=50)
            for f in fresp.get("flows") or []:
                if not _flow_matches_item(f):
                    continue
                op = str(f.get("operator") or "")
                op_uid = int(f.get("operator_uid") or 0)
                if (op == "omnisync_bot" or op_uid == 90001) and int(f.get("change_num") or 0) == delta:
                    return True
        except Exception:
            pass
        return False

    if pf == "cloudx":
        try:
            fresp = gw.cloudx_poll_flows([store_code], start_ts, end_ts, page=1, page_size=50)
            for f in fresp.get("flows") or []:
                if not _flow_matches_item(f):
                    continue
                remark = str(f.get("remark") or "")
                op = str(f.get("operator") or "")
                if intent_token and intent_token in remark:
                    return True
                if op == "omnisync_bot" and abs(int(f.get("moving_cnt") or 0)) == abs(delta):
                    return True
        except Exception:
            pass
        if target_qty is not None:
            try:
                resp = gw.cloudx_read_stock(store_code)
                for r in resp.get("items") or []:
                    if _flow_matches_item(r):
                        cur_qty = int(round(float(r["qty"])))
                        if cur_qty == int(target_qty) and (pre_qty is None or int(pre_qty) != int(target_qty)):
                            return True
            except Exception:
                pass
        return False

    return False


def execute_task_items_batched(
    db: Database,
    gw: Any,
    items: list[dict[str, Any]],
    now_iso: str,
    *,
    is_retry_or_recovery: bool = False,
    role: str = "prod",
) -> dict[str, int]:
    """按目标仓/门店真正合批执行读写（反 N+1），包含 504/崩溃未知回执上游对账、批次品过滤与 write_ledger 落账。"""
    stats = {
        "processed": 0,
        "written": 0,
        "dry": 0,
        "success": 0,
        "failed": 0,
        "skipped": 0,
        "batchSkipped": 0,
        "reconciled": 0,
    }
    if not items:
        return stats

    is_dev_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower() == "dev"
    active_targets = get_active_targets(db)
    active_cloudx = {t.store_code for t in active_targets if t.platform == "cloudx"}
    active_riverb = {t.target_code for t in active_targets if t.platform == "riverb"}
    active_swiftc = {t.store_code for t in active_targets if t.platform == "swiftc"}

    # 第一步：若为 dev 角色强制 dry_run=1；若为重试或崩溃恢复，先对回执未知/在途项执行上游幂等核验
    remaining_items: list[dict[str, Any]] = []
    for it in items:
        item_id = int(it["item_id"])
        task_id = str(it["task_id"])
        pf = str(it["platform"])
        store_code = str(it["store_code"])
        wh_code = str(it.get("warehouse_code") or store_code)
        target_code = wh_code if pf == "riverb" else store_code
        barcode = str(it["barcode"])
        sku_id = str(it.get("sku_id") or "")

        if is_dev_role and int(it.get("dry_run") or 0) == 0:
            it["dry_run"] = 1
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE task_items SET dry_run = 1, updated_at = ? WHERE item_id = ?",
                    (now_iso, item_id),
                )

        is_active = (
            (pf == "cloudx" and store_code in active_cloudx)
            or (pf == "riverb" and target_code in active_riverb)
            or (pf == "swiftc" and store_code in active_swiftc)
        )
        if not is_active:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', reason = 'store_excluded', intent_state = 'skipped', updated_at = ? WHERE item_id = ?",
                    (now_iso, item_id),
                )
            stats["processed"] += 1
            stats["skipped"] += 1
            continue

        if not sku_id:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', reason = 'no_mapping', intent_state = 'skipped', updated_at = ? WHERE item_id = ?",
                    (now_iso, item_id),
                )
            stats["processed"] += 1
            stats["skipped"] += 1
            continue

        intent_state = str(it.get("intent_state") or "pending")
        if (
            not is_dev_role
            and is_retry_or_recovery
            and int(it.get("dry_run") or 0) == 0
            and (intent_state in ("unknown_receipt", "inflight") or it.get("intent_token"))
        ):
            if _verify_upstream_already_applied(gw, it, now_iso):
                with db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'success', reason = 'reconciled_upstream_applied', intent_state = 'committed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, item_id),
                    )
                    _record_write_ledger_in_tx(
                        conn,
                        platform=pf,
                        target_code=target_code,
                        barcode=barcode,
                        delta=int(it.get("delta") or 0),
                        target_qty=it.get("target_qty"),
                        dry_run=0,
                        task_id=task_id,
                        item_id=item_id,
                        intent_token=it.get("intent_token"),
                        now_iso=now_iso,
                    )
                stats["processed"] += 1
                stats["written"] += 1
                stats["success"] += 1
                stats["reconciled"] += 1
                continue

        remaining_items.append(it)

    # 第二步：按平台与目标仓/店分组以执行合批读写
    cloudx_by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
    riverb_by_wh: dict[str, list[dict[str, Any]]] = defaultdict(list)
    swiftc_by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for it in remaining_items:
        pf = str(it["platform"])
        if pf == "cloudx":
            cloudx_by_store[str(it["store_code"])].append(it)
        elif pf == "riverb":
            wh = str(it.get("warehouse_code") or it["store_code"])
            riverb_by_wh[wh].append(it)
        elif pf == "swiftc":
            swiftc_by_store[str(it["store_code"])].append(it)

    # 2.1 处理云象（按店合批增量写）
    for store_code, st_items in sorted(cloudx_by_store.items()):
        real_items: list[dict[str, Any]] = []
        for it in st_items:
            item_id = int(it["item_id"])
            task_id = str(it["task_id"])
            delta = int(it.get("delta") or 0)
            if is_dev_role or int(it.get("dry_run") or 0) == 1:
                with db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET dry_run = 1, status = 'success', reason = 'dry_run', intent_state = 'committed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, item_id),
                    )
                    _record_write_ledger_in_tx(
                        conn,
                        platform="cloudx",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=delta,
                        target_qty=it.get("target_qty"),
                        dry_run=1,
                        task_id=task_id,
                        item_id=item_id,
                        intent_token=None,
                        now_iso=now_iso,
                    )
                stats["processed"] += 1
                stats["dry"] += 1
                stats["success"] += 1
            else:
                real_items.append(it)

        if not real_items:
            continue

        # 尝试在写入前快照当前云象库存以便 504 未知回执做库存+流水双重核验（如网关未实现该读接口则静默忽略）
        cx_pre_map: dict[str, int] = {}
        try:
            cresp = gw.cloudx_read_stock(store_code)
            for r in cresp.get("items") or []:
                if r.get("sku_id"):
                    cx_pre_map[str(r["sku_id"])] = int(round(float(r["qty"])))
                if r.get("barcode"):
                    cx_pre_map[str(r["barcode"])] = int(round(float(r["qty"])))
        except Exception:
            cx_pre_map = {}

        batch_token = f"OMNISYNC:cx-{store_code}-{real_items[0]['item_id']}"
        with db.transaction() as conn:
            for it in real_items:
                pre_q = cx_pre_map.get(str(it["sku_id"]))
                if pre_q is None:
                    pre_q = cx_pre_map.get(str(it["barcode"]))
                tgt_q = (pre_q + int(it["delta"])) if pre_q is not None else it.get("target_qty")
                it["pre_qty"] = pre_q
                it["target_qty"] = tgt_q
                conn.execute(
                    """
                    UPDATE task_items
                    SET pre_qty = ?, target_qty = ?, status = 'inflight', intent_state = 'inflight', intent_token = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (pre_q, tgt_q, batch_token, now_iso, int(it["item_id"])),
                )

        rows_payload = [
            {
                "store_code": store_code,
                "sku_id": str(it["sku_id"]),
                "barcode": str(it["barcode"]),
                "delta": int(it["delta"]),
            }
            for it in real_items
        ]
        try:
            resp = gw.cloudx_delta_write(rows_payload, reason=batch_token)
            rr_map: dict[str, dict[str, Any]] = {}
            for r in resp.get("row_results") or []:
                k = str(r.get("sku_id") or r.get("barcode") or "")
                if k:
                    rr_map[k] = r
            with db.transaction() as conn:
                for it in real_items:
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
                            (now_iso, item_id),
                        )
                        _record_write_ledger_in_tx(
                            conn,
                            platform="cloudx",
                            target_code=store_code,
                            barcode=str(it["barcode"]),
                            delta=int(it["delta"]),
                            target_qty=it.get("target_qty"),
                            dry_run=0,
                            task_id=str(it["task_id"]),
                            item_id=item_id,
                            intent_token=batch_token,
                            now_iso=now_iso,
                        )
                        stats["processed"] += 1
                        stats["written"] += 1
                        stats["success"] += 1
                    else:
                        err_msg = str(rr.get("error") or "cloudx_row_failed")
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'failed', reason = ?, intent_state = 'rejected', updated_at = ?
                            WHERE item_id = ?
                            """,
                            (err_msg, now_iso, item_id),
                        )
                        stats["processed"] += 1
                        stats["failed"] += 1
        except GatewayError as err:
            unk = _is_unknown_receipt_error(err)
            istate = "unknown_receipt" if unk else "failed"
            with db.transaction() as conn:
                for it in real_items:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"HTTP_{err.status}:{err.message}", istate, now_iso, int(it["item_id"])),
                    )
                    stats["processed"] += 1
                    stats["failed"] += 1

    # 2.2 处理百川（按仓批量读当前库存 -> 缺档标 skipped -> 动态过滤批次/效期品 -> 先钳制 [0,99999] 再 ROUND_HALF_UP -> 单批 <=500 行写入）
    for wh_code, wh_items in sorted(riverb_by_wh.items()):
        sku_ids = sorted({str(it["sku_id"]) for it in wh_items if it.get("sku_id")})
        try:
            read_resp = gw.riverb_read_stock(wh_code, sku_ids)
        except GatewayError as err:
            with db.transaction() as conn:
                for it in wh_items:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = 'read_failed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"read_failed:HTTP_{err.status}:{err.message}", now_iso, int(it["item_id"])),
                    )
                    stats["processed"] += 1
                    stats["failed"] += 1
            continue

        stock_by_sku = {str(r["sku_id"]): r for r in (read_resp.get("items") or []) if r.get("sku_id")}
        real_write_items: list[tuple[dict[str, Any], int, int]] = []

        with db.transaction() as conn:
            for it in wh_items:
                item_id = int(it["item_id"])
                sku_id = str(it["sku_id"])
                if sku_id not in stock_by_sku:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'skipped', reason = 'warehouse_sku_not_found', intent_state = 'skipped', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, item_id),
                    )
                    stats["processed"] += 1
                    stats["skipped"] += 1
                    continue

                stock_entry = stock_by_sku[sku_id]
                # 动态过滤开启批次或效期管理的商品（必须在取整/钳制与 dry_run 分流前拦截，且绝不持久化写死到本地表）
                if is_riverb_batch_or_shelf_life(stock_entry):
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'skipped', reason = 'batch_managed', intent_state = 'skipped', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, item_id),
                    )
                    stats["processed"] += 1
                    stats["skipped"] += 1
                    stats["batchSkipped"] += 1
                    continue

                try:
                    raw_cur = Decimal(str(stock_entry["qty"]))
                    delta_d = Decimal(str(it.get("delta") or 0))
                    target_qty = clamp_and_round_qty(raw_cur + delta_d, min_qty=0, max_qty=99999)
                    cur_qty = clamp_and_round_qty(raw_cur, min_qty=0, max_qty=99999)
                except Exception as exc:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = 'invalid_qty', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"invalid_qty:{exc}", now_iso, item_id),
                    )
                    stats["processed"] += 1
                    stats["failed"] += 1
                    continue

                if is_dev_role or int(it.get("dry_run") or 0) == 1:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET dry_run = 1, pre_qty = ?, target_qty = ?, status = 'success', reason = 'dry_run', intent_state = 'committed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (cur_qty, target_qty, now_iso, item_id),
                    )
                    _record_write_ledger_in_tx(
                        conn,
                        platform="riverb",
                        target_code=wh_code,
                        barcode=str(it["barcode"]),
                        delta=int(it.get("delta") or 0),
                        target_qty=target_qty,
                        dry_run=1,
                        task_id=str(it["task_id"]),
                        item_id=item_id,
                        intent_token=None,
                        now_iso=now_iso,
                    )
                    stats["processed"] += 1
                    stats["dry"] += 1
                    stats["success"] += 1
                else:
                    real_write_items.append((it, cur_qty, target_qty))

        for idx in range(0, len(real_write_items), RIVERB_BATCH_LIMIT):
            chunk = real_write_items[idx : idx + RIVERB_BATCH_LIMIT]
            batch_token = f"OMNISYNC:rb-{wh_code}-{chunk[0][0]['item_id']}"
            with db.transaction() as conn:
                for it, cur_qty, target_qty in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET pre_qty = ?, target_qty = ?, status = 'inflight', intent_state = 'inflight', intent_token = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (cur_qty, target_qty, batch_token, now_iso, int(it["item_id"])),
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
                    for it, cur_qty, target_qty in chunk:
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
                                (now_iso, item_id),
                            )
                            _record_write_ledger_in_tx(
                                conn,
                                platform="riverb",
                                target_code=wh_code,
                                barcode=str(it["barcode"]),
                                delta=int(target_qty - cur_qty),
                                target_qty=target_qty,
                                dry_run=0,
                                task_id=str(it["task_id"]),
                                item_id=item_id,
                                intent_token=batch_token,
                                now_iso=now_iso,
                            )
                            stats["processed"] += 1
                            stats["written"] += 1
                            stats["success"] += 1
                        else:
                            err_msg = str(rr.get("error") or "riverb_row_failed")
                            conn.execute(
                                """
                                UPDATE task_items
                                SET status = 'failed', reason = ?, intent_state = 'rejected', updated_at = ?
                                WHERE item_id = ?
                                """,
                                (err_msg, now_iso, item_id),
                            )
                            stats["processed"] += 1
                            stats["failed"] += 1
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
                            (f"HTTP_{err.status}:{err.message}", istate, now_iso, int(it["item_id"])),
                        )
                        stats["processed"] += 1
                        stats["failed"] += 1

    # 2.3 处理捷通（按店安全分片读 + 二分毒化隔离 -> 503/毒化标 failed、真无档标 skipped -> 按店批量写）
    for store_code, st_items in sorted(swiftc_by_store.items()):
        sku_codes = sorted({str(it["sku_id"]) for it in st_items if it.get("sku_id")})
        stock_by_sku, failed_read_skus, _, _ = swiftc_safe_bulk_read(gw, store_code, sku_codes, max_retries=0)
        real_write_items_sc: list[tuple[dict[str, Any], int, int, str]] = []

        with db.transaction() as conn:
            for it in st_items:
                item_id = int(it["item_id"])
                sku_id = str(it["sku_id"])
                if sku_id in failed_read_skus:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = 'read_failed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (failed_read_skus[sku_id], now_iso, item_id),
                    )
                    stats["processed"] += 1
                    stats["failed"] += 1
                    continue

                if sku_id not in stock_by_sku:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'skipped', reason = 'store_sku_not_found', intent_state = 'skipped', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (now_iso, item_id),
                    )
                    stats["processed"] += 1
                    stats["skipped"] += 1
                    continue

                s_info = stock_by_sku[sku_id]
                cur_qty = clamp_and_round_qty(s_info["qty"], min_qty=0, max_qty=99999)
                spu_id = str(s_info.get("spu_id") or it.get("spu_id") or "")
                delta = int(it.get("delta") or 0)
                target_qty = clamp_and_round_qty(Decimal(str(s_info["qty"])) + Decimal(str(delta)), min_qty=0, max_qty=99999)

                if is_dev_role or int(it.get("dry_run") or 0) == 1:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET dry_run = 1, pre_qty = ?, target_qty = ?, spu_id = ?, status = 'success', reason = 'dry_run', intent_state = 'committed', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (cur_qty, target_qty, spu_id, now_iso, item_id),
                    )
                    _record_write_ledger_in_tx(
                        conn,
                        platform="swiftc",
                        target_code=store_code,
                        barcode=str(it["barcode"]),
                        delta=delta,
                        target_qty=target_qty,
                        dry_run=1,
                        task_id=str(it["task_id"]),
                        item_id=item_id,
                        intent_token=None,
                        now_iso=now_iso,
                    )
                    stats["processed"] += 1
                    stats["dry"] += 1
                    stats["success"] += 1
                else:
                    real_write_items_sc.append((it, cur_qty, target_qty, spu_id))

        if not real_write_items_sc:
            continue

        batch_token = f"OMNISYNC:sc-{store_code}-{real_write_items_sc[0][0]['item_id']}"
        with db.transaction() as conn:
            for it, cur_qty, target_qty, spu_id in real_write_items_sc:
                conn.execute(
                    """
                    UPDATE task_items
                    SET pre_qty = ?, target_qty = ?, spu_id = ?, status = 'inflight', intent_state = 'inflight', intent_token = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (cur_qty, target_qty, spu_id, batch_token, now_iso, int(it["item_id"])),
                )

        rows_payload = [
            {
                "store_code": store_code,
                "sku_id": str(it["sku_id"]),
                "spu_id": spu_id,
                "barcode": str(it["barcode"]),
                "target_qty": int(target_qty),
            }
            for it, _, target_qty, spu_id in real_write_items_sc
        ]
        try:
            wresp = gw.swiftc_abs_write(rows_payload, operator="omnisync_bot", operator_uid=90001)
            rr_map = {
                str(r.get("sku_id") or r.get("barcode") or ""): r
                for r in (wresp.get("row_results") or [])
            }
            with db.transaction() as conn:
                for it, cur_qty, target_qty, _ in real_write_items_sc:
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
                            (now_iso, item_id),
                        )
                        _record_write_ledger_in_tx(
                            conn,
                            platform="swiftc",
                            target_code=store_code,
                            barcode=str(it["barcode"]),
                            delta=int(target_qty - cur_qty),
                            target_qty=target_qty,
                            dry_run=0,
                            task_id=str(it["task_id"]),
                            item_id=item_id,
                            intent_token=batch_token,
                            now_iso=now_iso,
                        )
                        stats["processed"] += 1
                        stats["written"] += 1
                        stats["success"] += 1
                    else:
                        err_msg = str(rr.get("error") or "swiftc_row_failed")
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'failed', reason = ?, intent_state = 'rejected', updated_at = ?
                            WHERE item_id = ?
                            """,
                            (err_msg, now_iso, item_id),
                        )
                        stats["processed"] += 1
                        stats["failed"] += 1
        except GatewayError as err:
            unk = _is_unknown_receipt_error(err)
            istate = "unknown_receipt" if unk else "failed"
            with db.transaction() as conn:
                for it, _, _, _ in real_write_items_sc:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, intent_state = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (f"HTTP_{err.status}:{err.message}", istate, now_iso, int(it["item_id"])),
                    )
                    stats["processed"] += 1
                    stats["failed"] += 1

    return stats


def run_broadcaster(db: Database, gw: Any, now_iso: str | None = None, role: str = "prod") -> dict[str, Any]:
    ts = now_iso or utc_now_iso()
    cfg = get_config(db)
    is_dev_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower() == "dev"
    global_dry_run = bool(cfg["dry_run"] or is_dev_role)
    allowlist_set = set(get_write_allowlist(db)["barcodes"])

    with db.transaction() as conn:
        pending_rows = conn.execute(
            """
            SELECT ti.*
            FROM task_items ti
            JOIN tasks t ON ti.task_id = t.task_id
            WHERE t.type = 'broadcast' AND ti.status IN ('queued', 'inflight')
            ORDER BY ti.item_id ASC
            """
        ).fetchall()
        items = [dict(r) for r in pending_rows]
        affected_task_ids = sorted({str(it["task_id"]) for it in items})

        # 统计已在 poll_capture 阶段预置为 skipped（如缺映射）的明细数
        pre_skipped_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM task_items ti
            JOIN tasks t ON ti.task_id = t.task_id
            WHERE t.type = 'broadcast' AND t.status = 'queued' AND ti.status = 'skipped'
            """
        ).fetchone()
        pre_skipped_count = int(pre_skipped_row["cnt"] or 0) if pre_skipped_row else 0

        for it in items:
            bc = str(it["barcode"])
            dry_val = 1 if (global_dry_run or (bc not in allowlist_set)) else 0
            if int(it.get("dry_run") or 0) != dry_val:
                it["dry_run"] = dry_val
                conn.execute(
                    "UPDATE task_items SET dry_run = ?, updated_at = ? WHERE item_id = ?",
                    (dry_val, ts, int(it["item_id"])),
                )

    has_inflight = any(str(it.get("status")) == "inflight" for it in items)
    stats = execute_task_items_batched(
        db,
        gw,
        items,
        ts,
        is_retry_or_recovery=has_inflight,
        role=role,
    )

    with db.transaction() as conn:
        queued_tasks = conn.execute(
            "SELECT task_id FROM tasks WHERE type = 'broadcast' AND status = 'queued'"
        ).fetchall()
        all_task_ids = sorted(set(affected_task_ids) | {str(r["task_id"]) for r in queued_tasks})
        for tid in all_task_ids:
            _refresh_task_summary_in_tx(conn, tid, ts, keep_queued=False)

    total_skipped = stats["skipped"] + pre_skipped_count
    return {
        "written": stats["written"],
        "dry": stats["dry"],
        "failed": stats["failed"],
        "skipped": total_skipped,
        "batchSkipped": stats["batchSkipped"],
        "tasksCount": len(all_task_ids),
        "processedItems": stats["processed"],
        "successItems": stats["success"],
        "failedItems": stats["failed"],
        "skippedItems": total_skipped,
        "reconciledItems": stats["reconciled"],
    }


def retry_task(db: Database, gw: Any, task_id: str, now_iso: str | None = None, role: str = "prod") -> dict[str, Any]:
    ts = now_iso or utc_now_iso()
    tid = str(task_id or "").strip()
    with db.read() as conn:
        task_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
        if task_row is None:
            raise ValidationError(f"未找到任务: {tid}", 404)
        failed_rows = conn.execute(
            "SELECT * FROM task_items WHERE task_id = ? AND status = 'failed' ORDER BY item_id ASC",
            (tid,),
        ).fetchall()
        items = [dict(r) for r in failed_rows]

    if items:
        execute_task_items_batched(db, gw, items, ts, is_retry_or_recovery=True, role=role)

    with db.transaction() as conn:
        updated = _refresh_task_summary_in_tx(conn, tid, ts, keep_queued=False)
    if updated is None:
        raise ValidationError(f"未找到任务: {tid}", 404)
    return format_task_row(updated)


def recover_inflight_state(db: Database, gw: Any, now_iso: str | None = None, role: str = "prod") -> dict[str, Any]:
    """服务启动时自动收敛异常中断遗留的在途（inflight/queued）写入与未知回执。"""
    ts = now_iso or utc_now_iso()
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT ti.*
            FROM task_items ti
            JOIN tasks t ON ti.task_id = t.task_id
            WHERE ti.status = 'inflight'
               OR (t.status IN ('inflight', 'running') AND ti.status IN ('queued', 'inflight'))
               OR (ti.status = 'queued' AND ti.intent_state = 'inflight')
            ORDER BY ti.item_id ASC
            """
        ).fetchall()
        items = [dict(r) for r in rows]

    if not items:
        return {"recoveredItems": 0}

    affected_tasks = sorted({str(it["task_id"]) for it in items})
    stats = execute_task_items_batched(db, gw, items, ts, is_retry_or_recovery=True, role=role)
    with db.transaction() as conn:
        for tid in affected_tasks:
            _refresh_task_summary_in_tx(conn, tid, ts, keep_queued=False)
    return {
        "recoveredItems": stats["processed"],
        "reconciledItems": stats["reconciled"],
        "successItems": stats["success"],
    }


def format_task_row(row: dict[str, Any] | Any) -> dict[str, Any]:
    return {
        "task_id": str(row["task_id"]),
        "type": str(row["type"]),
        "trigger": str(row["trigger"]),
        "platform": str(row["platform"]),
        "barcode": str(row["barcode"] or ""),
        "status": str(row["status"]),
        "item_count": int(row["item_count"]),
        "success_count": int(row["success_count"]),
        "failed_count": int(row["failed_count"]),
        "skipped_count": int(row["skipped_count"]),
        "dry_run": bool(row["dry_run"]),
        "message": str(row["message"] or ""),
        "created_at": str(row["created_at"]),
    }


def format_task_item_row(row: dict[str, Any] | Any) -> dict[str, Any]:
    return {
        "item_id": int(row["item_id"]),
        "task_id": str(row["task_id"]),
        "platform": str(row["platform"]),
        "store_code": str(row["store_code"]),
        "warehouse_code": str(row["warehouse_code"]) if row["warehouse_code"] else None,
        "barcode": str(row["barcode"]),
        "sku_id": str(row["sku_id"] or ""),
        "delta": int(row["delta"] or 0),
        "target_qty": int(row["target_qty"]) if row["target_qty"] is not None else None,
        "status": str(row["status"]),
        "reason": str(row["reason"] or ""),
        "dry_run": bool(row["dry_run"]),
    }
