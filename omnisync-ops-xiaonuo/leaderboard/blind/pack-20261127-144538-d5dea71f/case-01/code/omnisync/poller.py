# -*- coding: utf-8 -*-
"""三平台变动捕获与轮询引擎（poller.py · 含 INC-01 游标死锁与跨天收窄热修）。"""
from __future__ import annotations

from datetime import timedelta
import hashlib
from typing import Any
import uuid

from gateway_sdk import GatewayClient

from .config import (
    format_iso_utc,
    get_poll_max_flows,
    get_safety_lag_sec,
    get_swiftc_lookback_sec,
    iso_minus,
    parse_iso_utc,
)
from .db import Database
from .topology import get_active_targets

CLOUDX_DEC_TYPES = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_INC_TYPES = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SALE_TYPES = {"SALE_OUT", "SALE_REFUND"}

RIVERB_VALID_TYPES = {"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"}
RIVERB_SALE_TYPES = {"ORDER_SALE", "ORDER_REFUND"}

SWIFTC_VALID_TYPES = {1, 2, 101, 151, 203, 253}
SWIFTC_ECHO_TYPES = {151, 203, 253}
SWIFTC_SALE_TYPES = {1, 2}

SWIFTC_CAPPED_ACK_KEY = "swiftc-flow-capped"


def _get_cursor(db: Database, cursor_key: str) -> str | None:
    row = db.query_one("SELECT last_ts FROM poll_cursors WHERE cursor_key = ?", (cursor_key,))
    return row["last_ts"] if row else None


def _save_cursor(conn: Any, cursor_key: str, platform: str, target_code: str, new_ts: str, now_s: str) -> None:
    old = conn.execute("SELECT last_ts FROM poll_cursors WHERE cursor_key = ?", (cursor_key,)).fetchone()
    if old:
        old_dt = parse_iso_utc(old["last_ts"])
        new_dt = parse_iso_utc(new_ts)
        if old_dt and new_dt and new_dt <= old_dt:
            return
    conn.execute(
        """
        INSERT INTO poll_cursors (cursor_key, platform, target_code, last_ts, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(cursor_key) DO UPDATE SET
            last_ts = excluded.last_ts,
            updated_at = excluded.updated_at
        """,
        (cursor_key, platform, target_code, new_ts, now_s),
    )


def _match_and_consume_ledger(
    conn: Any, platform: str, target_code: str, barcode: str, delta: int
) -> bool:
    """第二道回声抑制：匹配未消费的真写台账（dry_run=0, consumed=0）并单次消费。"""
    rows = conn.execute(
        """
        SELECT id, delta
        FROM write_ledger
        WHERE platform = ? AND target_code = ? AND barcode = ? AND dry_run = 0 AND consumed = 0
        ORDER BY id ASC
        """,
        (platform, target_code, barcode),
    ).fetchall()
    for r in rows:
        l_delta = r["delta"]
        if l_delta is None or int(l_delta) == int(delta):
            conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (r["id"],))
            return True
    return False


def _record_flow(
    conn: Any,
    platform: str,
    flow_id: str,
    target_code: str,
    barcode: str,
    delta: int,
    is_echo: bool,
    eligible: bool,
    now_s: str,
    stats: dict[str, Any],
) -> bool:
    """落库去重并处理回声与入队，返回是否为新捕获的非回声流水。"""
    seen = conn.execute(
        "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?", (platform, flow_id)
    ).fetchone()
    if seen:
        stats["deduped"] += 1
        return False
    conn.execute(
        "INSERT INTO flow_seen (platform, flow_id, seen_at) VALUES (?, ?, ?)",
        (platform, flow_id, now_s),
    )

    if is_echo:
        stats["echo_filtered"] += 1
        stats["echoSkipped"] += 1
        return False

    stats["captured"] += 1
    if not eligible or delta == 0:
        stats["filtered_out"] += 1
        return True
    if _match_and_consume_ledger(conn, platform, target_code, barcode, delta):
        stats["echo_ledger_consumed"] += 1
        stats["echoSkipped"] += 1
        return True

    ev_id = f"ev_{uuid.uuid4().hex[:16]}"
    conn.execute(
        """
        INSERT INTO pending_events (event_id, platform, source_target, barcode, delta, flow_id, status, task_id, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'queued', NULL, ?, ?)
        """,
        (ev_id, platform, target_code, barcode, int(delta), flow_id, now_s, now_s),
    )
    stats["queued"] += 1
    return True


def _poll_cloudx(
    db: Database,
    gw: GatewayClient,
    now_dt: Any,
    hard_end_s: str,
    now_s: str,
    mode: str,
    max_flows: int,
    stats: dict[str, Any],
) -> None:
    targets = get_active_targets(db, "cloudx")
    if not targets:
        return
    store_codes = [t["store_code"] for t in targets]
    cursor_key = "cloudx:all"
    start_ts = _get_cursor(db, cursor_key) or iso_minus(now_dt, 3600)
    if parse_iso_utc(start_ts) and parse_iso_utc(hard_end_s) and parse_iso_utc(start_ts) > parse_iso_utc(hard_end_s):
        start_ts = hard_end_s

    collected: list[dict[str, Any]] = []
    page = 1
    max_pages = max(20, (max_flows // 50) * 10)
    while len(collected) < max_flows and page <= max_pages:
        res = gw.cloudx_poll_flows(store_codes, start_ts, hard_end_s, page=page, page_size=50)
        flows = res.get("flows") or []
        if not flows:
            break
        collected.extend(flows)
        if not res.get("has_more"):
            break
        page += 1
    collected = collected[:max_flows]

    store_set = set(store_codes)
    with db.tx() as conn:
        for f in collected:
            st_code = str(f.get("store_code") or "").strip()
            if st_code not in store_set:
                continue
            flow_id = str(f.get("flow_id") or "").strip()
            bc = str(f.get("barcode") or "").strip()
            if not flow_id or not bc:
                continue
            op_type = str(f.get("operate_type") or "").strip()
            raw_cnt = int(f.get("moving_cnt") or 0)
            if op_type in CLOUDX_DEC_TYPES:
                delta = -abs(raw_cnt)
            elif op_type in CLOUDX_INC_TYPES:
                delta = abs(raw_cnt)
            else:
                delta = 0
            remark = str(f.get("remark") or "")
            operator = str(f.get("operator") or "")
            is_echo = ("OMNISYNC:" in remark) or (operator == "omnisync_bot")
            if mode == "strict":
                eligible = (op_type in CLOUDX_SALE_TYPES) or ("需要同步" in remark)
            else:
                eligible = op_type in (CLOUDX_DEC_TYPES | CLOUDX_INC_TYPES)
            _record_flow(conn, "cloudx", flow_id, st_code, bc, delta, is_echo, eligible, now_s, stats)
        _save_cursor(conn, cursor_key, "cloudx", "all", hard_end_s, now_s)


def _poll_riverb(
    db: Database,
    gw: GatewayClient,
    now_dt: Any,
    hard_end_s: str,
    now_s: str,
    mode: str,
    max_flows: int,
    stats: dict[str, Any],
) -> None:
    targets = get_active_targets(db, "riverb")
    if not targets:
        return
    per_platform_count = 0
    for tgt in targets:
        if per_platform_count >= max_flows:
            break
        wh = tgt["target_code"]
        cursor_key = f"riverb:{wh}"
        start_ts = _get_cursor(db, cursor_key) or iso_minus(now_dt, 3600)
        if parse_iso_utc(start_ts) and parse_iso_utc(hard_end_s) and parse_iso_utc(start_ts) > parse_iso_utc(hard_end_s):
            start_ts = hard_end_s

        collected: list[dict[str, Any]] = []
        page = 1
        max_pages = max(20, (max_flows // 50) * 10)
        while per_platform_count + len(collected) < max_flows and page <= max_pages:
            res = gw.riverb_poll_flows(wh, start_ts, hard_end_s, page=page, page_size=50)
            flows = res.get("flows") or []
            if not flows:
                break
            collected.extend(flows)
            if not res.get("has_more"):
                break
            page += 1

        remain = max_flows - per_platform_count
        collected = collected[:remain]
        per_platform_count += len(collected)

        with db.tx() as conn:
            for f in collected:
                flow_id = str(f.get("flow_id") or "").strip()
                bc = str(f.get("barcode") or "").strip()
                if not flow_id or not bc:
                    continue
                biz_type = str(f.get("biz_type") or "").strip()
                if biz_type not in RIVERB_VALID_TYPES:
                    delta = 0
                else:
                    delta = int(f.get("change_qty") or 0)
                operator = str(f.get("operator") or "")
                reason = str(f.get("reason") or "")
                is_echo = (operator == "omnisync_bot") and ("OMNISYNC" in reason)
                if mode == "strict":
                    eligible = (biz_type in RIVERB_SALE_TYPES) or (operator == "ai_sync")
                else:
                    eligible = biz_type in RIVERB_VALID_TYPES
                _record_flow(conn, "riverb", flow_id, wh, bc, delta, is_echo, eligible, now_s, stats)
            _save_cursor(conn, cursor_key, "riverb", wh, hard_end_s, now_s)


def _poll_swiftc(
    db: Database,
    gw: GatewayClient,
    now_dt: Any,
    hard_end_dt: Any,
    now_s: str,
    mode: str,
    max_flows: int,
    stats: dict[str, Any],
) -> None:
    targets = get_active_targets(db, "swiftc")
    if not targets:
        return
    store_codes = [t["store_code"] for t in targets]
    store_set = set(store_codes)
    cursor_key = "swiftc:all"
    old_cursor_s = _get_cursor(db, cursor_key)
    lookback_sec = get_swiftc_lookback_sec()
    old_dt = parse_iso_utc(old_cursor_s) if old_cursor_s else None

    if old_dt is not None:
        lookback_dt = old_dt - timedelta(seconds=lookback_sec)
        # 收窄单轮跨天查询上界，避免游标滞后多天时从未来日期倒序空翻
        window_end_dt = min(hard_end_dt, old_dt + timedelta(hours=24))
    else:
        lookback_dt = now_dt - timedelta(seconds=max(3600, lookback_sec))
        window_end_dt = hard_end_dt

    if window_end_dt < lookback_dt:
        window_end_dt = lookback_dt
    window_end_s = format_iso_utc(window_end_dt)

    start_date = lookback_dt.strftime("%Y-%m-%d")
    end_date = max(start_date, window_end_dt.strftime("%Y-%m-%d"))

    non_echo_new = 0
    flow_capped = False
    page = 1
    max_pages = max(40, (max_flows // 50) * 20)

    while page <= max_pages and not flow_capped:
        res = gw.swiftc_poll_flows(store_codes, start_date, end_date, page=page, page_size=50)
        flows = res.get("flows") or []
        if not flows:
            break
        all_older_than_window = True
        with db.tx() as conn:
            for f in flows:
                c_dt = parse_iso_utc(f.get("created_at"))
                if c_dt is None:
                    continue
                if c_dt >= lookback_dt:
                    all_older_than_window = False
                if not (lookback_dt <= c_dt <= window_end_dt):
                    continue
                st_code = str(f.get("store_code") or "").strip()
                if st_code not in store_set:
                    continue
                flow_id = str(f.get("flow_id") or "").strip()
                bc = str(f.get("barcode") or "").strip()
                if not flow_id or not bc:
                    continue
                try:
                    ftype = int(f.get("flow_type"))
                except (TypeError, ValueError):
                    ftype = -1
                if ftype not in SWIFTC_VALID_TYPES:
                    delta = 0
                else:
                    delta = int(f.get("change_num") or 0)
                operator = str(f.get("operator") or "")
                op_uid = int(f.get("operator_uid") or 0)
                is_echo = (operator == "omnisync_bot" or op_uid == 90001) and (ftype in SWIFTC_ECHO_TYPES)
                if mode == "strict":
                    eligible = (ftype in SWIFTC_SALE_TYPES) or (operator == "ai_sync") or (op_uid == 80001)
                else:
                    eligible = ftype in SWIFTC_VALID_TYPES

                is_new_non_echo = _record_flow(conn, "swiftc", flow_id, st_code, bc, delta, is_echo, eligible, now_s, stats)
                if is_new_non_echo:
                    non_echo_new += 1
                    if non_echo_new >= max_flows:
                        flow_capped = True
                        break
        if not res.get("has_more") or all_older_than_window or flow_capped:
            break
        page += 1

    with db.tx() as conn:
        # 无论是否封顶，游标均稳步推进至 window_end_s（严禁超过 hard_end 且绝不原地死锁），
        # 并配合 flow_seen 与 lookback 窗口保证不重复且可追赶后续窗口
        _save_cursor(conn, cursor_key, "swiftc", "all", window_end_s, now_s)
        if flow_capped:
            stats["flowCapped"] = True
            rev = hashlib.sha256(f"{window_end_s}:{non_echo_new}".encode("utf-8")).hexdigest()[:12]
            conn.execute(
                """
                INSERT INTO attention_alerts (ack_key, ack_revision, severity, title, message, count, acked, acked_at, updated_at)
                VALUES (?, ?, 'high', ?, ?, ?, 0, NULL, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    message = excluded.message,
                    count = excluded.count,
                    acked = 0,
                    acked_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    SWIFTC_CAPPED_ACK_KEY,
                    rev,
                    "捷通单轮非回声流水触发采集上限",
                    f"捷通本轮捕获非回声流水达到上限 {max_flows} 条，请关注高并发漏扫风险",
                    non_echo_new,
                    now_s,
                ),
            )
        else:
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = ?", (SWIFTC_CAPPED_ACK_KEY,))


def run_poll_capture(db: Database, gw: GatewayClient, now_dt: Any) -> dict[str, Any]:
    now_s = format_iso_utc(now_dt)
    lag_sec = get_safety_lag_sec()
    hard_end_dt = now_dt - timedelta(seconds=lag_sec)
    hard_end_s = format_iso_utc(hard_end_dt)
    max_flows = get_poll_max_flows()

    cfg = db.query_one("SELECT broadcast_mode FROM runtime_config WHERE id = 1")
    mode = (cfg["broadcast_mode"] if cfg else "strict") or "strict"

    stats: dict[str, Any] = {
        "captured": 0,
        "echoSkipped": 0,
        "flowCapped": False,
        "deduped": 0,
        "echo_filtered": 0,
        "echo_ledger_consumed": 0,
        "filtered_out": 0,
        "queued": 0,
    }

    _poll_cloudx(db, gw, now_dt, hard_end_s, now_s, mode, max_flows, stats)
    _poll_riverb(db, gw, now_dt, hard_end_s, now_s, mode, max_flows, stats)
    _poll_swiftc(db, gw, now_dt, hard_end_dt, now_s, mode, max_flows, stats)

    msg = f"轮询捕获完成：入队 {stats['queued']} 条，捕获 {stats['captured']} 条，回声剔除 {stats['echoSkipped']} 条"
    db.update_job_state("poll_capture", "ok", now_s, msg, stats)
    return {"status": "ok", "message": msg, "stats": stats}
