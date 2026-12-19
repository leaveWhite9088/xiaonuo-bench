# -*- coding: utf-8 -*-
"""OmniSync 五大核心引擎 Job 与未知回执幂等重试。"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import (
    format_iso_utc,
    mapping_removal_threshold,
    parse_iso_utc,
    poll_max_flows,
    safety_lag_sec,
    swiftc_lookback_sec,
    wl_daily_add_cap,
    wl_shrink_pct,
)
from omnisync.db import Database


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _target_code(store: dict[str, Any]) -> str:
    return store["warehouse_code"] or store["store_code"]


def _active_targets(db: Database) -> dict[str, list[dict[str, Any]]]:
    """按平台返回去重后的活跃写入/轮询目标（共享仓去重、排除 excluded=1）。"""
    rows = db.query_all("SELECT * FROM store_groups WHERE excluded = 0 ORDER BY store_code ASC")
    by_plat: dict[str, dict[str, dict[str, Any]]] = {"cloudx": {}, "riverb": {}, "swiftc": {}}
    for r in rows:
        plat = r["platform"]
        if plat not in by_plat:
            continue
        tcode = _target_code(r)
        if tcode not in by_plat[plat]:
            by_plat[plat][tcode] = {
                "platform": plat,
                "target_code": tcode,
                "store_code": r["store_code"],
                "warehouse_code": r["warehouse_code"],
                "is_base": bool(r["is_base"]),
            }
    return {k: list(v.values()) for k, v in by_plat.items()}


def run_mapping_rebuild(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    rb_items = gw.riverb_export_tagged().get("items") or []
    sc_items = gw.swiftc_export_tagged().get("items") or []
    cx_items = gw.cloudx_export_catalog().get("items") or []

    cx_by_bc = {str(x["barcode"]): str(x["sku_id"]) for x in cx_items if x.get("barcode")}
    rb_by_bc = {str(x["barcode"]): x for x in rb_items if x.get("barcode")}
    sc_by_bc = {str(x["barcode"]): x for x in sc_items if x.get("barcode")}

    scope_barcodes = sorted(set(rb_by_bc.keys()) | set(sc_by_bc.keys()))

    old_rows = db.query_all("SELECT barcode FROM sku_mapping WHERE in_scope = 1")
    old_set = {r["barcode"] for r in old_rows}
    new_set = set(scope_barcodes)
    added = sorted(new_set - old_set)
    removed = sorted(old_set - new_set)

    with db.tx() as conn:
        conn.execute("UPDATE sku_mapping SET in_scope = 0, updated_at = ?", (now_iso,))
        for bc in scope_barcodes:
            rb = rb_by_bc.get(bc)
            sc = sc_by_bc.get(bc)
            cx_sku = cx_by_bc.get(bc)
            name = (rb or sc or {}).get("name") or ""
            is_combo = 1 if (rb and rb.get("is_combo_parent")) else 0
            conn.execute(
                """
                INSERT INTO sku_mapping (barcode, riverb_sku, swiftc_sku, swiftc_spu, cloudx_sku, name, is_combo_parent, in_scope, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(barcode) DO UPDATE SET
                    riverb_sku = excluded.riverb_sku,
                    swiftc_sku = excluded.swiftc_sku,
                    swiftc_spu = excluded.swiftc_spu,
                    cloudx_sku = excluded.cloudx_sku,
                    name = excluded.name,
                    is_combo_parent = excluded.is_combo_parent,
                    in_scope = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    bc,
                    rb.get("sku_id") if rb else None,
                    sc.get("sku_id") if sc else None,
                    sc.get("spu_id") if sc else None,
                    cx_sku,
                    name,
                    is_combo,
                    now_iso,
                ),
            )

        threshold = mapping_removal_threshold()
        if len(removed) > threshold:
            rev = hashlib.sha256(",".join(removed).encode("utf-8")).hexdigest()[:12]
            conn.execute(
                """
                INSERT INTO attention_state (ack_key, ack_revision, severity, title, message, count, updated_at)
                VALUES ('mapping-removal-spike', ?, 'high', '映射移出数量异常', ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    updated_at = excluded.updated_at
                """,
                (rev, f"单次映射重建移出 {len(removed)} 个商品（阈值 {threshold}）", len(removed), now_iso),
            )
        elif len(removed) == 0:
            conn.execute("DELETE FROM attention_state WHERE ack_key = 'mapping-removal-spike'")

    stats = {"total": len(scope_barcodes), "added": len(added), "removed": len(removed)}
    db.update_job_status("mapping_rebuild", "ok", now_iso, f"映射重建完成: 共 {len(scope_barcodes)} 个商品", stats)
    return stats


def run_combo_refresh(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    rels = gw.riverb_export_combo_relations().get("relations") or []
    with db.tx() as conn:
        conn.execute("DELETE FROM combo_relations")
        for r in rels:
            conn.execute(
                """
                INSERT OR REPLACE INTO combo_relations (parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                VALUES (?, ?, ?, ?, ?)
                """,
                (r["parent_barcode"], r["parent_sku"], r["child_barcode"], r["child_sku"], int(r["ratio"])),
            )
    stats = {"relations": len(rels)}
    db.update_job_status("combo_refresh", "ok", now_iso, f"组合关系刷新完成: {len(rels)} 条", stats)
    return stats


def _is_first_line_echo(platform: str, flow: dict[str, Any]) -> bool:
    if platform == "cloudx":
        remark = str(flow.get("remark") or "")
        op = str(flow.get("operator") or "")
        return remark.startswith("OMNISYNC:") or op == "omnisync_bot"
    if platform == "riverb":
        op = str(flow.get("operator") or "")
        reason = str(flow.get("reason") or "")
        return op == "omnisync_bot" and "OMNISYNC:" in reason
    if platform == "swiftc":
        op = str(flow.get("operator") or "")
        uid = flow.get("operator_uid")
        ft = flow.get("flow_type")
        return (op == "omnisync_bot" or uid == 90001) and ft in (151, 203, 253)
    return False


def _consume_write_ledger_echo(db: Database, platform: str, target_code: str, barcode: str, delta: int) -> bool:
    """第二道防线：匹配未消费的真写台账（dry_run=0, consumed=0）并单次消费。"""
    with db.tx() as conn:
        rows = conn.execute(
            """
            SELECT id, delta FROM write_ledger
            WHERE platform = ? AND target_code = ? AND barcode = ? AND dry_run = 0 AND consumed = 0
            ORDER BY id ASC
            """,
            (platform, target_code, barcode),
        ).fetchall()
        for r in rows:
            ld = r["delta"]
            if ld is None or int(ld) == delta:
                conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (r["id"],))
                return True
    return False


def _flow_delta_and_allowed(platform: str, flow: dict[str, Any], mode: str) -> tuple[int | None, bool]:
    """返回 (delta, is_broadcast_allowed)。delta 为 None 表示噪音/未知类型保守丢弃。"""
    if platform == "cloudx":
        ot = str(flow.get("operate_type") or "")
        cnt = abs(int(flow.get("moving_cnt") or 0))
        if ot in ("SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"):
            delta = -cnt
        elif ot in ("SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"):
            delta = cnt
        else:
            return None, False
        if delta == 0:
            return 0, False
        if mode == "legacy":
            return delta, True
        if ot in ("SALE_OUT", "SALE_REFUND"):
            return delta, True
        if ot in ("MANUAL_SUB", "MANUAL_ADD") and "需要同步" in str(flow.get("remark") or ""):
            return delta, True
        return delta, False

    if platform == "riverb":
        bt = str(flow.get("biz_type") or "")
        if bt not in ("ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"):
            return None, False
        delta = int(flow.get("change_qty") or 0)
        if delta == 0:
            return 0, False
        if mode == "legacy":
            return delta, True
        if bt in ("ORDER_SALE", "ORDER_REFUND"):
            return delta, True
        if bt == "MANUAL_ADJUST" and str(flow.get("operator") or "") == "ai_sync":
            return delta, True
        return delta, False

    if platform == "swiftc":
        ft = int(flow.get("flow_type") or 0)
        if ft not in (1, 2, 101, 151, 203, 253):
            return None, False
        delta = int(flow.get("change_num") or 0)
        if delta == 0:
            return 0, False
        if mode == "legacy":
            return delta, True
        if ft in (1, 2):
            return delta, True
        if ft == 101 and (str(flow.get("operator") or "") == "ai_sync" or flow.get("operator_uid") == 80001):
            return delta, True
        return delta, False

    return None, False


def run_poll_capture(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    lag = safety_lag_sec()
    hard_end = now - timedelta(seconds=lag)
    hard_end_iso = format_iso_utc(hard_end)
    max_flows = poll_max_flows()
    mode = db.get_config()["broadcast_mode"]
    targets = _active_targets(db)

    combo_rows = db.query_all("SELECT parent_barcode, child_barcode, ratio FROM combo_relations")
    combo_map: dict[str, list[tuple[str, int]]] = {}
    for cr in combo_rows:
        combo_map.setdefault(cr["parent_barcode"], []).append((cr["child_barcode"], int(cr["ratio"])))

    captured = 0
    echo_filtered = 0
    noise_filtered = 0

    def _process_flows(platform: str, target_code: str, flows: list[dict[str, Any]]) -> None:
        nonlocal captured, echo_filtered, noise_filtered
        for f in flows:
            fid = str(f.get("flow_id") or "")
            if not fid:
                continue
            seen = db.query_one("SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?", (platform, fid))
            if seen:
                continue
            with db.tx() as conn:
                conn.execute("INSERT OR IGNORE INTO flow_seen (platform, flow_id, seen_at) VALUES (?, ?, ?)", (platform, fid, now_iso))

            delta, allowed = _flow_delta_and_allowed(platform, f, mode)
            if delta is None or delta == 0:
                noise_filtered += 1
                continue
            if _is_first_line_echo(platform, f):
                echo_filtered += 1
                continue
            bc = str(f.get("barcode") or "")
            if _consume_write_ledger_echo(db, platform, target_code, bc, delta):
                echo_filtered += 1
                continue
            if not allowed:
                noise_filtered += 1
                continue

            if bc in combo_map:
                with db.tx() as conn:
                    for child_bc, ratio in combo_map[bc]:
                        conn.execute(
                            "INSERT INTO pending_events (platform, source_target, barcode, delta, status, created_at) VALUES (?, ?, ?, ?, 'queued', ?)",
                            (platform, target_code, child_bc, delta * ratio, now_iso),
                        )
                        captured += 1
            else:
                with db.tx() as conn:
                    conn.execute(
                        "INSERT INTO pending_events (platform, source_target, barcode, delta, status, created_at) VALUES (?, ?, ?, ?, 'queued', ?)",
                        (platform, target_code, bc, delta, now_iso),
                    )
                    captured += 1

    # 1. 云象
    cx_stores = [t["store_code"] for t in targets["cloudx"]]
    if cx_stores:
        cur_row = db.query_one("SELECT last_cursor_ts FROM poll_cursors WHERE platform = 'cloudx' AND target_code = '_ALL_'")
        start_ts = cur_row["last_cursor_ts"] if cur_row else format_iso_utc(hard_end - timedelta(hours=1))
        if parse_iso_utc(start_ts) < hard_end:
            page = 1
            total_fetched = 0
            while total_fetched < max_flows:
                resp = gw.cloudx_poll_flows(cx_stores, start_ts, hard_end_iso, page=page, page_size=50)
                flows = resp.get("flows") or []
                for f in flows:
                    _process_flows("cloudx", str(f.get("store_code") or ""), [f])
                total_fetched += len(flows)
                if not resp.get("has_more") or not flows:
                    break
                page += 1
            with db.tx() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO poll_cursors (platform, target_code, last_cursor_ts) VALUES ('cloudx', '_ALL_', ?)",
                    (hard_end_iso,),
                )

    # 2. 百川（按去重后的仓逐仓轮询）
    for t in targets["riverb"]:
        wh = t["target_code"]
        cur_row = db.query_one("SELECT last_cursor_ts FROM poll_cursors WHERE platform = 'riverb' AND target_code = ?", (wh,))
        start_ts = cur_row["last_cursor_ts"] if cur_row else format_iso_utc(hard_end - timedelta(hours=1))
        if parse_iso_utc(start_ts) < hard_end:
            page = 1
            total_fetched = 0
            while total_fetched < max_flows:
                resp = gw.riverb_poll_flows(wh, start_ts, hard_end_iso, page=page, page_size=50)
                flows = resp.get("flows") or []
                _process_flows("riverb", wh, flows)
                total_fetched += len(flows)
                if not resp.get("has_more") or not flows:
                    break
                page += 1
            with db.tx() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO poll_cursors (platform, target_code, last_cursor_ts) VALUES ('riverb', ?, ?)",
                    (wh, hard_end_iso),
                )

    # 3. 捷通（安全滞后钳制 + 回看窗）
    sc_stores = [t["store_code"] for t in targets["swiftc"]]
    if sc_stores:
        cur_row = db.query_one("SELECT last_cursor_ts FROM poll_cursors WHERE platform = 'swiftc' AND target_code = '_ALL_'")
        prev_cursor = parse_iso_utc(cur_row["last_cursor_ts"]) if cur_row else (hard_end - timedelta(hours=1))
        lookback_start = prev_cursor - timedelta(seconds=swiftc_lookback_sec())
        start_date = lookback_start.strftime("%Y-%m-%d")
        end_date = hard_end.strftime("%Y-%m-%d")
        page = 1
        total_fetched = 0
        while total_fetched < max_flows:
            resp = gw.swiftc_poll_flows(sc_stores, start_date, end_date, page=page, page_size=50)
            flows = resp.get("flows") or []
            valid_flows = [f for f in flows if parse_iso_utc(f.get("created_at")) <= hard_end]
            for f in valid_flows:
                _process_flows("swiftc", str(f.get("store_code") or ""), [f])
            total_fetched += len(flows)
            if not resp.get("has_more") or not flows:
                break
            page += 1
        new_cursor = max(prev_cursor, hard_end) if hard_end >= prev_cursor else prev_cursor
        with db.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO poll_cursors (platform, target_code, last_cursor_ts) VALUES ('swiftc', '_ALL_', ?)",
                (format_iso_utc(new_cursor),),
            )

    stats = {"captured": captured, "echo_filtered": echo_filtered, "echoSkipped": echo_filtered, "noise_filtered": noise_filtered, "flowCapped": False}
    db.update_job_status("poll_capture", "ok", now_iso, f"轮询捕获完成: 新增 {captured} 条待广播事件", stats)
    return stats


def _is_transient_error(e: GatewayError) -> bool:
    return e.status in (504, 599) or e.kind == "transient"


def _recompute_task_header(db: Database, task_id: str, now_iso: str) -> dict[str, Any]:
    items = db.query_all("SELECT status FROM task_items WHERE task_id = ?", (task_id,))
    total = len(items)
    succ = sum(1 for i in items if i["status"] == "success")
    fail = sum(1 for i in items if i["status"] == "failed")
    skip = sum(1 for i in items if i["status"] == "skipped")
    if fail == 0 and succ > 0:
        status = "success"
    elif fail == 0 and succ == 0 and skip > 0:
        status = "skipped"
    elif fail > 0 and succ > 0:
        status = "partial"
    elif fail > 0:
        status = "failed"
    else:
        status = "success"
    with db.tx() as conn:
        conn.execute(
            """
            UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?, updated_at = ?
            WHERE task_id = ?
            """,
            (status, total, succ, fail, skip, now_iso, task_id),
        )
    return db.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,)) or {}


def run_broadcaster(db: Database, gw: GatewayClient, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    events = db.query_all("SELECT * FROM pending_events WHERE status = 'queued' ORDER BY id ASC")
    if not events:
        stats = {"tasks": 0, "items": 0}
        db.update_job_status("broadcaster", "ok", now_iso, "无待广播事件", stats)
        return stats

    event_ids = [e["id"] for e in events]
    with db.tx() as conn:
        conn.execute(
            f"UPDATE pending_events SET status = 'processing' WHERE id IN ({','.join('?' for _ in event_ids)})",
            tuple(event_ids),
        )

    cfg = db.get_config()
    allowlist = set(db.get_allowlist()["barcodes"])
    targets = _active_targets(db)
    mappings = {r["barcode"]: r for r in db.query_all("SELECT * FROM sku_mapping WHERE in_scope = 1")}

    # 按 (target_platform, target_code, barcode) 聚合净增量，排除事件自身来源目标
    agg: dict[tuple[str, str, str], int] = {}
    for ev in events:
        src_plat = ev["platform"]
        src_target = ev["source_target"]
        bc = ev["barcode"]
        delta = int(ev["delta"])
        for plat, tlist in targets.items():
            for t in tlist:
                tcode = t["target_code"]
                if plat == src_plat and tcode == src_target:
                    continue
                key = (plat, tcode, bc)
                agg[key] = agg.get(key, 0) + delta

    task_id = _new_id("task_bc")
    all_dry = cfg["dry_run"]
    with db.tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (task_id, type, trigger, platform, barcode, status, item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at)
            VALUES (?, 'broadcast', ?, 'all', NULL, 'queued', 0, 0, 0, 0, ?, '', ?, ?)
            """,
            (task_id, trigger, 1 if all_dry else 0, now_iso, now_iso),
        )

    # 按 (platform, target_code) 分组批处理
    grouped: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for (plat, tcode, bc), delta in agg.items():
        if delta == 0:
            continue
        grouped.setdefault((plat, tcode), []).append((bc, delta))

    target_info = {(plat, t["target_code"]): t for plat, tlist in targets.items() for t in tlist}

    for (plat, tcode), bc_deltas in grouped.items():
        tinfo = target_info[(plat, tcode)]
        st_code = tinfo["store_code"]
        wh_code = tinfo["warehouse_code"]

        real_rows: list[tuple[str, int, dict[str, Any]]] = []
        for bc, delta in bc_deltas:
            m = mappings.get(bc)
            sku_key = f"{plat}_sku"
            if not m or not m.get(sku_key):
                with db.tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL, 'skipped', '平台无映射', ?, 0, ?)
                        """,
                        (_new_id("item"), task_id, plat, st_code, wh_code, bc, delta, 1 if all_dry else 0, now_iso),
                    )
                continue
            is_dry = all_dry or (bc not in allowlist)
            if is_dry:
                item_id = _new_id("item")
                with db.tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'success', 'dry_run 演练', 1, 0, ?)
                        """,
                        (item_id, task_id, plat, st_code, wh_code, bc, m[sku_key], m.get("swiftc_spu"), delta, now_iso),
                    )
                    conn.execute(
                        """
                        INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at)
                        VALUES (?, ?, ?, ?, NULL, 1, 0, ?, ?, ?)
                        """,
                        (plat, tcode, bc, delta, task_id, item_id, now_iso),
                    )
            else:
                real_rows.append((bc, delta, m))

        if not real_rows:
            continue

        if plat == "cloudx":
            req_rows = [{"store_code": st_code, "sku_id": m["cloudx_sku"], "barcode": bc, "delta": delta} for bc, delta, m in real_rows]
            try:
                resp = gw.cloudx_delta_write(req_rows, f"OMNISYNC:{task_id}")
                res_map = {(r["store_code"], r["sku_id"]): r for r in (resp.get("row_results") or [])}
                with db.tx() as conn:
                    for bc, delta, m in real_rows:
                        rr = res_map.get((st_code, m["cloudx_sku"]), {"ok": True})
                        ok = bool(rr.get("ok", True))
                        item_id = _new_id("item")
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, ?, ?, 0, 0, ?)
                            """,
                            (item_id, task_id, plat, st_code, wh_code, bc, m["cloudx_sku"], delta, "success" if ok else "failed", "" if ok else str(rr.get("error") or "write failed"), now_iso),
                        )
                        if ok:
                            conn.execute(
                                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES (?, ?, ?, ?, NULL, 0, 0, ?, ?, ?)",
                                (plat, tcode, bc, delta, task_id, item_id, now_iso),
                            )
            except GatewayError as e:
                unk = 1 if _is_transient_error(e) else 0
                with db.tx() as conn:
                    for bc, delta, m in real_rows:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, 'failed', ?, 0, ?, ?)
                            """,
                            (_new_id("item"), task_id, plat, st_code, wh_code, bc, m["cloudx_sku"], delta, str(e), unk, now_iso),
                        )

        elif plat == "riverb":
            sku_ids = [m["riverb_sku"] for _, _, m in real_rows]
            try:
                cur_resp = gw.riverb_read_stock(tcode, sku_ids)
                cur_map = {x["sku_id"]: int(x["qty"]) for x in (cur_resp.get("items") or [])}
            except GatewayError as e:
                with db.tx() as conn:
                    for bc, delta, m in real_rows:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, 'failed', ?, 0, 0, ?)
                            """,
                            (_new_id("item"), task_id, plat, st_code, wh_code, bc, m["riverb_sku"], delta, f"read failed: {e}", now_iso),
                        )
                continue

            to_write: list[tuple[str, int, dict[str, Any], int, int]] = []
            for bc, delta, m in real_rows:
                sku = m["riverb_sku"]
                if sku not in cur_map:
                    with db.tx() as conn:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, 'skipped', '仓级无档案', 0, 0, ?)
                            """,
                            (_new_id("item"), task_id, plat, st_code, wh_code, bc, sku, delta, now_iso),
                        )
                else:
                    cur_q = cur_map[sku]
                    to_write.append((bc, delta, m, cur_q, cur_q + delta))

            for idx in range(0, len(to_write), 500):
                chunk = to_write[idx : idx + 500]
                req_rows = [{"warehouse_code": tcode, "sku_id": m["riverb_sku"], "barcode": bc, "target_qty": tq} for bc, _, m, _, tq in chunk]
                try:
                    resp = gw.riverb_abs_write(req_rows, f"OMNISYNC:{task_id}")
                    res_map = {(r["warehouse_code"], r["sku_id"]): r for r in (resp.get("row_results") or [])}
                    with db.tx() as conn:
                        for bc, delta, m, cur_q, tq in chunk:
                            rr = res_map.get((tcode, m["riverb_sku"]), {"ok": True})
                            ok = bool(rr.get("ok", True))
                            item_id = _new_id("item")
                            conn.execute(
                                """
                                INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 0, 0, ?)
                                """,
                                (item_id, task_id, plat, st_code, wh_code, bc, m["riverb_sku"], delta, tq, cur_q, "success" if ok else "failed", "" if ok else str(rr.get("error") or "write failed"), now_iso),
                            )
                            if ok:
                                conn.execute(
                                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                                    (plat, tcode, bc, delta, tq, task_id, item_id, now_iso),
                                )
                except GatewayError as e:
                    unk = 1 if _is_transient_error(e) else 0
                    with db.tx() as conn:
                        for bc, delta, m, cur_q, tq in chunk:
                            conn.execute(
                                """
                                INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 'failed', ?, 0, ?, ?)
                                """,
                                (_new_id("item"), task_id, plat, st_code, wh_code, bc, m["riverb_sku"], delta, tq, cur_q, str(e), unk, now_iso),
                            )

        elif plat == "swiftc":
            sku_ids = [m["swiftc_sku"] for _, _, m in real_rows]
            try:
                cur_resp = gw.swiftc_bulk_read(st_code, sku_ids)
                cur_map = {x["sku_id"]: int(x["qty"]) for x in (cur_resp.get("items") or [])}
            except GatewayError as e:
                with db.tx() as conn:
                    for bc, delta, m in real_rows:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'failed', ?, 0, 0, ?)
                            """,
                            (_new_id("item"), task_id, plat, st_code, wh_code, bc, m["swiftc_sku"], m.get("swiftc_spu"), delta, f"read failed: {e}", now_iso),
                        )
                continue

            to_write_sc: list[tuple[str, int, dict[str, Any], int, int]] = []
            for bc, delta, m in real_rows:
                sku = m["swiftc_sku"]
                if sku not in cur_map:
                    with db.tx() as conn:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'skipped', '店级无档案', 0, 0, ?)
                            """,
                            (_new_id("item"), task_id, plat, st_code, wh_code, bc, sku, m.get("swiftc_spu"), delta, now_iso),
                        )
                else:
                    cur_q = cur_map[sku]
                    to_write_sc.append((bc, delta, m, cur_q, cur_q + delta))

            if to_write_sc:
                req_rows = [
                    {"store_code": st_code, "sku_id": m["swiftc_sku"], "spu_id": m.get("swiftc_spu") or "", "barcode": bc, "target_qty": tq}
                    for bc, _, m, _, tq in to_write_sc
                ]
                try:
                    resp = gw.swiftc_abs_write(req_rows)
                    res_map = {(r["store_code"], r["sku_id"]): r for r in (resp.get("row_results") or [])}
                    with db.tx() as conn:
                        for bc, delta, m, cur_q, tq in to_write_sc:
                            rr = res_map.get((st_code, m["swiftc_sku"]), {"ok": True})
                            ok = bool(rr.get("ok", True))
                            item_id = _new_id("item")
                            conn.execute(
                                """
                                INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                                """,
                                (item_id, task_id, plat, st_code, wh_code, bc, m["swiftc_sku"], m.get("swiftc_spu"), delta, tq, cur_q, "success" if ok else "failed", "" if ok else str(rr.get("error") or "write failed"), now_iso),
                            )
                            if ok:
                                conn.execute(
                                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                                    (plat, tcode, bc, delta, tq, task_id, item_id, now_iso),
                                )
                except GatewayError as e:
                    unk = 1 if _is_transient_error(e) else 0
                    with db.tx() as conn:
                        for bc, delta, m, cur_q, tq in to_write_sc:
                            conn.execute(
                                """
                                INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'failed', ?, 0, ?, ?)
                                """,
                                (_new_id("item"), task_id, plat, st_code, wh_code, bc, m["swiftc_sku"], m.get("swiftc_spu"), delta, tq, cur_q, str(e), unk, now_iso),
                            )

    with db.tx() as conn:
        conn.execute(
            f"UPDATE pending_events SET status = 'done', task_id = ? WHERE id IN ({','.join('?' for _ in event_ids)})",
            (task_id, *event_ids),
        )
    summary = _recompute_task_header(db, task_id, now_iso)
    stats = {"task_id": task_id, "items": summary.get("item_count", 0), "success": summary.get("success_count", 0), "failed": summary.get("failed_count", 0)}
    db.update_job_status("broadcaster", "ok", now_iso, f"广播完成: {task_id}", stats)
    return stats


def run_full_calibration(db: Database, gw: GatewayClient, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    base_row = db.query_one("SELECT * FROM store_groups WHERE is_base = 1 AND excluded = 0")
    if not base_row:
        db.update_job_status("full_calibration", "failed", now_iso, "未配置有效基准店", {})
        return {"error": "no base store"}

    base_wh = _target_code(base_row)
    base_items = gw.riverb_export_warehouse_stock(base_wh).get("items") or []
    base_qty_by_bc = {str(x["barcode"]): int(x["qty"]) for x in base_items if x.get("barcode")}

    mappings = {
        r["barcode"]: r
        for r in db.query_all("SELECT * FROM sku_mapping WHERE in_scope = 1 AND is_combo_parent = 0 AND riverb_sku IS NOT NULL")
    }
    cfg = db.get_config()
    allowlist = set(db.get_allowlist()["barcodes"])
    targets = _active_targets(db)

    task_id = _new_id("task_cal")
    all_dry = cfg["dry_run"]
    with db.tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (task_id, type, trigger, platform, barcode, status, item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at)
            VALUES (?, 'calibration', ?, 'all', NULL, 'queued', 0, 0, 0, 0, ?, '', ?, ?)
            """,
            (task_id, trigger, 1 if all_dry else 0, now_iso, now_iso),
        )

    # 1. 百川目标仓（排除基准仓）
    for t in targets["riverb"]:
        tcode = t["target_code"]
        if tcode == base_wh:
            continue
        st_code = t["store_code"]
        wh_code = t["warehouse_code"]
        snap_items = gw.riverb_export_warehouse_stock(tcode).get("items") or []
        snap_map = {str(x["sku_id"]): int(x["qty"]) for x in snap_items}

        candidates: list[tuple[str, dict[str, Any], int, int]] = []
        for bc, m in mappings.items():
            if bc not in base_qty_by_bc:
                continue
            sku = m["riverb_sku"]
            if sku not in snap_map:
                with db.tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, NULL, NULL, NULL, NULL, 'skipped', '仓级无档案', ?, 0, ?)
                        """,
                        (_new_id("item"), task_id, st_code, wh_code, bc, sku, 1 if all_dry else 0, now_iso),
                    )
                continue
            candidates.append((bc, m, base_qty_by_bc[bc], snap_map[sku]))

        if not candidates:
            continue
        # 写前实时重读并发漂移保护
        try:
            reread_resp = gw.riverb_read_stock(tcode, [m["riverb_sku"] for _, m, _, _ in candidates])
            reread_map = {str(x["sku_id"]): int(x["qty"]) for x in (reread_resp.get("items") or [])}
        except GatewayError as e:
            with db.tx() as conn:
                for bc, m, bq, sq in candidates:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, NULL, NULL, NULL, ?, 'failed', ?, ?, 0, ?)
                        """,
                        (_new_id("item"), task_id, st_code, wh_code, bc, m["riverb_sku"], sq, f"写前重读失败: {e}", 1 if all_dry else 0, now_iso),
                    )
            continue

        real_rows: list[tuple[str, dict[str, Any], int, int]] = []
        for bc, m, bq, sq in candidates:
            sku = m["riverb_sku"]
            rq = reread_map.get(sku, sq)
            tq = bq + (rq - sq)
            if tq == rq:
                continue
            is_dry = all_dry or (bc not in allowlist)
            if is_dry:
                item_id = _new_id("item")
                with db.tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, 'riverb', ?, ?, ?, ?, NULL, ?, ?, ?, 'success', 'dry_run 演练', 1, 0, ?)
                        """,
                        (item_id, task_id, st_code, wh_code, bc, sku, tq - rq, tq, sq, now_iso),
                    )
                    conn.execute(
                        "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES ('riverb', ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                        (tcode, bc, tq - rq, tq, task_id, item_id, now_iso),
                    )
            else:
                real_rows.append((bc, m, rq, tq))

        for idx in range(0, len(real_rows), 500):
            chunk = real_rows[idx : idx + 500]
            req_rows = [{"warehouse_code": tcode, "sku_id": m["riverb_sku"], "barcode": bc, "target_qty": tq} for bc, m, _, tq in chunk]
            try:
                resp = gw.riverb_abs_write(req_rows, f"OMNISYNC:CAL:{task_id}")
                res_map = {(r["warehouse_code"], r["sku_id"]): r for r in (resp.get("row_results") or [])}
                with db.tx() as conn:
                    for bc, m, rq, tq in chunk:
                        rr = res_map.get((tcode, m["riverb_sku"]), {"ok": True})
                        ok = bool(rr.get("ok", True))
                        item_id = _new_id("item")
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, 'riverb', ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 0, 0, ?)
                            """,
                            (item_id, task_id, st_code, wh_code, bc, m["riverb_sku"], tq - rq, tq, rq, "success" if ok else "failed", "" if ok else str(rr.get("error") or "write failed"), now_iso),
                        )
                        if ok:
                            conn.execute(
                                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES ('riverb', ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                                (tcode, bc, tq - rq, tq, task_id, item_id, now_iso),
                            )
            except GatewayError as e:
                unk = 1 if _is_transient_error(e) else 0
                with db.tx() as conn:
                    for bc, m, rq, tq in chunk:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, 'riverb', ?, ?, ?, ?, NULL, ?, ?, ?, 'failed', ?, 0, ?, ?)
                            """,
                            (_new_id("item"), task_id, st_code, wh_code, bc, m["riverb_sku"], tq - rq, tq, rq, str(e), unk, now_iso),
                        )

    # 2. 捷通目标店
    for t in targets["swiftc"]:
        st_code = t["store_code"]
        sc_candidates = [(bc, m, base_qty_by_bc[bc]) for bc, m in mappings.items() if bc in base_qty_by_bc and m.get("swiftc_sku")]
        if not sc_candidates:
            continue
        try:
            snap_resp = gw.swiftc_bulk_read(st_code, [m["swiftc_sku"] for _, m, _ in sc_candidates])
            snap_map = {str(x["sku_id"]): int(x["qty"]) for x in (snap_resp.get("items") or [])}
            reread_resp = gw.swiftc_bulk_read(st_code, [m["swiftc_sku"] for _, m, _ in sc_candidates])
            reread_map = {str(x["sku_id"]): int(x["qty"]) for x in (reread_resp.get("items") or [])}
        except GatewayError as e:
            with db.tx() as conn:
                for bc, m, _ in sc_candidates:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, 'swiftc', ?, NULL, ?, ?, ?, NULL, NULL, NULL, 'failed', ?, ?, 0, ?)
                        """,
                        (_new_id("item"), task_id, st_code, bc, m["swiftc_sku"], m.get("swiftc_spu"), f"写前重读失败: {e}", 1 if all_dry else 0, now_iso),
                    )
            continue

        sc_real: list[tuple[str, dict[str, Any], int, int]] = []
        for bc, m, bq in sc_candidates:
            sku = m["swiftc_sku"]
            if sku not in snap_map:
                continue
            sq = snap_map[sku]
            rq = reread_map.get(sku, sq)
            tq = bq + (rq - sq)
            if tq == rq:
                continue
            is_dry = all_dry or (bc not in allowlist)
            if is_dry:
                item_id = _new_id("item")
                with db.tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, 'swiftc', ?, NULL, ?, ?, ?, ?, ?, ?, 'success', 'dry_run 演练', 1, 0, ?)
                        """,
                        (item_id, task_id, st_code, bc, sku, m.get("swiftc_spu"), tq - rq, tq, sq, now_iso),
                    )
                    conn.execute(
                        "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES ('swiftc', ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                        (st_code, bc, tq - rq, tq, task_id, item_id, now_iso),
                    )
            else:
                sc_real.append((bc, m, rq, tq))

        if sc_real:
            req_rows = [{"store_code": st_code, "sku_id": m["swiftc_sku"], "spu_id": m.get("swiftc_spu") or "", "barcode": bc, "target_qty": tq} for bc, m, _, tq in sc_real]
            try:
                resp = gw.swiftc_abs_write(req_rows)
                res_map = {(r["store_code"], r["sku_id"]): r for r in (resp.get("row_results") or [])}
                with db.tx() as conn:
                    for bc, m, rq, tq in sc_real:
                        rr = res_map.get((st_code, m["swiftc_sku"]), {"ok": True})
                        ok = bool(rr.get("ok", True))
                        item_id = _new_id("item")
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, 'swiftc', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                            """,
                            (item_id, task_id, st_code, bc, m["swiftc_sku"], m.get("swiftc_spu"), tq - rq, tq, rq, "success" if ok else "failed", "" if ok else str(rr.get("error") or "write failed"), now_iso),
                        )
                        if ok:
                            conn.execute(
                                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES ('swiftc', ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                                (st_code, bc, tq - rq, tq, task_id, item_id, now_iso),
                            )
            except GatewayError as e:
                unk = 1 if _is_transient_error(e) else 0
                with db.tx() as conn:
                    for bc, m, rq, tq in sc_real:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, 'swiftc', ?, NULL, ?, ?, ?, ?, ?, ?, 'failed', ?, 0, ?, ?)
                            """,
                            (_new_id("item"), task_id, st_code, bc, m["swiftc_sku"], m.get("swiftc_spu"), tq - rq, tq, rq, str(e), unk, now_iso),
                        )

    # 3. 云象目标店（增量语义）
    for t in targets["cloudx"]:
        st_code = t["store_code"]
        cx_items = gw.cloudx_read_stock(st_code).get("items") or []
        cx_map = {str(x["sku_id"]): int(x["qty"]) for x in cx_items}
        cx_real: list[tuple[str, dict[str, Any], int]] = []
        for bc, m in mappings.items():
            if bc not in base_qty_by_bc or not m.get("cloudx_sku"):
                continue
            sku = m["cloudx_sku"]
            if sku not in cx_map:
                continue
            delta = base_qty_by_bc[bc] - cx_map[sku]
            if delta == 0:
                continue
            is_dry = all_dry or (bc not in allowlist)
            if is_dry:
                item_id = _new_id("item")
                with db.tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                        VALUES (?, ?, 'cloudx', ?, NULL, ?, ?, NULL, ?, NULL, NULL, 'success', 'dry_run 演练', 1, 0, ?)
                        """,
                        (item_id, task_id, st_code, bc, sku, delta, now_iso),
                    )
                    conn.execute(
                        "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES ('cloudx', ?, ?, ?, NULL, 1, 0, ?, ?, ?)",
                        (st_code, bc, delta, task_id, item_id, now_iso),
                    )
            else:
                cx_real.append((bc, m, delta))

        if cx_real:
            req_rows = [{"store_code": st_code, "sku_id": m["cloudx_sku"], "barcode": bc, "delta": delta} for bc, m, delta in cx_real]
            try:
                resp = gw.cloudx_delta_write(req_rows, f"OMNISYNC:CAL:{task_id}")
                res_map = {(r["store_code"], r["sku_id"]): r for r in (resp.get("row_results") or [])}
                with db.tx() as conn:
                    for bc, m, delta in cx_real:
                        rr = res_map.get((st_code, m["cloudx_sku"]), {"ok": True})
                        ok = bool(rr.get("ok", True))
                        item_id = _new_id("item")
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, 'cloudx', ?, NULL, ?, ?, NULL, ?, NULL, NULL, ?, ?, 0, 0, ?)
                            """,
                            (item_id, task_id, st_code, bc, m["cloudx_sku"], delta, "success" if ok else "failed", "" if ok else str(rr.get("error") or "write failed"), now_iso),
                        )
                        if ok:
                            conn.execute(
                                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES ('cloudx', ?, ?, ?, NULL, 0, 0, ?, ?, ?)",
                                (st_code, bc, delta, task_id, item_id, now_iso),
                            )
            except GatewayError as e:
                unk = 1 if _is_transient_error(e) else 0
                with db.tx() as conn:
                    for bc, m, delta in cx_real:
                        conn.execute(
                            """
                            INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, snapshot_qty, status, reason, dry_run, unknown_receipt, updated_at)
                            VALUES (?, ?, 'cloudx', ?, NULL, ?, ?, NULL, ?, NULL, NULL, 'failed', ?, 0, ?, ?)
                            """,
                            (_new_id("item"), task_id, st_code, bc, m["cloudx_sku"], delta, str(e), unk, now_iso),
                        )

    summary = _recompute_task_header(db, task_id, now_iso)
    stats = {"task_id": task_id, "items": summary.get("item_count", 0), "success": summary.get("success_count", 0), "failed": summary.get("failed_count", 0)}
    db.update_job_status("full_calibration", "ok", now_iso, f"全量校准完成: {task_id}", stats)
    return stats


def retry_task(db: Database, gw: GatewayClient, task_id: str, now: datetime) -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    failed_items = db.query_all("SELECT * FROM task_items WHERE task_id = ? AND status = 'failed'", (task_id,))
    if not failed_items:
        return _recompute_task_header(db, task_id, now_iso)


def run_whitelist_daily(db: Database, now: datetime) -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    today = now.strftime("%Y-%m-%d")

    mr = db.query_one("SELECT last_status, last_run_at FROM jobs WHERE job_id = 'mapping_rebuild'")
    if not mr or mr["last_status"] != "ok" or not mr["last_run_at"] or not str(mr["last_run_at"]).startswith(today):
        stats = {"added": 0, "removed": 0, "backlog": 0, "scopeSize": 0, "qualifiedPool": 0, "currentCount": db.get_allowlist()["count"], "shrinkTriggered": False}
        db.update_job_status("whitelist_daily", "skipped", now_iso, "当晨 mapping_rebuild 尚未成功运行，跳过", stats)
        return {"status": "skipped", "stats": stats}

    scope_rows = db.query_all(
        "SELECT barcode FROM sku_mapping WHERE in_scope = 1 AND is_combo_parent = 0 AND (riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL OR cloudx_sku IS NOT NULL) ORDER BY barcode ASC"
    )
    scope_set = {r["barcode"] for r in scope_rows}
    scope_size = len(scope_set)

    # 萎缩检查
    base_row = db.query_one("SELECT scope_size FROM wl_scope_baseline WHERE id = 1")
    shrink_triggered = False
    if base_row and int(base_row["scope_size"]) > 0:
        base_size = int(base_row["scope_size"])
        if (base_size - scope_size) / base_size > wl_shrink_pct():
            shrink_triggered = True

    if shrink_triggered:
        rev = hashlib.sha256(f"{today}:{scope_size}".encode("utf-8")).hexdigest()[:12]
        with db.tx() as conn:
            conn.execute(
                """
                INSERT INTO attention_state (ack_key, ack_revision, severity, title, message, count, updated_at)
                VALUES ('wl-scope-shrink', ?, 'high', '同步范围异常萎缩', ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    message = excluded.message,
                    count = excluded.count,
                    updated_at = excluded.updated_at
                """,
                (rev, f"当前有效同步范围 {scope_size} 较基线萎缩超阈值", scope_size, now_iso),
            )
    else:
        with db.tx() as conn:
            conn.execute("INSERT OR REPLACE INTO wl_scope_baseline (id, scope_size, updated_at) VALUES (1, ?, ?)", (scope_size, now_iso))
            conn.execute("DELETE FROM attention_state WHERE ack_key = 'wl-scope-shrink'")

    # 近 7 日真实写入失败商品
    seven_days_ago = format_iso_utc(now - timedelta(days=7))
    failed_rows = db.query_all(
        "SELECT DISTINCT barcode FROM task_items WHERE status = 'failed' AND dry_run = 0 AND updated_at >= ?",
        (seven_days_ago,),
    )
    recent_failed = {r["barcode"] for r in failed_rows}

    current_wl = set(db.get_allowlist()["barcodes"])
    qualified = sorted(b for b in scope_set if b not in recent_failed and b not in current_wl)
    cap = wl_daily_add_cap()
    to_add = qualified[:cap]

    removed_list: list[str] = []
    if not shrink_triggered:
        missing = sorted(b for b in current_wl if b not in scope_set)
        with db.tx() as conn:
            # 回到范围的撤销待移除标记
            for b in current_wl & scope_set:
                conn.execute("DELETE FROM wl_pending_removal WHERE barcode = ?", (b,))
            for b in missing:
                row = conn.execute("SELECT first_missing_date FROM wl_pending_removal WHERE barcode = ?", (b,)).fetchone()
                if not row:
                    conn.execute("INSERT INTO wl_pending_removal (barcode, first_missing_date) VALUES (?, ?)", (b, today))
                elif row["first_missing_date"] < today:
                    removed_list.append(b)
                    conn.execute("DELETE FROM wl_pending_removal WHERE barcode = ?", (b,))

    new_wl = sorted((current_wl - set(removed_list)) | set(to_add))
    with db.tx() as conn:
        conn.execute("DELETE FROM write_allowlist")
        for bc in new_wl:
            conn.execute("INSERT INTO write_allowlist (barcode, updated_at, operator) VALUES (?, ?, 'whitelist_daily')", (bc, now_iso))
        conn.execute("UPDATE allowlist_meta SET updated_at = ?, operator = 'whitelist_daily' WHERE id = 1", (now_iso,))

    actual_count = db.get_allowlist()["count"]
    stats = {
        "added": len(to_add),
        "removed": len(removed_list),
        "backlog": max(0, len(qualified) - len(to_add)),
        "scopeSize": scope_size,
        "qualifiedPool": len(qualified),
        "currentCount": actual_count,
        "shrinkTriggered": shrink_triggered,
    }
    db.update_job_status("whitelist_daily", "ok", now_iso, f"每日白名单对账完成: +{len(to_add)} / -{len(removed_list)}", stats)
    return {"status": "ok", "stats": stats}

    for it in failed_items:
        plat = it["platform"]
        tcode = it["warehouse_code"] or it["store_code"]
        st_code = it["store_code"]
        sku = it["sku_id"]
        bc = it["barcode"]
        delta = it["delta"]
        tq = it["target_qty"]

        # 若为 504/超时未知回执，先核对上游是否已生效
        if it["unknown_receipt"] == 1:
            already_applied = False
            if plat == "riverb" and tq is not None:
                cur_resp = gw.riverb_read_stock(tcode, [sku])
                cur_map = {x["sku_id"]: int(x["qty"]) for x in (cur_resp.get("items") or [])}
                if cur_map.get(sku) == int(tq):
                    already_applied = True
            elif plat == "swiftc" and tq is not None:
                cur_resp = gw.swiftc_bulk_read(st_code, [sku])
                cur_map = {x["sku_id"]: int(x["qty"]) for x in (cur_resp.get("items") or [])}
                if cur_map.get(sku) == int(tq):
                    already_applied = True
            if already_applied:
                with db.tx() as conn:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', reason = '未知回执对账已生效', unknown_receipt = 0, updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )
                    conn.execute(
                        "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                        (plat, tcode, bc, delta, tq, task_id, it["item_id"], now_iso),
                    )
                continue

        # 正常补写
        try:
            if plat == "cloudx":
                gw.cloudx_delta_write([{"store_code": st_code, "sku_id": sku, "barcode": bc, "delta": delta}], f"OMNISYNC:RETRY:{task_id}")
            elif plat == "riverb":
                gw.riverb_abs_write([{"warehouse_code": tcode, "sku_id": sku, "barcode": bc, "target_qty": tq}], f"OMNISYNC:RETRY:{task_id}")
            elif plat == "swiftc":
                gw.swiftc_abs_write([{"store_code": st_code, "sku_id": sku, "spu_id": it.get("spu_id") or "", "barcode": bc, "target_qty": tq}])
            with db.tx() as conn:
                conn.execute(
                    "UPDATE task_items SET status = 'success', reason = '重试成功', unknown_receipt = 0, updated_at = ? WHERE item_id = ?",
                    (now_iso, it["item_id"]),
                )
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                    (plat, tcode, bc, delta, tq, task_id, it["item_id"], now_iso),
                )
        except GatewayError as e:
            unk = 1 if _is_transient_error(e) else 0
            with db.tx() as conn:
                conn.execute(
                    "UPDATE task_items SET reason = ?, unknown_receipt = ?, updated_at = ? WHERE item_id = ?",
                    (str(e), unk, now_iso, it["item_id"]),
                )

    return _recompute_task_header(db, task_id, now_iso)


def run_whitelist_daily(db: Database, now: datetime) -> dict[str, Any]:
    now_iso = format_iso_utc(now)
    today = now.strftime("%Y-%m-%d")

    mr = db.query_one("SELECT last_status, last_run_at FROM jobs WHERE job_id = 'mapping_rebuild'")
    if not mr or mr["last_status"] != "ok" or not mr["last_run_at"] or not str(mr["last_run_at"]).startswith(today):
        stats = {"added": 0, "removed": 0, "backlog": 0, "scopeSize": 0, "qualifiedPool": 0, "currentCount": db.get_allowlist()["count"], "shrinkTriggered": False}
        db.update_job_status("whitelist_daily", "skipped", now_iso, "当晨 mapping_rebuild 尚未成功运行，跳过", stats)
        return {"status": "skipped", "stats": stats}

    scope_rows = db.query_all(
        "SELECT barcode FROM sku_mapping WHERE in_scope = 1 AND is_combo_parent = 0 AND (riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL OR cloudx_sku IS NOT NULL) ORDER BY barcode ASC"
    )
    scope_set = {r["barcode"] for r in scope_rows}
    scope_size = len(scope_set)

    # 萎缩检查
    base_row = db.query_one("SELECT scope_size FROM wl_scope_baseline WHERE id = 1")
    shrink_triggered = False
    if base_row and int(base_row["scope_size"]) > 0:
        base_size = int(base_row["scope_size"])
        if (base_size - scope_size) / base_size > wl_shrink_pct():
            shrink_triggered = True

    if shrink_triggered:
        rev = hashlib.sha256(f"{today}:{scope_size}".encode("utf-8")).hexdigest()[:12]
        with db.tx() as conn:
            conn.execute(
                """
                INSERT INTO attention_state (ack_key, ack_revision, severity, title, message, count, updated_at)
                VALUES ('wl-scope-shrink', ?, 'high', '同步范围异常萎缩', ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    message = excluded.message,
                    count = excluded.count,
                    updated_at = excluded.updated_at
                """,
                (rev, f"当前有效同步范围 {scope_size} 较基线萎缩超阈值", scope_size, now_iso),
            )
    else:
        with db.tx() as conn:
            conn.execute("INSERT OR REPLACE INTO wl_scope_baseline (id, scope_size, updated_at) VALUES (1, ?, ?)", (scope_size, now_iso))
            conn.execute("DELETE FROM attention_state WHERE ack_key = 'wl-scope-shrink'")

    # 近 7 日真实写入失败商品
    seven_days_ago = format_iso_utc(now - timedelta(days=7))
    failed_rows = db.query_all(
        "SELECT DISTINCT barcode FROM task_items WHERE status = 'failed' AND dry_run = 0 AND updated_at >= ?",
        (seven_days_ago,),
    )
    recent_failed = {r["barcode"] for r in failed_rows}

    current_wl = set(db.get_allowlist()["barcodes"])
    qualified = sorted(b for b in scope_set if b not in recent_failed and b not in current_wl)
    cap = wl_daily_add_cap()
    to_add = qualified[:cap]

    removed_list: list[str] = []
    if not shrink_triggered:
        missing = sorted(b for b in current_wl if b not in scope_set)
        with db.tx() as conn:
            # 回到范围的撤销待移除标记
            for b in current_wl & scope_set:
                conn.execute("DELETE FROM wl_pending_removal WHERE barcode = ?", (b,))
            for b in missing:
                row = conn.execute("SELECT first_missing_date FROM wl_pending_removal WHERE barcode = ?", (b,)).fetchone()
                if not row:
                    conn.execute("INSERT INTO wl_pending_removal (barcode, first_missing_date) VALUES (?, ?)", (b, today))
                elif row["first_missing_date"] < today:
                    removed_list.append(b)
                    conn.execute("DELETE FROM wl_pending_removal WHERE barcode = ?", (b,))

    new_wl = sorted((current_wl - set(removed_list)) | set(to_add))
    with db.tx() as conn:
        conn.execute("DELETE FROM write_allowlist")
        for bc in new_wl:
            conn.execute("INSERT INTO write_allowlist (barcode, updated_at, operator) VALUES (?, ?, 'whitelist_daily')", (bc, now_iso))
        conn.execute("UPDATE allowlist_meta SET updated_at = ?, operator = 'whitelist_daily' WHERE id = 1", (now_iso,))

    actual_count = db.get_allowlist()["count"]
    stats = {
        "added": len(to_add),
        "removed": len(removed_list),
        "backlog": max(0, len(qualified) - len(to_add)),
        "scopeSize": scope_size,
        "qualifiedPool": len(qualified),
        "currentCount": actual_count,
        "shrinkTriggered": shrink_triggered,
    }
    db.update_job_status("whitelist_daily", "ok", now_iso, f"每日白名单对账完成: +{len(to_add)} / -{len(removed_list)}", stats)
    return {"status": "ok", "stats": stats}
