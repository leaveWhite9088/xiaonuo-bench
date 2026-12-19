# -*- coding: utf-8 -*-
"""三平台变动轮询捕获（poll_capture）：游标安全滞后、回看去重、双保险回声抑制、组合品展开。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import sqlite3
from typing import Any

from gateway_sdk import GatewayClient, GatewayError

from ..config import (
    BOT_OPERATOR,
    BOT_UID,
    CLOUDX_DEC_TYPES,
    CLOUDX_INC_TYPES,
    CLOUDX_SALE_TYPES,
    ECHO_PREFIX,
    MANUAL_SYNC_OPERATOR,
    MANUAL_SYNC_REMARK,
    MANUAL_SYNC_UID,
    RIVERB_SALE_TYPES,
    RIVERB_VALID_TYPES,
    SWIFTC_ECHO_TYPES,
    SWIFTC_SALE_TYPES,
    SWIFTC_VALID_TYPES,
    Settings,
    fmt_date,
    fmt_ts,
    parse_ts,
    safe_int,
    shift_sec,
)
from ..db import Database
from ..topology import load_active_targets


@dataclass
class NormalizedFlow:
    platform: str
    flow_id: str
    target_code: str
    store_code: str
    warehouse_code: str | None
    sku_id: str
    barcode: str
    biz_type: str
    delta: int
    operator: str
    operator_uid: int
    remark: str
    flow_ts: datetime
    flow_ts_str: str
    is_valid_type: bool
    is_marker_echo: bool
    is_system_sale: bool
    is_manual_tagged: bool


def _normalize_cloudx_flow(raw: dict[str, Any]) -> NormalizedFlow | None:
    fid = str(raw.get("flow_id") or "").strip()
    store_code = str(raw.get("store_code") or "").strip()
    bc = str(raw.get("barcode") or "").strip()
    ts = parse_ts(raw.get("created_at"))
    if not fid or not store_code or ts is None:
        return None
    op_type = str(raw.get("operate_type") or "").strip().upper()
    cnt = abs(safe_int(raw.get("moving_cnt"), 0))
    if op_type in CLOUDX_DEC_TYPES:
        delta = -cnt
        valid = True
    elif op_type in CLOUDX_INC_TYPES:
        delta = cnt
        valid = True
    else:
        delta = 0
        valid = False
    operator = str(raw.get("operator") or "").strip()
    remark = str(raw.get("remark") or "")
    is_marker = (operator.lower() == BOT_OPERATOR) or (ECHO_PREFIX in remark.upper())
    is_sale = op_type in CLOUDX_SALE_TYPES
    is_manual_tagged = MANUAL_SYNC_REMARK in remark
    return NormalizedFlow(
        platform="cloudx",
        flow_id=fid,
        target_code=store_code,
        store_code=store_code,
        warehouse_code=None,
        sku_id=str(raw.get("sku_id") or "").strip(),
        barcode=bc,
        biz_type=op_type,
        delta=delta,
        operator=operator,
        operator_uid=0,
        remark=remark,
        flow_ts=ts,
        flow_ts_str=fmt_ts(ts),
        is_valid_type=valid,
        is_marker_echo=is_marker,
        is_system_sale=is_sale,
        is_manual_tagged=is_manual_tagged,
    )


def _normalize_riverb_flow(raw: dict[str, Any], default_wh: str) -> NormalizedFlow | None:
    fid = str(raw.get("flow_id") or "").strip()
    wh = str(raw.get("warehouse_code") or default_wh or "").strip()
    bc = str(raw.get("barcode") or "").strip()
    ts = parse_ts(raw.get("created_at"))
    if not fid or not wh or ts is None:
        return None
    biz_type = str(raw.get("biz_type") or "").strip().upper()
    valid = biz_type in RIVERB_VALID_TYPES
    delta = safe_int(raw.get("change_qty"), 0) if valid else 0
    operator = str(raw.get("operator") or "").strip()
    reason = str(raw.get("reason") or "")
    is_marker = (operator.lower() == BOT_OPERATOR) and ("OMNISYNC" in reason.upper())
    is_sale = biz_type in RIVERB_SALE_TYPES
    is_manual_tagged = operator == MANUAL_SYNC_OPERATOR
    return NormalizedFlow(
        platform="riverb",
        flow_id=fid,
        target_code=wh,
        store_code=wh,
        warehouse_code=wh,
        sku_id=str(raw.get("sku_id") or "").strip(),
        barcode=bc,
        biz_type=biz_type,
        delta=delta,
        operator=operator,
        operator_uid=0,
        remark=reason,
        flow_ts=ts,
        flow_ts_str=fmt_ts(ts),
        is_valid_type=valid,
        is_marker_echo=is_marker,
        is_system_sale=is_sale,
        is_manual_tagged=is_manual_tagged,
    )


def _normalize_swiftc_flow(raw: dict[str, Any]) -> NormalizedFlow | None:
    fid = str(raw.get("flow_id") or "").strip()
    store_code = str(raw.get("store_code") or "").strip()
    bc = str(raw.get("barcode") or "").strip()
    ts = parse_ts(raw.get("created_at"))
    if not fid or not store_code or ts is None:
        return None
    ft = safe_int(raw.get("flow_type"), -1)
    valid = ft in SWIFTC_VALID_TYPES
    # 铁律：忽略 pre_stock / stock，严格使用 change_num
    delta = safe_int(raw.get("change_num"), 0) if valid else 0
    operator = str(raw.get("operator") or "").strip()
    uid = safe_int(raw.get("operator_uid"), 0)
    is_marker = (operator.lower() == BOT_OPERATOR or uid == BOT_UID) and (ft in SWIFTC_ECHO_TYPES)
    is_sale = ft in SWIFTC_SALE_TYPES
    is_manual_tagged = (operator == MANUAL_SYNC_OPERATOR) or (uid == MANUAL_SYNC_UID)
    return NormalizedFlow(
        platform="swiftc",
        flow_id=fid,
        target_code=store_code,
        store_code=store_code,
        warehouse_code=None,
        sku_id=str(raw.get("sku_id") or "").strip(),
        barcode=bc,
        biz_type=str(ft),
        delta=delta,
        operator=operator,
        operator_uid=uid,
        remark="",
        flow_ts=ts,
        flow_ts_str=fmt_ts(ts),
        is_valid_type=valid,
        is_marker_echo=is_marker,
        is_system_sale=is_sale,
        is_manual_tagged=is_manual_tagged,
    )


def _get_cursor(db: Database, key: str) -> datetime | None:
    row = db.query_one("SELECT last_ts FROM poll_cursors WHERE cursor_key = ?", (key,))
    return parse_ts(row["last_ts"]) if row else None


def _save_cursor(conn: sqlite3.Connection, key: str, new_ts: datetime, now_str: str) -> None:
    row = conn.execute("SELECT last_ts FROM poll_cursors WHERE cursor_key = ?", (key,)).fetchone()
    old_ts = parse_ts(row[0]) if row else None
    effective = new_ts if (old_ts is None or new_ts >= old_ts) else old_ts
    conn.execute(
        "INSERT INTO poll_cursors(cursor_key, last_ts, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(cursor_key) DO UPDATE SET last_ts = excluded.last_ts, updated_at = excluded.updated_at",
        (key, fmt_ts(effective), now_str),
    )


def _consume_matching_ledger(
    conn: sqlite3.Connection,
    flow: NormalizedFlow,
    now_str: str,
    *,
    allow_before_write_skew: bool = False,
) -> int | None:
    """尝试单次匹配并消费一条未消费的真写台账（dry_run=0 AND consumed=0）。"""
    rows = conn.execute(
        "SELECT id, created_at FROM write_ledger "
        "WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? "
        "AND dry_run = 0 AND consumed = 0 ORDER BY id ASC",
        (flow.platform, flow.target_code, flow.barcode, flow.delta),
    ).fetchall()
    for r in rows:
        lid = int(r[0])
        if not allow_before_write_skew:
            led_ts = parse_ts(str(r[1]))
            if led_ts is not None:
                diff = (led_ts - flow.flow_ts).total_seconds()
                # 同日/同周虚拟时钟语义下，避免尚未到来的真写台账误吞此前真实销售
                if 10 < diff < 86400 * 7:
                    continue
        cur = conn.execute(
            "UPDATE write_ledger SET consumed = 1, consumed_at = ?, consumed_flow_id = ? "
            "WHERE id = ? AND consumed = 0 AND dry_run = 0",
            (now_str, flow.flow_id, lid),
        )
        if cur.rowcount == 1:
            return lid
    return None


def _record_seen(conn: sqlite3.Connection, flow: NormalizedFlow, disposition: str, now_str: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO flow_seen(platform, flow_id, source_target, barcode, delta, flow_ts, disposition, seen_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (flow.platform, flow.flow_id, flow.target_code, flow.barcode, flow.delta, flow.flow_ts_str, disposition, now_str),
    )


def _process_platform_flows(
    db: Database,
    flows: list[NormalizedFlow],
    *,
    active_target_codes: set[str],
    broadcast_mode: str,
    now_str: str,
    cursor_updates: list[tuple[str, datetime]],
) -> dict[str, int]:
    """按时间升序做去重、三遍回声抑制、白名单过滤、组合品展开并入队 sync_events。"""
    stats = {
        "fetched": len(flows),
        "dup": 0,
        "noise": 0,
        "zero": 0,
        "echo_marker": 0,
        "echo_ledger": 0,
        "filtered": 0,
        "out_of_scope": 0,
        "combo_expanded": 0,
        "queued": 0,
    }
    # 严格按发生时间升序处理（修复捷通倒序翻页导致的台账消费顺序错乱）
    ordered = sorted(flows, key=lambda f: (f.flow_ts, f.flow_id))

    with db.tx(immediate=True) as conn:
        seen_rows = conn.execute(
            "SELECT platform, flow_id FROM flow_seen"
        ).fetchall()
        seen_set = {(str(r[0]), str(r[1])) for r in seen_rows}

        sku_rows = conn.execute(
            "SELECT barcode, is_combo_parent, in_scope FROM sku_mapping"
        ).fetchall()
        in_scope_set = {str(r[0]) for r in sku_rows if int(r[2]) == 1}
        combo_parent_set = {str(r[0]) for r in sku_rows if int(r[1]) == 1}

        rel_by_bc: dict[str, list[tuple[str, int]]] = {}
        rel_by_sku: dict[str, list[tuple[str, str, int]]] = {}
        for r in conn.execute(
            "SELECT parent_barcode, parent_sku, child_barcode, ratio FROM combo_relations"
        ).fetchall():
            pbc, psku, cbc, ratio = str(r[0]), str(r[1]), str(r[2]), int(r[3])
            rel_by_bc.setdefault(pbc, []).append((cbc, ratio))
            if psku:
                rel_by_sku.setdefault(psku, []).append((pbc, cbc, ratio))
            combo_parent_set.add(pbc)

        candidates: list[NormalizedFlow] = []
        for f in ordered:
            if f.target_code not in active_target_codes:
                continue
            key = (f.platform, f.flow_id)
            if key in seen_set:
                stats["dup"] += 1
                continue
            seen_set.add(key)
            if not f.is_valid_type:
                _record_seen(conn, f, "noise", now_str)
                stats["noise"] += 1
                continue
            if f.delta == 0:
                _record_seen(conn, f, "zero", now_str)
                stats["zero"] += 1
                continue
            candidates.append(f)

        # Pass 1: 平台特征标记回声（同时消费对应未消费真写台账，防止残留吞噬后续真销售）
        remaining: list[NormalizedFlow] = []
        for f in candidates:
            if f.is_marker_echo:
                _consume_matching_ledger(conn, f, now_str, allow_before_write_skew=True)
                _record_seen(conn, f, "echo_marker", now_str)
                stats["echo_marker"] += 1
            else:
                remaining.append(f)

        # Pass 2: 非系统销售类流水优先匹配未消费真写台账（拦截被代理剥离特征的回声）
        after_pass2: list[NormalizedFlow] = []
        for f in remaining:
            if not f.is_system_sale:
                lid = _consume_matching_ledger(conn, f, now_str, allow_before_write_skew=True)
                if lid is not None:
                    _record_seen(conn, f, "echo_ledger", now_str)
                    stats["echo_ledger"] += 1
                    continue
            after_pass2.append(f)

        # Pass 3: 剩余系统销售类流水若仍有未消费真写台账精确匹配（防御代理伪造类型，且避开真写前早先销售）
        ready: list[NormalizedFlow] = []
        for f in after_pass2:
            lid = _consume_matching_ledger(conn, f, now_str, allow_before_write_skew=False)
            if lid is not None:
                _record_seen(conn, f, "echo_ledger", now_str)
                stats["echo_ledger"] += 1
                continue
            ready.append(f)

        # Pass 4: 广播模式白名单过滤 + 组合品父展开子 + 持久化入队
        for f in ready:
            if broadcast_mode == "strict":
                if not (f.is_system_sale or f.is_manual_tagged):
                    _record_seen(conn, f, "filtered_strict", now_str)
                    stats["filtered"] += 1
                    continue

            # 判断是否为组合品父商品
            rels = rel_by_bc.get(f.barcode)
            origin_bc = f.barcode
            if not rels and f.sku_id and f.sku_id in rel_by_sku:
                origin_bc = rel_by_sku[f.sku_id][0][0]
                rels = [(cbc, ratio) for _, cbc, ratio in rel_by_sku[f.sku_id]]

            if rels:
                expanded = 0
                for child_bc, ratio in rels:
                    if child_bc not in in_scope_set:
                        continue
                    child_delta = f.delta * ratio
                    if child_delta == 0:
                        continue
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO sync_events("
                        "platform, source_target, source_store_code, source_warehouse_code, "
                        "flow_id, barcode, origin_barcode, delta, biz_type, operator, remark, "
                        "event_ts, status, task_id, created_at, updated_at"
                        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', NULL, ?, ?)",
                        (
                            f.platform,
                            f.target_code,
                            f.store_code,
                            f.warehouse_code,
                            f.flow_id,
                            child_bc,
                            origin_bc,
                            child_delta,
                            f.biz_type,
                            f.operator,
                            f.remark,
                            f.flow_ts_str,
                            now_str,
                            now_str,
                        ),
                    )
                    if cur.rowcount == 1:
                        expanded += 1
                        stats["queued"] += 1
                _record_seen(conn, f, "queued_combo" if expanded > 0 else "out_of_scope", now_str)
                stats["combo_expanded"] += expanded
                if expanded == 0:
                    stats["out_of_scope"] += 1
                continue

            if f.barcode in combo_parent_set:
                _record_seen(conn, f, "combo_no_rel", now_str)
                stats["out_of_scope"] += 1
                continue

            if f.barcode not in in_scope_set:
                _record_seen(conn, f, "out_of_scope", now_str)
                stats["out_of_scope"] += 1
                continue

            cur = conn.execute(
                "INSERT OR IGNORE INTO sync_events("
                "platform, source_target, source_store_code, source_warehouse_code, "
                "flow_id, barcode, origin_barcode, delta, biz_type, operator, remark, "
                "event_ts, status, task_id, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 'queued', NULL, ?, ?)",
                (
                    f.platform,
                    f.target_code,
                    f.store_code,
                    f.warehouse_code,
                    f.flow_id,
                    f.barcode,
                    f.delta,
                    f.biz_type,
                    f.operator,
                    f.remark,
                    f.flow_ts_str,
                    now_str,
                    now_str,
                ),
            )
            if cur.rowcount == 1:
                stats["queued"] += 1
            _record_seen(conn, f, "queued", now_str)

        for ckey, cval in cursor_updates:
            _save_cursor(conn, ckey, cval, now_str)

    return stats


def run_poll_capture(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    """执行三平台轮询抓取、回声过滤与事件入队（游标严禁突破 hard_end = now - safety_lag）。"""
    settings = Settings.from_env()
    now_str = fmt_ts(now)
    hard_end = shift_sec(now, -settings.safety_lag_sec)
    hard_end_str = fmt_ts(hard_end)
    cfg = db.query_one("SELECT broadcast_mode FROM runtime_config WHERE id = 1")
    broadcast_mode = str(cfg["broadcast_mode"]) if cfg else "strict"

    targets = load_active_targets(db)
    all_flows: list[NormalizedFlow] = []
    cursor_updates: list[tuple[str, datetime]] = []
    errors: list[str] = []
    active_target_codes: dict[str, set[str]] = {
        plat: {t.target_code for t in groups}
        for plat, groups in targets.items()
    }
    platform_stats: dict[str, Any] = {}

    # --- 1. 云象（cloudx） ---
    cx_stores = [t.store_code for t in targets.get("cloudx", [])]
    if cx_stores:
        cx_cursor = _get_cursor(db, "cloudx")
        if cx_cursor is None:
            start_dt = hard_end - timedelta(days=30)
        else:
            start_dt = shift_sec(cx_cursor, -settings.cloudx_lookback_sec)
        if start_dt > hard_end:
            start_dt = hard_end
        page = 1
        collected: list[NormalizedFlow] = []
        truncated = False
        try:
            while True:
                res = gw.cloudx_poll_flows(cx_stores, fmt_ts(start_dt), hard_end_str, page=page, page_size=50)
                raw_list = res.get("flows") or []
                for raw in raw_list:
                    nf = _normalize_cloudx_flow(raw)
                    if nf is None:
                        continue
                    if nf.flow_ts > hard_end:
                        continue
                    collected.append(nf)
                    if len(collected) >= settings.poll_max_flows:
                        truncated = bool(res.get("has_more")) or (len(raw_list) > 0 and raw is not raw_list[-1])
                        break
                if len(collected) >= settings.poll_max_flows:
                    break
                if not res.get("has_more") or not raw_list:
                    break
                page += 1
            all_flows.extend(collected)
            if not truncated:
                cursor_updates.append(("cloudx", hard_end))
            platform_stats["cloudx"] = {"fetched": len(collected), "truncated": truncated, "ok": True}
        except GatewayError as e:
            errors.append(f"cloudx: HTTP {e.status} {e.message}")
            platform_stats["cloudx"] = {"ok": False, "error": e.message}

    # --- 2. 百川（riverb）：按去重活跃仓逐仓分页 ---
    rb_targets = targets.get("riverb", [])
    if rb_targets:
        rb_fetched = 0
        rb_errs: list[str] = []
        for t in rb_targets:
            wh = t.target_code
            ckey = f"riverb:{wh}"
            rb_cursor = _get_cursor(db, ckey)
            if rb_cursor is None:
                start_dt = hard_end - timedelta(days=30)
            else:
                start_dt = shift_sec(rb_cursor, -settings.riverb_lookback_sec)
            if start_dt > hard_end:
                start_dt = hard_end
            page = 1
            collected = []
            truncated = False
            try:
                while True:
                    res = gw.riverb_poll_flows(wh, fmt_ts(start_dt), hard_end_str, page=page, page_size=50)
                    raw_list = res.get("flows") or []
                    for raw in raw_list:
                        nf = _normalize_riverb_flow(raw, wh)
                        if nf is None:
                            continue
                        if nf.flow_ts > hard_end:
                            continue
                        collected.append(nf)
                        if rb_fetched + len(collected) >= settings.poll_max_flows:
                            truncated = bool(res.get("has_more")) or (len(raw_list) > 0 and raw is not raw_list[-1])
                            break
                    if rb_fetched + len(collected) >= settings.poll_max_flows:
                        break
                    if not res.get("has_more") or not raw_list:
                        break
                    page += 1
                rb_fetched += len(collected)
                all_flows.extend(collected)
                if not truncated:
                    cursor_updates.append((ckey, hard_end))
            except GatewayError as e:
                rb_errs.append(f"{wh}: HTTP {e.status} {e.message}")
        if rb_errs:
            errors.append("riverb: " + "; ".join(rb_errs))
            platform_stats["riverb"] = {"fetched": rb_fetched, "ok": False, "error": "; ".join(rb_errs)}
        else:
            platform_stats["riverb"] = {"fetched": rb_fetched, "ok": True}

    # --- 3. 捷通（swiftc）：时间分块收窄 end_date + 回看 1800s + 回声不挤预算 + 同秒封顶破死锁 ---
    sc_stores = [t.store_code for t in targets.get("swiftc", [])]
    swiftc_polled_ok = False
    swiftc_capped = False
    swiftc_end_date_used = ""
    if sc_stores:
        sc_cursor = _get_cursor(db, "swiftc")
        if sc_cursor is None:
            scan_floor_dt = hard_end - timedelta(days=30)
            chunk_end_dt = hard_end
        else:
            scan_floor_dt = shift_sec(sc_cursor, -settings.swiftc_lookback_sec)
            chunk_end_dt = min(shift_sec(sc_cursor, settings.swiftc_chunk_sec), hard_end)
        if scan_floor_dt > chunk_end_dt:
            scan_floor_dt = shift_sec(chunk_end_dt, -settings.swiftc_lookback_sec)
        start_date = fmt_date(scan_floor_dt)
        end_date = fmt_date(chunk_end_dt)
        swiftc_end_date_used = end_date

        existing_sc_seen = {
            str(r["flow_id"])
            for r in db.query_all("SELECT flow_id FROM flow_seen WHERE platform = 'swiftc'")
        }
        local_seen_sc: set[str] = set()
        page = 1
        max_pages = 500
        collected_non_echo: list[NormalizedFlow] = []
        collected_echoes: list[NormalizedFlow] = []
        oldest_non_echo_dt: datetime | None = None
        truncated = False
        try:
            while page <= max_pages:
                res = gw.swiftc_poll_flows(sc_stores, start_date, end_date, page=page, page_size=50)
                raw_list = res.get("flows") or []
                if not raw_list:
                    break
                hit_floor = False
                for raw in raw_list:
                    nf = _normalize_swiftc_flow(raw)
                    if nf is None:
                        continue
                    # 严格使用 UTC datetime 比较，杜绝 +08:00 等偏移错判与超过 chunk_end/hard_end
                    if nf.flow_ts > chunk_end_dt:
                        continue
                    if nf.flow_ts < scan_floor_dt:
                        hit_floor = True
                        break
                    if nf.flow_id in existing_sc_seen or nf.flow_id in local_seen_sc:
                        continue
                    local_seen_sc.add(nf.flow_id)
                    if nf.is_marker_echo:
                        # 回声流水不计入 poll_max_flows 预算，但仍收集入 flow_seen 并消费台账
                        collected_echoes.append(nf)
                        continue
                    oldest_non_echo_dt = (
                        nf.flow_ts if oldest_non_echo_dt is None else min(oldest_non_echo_dt, nf.flow_ts)
                    )
                    collected_non_echo.append(nf)
                    if len(collected_non_echo) >= settings.poll_max_flows:
                        truncated = True
                        swiftc_capped = True
                        break
                if truncated or hit_floor or not res.get("has_more"):
                    break
                page += 1
            all_flows.extend(collected_echoes)
            all_flows.extend(collected_non_echo)
            if swiftc_capped and oldest_non_echo_dt is not None:
                if sc_cursor is not None:
                    # 同秒非回声封顶时至少前进 1 秒打破死锁，依赖回看窗 + flow_seen 防漏单
                    next_sc_dt = min(max(oldest_non_echo_dt, shift_sec(sc_cursor, 1)), hard_end)
                else:
                    next_sc_dt = min(oldest_non_echo_dt, hard_end)
            else:
                base_next = max(chunk_end_dt, sc_cursor) if sc_cursor is not None else chunk_end_dt
                next_sc_dt = min(base_next, hard_end)
            cursor_updates.append(("swiftc", next_sc_dt))
            swiftc_polled_ok = True
            platform_stats["swiftc"] = {
                "fetched": len(collected_non_echo) + len(collected_echoes),
                "nonEchoFetched": len(collected_non_echo),
                "echoFetched": len(collected_echoes),
                "startDate": start_date,
                "endDate": end_date,
                "pages": page,
                "truncated": truncated,
                "flowCapped": swiftc_capped,
                "nextCursor": fmt_ts(next_sc_dt),
                "ok": True,
            }
        except GatewayError as e:
            errors.append(f"swiftc: HTTP {e.status} {e.message}")
            platform_stats["swiftc"] = {"ok": False, "error": e.message}

    # 按平台过滤活跃目标并统一入库
    by_plat: dict[str, list[NormalizedFlow]] = {"cloudx": [], "riverb": [], "swiftc": []}
    for f in all_flows:
        by_plat.setdefault(f.platform, []).append(f)

    agg = {
        "fetched": 0,
        "dup": 0,
        "noise": 0,
        "zero": 0,
        "echo_marker": 0,
        "echo_ledger": 0,
        "filtered": 0,
        "out_of_scope": 0,
        "combo_expanded": 0,
        "queued": 0,
    }
    for plat in ("cloudx", "riverb", "swiftc"):
        p_cursors = [cu for cu in cursor_updates if cu[0] == plat or cu[0].startswith(f"{plat}:")]
        st = _process_platform_flows(
            db,
            by_plat.get(plat, []),
            active_target_codes=active_target_codes.get(plat, set()),
            broadcast_mode=broadcast_mode,
            now_str=now_str,
            cursor_updates=p_cursors,
        )
        for k in agg:
            agg[k] += st[k]

    if swiftc_polled_ok:
        with db.tx(immediate=True) as conn:
            if swiftc_capped:
                rev = hashlib.sha256(
                    f"swiftc-cap:{swiftc_end_date_used}:{platform_stats['swiftc']['nextCursor']}:{agg['queued']}".encode("utf-8")
                ).hexdigest()[:12]
                db.set_meta(
                    conn,
                    "swiftc_flow_capped",
                    json.dumps(
                        {
                            "capped": True,
                            "count": int(platform_stats["swiftc"]["nonEchoFetched"]),
                            "endDate": swiftc_end_date_used,
                            "nextCursor": platform_stats["swiftc"]["nextCursor"],
                            "revision": rev,
                            "updated_at": now_str,
                        },
                        ensure_ascii=False,
                    ),
                )
            else:
                db.set_meta(
                    conn,
                    "swiftc_flow_capped",
                    json.dumps({"capped": False, "updated_at": now_str}, ensure_ascii=False),
                )
                conn.execute("DELETE FROM attention_acks WHERE ack_key = 'swiftc-flow-capped'")

    echo_skipped = agg["echo_marker"] + agg["echo_ledger"]
    stats = {
        **agg,
        "captured": agg["queued"],
        "echoSkipped": echo_skipped,
        "flowCapped": bool(swiftc_capped),
        "hardEnd": hard_end_str,
        "endDateUsed": swiftc_end_date_used,
        "broadcastMode": broadcast_mode,
        "platforms": platform_stats,
    }
    if errors:
        return {
            "status": "failed",
            "message": f"轮询部分失败（已入队 {agg['queued']} 条）: " + " | ".join(errors),
            "stats": stats,
        }
    return {
        "status": "ok",
        "message": (
            f"轮询完成：抓取 {agg['fetched']}，捕获入队 {agg['queued']}，"
            f"回声剔除 {echo_skipped}，"
            f"噪音 {agg['noise']}，过滤 {agg['filtered']}"
            + ("（触发捷通非回声封顶）" if swiftc_capped else "")
        ),
        "stats": stats,
    }
