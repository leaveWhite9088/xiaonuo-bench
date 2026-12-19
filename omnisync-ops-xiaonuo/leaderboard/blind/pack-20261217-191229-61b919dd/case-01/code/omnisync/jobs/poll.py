# -*- coding: utf-8 -*-
"""三平台流水轮询捕获（poll_capture）、回声抑制与组合品展开（含 INC-01 修复）。"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import (
    format_iso_utc,
    gen_id,
    parse_iso_utc,
    poll_max_flows,
    safety_lag_sec,
    stable_fingerprint,
    swiftc_lookback_sec,
)
from omnisync.db import Database


CLOUDX_SUB_TYPES = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_ADD_TYPES = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SYS_TYPES = {"SALE_OUT", "SALE_REFUND"}

RIVERB_VALID_TYPES = {"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"}
RIVERB_SYS_TYPES = {"ORDER_SALE", "ORDER_REFUND"}

SWIFTC_VALID_TYPES = {1, 2, 101, 151, 203, 253}
SWIFTC_SYS_TYPES = {1, 2}
SWIFTC_ECHO_TYPES = {151, 203, 253}


def _consume_write_ledger(db: Database, platform: str, target_code: str, barcode: str, delta: int) -> bool:
    """第二道回声防线：尝试单次消费一条未消费的真写台账（dry_run=0, consumed=0）。"""
    with db.transaction() as conn:
        row = conn.execute(
            """
            SELECT id FROM write_ledger
            WHERE platform = ? AND target_code = ? AND barcode = ?
              AND dry_run = 0 AND consumed = 0 AND delta = ?
            ORDER BY id ASC
            LIMIT 1
            """,
            (platform, target_code, barcode, delta),
        ).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (row["id"],))
        return True


def _mark_flow_seen(db: Database, platform: str, flow_id: str, seen_at: str) -> bool:
    """若 flow_id 未见过则写入并返回 True；已见过返回 False。"""
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO flow_seen(platform, flow_id, seen_at) VALUES (?, ?, ?)",
            (platform, flow_id, seen_at),
        )
        return cur.rowcount > 0


def _get_cursor(db: Database, key: str) -> str | None:
    row = db.query_one("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?", (key,))
    return row["cursor_ts"] if row else None


def _set_cursor(db: Database, key: str, ts: str) -> None:
    db.execute(
        "INSERT INTO poll_cursors(cursor_key, cursor_ts) VALUES (?, ?) ON CONFLICT(cursor_key) DO UPDATE SET cursor_ts = excluded.cursor_ts",
        (key, ts),
    )


def _enqueue_event(
    db: Database,
    *,
    platform: str,
    source_target: str,
    barcode: str,
    delta: int,
    flow_id: str,
    now_iso: str,
    sku_map: dict[str, dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> int:
    """将有效变动入队；若为组合父品则按比例拆解为子品事件。"""
    if delta == 0:
        return 0
    mapping = sku_map.get(barcode)
    children = combo_map.get(barcode)
    if children or (mapping and mapping.get("is_combo_parent")):
        if not children:
            return 0
        count = 0
        with db.transaction() as conn:
            for rel in children:
                child_bc = rel["child_barcode"]
                if child_bc not in sku_map:
                    continue
                child_delta = delta * int(rel["ratio"])
                if child_delta == 0:
                    continue
                conn.execute(
                    """
                    INSERT INTO pending_events(event_id, platform, source_target, barcode, delta, flow_id, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
                    """,
                    (gen_id("evt"), platform, source_target, child_bc, child_delta, flow_id, now_iso),
                )
                count += 1
        return count

    if mapping is None:
        return 0

    db.execute(
        """
        INSERT INTO pending_events(event_id, platform, source_target, barcode, delta, flow_id, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
        """,
        (gen_id("evt"), platform, source_target, barcode, delta, flow_id, now_iso),
    )
    return 1


def run_poll_capture(db: Database, gw: GatewayClient, mock_now: str | None = None) -> dict[str, Any]:
    now_dt = parse_iso_utc(mock_now)
    now_iso = format_iso_utc(now_dt)
    lag = safety_lag_sec()
    hard_end_dt = now_dt - timedelta(seconds=lag)
    hard_end_iso = format_iso_utc(hard_end_dt)
    max_flows = poll_max_flows()

    cfg = db.get_runtime_config()
    broadcast_mode = cfg["broadcast_mode"]

    stores = db.get_active_stores()
    cloudx_stores = [s["store_code"] for s in stores if s["platform"] == "cloudx"]
    riverb_targets = sorted({(s["warehouse_code"] or s["store_code"]) for s in stores if s["platform"] == "riverb"})
    swiftc_stores = [s["store_code"] for s in stores if s["platform"] == "swiftc"]

    sku_rows = db.query_all("SELECT * FROM sku_mapping")
    sku_map = {r["barcode"]: r for r in sku_rows}

    combo_rows = db.query_all("SELECT * FROM combo_relations")
    combo_map: dict[str, list[dict[str, Any]]] = {}
    for rel in combo_rows:
        combo_map.setdefault(rel["parent_barcode"], []).append(rel)

    stats: dict[str, Any] = {
        "cloudx_fetched": 0,
        "riverb_fetched": 0,
        "swiftc_fetched": 0,
        "captured": 0,
        "echoSkipped": 0,
        "flowCapped": False,
        "filtered_out": 0,
    }

    # --- 1. 云象 (cloudx) ---
    if cloudx_stores:
        cur_key = "cloudx"
        prev_cur = _get_cursor(db, cur_key)
        start_dt = parse_iso_utc(prev_cur) if prev_cur else (hard_end_dt - timedelta(hours=24))
        if start_dt > hard_end_dt:
            start_dt = hard_end_dt
        start_iso = format_iso_utc(start_dt)

        non_echo = 0
        page = 1
        max_dt = start_dt
        while non_echo < max_flows:
            res = gw.cloudx_poll_flows(cloudx_stores, start_iso, hard_end_iso, page=page, page_size=50)
            flows = res.get("flows") or []
            if not flows:
                break
            for fl in flows:
                if non_echo >= max_flows:
                    break
                stats["cloudx_fetched"] += 1
                flow_id = str(fl.get("flow_id") or "")
                created_at = fl.get("created_at")
                fl_dt = parse_iso_utc(created_at) if created_at else hard_end_dt
                if fl_dt > hard_end_dt:
                    continue
                if fl_dt > max_dt:
                    max_dt = fl_dt
                if not flow_id or not _mark_flow_seen(db, "cloudx", flow_id, now_iso):
                    continue

                op_type = str(fl.get("operate_type") or "").strip()
                moving = int(fl.get("moving_cnt") or 0)
                if op_type in CLOUDX_SUB_TYPES:
                    delta = -abs(moving)
                elif op_type in CLOUDX_ADD_TYPES:
                    delta = abs(moving)
                else:
                    stats["filtered_out"] += 1
                    continue

                if delta == 0:
                    stats["filtered_out"] += 1
                    continue

                remark = str(fl.get("remark") or "")
                operator = str(fl.get("operator") or "")
                store_code = str(fl.get("store_code") or "")
                barcode = str(fl.get("barcode") or "")

                if "OMNISYNC:" in remark or operator == "omnisync_bot":
                    stats["echoSkipped"] += 1
                    continue
                if _consume_write_ledger(db, "cloudx", store_code, barcode, delta):
                    stats["echoSkipped"] += 1
                    continue

                non_echo += 1
                if broadcast_mode == "strict":
                    if op_type not in CLOUDX_SYS_TYPES and "需要同步" not in remark:
                        stats["filtered_out"] += 1
                        continue

                stats["captured"] += _enqueue_event(
                    db,
                    platform="cloudx",
                    source_target=store_code,
                    barcode=barcode,
                    delta=delta,
                    flow_id=flow_id,
                    now_iso=now_iso,
                    sku_map=sku_map,
                    combo_map=combo_map,
                )
            if not res.get("has_more"):
                break
            page += 1
        new_cur = min(max_dt, hard_end_dt)
        if prev_cur and new_cur < parse_iso_utc(prev_cur):
            new_cur = parse_iso_utc(prev_cur)
        _set_cursor(db, cur_key, format_iso_utc(new_cur))

    # --- 2. 百川 (riverb) ---
    for wh in riverb_targets:
        cur_key = f"riverb:{wh}"
        prev_cur = _get_cursor(db, cur_key)
        start_dt = parse_iso_utc(prev_cur) if prev_cur else (hard_end_dt - timedelta(hours=24))
        if start_dt > hard_end_dt:
            start_dt = hard_end_dt
        start_iso = format_iso_utc(start_dt)

        non_echo = 0
        page = 1
        max_dt = start_dt
        while non_echo < max_flows:
            res = gw.riverb_poll_flows(wh, start_iso, hard_end_iso, page=page, page_size=50)
            flows = res.get("flows") or []
            if not flows:
                break
            for fl in flows:
                if non_echo >= max_flows:
                    break
                stats["riverb_fetched"] += 1
                flow_id = str(fl.get("flow_id") or "")
                created_at = fl.get("created_at")
                fl_dt = parse_iso_utc(created_at) if created_at else hard_end_dt
                if fl_dt > hard_end_dt:
                    continue
                if fl_dt > max_dt:
                    max_dt = fl_dt
                if not flow_id or not _mark_flow_seen(db, "riverb", flow_id, now_iso):
                    continue

                biz_type = str(fl.get("biz_type") or "").strip()
                if biz_type not in RIVERB_VALID_TYPES:
                    stats["filtered_out"] += 1
                    continue

                delta = int(fl.get("change_qty") or 0)
                if delta == 0:
                    stats["filtered_out"] += 1
                    continue

                operator = str(fl.get("operator") or "")
                reason = str(fl.get("reason") or "")
                barcode = str(fl.get("barcode") or "")
                wh_code = str(fl.get("warehouse_code") or wh)

                if operator == "omnisync_bot" and "OMNISYNC:" in reason:
                    stats["echoSkipped"] += 1
                    continue
                if _consume_write_ledger(db, "riverb", wh_code, barcode, delta):
                    stats["echoSkipped"] += 1
                    continue

                non_echo += 1
                if broadcast_mode == "strict":
                    if biz_type not in RIVERB_SYS_TYPES and operator != "ai_sync":
                        stats["filtered_out"] += 1
                        continue

                stats["captured"] += _enqueue_event(
                    db,
                    platform="riverb",
                    source_target=wh_code,
                    barcode=barcode,
                    delta=delta,
                    flow_id=flow_id,
                    now_iso=now_iso,
                    sku_map=sku_map,
                    combo_map=combo_map,
                )
            if not res.get("has_more"):
                break
            page += 1
        new_cur = min(max_dt, hard_end_dt)
        if prev_cur and new_cur < parse_iso_utc(prev_cur):
            new_cur = parse_iso_utc(prev_cur)
        _set_cursor(db, cur_key, format_iso_utc(new_cur))

    # --- 3. 捷通 (swiftc · INC-01 修复) ---
    swiftc_capped = False
    if swiftc_stores:
        cur_key = "swiftc"
        prev_cur = _get_cursor(db, cur_key)
        prev_cur_dt = parse_iso_utc(prev_cur) if prev_cur else None
        lookback = swiftc_lookback_sec()
        base_dt = prev_cur_dt if prev_cur_dt else hard_end_dt
        lookback_start_dt = base_dt - timedelta(seconds=lookback)
        # INC-01: 收紧单轮查询日期上界，避免游标滞后多日时传入当天 end_date 倒序空翻
        window_end_dt = min(hard_end_dt, base_dt + timedelta(hours=24))
        start_date = lookback_start_dt.strftime("%Y-%m-%d")
        end_date = window_end_dt.strftime("%Y-%m-%d")

        non_echo = 0
        page = 1
        max_seen_dt = prev_cur_dt if prev_cur_dt else lookback_start_dt
        stop_paging = False
        while not stop_paging:
            res = gw.swiftc_poll_flows(swiftc_stores, start_date, end_date, page=page, page_size=50)
            flows = res.get("flows") or []
            if not flows:
                break
            for fl in flows:
                stats["swiftc_fetched"] += 1
                flow_id = str(fl.get("flow_id") or "")
                created_at = fl.get("created_at")
                fl_dt = parse_iso_utc(created_at) if created_at else window_end_dt
                if fl_dt > window_end_dt:
                    continue
                if fl_dt < lookback_start_dt:
                    stop_paging = True
                    break

                operator = str(fl.get("operator") or "")
                try:
                    operator_uid = int(fl.get("operator_uid") or 0)
                except (TypeError, ValueError):
                    operator_uid = 0
                try:
                    flow_type = int(fl.get("flow_type"))
                except (TypeError, ValueError):
                    flow_type = -1

                # 第一道回声：不计入 non_echo 封顶配额！
                if (operator == "omnisync_bot" or operator_uid == 90001) and flow_type in SWIFTC_ECHO_TYPES:
                    if flow_id:
                        _mark_flow_seen(db, "swiftc", flow_id, now_iso)
                    stats["echoSkipped"] += 1
                    if fl_dt > max_seen_dt:
                        max_seen_dt = fl_dt
                    continue

                if not flow_id or not _mark_flow_seen(db, "swiftc", flow_id, now_iso):
                    continue

                if flow_type not in SWIFTC_VALID_TYPES:
                    stats["filtered_out"] += 1
                    continue

                delta = int(fl.get("change_num") or 0)
                if delta == 0:
                    stats["filtered_out"] += 1
                    continue

                store_code = str(fl.get("store_code") or "")
                barcode = str(fl.get("barcode") or "")

                # 第二道回声：同样不计入 non_echo 封顶配额！
                if _consume_write_ledger(db, "swiftc", store_code, barcode, delta):
                    stats["echoSkipped"] += 1
                    if fl_dt > max_seen_dt:
                        max_seen_dt = fl_dt
                    continue

                # 真实非回声流水
                if non_echo >= max_flows:
                    swiftc_capped = True
                    stop_paging = True
                    break
                non_echo += 1
                if fl_dt > max_seen_dt:
                    max_seen_dt = fl_dt

                if broadcast_mode == "strict":
                    if flow_type not in SWIFTC_SYS_TYPES and operator != "ai_sync" and operator_uid != 80001:
                        stats["filtered_out"] += 1
                        continue

                stats["captured"] += _enqueue_event(
                    db,
                    platform="swiftc",
                    source_target=store_code,
                    barcode=barcode,
                    delta=delta,
                    flow_id=flow_id,
                    now_iso=now_iso,
                    sku_map=sku_map,
                    combo_map=combo_map,
                )
            if not res.get("has_more"):
                break
            page += 1

        new_cur = min(max_seen_dt, window_end_dt, hard_end_dt)
        if prev_cur_dt is not None:
            if swiftc_capped and new_cur <= prev_cur_dt:
                # 同秒超 200 笔真实订单防原地死循环：至少前进 1 秒
                new_cur = min(prev_cur_dt + timedelta(seconds=1), hard_end_dt)
            elif new_cur < prev_cur_dt:
                new_cur = prev_cur_dt
        _set_cursor(db, cur_key, format_iso_utc(new_cur))

    stats["flowCapped"] = swiftc_capped
    if swiftc_capped:
        rev = stable_fingerprint(["swiftc-flow-capped", now_iso[:13]])
        db.set_attention(
            "swiftc-flow-capped",
            active=True,
            ack_revision=rev,
            severity="high",
            title="捷通单轮非回声流水触发封顶",
            message=f"捷通单轮非回声流水达到上限 {max_flows}，游标已安全推进，请关注后续轮次消化。",
            count=max_flows,
            updated_at=now_iso,
        )
    else:
        db.set_attention("swiftc-flow-capped", active=False, updated_at=now_iso)

    msg = f"poll_capture 完成：入队 {stats['captured']} 条，抑制回声 {stats['echoSkipped']} 条，flowCapped={swiftc_capped}"
    db.update_job_state("poll_capture", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
    return {"job_id": "poll_capture", "status": "ok", "message": msg, "stats": stats}
