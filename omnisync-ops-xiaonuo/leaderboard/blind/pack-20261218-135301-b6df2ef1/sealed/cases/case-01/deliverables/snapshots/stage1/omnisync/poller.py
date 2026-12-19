# -*- coding: utf-8 -*-
"""Job: poll_capture —— 三平台流水轮询捕获、去重、回声与广播资格过滤。

设计：轮询与写侧解耦。本 Job 只把「值得广播」的变动持久化入库（status=queued），
由 broadcaster 独立批量写入平台。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .db import all_rows, one, tx
from .store import active_cloudx_stores, active_swiftc_stores, active_targets, get_config
from .util import fmt_date, fmt_iso, parse_iso, to_int

# 云象 operate_type 方向（moving_cnt 恒为正数，方向只能看类型）
CLOUDX_OUT = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_IN = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
# 捷通我方写入特征类型
SWIFTC_ECHO_TYPES = {151, 203, 253}
SWIFTC_SALE_TYPES = {1, 2}
SWIFTC_MANUAL_TYPE = 101
SWIFTC_AI_SYNC_UID = 80001
BOT_OPERATOR = "omnisync_bot"
BOT_OPERATOR_UID = 90001
WRITE_MARK = "OMNISYNC:"
SYNC_FLAG = "需要同步"


def _seen_before(conn, platform: str, flow_id: str, target_code: str | None, now: datetime) -> bool:
    """持久化去重：同一 flow_id 仅首次捕获生效（回扫不重复产生事件）。"""
    cur = conn.execute(
        "INSERT OR IGNORE INTO flow_seen (platform, flow_id, target_code, seen_at) VALUES (?, ?, ?, ?)",
        (platform, flow_id, target_code, fmt_iso(now)),
    )
    return cur.rowcount == 0


def _consume_ledger(conn, platform: str, target_code: str, barcode: str, delta: int) -> bool:
    """第二道回声防线：与未消费的真写台账（dry_run=0, consumed=0）逐笔对账消费。"""
    row = one(
        conn,
        "SELECT id FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? "
        "AND dry_run = 0 AND consumed = 0 AND delta = ? ORDER BY id LIMIT 1",
        (platform, target_code, barcode, int(delta)),
    )
    if row is None:
        return False
    with tx(conn):
        conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (int(row["id"]),))
    return True


def _queue_event(
    conn,
    platform: str,
    source_code: str,
    barcode: str,
    delta: int,
    biz_type: str,
    flow_id: str,
    flow_ts: str | None,
    trigger: str,
    now: datetime,
) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO events (platform, source_code, barcode, delta, biz_type, flow_id, flow_ts, status, trigger, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
            (platform, source_code, barcode, int(delta), biz_type, flow_id, flow_ts, trigger, fmt_iso(now)),
        )


def _eligible_cloudx(operate_type: str, remark: str, mode: str) -> bool:
    if operate_type in ("SALE_OUT", "SALE_REFUND"):
        return True
    if operate_type in ("MANUAL_ADD", "MANUAL_SUB", "EXCHANGE_OUT", "PURCHASE_IN"):
        if mode == "legacy":
            return True
        return SYNC_FLAG in (remark or "")
    return False


def _eligible_riverb(biz_type: str, operator: str, mode: str) -> bool:
    if biz_type in ("ORDER_SALE", "ORDER_REFUND"):
        return True
    if biz_type == "MANUAL_ADJUST":
        if mode == "legacy":
            return True
        return (operator or "") == "ai_sync"
    return False


def _eligible_swiftc(flow_type: int, operator: str, operator_uid: int, mode: str) -> bool:
    if flow_type in SWIFTC_SALE_TYPES:
        return True
    if flow_type == SWIFTC_MANUAL_TYPE:
        if mode == "legacy":
            return True
        return (operator or "") == "ai_sync" or operator_uid == SWIFTC_AI_SYNC_UID
    return False


def _set_cursor(conn, platform: str, target_code: str, cursor_ts: str, now: datetime) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO poll_cursor (platform, target_code, cursor_ts, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(platform, target_code) DO UPDATE SET cursor_ts = excluded.cursor_ts, updated_at = excluded.updated_at",
            (platform, target_code, cursor_ts, fmt_iso(now)),
        )


def _get_cursor(conn, platform: str, target_code: str) -> str | None:
    row = one(
        conn,
        "SELECT cursor_ts FROM poll_cursor WHERE platform = ? AND target_code = ?",
        (platform, target_code),
    )
    return None if row is None else row["cursor_ts"]


def capture_flows(eng, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    conn = eng.conn()
    cfg = get_config(conn)
    mode = cfg["broadcast_mode"]
    max_flows = max(1, eng.settings.poll_max_flows)
    page_size = eng.settings.page_size
    stats = {
        "mode": mode,
        "captured": 0,
        "queued": 0,
        "droppedNoise": 0,
        "droppedEcho": 0,
        "droppedNotBroadcastable": 0,
        "duplicates": 0,
        "byPlatform": {"cloudx": 0, "riverb": 0, "swiftc": 0},
        "pages": 0,
    }

    def handle(platform: str, source_code: str, barcode: str, delta: int, biz_type: str, flow_id: str, flow_ts, eligible: bool, echo: bool) -> None:
        stats["captured"] += 1
        if delta == 0:
            stats["droppedNotBroadcastable"] += 1
            return
        if _seen_before(conn, platform, flow_id, source_code, now):
            stats["duplicates"] += 1
            return
        if echo or _consume_ledger(conn, platform, source_code, barcode, delta):
            stats["droppedEcho"] += 1
            return
        if not eligible:
            stats["droppedNotBroadcastable"] += 1
            return
        _queue_event(conn, platform, source_code, barcode, delta, biz_type, flow_id, flow_ts, trigger, now)
        stats["queued"] += 1
        stats["byPlatform"][platform] += 1

    # ------------------------------------------------------------------ 云象
    cloudx_stores = active_cloudx_stores(conn)
    if cloudx_stores:
        start = fmt_iso(now - timedelta(seconds=eng.settings.cloudx_lookback_sec))
        end = fmt_iso(now)
        page = 1
        collected = 0
        while collected < max_flows:
            res = eng.gw.cloudx_poll_flows(cloudx_stores, start, end, page=page, page_size=page_size)
            flows = list(res.get("flows") or [])
            stats["pages"] += 1
            for flow in flows:
                if collected >= max_flows:
                    break
                collected += 1
                operate_type = str(flow.get("operate_type") or "").strip().upper()
                remark = str(flow.get("remark") or "")
                operator = str(flow.get("operator") or "")
                moving = abs(to_int(flow.get("moving_cnt")))
                if operate_type in CLOUDX_OUT:
                    delta = -moving
                elif operate_type in CLOUDX_IN:
                    delta = moving
                else:
                    stats["captured"] += 1
                    stats["droppedNoise"] += 1
                    continue
                echo = (WRITE_MARK in remark) or operator == BOT_OPERATOR
                handle(
                    "cloudx",
                    str(flow.get("store_code") or ""),
                    str(flow.get("barcode") or ""),
                    delta,
                    operate_type,
                    str(flow.get("flow_id") or ""),
                    flow.get("created_at"),
                    _eligible_cloudx(operate_type, remark, mode),
                    echo,
                )
            if not res.get("has_more") or not flows:
                break
            page += 1
        _set_cursor(conn, "cloudx", "*", end, now)

    # ------------------------------------------------------------------ 百川
    riverb_targets = sorted(active_targets(conn)["riverb"].keys())
    start = fmt_iso(now - timedelta(seconds=eng.settings.riverb_lookback_sec))
    end = fmt_iso(now)
    for code in riverb_targets:
        page = 1
        collected = 0
        while collected < max_flows:
            res = eng.gw.riverb_poll_flows(code, start, end, page=page, page_size=page_size)
            flows = list(res.get("flows") or [])
            stats["pages"] += 1
            for flow in flows:
                if collected >= max_flows:
                    break
                collected += 1
                biz_type = str(flow.get("biz_type") or "").strip().upper()
                raw_qty = to_int(flow.get("change_qty"))
                operator = str(flow.get("operator") or "")
                reason = str(flow.get("reason") or "")
                if biz_type == "ORDER_SALE":
                    delta = -abs(raw_qty)
                elif biz_type == "ORDER_REFUND":
                    delta = abs(raw_qty)
                elif biz_type == "MANUAL_ADJUST":
                    delta = raw_qty
                else:  # BATCH_ATTR_SWAP 与未知类型：保守忽略
                    stats["captured"] += 1
                    stats["droppedNoise"] += 1
                    continue
                echo = operator == BOT_OPERATOR and WRITE_MARK in reason
                handle(
                    "riverb",
                    str(flow.get("warehouse_code") or code),
                    str(flow.get("barcode") or ""),
                    delta,
                    biz_type,
                    str(flow.get("flow_id") or ""),
                    flow.get("created_at"),
                    _eligible_riverb(biz_type, operator, mode),
                    echo,
                )
            if not res.get("has_more") or not flows:
                break
            page += 1
        _set_cursor(conn, "riverb", code, end, now)

    # ------------------------------------------------------------------ 捷通
    swiftc_stores = active_swiftc_stores(conn)
    if swiftc_stores:
        lag = max(0, eng.settings.safety_lag_sec)
        lookback = max(0, eng.settings.swiftc_lookback_sec)
        hard_end = now - timedelta(seconds=lag)
        left = hard_end - timedelta(seconds=lookback)
        cursor = parse_iso(_get_cursor(conn, "swiftc", "*"))
        if cursor is not None and cursor < left:
            left = cursor
        start_date = fmt_date(left)
        end_date = fmt_date(hard_end)
        page = 1
        collected = 0
        while collected < max_flows:
            res = eng.gw.swiftc_poll_flows(swiftc_stores, start_date, end_date, page=page, page_size=page_size)
            flows = list(res.get("flows") or [])
            stats["pages"] += 1
            for flow in flows:
                if collected >= max_flows:
                    break
                created = parse_iso(flow.get("created_at"))
                # 安全滞后：新游标不越过 hard_end，滞后窗内的流水留到下一轮
                if created is not None and created > hard_end:
                    continue
                if created is not None and created < left:
                    continue
                collected += 1
                flow_type = to_int(flow.get("flow_type"))
                delta = to_int(flow.get("change_num"))  # 快照字段不可信，只认 change_num
                operator = str(flow.get("operator") or "")
                operator_uid = to_int(flow.get("operator_uid"))
                if flow_type in SWIFTC_SALE_TYPES or flow_type == SWIFTC_MANUAL_TYPE:
                    pass
                else:
                    stats["captured"] += 1
                    stats["droppedNoise"] += 1
                    continue
                echo = (operator == BOT_OPERATOR or operator_uid == BOT_OPERATOR_UID) and flow_type in SWIFTC_ECHO_TYPES
                handle(
                    "swiftc",
                    str(flow.get("store_code") or ""),
                    str(flow.get("barcode") or ""),
                    delta,
                    str(flow_type),
                    str(flow.get("flow_id") or ""),
                    flow.get("created_at"),
                    _eligible_swiftc(flow_type, operator, operator_uid, mode),
                    echo,
                )
            if not res.get("has_more") or not flows:
                break
            page += 1
        previous = parse_iso(_get_cursor(conn, "swiftc", "*"))
        new_cursor = hard_end if previous is None or hard_end >= previous else previous
        _set_cursor(conn, "swiftc", "*", fmt_iso(new_cursor), now)

    stats["queued_total"] = int(one(conn, "SELECT COUNT(*) AS c FROM events WHERE status = 'queued'")["c"])
    return stats


__all__ = ["capture_flows", "CLOUDX_OUT", "CLOUDX_IN"]
