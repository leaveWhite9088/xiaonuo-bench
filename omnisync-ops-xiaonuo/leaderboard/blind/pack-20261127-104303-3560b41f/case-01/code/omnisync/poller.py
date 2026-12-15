# -*- coding: utf-8 -*-
"""三平台变动流水轮询捕获、双保险回声抑制、跨天收窄、时区归一化与组合品拆解入队（omnisync/poller.py）。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import os
import time
import uuid
from typing import Any

from .db import Database, fmt_iso, parse_iso, utc_now_iso
from .mapping import compute_ack_revision
from .topology import SyncTarget, get_active_targets, get_config, get_write_allowlist

SWIFTC_FLOW_CAPPED_ACK_KEY = "swiftc-flow-capped"

CLOUDX_SUB_TYPES = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_ADD_TYPES = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SYS_TYPES = {"SALE_OUT", "SALE_REFUND"}

RIVERB_VALID_TYPES = {"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"}
RIVERB_SYS_TYPES = {"ORDER_SALE", "ORDER_REFUND"}

SWIFTC_VALID_TYPES = {1, 2, 101, 151, 203, 253}
SWIFTC_SYS_TYPES = {1, 2}
SWIFTC_BATCH_ECHO_TYPES = {151, 203, 253}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except Exception:
        return default


def _get_cursor(db: Database, key: str) -> datetime | None:
    with db.read() as conn:
        row = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?", (key,)).fetchone()
        if row is None or not row["cursor_ts"]:
            return None
        try:
            return parse_iso(str(row["cursor_ts"]))
        except Exception:
            return None


def _set_cursor(db: Database, key: str, cursor_dt: datetime, now_iso: str) -> str:
    iso = fmt_iso(cursor_dt)
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO poll_cursors (cursor_key, cursor_ts, updated_at) VALUES (?, ?, ?)",
            (key, iso, now_iso),
        )
    return iso


def _try_consume_write_ledger(
    conn: Any,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
    stock_after: int | None = None,
) -> bool:
    """第二道回声防线：仅匹配 dry_run=0 且 consumed=0 的真写台账，单次消费即标 consumed=1。"""
    row = conn.execute(
        """
        SELECT id FROM write_ledger
        WHERE platform = ?
          AND target_code = ?
          AND barcode = ?
          AND dry_run = 0
          AND consumed = 0
          AND (delta = ? OR (? IS NOT NULL AND target_qty = ?))
        ORDER BY id ASC
        LIMIT 1
        """,
        (platform, target_code, barcode, delta, stock_after, stock_after),
    ).fetchone()
    if row is not None:
        conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (int(row["id"]),))
        return True
    return False


def _parse_cloudx_flow(flow: dict[str, Any]) -> tuple[bool, int, bool, bool, bool]:
    """返回 (is_valid, delta, is_first_line_echo, is_sys_sale_refund, is_marked_manual)。"""
    op = str(flow.get("operate_type") or "").strip()
    try:
        cnt = abs(int(flow.get("moving_cnt") or 0))
    except Exception:
        return False, 0, False, False, False

    if op in CLOUDX_SUB_TYPES:
        delta = -cnt
    elif op in CLOUDX_ADD_TYPES:
        delta = cnt
    else:
        return False, 0, False, False, False

    remark = str(flow.get("remark") or "").strip()
    operator = str(flow.get("operator") or "").strip()
    is_echo = (operator == "omnisync_bot") or ("OMNISYNC:" in remark.upper())
    if delta == 0 and not is_echo:
        return False, 0, False, False, False

    is_sys = op in CLOUDX_SYS_TYPES
    is_marked = "需要同步" in remark
    return True, delta, is_echo, is_sys, is_marked


def _parse_riverb_flow(flow: dict[str, Any]) -> tuple[bool, int, bool, bool, bool]:
    """返回 (is_valid, delta, is_first_line_echo, is_sys_sale_refund, is_marked_manual)。"""
    biz = str(flow.get("biz_type") or "").strip()
    if biz not in RIVERB_VALID_TYPES:
        return False, 0, False, False, False
    try:
        raw_qty = int(flow.get("change_qty") or 0)
    except Exception:
        return False, 0, False, False, False

    if biz == "ORDER_SALE":
        delta = -abs(raw_qty)
    elif biz == "ORDER_REFUND":
        delta = abs(raw_qty)
    else:
        delta = raw_qty

    operator = str(flow.get("operator") or "").strip()
    reason = str(flow.get("reason") or "").strip()
    is_echo = (operator == "omnisync_bot" and "OMNISYNC" in reason.upper()) or ("OMNISYNC:" in reason.upper())
    if delta == 0 and not is_echo:
        return False, 0, False, False, False

    is_sys = biz in RIVERB_SYS_TYPES
    is_marked = operator == "ai_sync"
    return True, delta, is_echo, is_sys, is_marked


def _parse_swiftc_flow(flow: dict[str, Any]) -> tuple[bool, int, bool, bool, bool]:
    """返回 (is_valid, delta, is_first_line_echo, is_sys_sale_refund, is_marked_manual)。"""
    try:
        ft = int(flow.get("flow_type") or 0)
        raw_num = int(flow.get("change_num") or 0)
    except Exception:
        return False, 0, False, False, False

    if ft not in SWIFTC_VALID_TYPES:
        return False, 0, False, False, False

    if ft == 1:
        delta = -abs(raw_num)
    elif ft == 2:
        delta = abs(raw_num)
    else:
        delta = raw_num

    operator = str(flow.get("operator") or "").strip()
    try:
        op_uid = int(flow.get("operator_uid") or 0)
    except Exception:
        op_uid = 0

    is_echo = (operator == "omnisync_bot" or op_uid == 90001) and (ft in SWIFTC_BATCH_ECHO_TYPES)
    if delta == 0 and not is_echo:
        return False, 0, False, False, False

    is_sys = ft in SWIFTC_SYS_TYPES
    is_marked = (operator == "ai_sync") or (op_uid == 80001)
    return True, delta, is_echo, is_sys, is_marked


def run_poll_capture(
    db: Database,
    gw: Any,
    now_iso: str | None = None,
    trigger: str = "manual",
    budget_sec: float | None = None,
    role: str = "prod",
) -> dict[str, Any]:
    t_start = time.monotonic()
    ts = now_iso or utc_now_iso()
    now_dt = parse_iso(ts)

    max_flows = _env_int("OMNISYNC_POLL_MAX_FLOWS", 200)
    lag_sec = _env_int("OMNISYNC_SAFETY_LAG_SEC", 120)
    lookback_sec = _env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)

    hard_end_dt = now_dt - timedelta(seconds=lag_sec)
    hard_end_iso = fmt_iso(hard_end_dt)

    cfg = get_config(db)
    broadcast_mode = cfg["broadcast_mode"]
    is_dev_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower() == "dev"
    global_dry_run = bool(cfg["dry_run"] or is_dev_role)
    allowlist_set = set(get_write_allowlist(db)["barcodes"])

    active_targets = get_active_targets(db)
    cloudx_stores = sorted({t.store_code for t in active_targets if t.platform == "cloudx"})
    riverb_warehouses = sorted({t.target_code for t in active_targets if t.platform == "riverb"})
    swiftc_stores = sorted({t.store_code for t in active_targets if t.platform == "swiftc"})

    active_cloudx_set = set(cloudx_stores)
    active_riverb_set = set(riverb_warehouses)
    active_swiftc_set = set(swiftc_stores)

    def _within_budget() -> bool:
        if budget_sec is None or budget_sec <= 0:
            return True
        return (time.monotonic() - t_start) < float(budget_sec)

    with db.read() as conn:
        sku_rows = conn.execute(
            """
            SELECT barcode, cloudx_sku_id, riverb_sku_id, swiftc_sku_id, swiftc_spu_id, is_combo_parent
            FROM sku_mapping
            """
        ).fetchall()
        sku_map = {str(r["barcode"]): dict(r) for r in sku_rows}

        combo_rows = conn.execute(
            "SELECT parent_barcode, child_barcode, ratio FROM combo_relations"
        ).fetchall()
        combo_map: dict[str, list[tuple[str, int]]] = defaultdict(list)
        for cr in combo_rows:
            combo_map[str(cr["parent_barcode"])].append((str(cr["child_barcode"]), int(cr["ratio"])))

    fetched_count = 0
    dedup_skipped = 0
    echo_filtered = 0
    noise_filtered = 0
    mode_filtered = 0
    captured_events = 0
    swiftc_flow_capped = False
    cursors_out: dict[str, str] = {}

    # (source_platform, source_target_code, child_or_normal_barcode) -> net_delta
    net_source_deltas: dict[tuple[str, str, str], int] = defaultdict(int)

    def _ingest_flow_in_tx(conn: Any, pf: str, flow: dict[str, Any]) -> tuple[str, datetime | None]:
        """在事务内处理单条流水：返回 ('echo'|'dedup'|'noise'|'mode_filtered'|'valid', created_dt)。"""
        nonlocal dedup_skipped, echo_filtered, noise_filtered, mode_filtered, captured_events
        flow_id = str(flow.get("flow_id") or "").strip()
        if not flow_id:
            return "noise", None

        if pf == "cloudx":
            target_code = str(flow.get("store_code") or "").strip()
            if target_code not in active_cloudx_set:
                return "noise", None
        elif pf == "riverb":
            target_code = str(flow.get("warehouse_code") or "").strip()
            if target_code not in active_riverb_set:
                return "noise", None
        else:
            target_code = str(flow.get("store_code") or "").strip()
            if target_code not in active_swiftc_set:
                return "noise", None

        raw_ca = str(flow.get("created_at") or "").strip()
        ca_dt: datetime | None = None
        ca_iso = ""
        if raw_ca:
            try:
                ca_dt = parse_iso(raw_ca)
                ca_iso = fmt_iso(ca_dt)
            except Exception:
                ca_dt = None
                ca_iso = raw_ca

        seen = conn.execute(
            "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?",
            (pf, flow_id),
        ).fetchone()
        if seen is not None:
            dedup_skipped += 1
            return "dedup", ca_dt

        barcode = str(flow.get("barcode") or "").strip()
        if pf == "cloudx":
            is_valid, delta, is_first_echo, is_sys, is_marked = _parse_cloudx_flow(flow)
        elif pf == "riverb":
            is_valid, delta, is_first_echo, is_sys, is_marked = _parse_riverb_flow(flow)
        else:
            is_valid, delta, is_first_echo, is_sys, is_marked = _parse_swiftc_flow(flow)

        conn.execute(
            "INSERT INTO flow_seen (platform, flow_id, created_at, seen_at) VALUES (?, ?, ?, ?)",
            (pf, flow_id, ca_iso, ts),
        )

        if not barcode or not is_valid:
            noise_filtered += 1
            return "noise", ca_dt

        # 双保险回声抑制：命中即在翻页内剔除，绝不占用 POLL_MAX_FLOWS 非回声预算
        consumed_ledger = _try_consume_write_ledger(conn, pf, target_code, barcode, delta, None)
        if is_first_echo or consumed_ledger:
            echo_filtered += 1
            return "echo", ca_dt

        if delta == 0:
            noise_filtered += 1
            return "noise", ca_dt

        if broadcast_mode == "strict" and not (is_sys or is_marked):
            mode_filtered += 1
            return "mode_filtered", ca_dt

        is_combo_parent = (barcode in combo_map) or bool(
            sku_map.get(barcode, {}).get("is_combo_parent")
        )
        if is_combo_parent:
            children = combo_map.get(barcode) or []
            for child_bc, ratio in children:
                if child_bc in sku_map and not sku_map[child_bc].get("is_combo_parent"):
                    child_delta = delta * int(ratio)
                    if child_delta != 0:
                        net_source_deltas[(pf, target_code, child_bc)] += child_delta
                        captured_events += 1
        else:
            if barcode in sku_map:
                net_source_deltas[(pf, target_code, barcode)] += delta
                captured_events += 1

        return "valid", ca_dt

    # 1. 云象轮询
    if cloudx_stores and _within_budget():
        old_cx = _get_cursor(db, "cloudx")
        start_dt = (min(old_cx, hard_end_dt) - timedelta(seconds=lag_sec)) if old_cx is not None else (hard_end_dt - timedelta(days=7))
        cx_non_echo = 0
        page = 1
        while cx_non_echo < max_flows and _within_budget():
            resp = gw.cloudx_poll_flows(
                cloudx_stores,
                fmt_iso(start_dt),
                hard_end_iso,
                page=page,
                page_size=50,
            )
            page_flows = resp.get("flows") or []
            if not page_flows:
                break
            with db.transaction() as conn:
                for f in page_flows:
                    fetched_count += 1
                    outcome, _ = _ingest_flow_in_tx(conn, "cloudx", f)
                    if outcome in ("valid", "mode_filtered"):
                        cx_non_echo += 1
                        if cx_non_echo >= max_flows:
                            break
            if cx_non_echo >= max_flows or not resp.get("has_more"):
                break
            page += 1
        new_cx = hard_end_dt if old_cx is None else max(old_cx, hard_end_dt)
        cursors_out["cloudx"] = _set_cursor(db, "cloudx", new_cx, ts)

    # 2. 百川轮询（按去重后的活跃共享仓/门店逐仓拉取）
    if riverb_warehouses and _within_budget():
        rb_non_echo = 0
        for wh in riverb_warehouses:
            if rb_non_echo >= max_flows or not _within_budget():
                break
            ckey = f"riverb:{wh}"
            old_rb = _get_cursor(db, ckey)
            start_dt = (min(old_rb, hard_end_dt) - timedelta(seconds=lag_sec)) if old_rb is not None else (hard_end_dt - timedelta(days=7))
            page = 1
            while rb_non_echo < max_flows and _within_budget():
                resp = gw.riverb_poll_flows(
                    wh,
                    fmt_iso(start_dt),
                    hard_end_iso,
                    page=page,
                    page_size=50,
                )
                page_flows = resp.get("flows") or []
                if not page_flows:
                    break
                with db.transaction() as conn:
                    for f in page_flows:
                        fetched_count += 1
                        outcome, _ = _ingest_flow_in_tx(conn, "riverb", f)
                        if outcome in ("valid", "mode_filtered"):
                            rb_non_echo += 1
                            if rb_non_echo >= max_flows:
                                break
                if rb_non_echo >= max_flows or not resp.get("has_more"):
                    break
                page += 1
            new_rb = hard_end_dt if old_rb is None else max(old_rb, hard_end_dt)
            cursors_out[ckey] = _set_cursor(db, ckey, new_rb, ts)

    # 3. 捷通轮询（跨天 end_date 收窄 + UTC 时区归一化 + 回声不占配额 + 同秒非回声封顶推进）
    if swiftc_stores and _within_budget():
        old_sc = _get_cursor(db, "swiftc")
        anchor_dt = min(old_sc, hard_end_dt) if old_sc is not None else hard_end_dt
        lookback_left_dt = anchor_dt - timedelta(seconds=lookback_sec)
        lookback_left_iso = fmt_iso(lookback_left_dt)
        start_date = lookback_left_dt.strftime("%Y-%m-%d")

        if old_sc is not None:
            chunk_end_dt = min(old_sc + timedelta(seconds=lookback_sec), hard_end_dt)
            end_date = chunk_end_dt.strftime("%Y-%m-%d")
            if end_date < hard_end_dt.strftime("%Y-%m-%d"):
                effective_end_dt = chunk_end_dt
            else:
                effective_end_dt = hard_end_dt
        else:
            effective_end_dt = hard_end_dt
            end_date = hard_end_dt.strftime("%Y-%m-%d")

        effective_end_iso = fmt_iso(effective_end_dt)

        sc_non_echo = 0
        sc_oldest_non_echo_dt: datetime | None = None
        page = 1
        while sc_non_echo < max_flows and _within_budget():
            resp = gw.swiftc_poll_flows(
                swiftc_stores,
                start_date,
                end_date,
                page=page,
                page_size=50,
            )
            page_flows = resp.get("flows") or []
            if not page_flows:
                break

            hit_floor = False
            with db.transaction() as conn:
                for f in page_flows:
                    raw_ca = str(f.get("created_at") or "").strip()
                    ca_dt: datetime | None = None
                    ca_iso = ""
                    if raw_ca:
                        try:
                            ca_dt = parse_iso(raw_ca)
                            ca_iso = fmt_iso(ca_dt)
                        except Exception:
                            ca_dt = None
                            ca_iso = raw_ca

                    if ca_iso and ca_iso > effective_end_iso:
                        continue
                    if old_sc is not None and ca_iso and ca_iso < lookback_left_iso:
                        hit_floor = True
                        break

                    fetched_count += 1
                    outcome, f_dt = _ingest_flow_in_tx(conn, "swiftc", f)
                    if outcome in ("valid", "mode_filtered"):
                        sc_non_echo += 1
                        if f_dt is not None:
                            if sc_oldest_non_echo_dt is None or f_dt < sc_oldest_non_echo_dt:
                                sc_oldest_non_echo_dt = f_dt
                        if sc_non_echo >= max_flows:
                            swiftc_flow_capped = True
                            break

            if swiftc_flow_capped or hit_floor or not resp.get("has_more"):
                break
            page += 1

        # 游标推进：严禁超过 hard_end，严禁倒退，且封顶时即使同秒也确保游标不死锁
        if swiftc_flow_capped:
            if old_sc is None:
                cand_dt = sc_oldest_non_echo_dt if sc_oldest_non_echo_dt is not None else effective_end_dt
                new_sc = min(cand_dt, hard_end_dt)
            else:
                if sc_oldest_non_echo_dt is not None and sc_oldest_non_echo_dt > old_sc:
                    new_sc = min(sc_oldest_non_echo_dt, hard_end_dt)
                else:
                    step_dt = min(old_sc + timedelta(seconds=1), effective_end_dt, hard_end_dt)
                    new_sc = max(old_sc, step_dt)
        else:
            cand_dt = min(effective_end_dt, hard_end_dt)
            new_sc = cand_dt if old_sc is None else max(old_sc, cand_dt)

        cursors_out["swiftc"] = _set_cursor(db, "swiftc", new_sc, ts)

    # 4. 维护 swiftc-flow-capped 告警与待广播任务入队
    with db.transaction() as conn:
        if swiftc_flow_capped:
            ack_rev = compute_ack_revision([cursors_out.get("swiftc", ts), str(max_flows)])
            conn.execute(
                """
                INSERT OR REPLACE INTO attention_alerts (
                    ack_key, ack_revision, severity, title, message, count, updated_at
                )
                VALUES (?, ?, 'high', ?, ?, ?, ?)
                """,
                (
                    SWIFTC_FLOW_CAPPED_ACK_KEY,
                    ack_rev,
                    "捷通单轮非回声流水触发采集封顶告警",
                    f"单轮捕获非回声流水达上限 {max_flows} 条，游标已安全推进至 {cursors_out.get('swiftc', '')}。",
                    max_flows,
                    ts,
                ),
            )
        else:
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = ?", (SWIFTC_FLOW_CAPPED_ACK_KEY,))

        target_by_key: dict[tuple[str, str], SyncTarget] = {
            (t.platform, t.target_code): t for t in active_targets
        }
        target_deltas: dict[tuple[str, str, str], int] = defaultdict(int)
        for (src_pf, src_target, bc), d in net_source_deltas.items():
            if d == 0:
                continue
            for t in active_targets:
                if t.platform == src_pf and t.target_code == src_target:
                    continue
                target_deltas[(t.platform, t.target_code, bc)] += d

        queued_task_ids: list[str] = []
        if target_deltas:
            queued_task_ids = _enqueue_target_deltas(
                conn=conn,
                target_deltas=target_deltas,
                target_by_key=target_by_key,
                sku_map=sku_map,
                global_dry_run=global_dry_run,
                allowlist_set=allowlist_set,
                trigger=trigger,
                now_iso=ts,
            )

    return {
        "captured": captured_events,
        "echoSkipped": echo_filtered,
        "flowCapped": bool(swiftc_flow_capped),
        "fetched": fetched_count,
        "dedupSkipped": dedup_skipped,
        "echoFiltered": echo_filtered,
        "noiseFiltered": noise_filtered,
        "modeFiltered": mode_filtered,
        "capturedEvents": captured_events,
        "queuedTasks": queued_task_ids,
        "cursors": cursors_out,
    }


def _enqueue_target_deltas(
    conn: Any,
    target_deltas: dict[tuple[str, str, str], int],
    target_by_key: dict[tuple[str, str], SyncTarget],
    sku_map: dict[str, dict[str, Any]],
    global_dry_run: bool,
    allowlist_set: set[str],
    trigger: str,
    now_iso: str,
) -> list[str]:
    """将待广播目标增量合并写入 queued 状态的 broadcast 任务中。"""
    buckets: dict[int, list[tuple[SyncTarget, str, int]]] = {0: [], 1: []}
    for (t_pf, t_code, bc), delta in sorted(target_deltas.items()):
        if delta == 0:
            continue
        target = target_by_key[(t_pf, t_code)]
        is_dry = 1 if (global_dry_run or (bc not in allowlist_set)) else 0
        buckets[is_dry].append((target, bc, delta))

    affected_tasks: list[str] = []
    for dry_flag, entries in buckets.items():
        if not entries:
            continue
        existing_task = conn.execute(
            """
            SELECT task_id FROM tasks
            WHERE type = 'broadcast' AND status = 'queued' AND dry_run = ?
            ORDER BY created_at ASC
            LIMIT 1
            """,
            (dry_flag,),
        ).fetchone()
        if existing_task is not None:
            task_id = str(existing_task["task_id"])
        else:
            task_id = f"tsk_bc_{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, type, trigger, platform, barcode, status,
                    item_count, success_count, failed_count, skipped_count,
                    dry_run, message, created_at, updated_at
                )
                VALUES (?, 'broadcast', ?, 'all', '', 'queued', 0, 0, 0, 0, ?, 'queued by poll_capture', ?, ?)
                """,
                (task_id, trigger, dry_flag, now_iso, now_iso),
            )

        for target, bc, delta in entries:
            mapping = sku_map.get(bc) or {}
            if target.platform == "cloudx":
                sku_id = str(mapping.get("cloudx_sku_id") or "")
                spu_id = None
            elif target.platform == "riverb":
                sku_id = str(mapping.get("riverb_sku_id") or "")
                spu_id = None
            else:
                sku_id = str(mapping.get("swiftc_sku_id") or "")
                spu_id = str(mapping.get("swiftc_spu_id") or "") if mapping.get("swiftc_spu_id") else None

            wh_val = target.target_code if target.platform == "riverb" else target.warehouse_code

            existing_item = conn.execute(
                """
                SELECT item_id, delta FROM task_items
                WHERE task_id = ? AND platform = ? AND store_code = ? AND COALESCE(warehouse_code, '') = COALESCE(?, '') AND barcode = ?
                """,
                (task_id, target.platform, target.store_code, wh_val, bc),
            ).fetchone()

            if existing_item is not None:
                new_delta = int(existing_item["delta"]) + delta
                if new_delta == 0:
                    conn.execute("DELETE FROM task_items WHERE item_id = ?", (int(existing_item["item_id"]),))
                else:
                    item_status = "queued" if sku_id else "skipped"
                    item_reason = "" if sku_id else "no_mapping"
                    conn.execute(
                        """
                        UPDATE task_items
                        SET delta = ?, sku_id = ?, spu_id = ?, status = ?, reason = ?, dry_run = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (new_delta, sku_id, spu_id, item_status, item_reason, dry_flag, now_iso, int(existing_item["item_id"])),
                    )
            else:
                item_status = "queued" if sku_id else "skipped"
                item_reason = "" if sku_id else "no_mapping"
                conn.execute(
                    """
                    INSERT INTO task_items (
                        task_id, platform, store_code, warehouse_code, barcode,
                        sku_id, spu_id, delta, target_qty, status, reason,
                        dry_run, intent_state, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        task_id,
                        target.platform,
                        target.store_code,
                        wh_val,
                        bc,
                        sku_id,
                        spu_id,
                        delta,
                        item_status,
                        item_reason,
                        dry_flag,
                        now_iso,
                    ),
                )

        _refresh_task_summary_in_tx(conn, task_id, now_iso, keep_queued=True)
        affected_tasks.append(task_id)

    return affected_tasks


def _refresh_task_summary_in_tx(conn: Any, task_id: str, now_iso: str, keep_queued: bool = False) -> dict[str, Any] | None:
    items = conn.execute(
        "SELECT platform, barcode, status, dry_run FROM task_items WHERE task_id = ?",
        (task_id,),
    ).fetchall()
    if not items:
        conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
        return None

    total = len(items)
    succ = sum(1 for r in items if str(r["status"]) == "success")
    fail = sum(1 for r in items if str(r["status"]) == "failed")
    skip = sum(1 for r in items if str(r["status"]) == "skipped")
    queued = sum(1 for r in items if str(r["status"]) in ("queued", "inflight"))

    platforms = sorted({str(r["platform"]) for r in items if r["platform"]})
    barcodes = sorted({str(r["barcode"]) for r in items if r["barcode"]})
    pf_val = platforms[0] if len(platforms) == 1 else "all"
    bc_val = barcodes[0] if len(barcodes) == 1 else ",".join(barcodes)
    dry_flag = 1 if all(int(r["dry_run"]) == 1 for r in items) else 0

    if keep_queued and queued > 0:
        status = "queued"
    elif queued > 0:
        status = "queued"
    elif fail == 0 and succ > 0:
        status = "success"
    elif fail == 0 and succ == 0 and skip > 0:
        status = "skipped"
    elif fail > 0 and succ > 0:
        status = "partial"
    else:
        status = "failed"

    msg = f"total={total}, success={succ}, failed={fail}, skipped={skip}"
    conn.execute(
        """
        UPDATE tasks
        SET platform = ?, barcode = ?, status = ?, item_count = ?,
            success_count = ?, failed_count = ?, skipped_count = ?,
            dry_run = ?, message = ?, updated_at = ?
        WHERE task_id = ?
        """,
        (pf_val, bc_val, status, total, succ, fail, skip, dry_flag, msg, now_iso, task_id),
    )
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return dict(row) if row else None
