# -*- coding: utf-8 -*-
"""三平台库存变动轮询捕获（poll_capture）：游标滞后钳制、跨天收窄、回声不占预算、同秒防死锁、去重与组合品展开。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.db import Database
from omnisync.utils import (
    format_iso_utc,
    get_env_int,
    parse_iso_utc,
    short_fingerprint,
    store_target_code,
)

CLOUDX_SUB_TYPES = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_ADD_TYPES = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SYS_TYPES = {"SALE_OUT", "SALE_REFUND"}

RIVERB_SYS_TYPES = {"ORDER_SALE", "ORDER_REFUND"}
RIVERB_VALID_TYPES = {"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"}

SWIFTC_SYS_TYPES = {1, 2}
SWIFTC_ECHO_TYPES = {151, 203, 253}
SWIFTC_VALID_TYPES = {1, 2, 101, 151, 203, 253}

MAX_SWIFTC_PAGES_GUARD = 500


def _get_cursor(conn: sqlite3.Connection, key: str) -> datetime | None:
    row = conn.execute("SELECT last_ts FROM poll_cursors WHERE cursor_key = ?", (key,)).fetchone()
    return parse_iso_utc(row["last_ts"]) if row else None


def _set_cursor(conn: sqlite3.Connection, key: str, dt: datetime, now_iso: str) -> None:
    old = _get_cursor(conn, key)
    if old is not None and dt < old:
        dt = old
    conn.execute(
        """
        INSERT INTO poll_cursors(cursor_key, last_ts, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(cursor_key) DO UPDATE SET
            last_ts = excluded.last_ts,
            updated_at = excluded.updated_at
        """,
        (key, format_iso_utc(dt), now_iso),
    )


def _consume_write_ledger(
    conn: sqlite3.Connection,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
) -> bool:
    """第二道回声抑制：匹配未消费的真写台账（dry_run=0, consumed=0）并单次消费。"""
    rows = conn.execute(
        """
        SELECT id, delta FROM write_ledger
        WHERE platform = ? AND target_code = ? AND barcode = ?
          AND dry_run = 0 AND consumed = 0
        ORDER BY id ASC
        """,
        (platform, target_code, barcode),
    ).fetchall()
    for r in rows:
        ld = r["delta"]
        if ld is not None and int(ld) == int(delta):
            conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (r["id"],))
            return True
    return False


def _is_platform_echo(platform: str, flow: dict[str, Any]) -> bool:
    """第一道回声抑制：按平台特征标记识别我方写入流水。"""
    if platform == "cloudx":
        op = str(flow.get("operator") or "")
        remark = str(flow.get("remark") or "")
        return op == "omnisync_bot" or "OMNISYNC:" in remark
    if platform == "riverb":
        op = str(flow.get("operator") or "")
        reason = str(flow.get("reason") or "")
        return op == "omnisync_bot" and "OMNISYNC:" in reason
    if platform == "swiftc":
        op = str(flow.get("operator") or "")
        uid = flow.get("operator_uid")
        ft = flow.get("flow_type")
        try:
            ft_int = int(ft) if ft is not None else -1
        except (TypeError, ValueError):
            ft_int = -1
        try:
            uid_int = int(uid) if uid is not None else -1
        except (TypeError, ValueError):
            uid_int = -1
        return (op == "omnisync_bot" or uid_int == 90001) and ft_int in SWIFTC_ECHO_TYPES
    return False


def _passes_broadcast_mode(platform: str, flow: dict[str, Any], mode: str) -> bool:
    """strict vs legacy 广播资格判定（调用前已确保非未知类型、非回声、非零变动）。"""
    if mode == "legacy":
        return True
    if platform == "cloudx":
        op_type = str(flow.get("operate_type") or "")
        if op_type in CLOUDX_SYS_TYPES:
            return True
        remark = str(flow.get("remark") or "")
        return "需要同步" in remark
    if platform == "riverb":
        biz = str(flow.get("biz_type") or "")
        if biz in RIVERB_SYS_TYPES:
            return True
        op = str(flow.get("operator") or "")
        return biz == "MANUAL_ADJUST" and op == "ai_sync"
    if platform == "swiftc":
        try:
            ft_int = int(flow.get("flow_type"))
        except (TypeError, ValueError):
            return False
        if ft_int in SWIFTC_SYS_TYPES:
            return True
        op = str(flow.get("operator") or "")
        try:
            uid_int = int(flow.get("operator_uid")) if flow.get("operator_uid") is not None else -1
        except (TypeError, ValueError):
            uid_int = -1
        return op == "ai_sync" or uid_int == 80001
    return False


def _extract_delta(platform: str, flow: dict[str, Any]) -> int | None:
    """解析三平台流水变动量；未知类型/噪音返回 None（fail-safe 保守丢弃）。"""
    if platform == "cloudx":
        op_type = str(flow.get("operate_type") or "")
        raw_cnt = flow.get("moving_cnt")
        if raw_cnt is None:
            return None
        cnt = abs(int(raw_cnt))
        if op_type in CLOUDX_SUB_TYPES:
            return -cnt
        if op_type in CLOUDX_ADD_TYPES:
            return cnt
        return None
    if platform == "riverb":
        biz = str(flow.get("biz_type") or "")
        if biz not in RIVERB_VALID_TYPES:
            return None
        raw_qty = flow.get("change_qty")
        if raw_qty is None:
            return None
        return int(raw_qty)
    if platform == "swiftc":
        try:
            ft_int = int(flow.get("flow_type"))
        except (TypeError, ValueError):
            return None
        if ft_int not in SWIFTC_VALID_TYPES:
            return None
        raw_num = flow.get("change_num")
        if raw_num is None:
            return None
        return int(raw_num)
    return None


def _process_flows(
    conn: sqlite3.Connection,
    *,
    platform: str,
    flows: list[dict[str, Any]],
    hard_end: datetime,
    mode: str,
    scope_map: dict[str, dict[str, Any]],
    combo_map: dict[str, list[tuple[str, int]]],
    now_iso: str,
    stats: dict[str, Any],
) -> tuple[datetime | None, datetime | None]:
    """过滤、去重、回声抑制、组合品展开并入队 pending_events。返回 (max_ts, min_ts)。"""
    max_ts: datetime | None = None
    min_ts: datetime | None = None
    for flow in flows:
        flow_id = str(flow.get("flow_id") or "").strip()
        if not flow_id:
            continue
        created_raw = str(flow.get("created_at") or "")
        if not created_raw:
            continue
        flow_ts = parse_iso_utc(created_raw)
        if flow_ts > hard_end:
            stats["lag_deferred"] += 1
            continue
        if max_ts is None or flow_ts > max_ts:
            max_ts = flow_ts
        if min_ts is None or flow_ts < min_ts:
            min_ts = flow_ts

        exists = conn.execute(
            "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?",
            (platform, flow_id),
        ).fetchone()
        if exists:
            stats["dedup_skipped"] += 1
            continue
        conn.execute(
            "INSERT INTO flow_seen(platform, flow_id, seen_at) VALUES (?, ?, ?)",
            (platform, flow_id, now_iso),
        )

        # 第一道回声抑制：先判回声（不计入有效 captured，单独计 echoSkipped）
        delta = _extract_delta(platform, flow)
        barcode = str(flow.get("barcode") or "").strip()
        target_code = (
            str(flow.get("warehouse_code") or "").strip()
            if platform == "riverb"
            else str(flow.get("store_code") or "").strip()
        )

        if _is_platform_echo(platform, flow):
            if target_code and barcode and delta is not None and delta != 0:
                _consume_write_ledger(
                    conn,
                    platform=platform,
                    target_code=target_code,
                    barcode=barcode,
                    delta=delta,
                )
            stats["echoSkipped"] += 1
            stats["echo_suppressed"] += 1
            continue

        stats["captured"] += 1

        if delta is None or delta == 0:
            stats["noise_dropped"] += 1
            continue

        if not barcode or barcode not in scope_map:
            stats["out_of_scope"] += 1
            continue

        if not target_code:
            continue

        # 第二道回声抑制：write_ledger 单次真写消费对账
        if _consume_write_ledger(
            conn,
            platform=platform,
            target_code=target_code,
            barcode=barcode,
            delta=delta,
        ):
            stats["echoSkipped"] += 1
            stats["echo_suppressed"] += 1
            continue

        if not _passes_broadcast_mode(platform, flow, mode):
            stats["mode_filtered"] += 1
            continue

        # 组合品父展开子（组合父严禁直写）
        sku_info = scope_map[barcode]
        children = combo_map.get(barcode)
        if children:
            for child_bc, ratio in children:
                child_delta = delta * int(ratio)
                if child_delta == 0:
                    continue
                conn.execute(
                    """
                    INSERT INTO pending_events
                        (platform, source_target, barcode, delta, flow_id, occurred_at, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
                    """,
                    (platform, target_code, child_bc, child_delta, flow_id, format_iso_utc(flow_ts), now_iso),
                )
                stats["queued"] += 1
                stats["combo_expanded"] += 1
        elif int(sku_info.get("is_combo_parent") or 0) == 1:
            stats["noise_dropped"] += 1
        else:
            conn.execute(
                """
                INSERT INTO pending_events
                    (platform, source_target, barcode, delta, flow_id, occurred_at, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
                """,
                (platform, target_code, barcode, delta, flow_id, format_iso_utc(flow_ts), now_iso),
            )
            stats["queued"] += 1

    return max_ts, min_ts


def run_poll_capture(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    """轮询三平台新增流水并入队 pending_events（含 INC-01 捷通防死锁与跨天收窄）。"""
    now_iso = format_iso_utc(now)
    lag_sec = get_env_int("OMNISYNC_SAFETY_LAG_SEC", 120)
    lookback_sec = get_env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)
    max_flows = get_env_int("OMNISYNC_POLL_MAX_FLOWS", 200)
    hard_end = now - timedelta(seconds=lag_sec)

    cfg = db.get_config()
    mode = cfg["broadcast_mode"]

    with db.read() as conn:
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
        combo_map: dict[str, list[tuple[str, int]]] = {}
        for r in conn.execute(
            "SELECT parent_barcode, child_barcode, ratio FROM combo_relations"
        ).fetchall():
            combo_map.setdefault(r["parent_barcode"], []).append(
                (r["child_barcode"], int(r["ratio"]))
            )
        old_cursors = {
            r["cursor_key"]: parse_iso_utc(r["last_ts"])
            for r in conn.execute("SELECT cursor_key, last_ts FROM poll_cursors").fetchall()
        }
        seen_swiftc_ids = {
            str(r["flow_id"])
            for r in conn.execute("SELECT flow_id FROM flow_seen WHERE platform = 'swiftc'").fetchall()
        }

    cloudx_stores = sorted({s["store_code"] for s in stores if s["platform"] == "cloudx"})
    riverb_targets = sorted(
        {store_target_code("riverb", s["store_code"], s["warehouse_code"]) for s in stores if s["platform"] == "riverb"}
    )
    swiftc_stores = sorted({s["store_code"] for s in stores if s["platform"] == "swiftc"})

    stats: dict[str, Any] = {
        "captured": 0,
        "queued": 0,
        "dedup_skipped": 0,
        "echoSkipped": 0,
        "echo_suppressed": 0,
        "noise_dropped": 0,
        "out_of_scope": 0,
        "mode_filtered": 0,
        "lag_deferred": 0,
        "combo_expanded": 0,
        "flowCapped": False,
    }

    # 1. 拉取云象流水
    cx_flows_all: list[dict[str, Any]] = []
    cx_truncated = False
    if cloudx_stores:
        cx_old = old_cursors.get("cloudx:all")
        cx_start = cx_old if cx_old is not None else (hard_end - timedelta(hours=24))
        if cx_start <= hard_end:
            page = 1
            while len(cx_flows_all) < max_flows:
                page_size = min(50, max_flows - len(cx_flows_all))
                resp = gw.cloudx_poll_flows(
                    cloudx_stores,
                    format_iso_utc(cx_start),
                    format_iso_utc(hard_end),
                    page=page,
                    page_size=page_size,
                )
                batch = resp.get("flows") or []
                cx_flows_all.extend(batch)
                if not resp.get("has_more") or not batch:
                    break
                if len(cx_flows_all) >= max_flows:
                    cx_truncated = True
                    break
                page += 1

    # 2. 按共享仓去重拉取百川流水
    rb_flows_by_wh: dict[str, tuple[list[dict[str, Any]], bool]] = {}
    for wh in riverb_targets:
        key = f"riverb:{wh}"
        rb_old = old_cursors.get(key)
        rb_start = rb_old if rb_old is not None else (hard_end - timedelta(hours=24))
        flows_wh: list[dict[str, Any]] = []
        truncated = False
        if rb_start <= hard_end:
            page = 1
            while len(flows_wh) < max_flows:
                page_size = min(50, max_flows - len(flows_wh))
                resp = gw.riverb_poll_flows(
                    wh,
                    format_iso_utc(rb_start),
                    format_iso_utc(hard_end),
                    page=page,
                    page_size=page_size,
                )
                batch = resp.get("flows") or []
                flows_wh.extend(batch)
                if not resp.get("has_more") or not batch:
                    break
                if len(flows_wh) >= max_flows:
                    truncated = True
                    break
                page += 1
        rb_flows_by_wh[wh] = (flows_wh, truncated)

    # 3. 拉取捷通流水（INC-01：跨天收窄 end_date + 回声与已去重流水不占预算 + 同秒封顶防死锁）
    sc_flows_all: list[dict[str, Any]] = []
    sc_flow_capped = False
    sc_window_end = hard_end
    sc_oldest_non_echo_ts: datetime | None = None
    if swiftc_stores:
        sc_old = old_cursors.get("swiftc:all")
        if sc_old is not None and sc_old.date() < hard_end.date():
            # 跨天积压：将 end_date 收窄到游标所在自然日，避免倒序空翻后续天数
            next_midnight = datetime(
                sc_old.year, sc_old.month, sc_old.day, tzinfo=timezone.utc
            ) + timedelta(days=1)
            sc_window_end = min(hard_end, next_midnight)
            end_date = sc_old.strftime("%Y-%m-%d")
        else:
            sc_window_end = hard_end
            end_date = hard_end.strftime("%Y-%m-%d")

        base_dt = sc_old if sc_old is not None else (sc_window_end - timedelta(seconds=lookback_sec))
        lookback_start = base_dt - timedelta(seconds=lookback_sec)
        start_date = lookback_start.strftime("%Y-%m-%d")

        page = 1
        non_echo_new_count = 0
        seen_in_this_run: set[str] = set()
        while page <= MAX_SWIFTC_PAGES_GUARD:
            resp = gw.swiftc_poll_flows(
                swiftc_stores,
                start_date,
                end_date,
                page=page,
                page_size=50,
            )
            batch = resp.get("flows") or []
            if not batch:
                break
            stop_early = False
            for f in batch:
                fid = str(f.get("flow_id") or "").strip()
                ts_raw = f.get("created_at")
                if not fid or not ts_raw:
                    continue
                fts = parse_iso_utc(str(ts_raw))
                if fts > sc_window_end:
                    stats["lag_deferred"] += 1
                    continue
                if fts < lookback_start:
                    stop_early = True
                    continue
                if fid in seen_swiftc_ids or fid in seen_in_this_run:
                    stats["dedup_skipped"] += 1
                    continue
                seen_in_this_run.add(fid)

                # 回声流水不计入 POLL_MAX_FLOWS 预算，防止校准洪峰挤占真实销售
                if _is_platform_echo("swiftc", f):
                    sc_flows_all.append(f)
                    continue

                if non_echo_new_count >= max_flows:
                    sc_flow_capped = True
                    break

                sc_flows_all.append(f)
                non_echo_new_count += 1
                if sc_oldest_non_echo_ts is None or fts < sc_oldest_non_echo_ts:
                    sc_oldest_non_echo_ts = fts

            if sc_flow_capped or stop_early or not resp.get("has_more"):
                break
            page += 1

    stats["flowCapped"] = sc_flow_capped

    # 4. 统一在写事务内处理流水、去重、回声消费、入队、推进游标与维护告警
    with db.write() as conn:
        if cloudx_stores:
            cx_max, _ = _process_flows(
                conn,
                platform="cloudx",
                flows=cx_flows_all,
                hard_end=hard_end,
                mode=mode,
                scope_map=scope_map,
                combo_map=combo_map,
                now_iso=now_iso,
                stats=stats,
            )
            new_cx_cur = cx_max if (cx_truncated and cx_max is not None) else hard_end
            _set_cursor(conn, "cloudx:all", min(new_cx_cur, hard_end), now_iso)

        for wh, (flows_wh, truncated) in rb_flows_by_wh.items():
            rb_max, _ = _process_flows(
                conn,
                platform="riverb",
                flows=flows_wh,
                hard_end=hard_end,
                mode=mode,
                scope_map=scope_map,
                combo_map=combo_map,
                now_iso=now_iso,
                stats=stats,
            )
            new_rb_cur = rb_max if (truncated and rb_max is not None) else hard_end
            _set_cursor(conn, f"riverb:{wh}", min(new_rb_cur, hard_end), now_iso)

        if swiftc_stores:
            _process_flows(
                conn,
                platform="swiftc",
                flows=sc_flows_all,
                hard_end=sc_window_end,
                mode=mode,
                scope_map=scope_map,
                combo_map=combo_map,
                now_iso=now_iso,
                stats=stats,
            )
            if not sc_flow_capped:
                new_sc_cur = sc_window_end
            else:
                sc_old = old_cursors.get("swiftc:all")
                if sc_oldest_non_echo_ts is not None and (sc_old is None or sc_oldest_non_echo_ts > sc_old):
                    new_sc_cur = min(sc_oldest_non_echo_ts, sc_window_end)
                elif sc_old is not None:
                    # 保持游标不倒退，且已消费的 200 条已落库 flow_seen 下轮不占预算，彻底打破同秒死锁
                    new_sc_cur = sc_old
                else:
                    new_sc_cur = sc_oldest_non_echo_ts or sc_window_end
            _set_cursor(conn, "swiftc:all", min(new_sc_cur, hard_end), now_iso)

        # 维护 INC-01 swiftc-flow-capped 告警（触发时挂出，恢复后自动清除）
        if sc_flow_capped:
            rev = short_fingerprint(f"swiftc-capped:{now.strftime('%Y-%m-%dT%H:%M')}")
            conn.execute(
                """
                INSERT INTO attention_items(ack_key, ack_revision, severity, title, message, count, updated_at)
                VALUES ('swiftc-flow-capped', ?, 'high', ?, ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    updated_at = excluded.updated_at
                """,
                (
                    rev,
                    "捷通单轮非回声流水触发采集封顶",
                    f"捷通本轮捕获非回声流水已达单轮上限 {max_flows}，已记录去重并将在下轮续扫。",
                    max_flows,
                    now_iso,
                ),
            )
        else:
            conn.execute("DELETE FROM attention_items WHERE ack_key = 'swiftc-flow-capped'")

    msg = (
        f"轮询完成：捕获 {stats['captured']} 条，入队 {stats['queued']} 条，"
        f"回声跳过 {stats['echoSkipped']} 条，捷通封顶={stats['flowCapped']}"
    )
    db.record_job_state("poll_capture", "ok", now_iso, msg, stats)
    return {"job_id": "poll_capture", "status": "ok", "message": msg, "stats": stats}
