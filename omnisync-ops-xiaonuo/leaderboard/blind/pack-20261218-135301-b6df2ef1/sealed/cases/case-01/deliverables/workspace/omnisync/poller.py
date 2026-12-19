# -*- coding: utf-8 -*-
"""Job: poll_capture —— 三平台流水轮询捕获、去重、回声与广播资格过滤。

Stage 2 热修要点（INC-01）：
1. 回声流水先剔除、后计入单轮封顶预算，避免整轮预算被回声挤占；
2. 封顶只统计「新捕获的非回声事件」，同秒洪峰下仍能持续推进游标（杜绝原地死循环）；
3. 捷通按「游标 + 分块（chunk）」前向推进，并把 ``end_date`` 收窄到块尾所在日期，
   避免倒序翻页空翻未来数据；跨时区 ``+08:00`` 偏移统一归一化为 UTC 后比较。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .db import all_rows, one, tx
from .store import (
    active_cloudx_stores,
    active_swiftc_stores,
    active_targets,
    clear_attention,
    get_config,
    upsert_attention,
)
from .util import fingerprint, fmt_date, fmt_iso, parse_iso, to_int

ACK_KEY_SWIFTC_CAPPED = "swiftc-flow-capped"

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
    max_pages = eng.settings.poll_max_pages
    stats: dict[str, Any] = {
        "mode": mode,
        "captured": 0,
        "queued": 0,
        "echoSkipped": 0,
        "flowCapped": False,
        "droppedNoise": 0,
        "droppedEcho": 0,
        "droppedNotBroadcastable": 0,
        "duplicates": 0,
        "byPlatform": {"cloudx": 0, "riverb": 0, "swiftc": 0},
        "pages": 0,
        "end_date_used": None,
    }

    def handle(
        platform: str,
        source_code: str,
        barcode: str,
        delta: int,
        biz_type: str,
        flow_id: str,
        flow_ts,
        eligible: bool,
        echo: bool,
    ) -> str:
        """返回处置结论：queued / duplicate / echo / noise / not_broadcastable。"""
        if _seen_before(conn, platform, flow_id, source_code, now):
            stats["duplicates"] += 1
            return "duplicate"
        if echo or _consume_ledger(conn, platform, source_code, barcode, delta):
            stats["droppedEcho"] += 1
            stats["echoSkipped"] += 1
            return "echo"
        if delta == 0 or not eligible:
            stats["droppedNotBroadcastable"] += 1
            return "not_broadcastable"
        _queue_event(conn, platform, source_code, barcode, delta, biz_type, flow_id, flow_ts, trigger, now)
        stats["queued"] += 1
        stats["byPlatform"][platform] += 1
        return "queued"

    # ------------------------------------------------------------------ 云象
    cloudx_stores = active_cloudx_stores(conn)
    if cloudx_stores:
        start = fmt_iso(now - timedelta(seconds=eng.settings.cloudx_lookback_sec))
        end = fmt_iso(now)
        page = 1
        while page <= max_pages:
            res = eng.gw.cloudx_poll_flows(cloudx_stores, start, end, page=page, page_size=page_size)
            flows = list(res.get("flows") or [])
            stats["pages"] += 1
            for flow in flows:
                stats["captured"] += 1
                operate_type = str(flow.get("operate_type") or "").strip().upper()
                remark = str(flow.get("remark") or "")
                operator = str(flow.get("operator") or "")
                moving = abs(to_int(flow.get("moving_cnt")))
                echo = (WRITE_MARK in remark) or operator == BOT_OPERATOR
                if operate_type in CLOUDX_OUT:
                    delta = -moving
                elif operate_type in CLOUDX_IN:
                    delta = moving
                elif echo:  # 我方写入产生的未知类型流水仍属回声，先剔除
                    handle("cloudx", str(flow.get("store_code") or ""), str(flow.get("barcode") or ""), 0,
                           operate_type, str(flow.get("flow_id") or ""), flow.get("created_at"), False, True)
                    continue
                else:  # 锁定释放等系统噪音 / 未知类型：保守丢弃
                    stats["droppedNoise"] += 1
                    _seen_before(conn, "cloudx", str(flow.get("flow_id") or ""), flow.get("store_code"), now)
                    continue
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
        while page <= max_pages:
            res = eng.gw.riverb_poll_flows(code, start, end, page=page, page_size=page_size)
            flows = list(res.get("flows") or [])
            stats["pages"] += 1
            for flow in flows:
                stats["captured"] += 1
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
                elif operator == BOT_OPERATOR and WRITE_MARK in reason:
                    handle("riverb", str(flow.get("warehouse_code") or code), str(flow.get("barcode") or ""), 0,
                           biz_type, str(flow.get("flow_id") or ""), flow.get("created_at"), False, True)
                    continue
                else:  # BATCH_ATTR_SWAP 与未知类型：保守忽略
                    stats["droppedNoise"] += 1
                    _seen_before(conn, "riverb", str(flow.get("flow_id") or ""), code, now)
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

    # ------------------------------------------------------------------ 捷通（分块前向推进）
    swiftc_stores = active_swiftc_stores(conn)
    if swiftc_stores:
        lag = max(0, eng.settings.safety_lag_sec)
        lookback = max(0, eng.settings.swiftc_lookback_sec)
        chunk_sec = eng.settings.swiftc_chunk_sec
        hard_end = now - timedelta(seconds=lag)
        raw_cursor = parse_iso(_get_cursor(conn, "swiftc", "*"))
        # 冷启动无游标时直接以 hard_end 为起点（覆盖最近回看窗），避免从很久以前逐块追赶
        cursor = raw_cursor or hard_end
        if cursor > hard_end:
            cursor = hard_end
        chunk_end = min(cursor + timedelta(seconds=chunk_sec), hard_end)
        scan_floor = cursor - timedelta(seconds=lookback)
        start_date = fmt_date(scan_floor)
        end_date = fmt_date(chunk_end)  # 收窄到块尾日期，避免倒序空翻未来数据
        stats["end_date_used"] = end_date
        page = 1
        new_captured = 0
        capped = False
        oldest_captured: datetime | None = None
        while page <= max_pages:
            res = eng.gw.swiftc_poll_flows(swiftc_stores, start_date, end_date, page=page, page_size=page_size)
            flows = list(res.get("flows") or [])
            stats["pages"] += 1
            if not flows:
                break
            hit_floor = False
            for flow in flows:
                created = parse_iso(flow.get("created_at"))  # 统一 UTC，兼容 +08:00
                if created is None:
                    continue
                if created > chunk_end:
                    continue  # 超出本轮块尾（滞后窗内），留给下一轮
                if created < scan_floor:
                    hit_floor = True
                    break
                stats["captured"] += 1
                flow_type = to_int(flow.get("flow_type"))
                delta = to_int(flow.get("change_num"))  # 快照字段不可信，只认 change_num
                operator = str(flow.get("operator") or "")
                operator_uid = to_int(flow.get("operator_uid"))
                echo = (operator == BOT_OPERATOR or operator_uid == BOT_OPERATOR_UID) and flow_type in SWIFTC_ECHO_TYPES
                if flow_type not in SWIFTC_SALE_TYPES and flow_type != SWIFTC_MANUAL_TYPE and not echo:
                    stats["droppedNoise"] += 1
                    _seen_before(conn, "swiftc", str(flow.get("flow_id") or ""), flow.get("store_code"), now)
                    continue
                outcome = handle(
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
                # 封顶只统计新捕获的非回声事件（回声/重复不挤占预算）
                if outcome == "queued":
                    new_captured += 1
                    oldest_captured = created if oldest_captured is None else min(oldest_captured, created)
                    if new_captured >= max_flows:
                        capped = True
                        break
            if capped or hit_floor or not res.get("has_more"):
                break
            page += 1

        stats["flowCapped"] = capped
        if capped and oldest_captured is not None:
            new_cursor = max(oldest_captured, cursor)
        else:
            new_cursor = chunk_end
        if new_cursor > hard_end:
            new_cursor = hard_end
        _set_cursor(conn, "swiftc", "*", fmt_iso(new_cursor), now)
        if capped:
            upsert_attention(
                conn,
                ACK_KEY_SWIFTC_CAPPED,
                fingerprint("swiftc-flow-capped", fmt_iso(new_cursor)),
                "mid",
                "捷通流水单轮封顶",
                f"捷通单轮非回声流水达到上限 {max_flows} 条，游标推进至 {fmt_iso(new_cursor)}，下一轮继续消费积压。",
                int(new_captured),
                {"cursor": fmt_iso(new_cursor), "cap": max_flows},
                now,
            )
        else:
            clear_attention(conn, ACK_KEY_SWIFTC_CAPPED)

    stats["queued_total"] = int(one(conn, "SELECT COUNT(*) AS c FROM events WHERE status = 'queued'")["c"])
    return stats


__all__ = ["capture_flows", "CLOUDX_OUT", "CLOUDX_IN", "ACK_KEY_SWIFTC_CAPPED"]
