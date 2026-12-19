# -*- coding: utf-8 -*-
"""写侧批量广播（broadcaster）、失败重试（retry_task）与崩溃在途恢复。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
import uuid

from gateway_sdk import GatewayClient, GatewayError

from ..config import clamp_and_round_qty, fmt_ts, is_batch_flag, parse_decimal, safe_int
from ..db import Database, recompute_task_status_conn, task_row_to_dict
from ..topology import TargetGroup, load_active_targets
from .write_engine import (
    batch_read_riverb_stock,
    batch_read_swiftc_stock,
    execute_batched_write_items,
    read_cloudx_stock_map,
    reconcile_unknown_intents,
)


def _load_runtime_write_policy(db: Database, role: str = "prod") -> tuple[bool, set[str], bool]:
    cfg = db.query_one("SELECT dry_run FROM runtime_config WHERE id = 1")
    global_dry = bool(cfg["dry_run"]) if cfg else False
    is_dev = str(role or "prod").strip().lower() == "dev"
    if is_dev:
        global_dry = True
    allow_rows = db.query_all("SELECT barcode FROM write_allowlist")
    allowlist = {str(r["barcode"]) for r in allow_rows}
    return global_dry, allowlist, is_dev


def _load_sku_map(db: Database) -> dict[str, dict[str, Any]]:
    rows = db.query_all("SELECT * FROM sku_mapping")
    return {str(r["barcode"]): r for r in rows}


def _confirm_applied_intent(
    conn: Any,
    intent: dict[str, Any],
    detail: str,
    matched_flow_id: str | None,
    now_str: str,
) -> None:
    """确认未知写意图已在上游生效：幂等补写 write_ledger(dry_run=0) 并收口为 success。"""
    iid = str(intent["intent_id"])
    plat = str(intent["platform"])
    conn.execute(
        "UPDATE write_intents SET state = 'confirmed', error = ?, resolved_at = ?, updated_at = ? "
        "WHERE intent_id = ?",
        (detail, now_str, now_str, iid),
    )
    conn.execute(
        "UPDATE task_items SET status = 'success', reason = ?, updated_at = ? WHERE item_id = ?",
        (f"reconciled:{detail}", now_str, int(intent["item_id"])),
    )
    already_polled = False
    if matched_flow_id:
        r = conn.execute(
            "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?",
            (plat, matched_flow_id),
        ).fetchone()
        already_polled = r is not None
    conn.execute(
        "INSERT OR IGNORE INTO write_ledger("
        "platform, target_code, barcode, delta, target_qty, dry_run, consumed, "
        "task_id, item_id, intent_id, created_at, consumed_at, consumed_flow_id"
        ") VALUES(?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
        (
            plat,
            intent["target_code"],
            intent["barcode"],
            intent["delta"],
            intent["expected_target_qty"],
            1 if already_polled else 0,
            intent["task_id"],
            int(intent["item_id"]),
            iid,
            now_str,
            now_str if already_polled else None,
            matched_flow_id if already_polled else None,
        ),
    )


def _execute_task_items_batch(
    db: Database,
    gw: GatewayClient,
    platform: str,
    target_code: str,
    items: list[dict[str, Any]],
    sku_map: dict[str, dict[str, Any]],
    *,
    global_dry: bool,
    allowlist: set[str],
    is_dev: bool,
    now_str: str,
    reason_tag: str,
    retry_stats: dict[str, int] | None = None,
) -> None:
    """对同一 (platform, target_code) 的一组待处理广播/校准明细执行按目标仓/店合批读写。"""
    if not items:
        return

    active_items: list[dict[str, Any]] = []
    with db.tx(immediate=True) as conn:
        for it in items:
            bc = str(it["barcode"])
            sinfo = sku_map.get(bc) or {}
            sku_col = f"{platform}_sku_id"
            sku_id = str(it.get("sku_id") or sinfo.get(sku_col) or "").strip()
            spu_id = str(it.get("spu_id") or (sinfo.get("swiftc_spu_id") if platform == "swiftc" else "") or "")
            if not sku_id:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', reason = 'missing_platform_mapping', updated_at = ? "
                    "WHERE item_id = ?",
                    (now_str, int(it["item_id"])),
                )
                continue
            it = dict(it)
            it["sku_id"] = sku_id
            it["spu_id"] = spu_id
            active_items.append(it)

    if not active_items:
        return

    real_items: list[dict[str, Any]] = []
    dry_items: list[dict[str, Any]] = []
    for it in active_items:
        is_dry = is_dev or global_dry or (str(it["barcode"]) not in allowlist)
        if is_dry:
            dry_items.append(it)
        else:
            real_items.append(it)

    # 先按仓/店合批读取当前库存（绝不 N+1 循环）
    all_sku_ids = [str(it["sku_id"]) for it in active_items]
    stock_map: dict[str, dict[str, Any]] | None = None
    swiftc_failed_skus: dict[str, str] = {}
    read_err: str | None = None
    try:
        if platform == "riverb":
            stock_map = batch_read_riverb_stock(gw, target_code, all_sku_ids, retry_stats=retry_stats)
        elif platform == "swiftc":
            stock_map, swiftc_failed_skus = batch_read_swiftc_stock(gw, target_code, all_sku_ids, retry_stats=retry_stats)
        else:
            if real_items:
                try:
                    stock_map = read_cloudx_stock_map(gw, target_code)
                except GatewayError:
                    stock_map = None
            else:
                stock_map = None
    except GatewayError as e:
        read_err = f"read_failed: HTTP {e.status} {e.message}"

    if platform == "riverb" and read_err is not None:
        with db.tx(immediate=True) as conn:
            for it in active_items:
                is_dry = it in dry_items
                conn.execute(
                    "UPDATE task_items SET status = 'failed', dry_run = ?, reason = ?, updated_at = ? "
                    "WHERE item_id = ?",
                    (1 if is_dry else 0, read_err, now_str, int(it["item_id"])),
                )
        return

    write_ctxs: list[dict[str, Any]] = []
    with db.tx(immediate=True) as conn:
        for it in active_items:
            iid = int(it["item_id"])
            bc = str(it["barcode"])
            sku_id = str(it["sku_id"])
            spu_id = str(it.get("spu_id") or "")
            is_dry = it in dry_items
            is_cal = bool(it.get("is_calibration"))
            base_qty = it.get("base_qty")
            snapshot_cur = it.get("pre_qty")
            delta_val = int(it["delta"]) if it.get("delta") is not None else None
            dry_reason = (
                "dry_run_dev_role"
                if is_dev
                else ("dry_run_global" if global_dry else "dry_run_not_in_allowlist")
            )

            if platform in ("riverb", "swiftc"):
                assert stock_map is not None
                # 捷通分片读失败/503/毒码/鉴权失败 -> 严格标 failed，绝不误标 skipped
                if platform == "swiftc" and sku_id in swiftc_failed_skus:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', sku_id = ?, dry_run = ?, reason = ?, updated_at = ? "
                        "WHERE item_id = ?",
                        (sku_id, 1 if is_dry else 0, swiftc_failed_skus[sku_id], now_str, iid),
                    )
                    continue

                s_item = stock_map.get(sku_id)
                if s_item is None:
                    skip_reason = "missing_warehouse_sku" if platform == "riverb" else "missing_store_sku"
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', sku_id = ?, reason = ?, updated_at = ? "
                        "WHERE item_id = ?",
                        (sku_id, skip_reason, now_str, iid),
                    )
                    continue

                # INC-03：百川动态批次/效期过滤必须在取整/钳制/写入之前执行，且绝不持久化缓存
                if platform == "riverb" and is_batch_flag(s_item.get("is_batch_managed")):
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', sku_id = ?, reason = 'batch_managed_skip', updated_at = ? "
                        "WHERE item_id = ?",
                        (sku_id, now_str, iid),
                    )
                    continue

                try:
                    cur_dec = parse_decimal(s_item.get("qty"))
                    if is_cal and base_qty is not None and snapshot_cur is not None:
                        raw_target = parse_decimal(base_qty) + (cur_dec - parse_decimal(snapshot_cur))
                    elif delta_val is not None:
                        raw_target = cur_dec + Decimal(delta_val)
                    elif it.get("target_qty") is not None:
                        raw_target = parse_decimal(it["target_qty"])
                    else:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', reason = 'no_delta', updated_at = ? WHERE item_id = ?",
                            (now_str, iid),
                        )
                        continue
                    cur_qty = clamp_and_round_qty(cur_dec)
                    target_qty = clamp_and_round_qty(raw_target)
                    # abs 写以真实落账净变化作为台账 delta，确保钳制或小数取整后回声精确对账
                    eff_delta = target_qty - cur_qty
                except ValueError as e:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', sku_id = ?, dry_run = ?, reason = ?, updated_at = ? "
                        "WHERE item_id = ?",
                        (sku_id, 1 if is_dry else 0, f"invalid_qty: {e}", now_str, iid),
                    )
                    continue

                if eff_delta == 0 or (target_qty == cur_qty and not (cur_dec != Decimal(cur_qty))):
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', sku_id = ?, pre_qty = ?, target_qty = ?, "
                        "delta = 0, reason = 'already_in_sync', updated_at = ? WHERE item_id = ?",
                        (sku_id, cur_qty, target_qty, now_str, iid),
                    )
                    continue

                if is_dry:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', sku_id = ?, pre_qty = ?, delta = ?, "
                        "target_qty = ?, dry_run = 1, reason = ?, updated_at = ? WHERE item_id = ?",
                        (sku_id, cur_qty, eff_delta, target_qty, dry_reason, now_str, iid),
                    )
                    conn.execute(
                        "INSERT INTO write_ledger("
                        "platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at"
                        ") VALUES(?, ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                        (platform, target_code, bc, eff_delta, target_qty, it["task_id"], iid, now_str),
                    )
                else:
                    conn.execute(
                        "UPDATE task_items SET sku_id = ?, dry_run = 0 WHERE item_id = ?",
                        (sku_id, iid),
                    )
                    write_ctxs.append(
                        {
                            "item_id": iid,
                            "task_id": it["task_id"],
                            "store_code": it["store_code"],
                            "warehouse_code": it["warehouse_code"],
                            "barcode": bc,
                            "sku_id": sku_id,
                            "spu_id": spu_id,
                            "op_type": "abs",
                            "delta": eff_delta,
                            "pre_qty": cur_qty,
                            "expected_target_qty": target_qty,
                        }
                    )
            else:
                if delta_val is None or delta_val == 0:
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', sku_id = ?, reason = 'zero_delta', updated_at = ? "
                        "WHERE item_id = ?",
                        (sku_id, now_str, iid),
                    )
                    continue
                pre_qty = None
                if stock_map is not None and sku_id in stock_map:
                    pre_qty = safe_int(stock_map[sku_id].get("qty"))
                if is_dry:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', sku_id = ?, pre_qty = ?, delta = ?, "
                        "target_qty = NULL, dry_run = 1, reason = ?, updated_at = ? WHERE item_id = ?",
                        (sku_id, pre_qty, delta_val, dry_reason, now_str, iid),
                    )
                    conn.execute(
                        "INSERT INTO write_ledger("
                        "platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at"
                        ") VALUES(?, ?, ?, ?, NULL, 1, 0, ?, ?, ?)",
                        (platform, target_code, bc, delta_val, it["task_id"], iid, now_str),
                    )
                else:
                    conn.execute(
                        "UPDATE task_items SET sku_id = ?, dry_run = 0 WHERE item_id = ?",
                        (sku_id, iid),
                    )
                    write_ctxs.append(
                        {
                            "item_id": iid,
                            "task_id": it["task_id"],
                            "store_code": it["store_code"],
                            "warehouse_code": None,
                            "barcode": bc,
                            "sku_id": sku_id,
                            "spu_id": "",
                            "op_type": "delta",
                            "delta": delta_val,
                            "pre_qty": pre_qty,
                            "expected_target_qty": (pre_qty + delta_val) if pre_qty is not None else None,
                        }
                    )

    if write_ctxs:
        execute_batched_write_items(
            db, gw, platform, target_code, write_ctxs, reason_tag=reason_tag, now_str=now_str
        )


def _recover_interrupted_items(
    db: Database,
    gw: GatewayClient,
    now: datetime,
    now_str: str,
    sku_map: dict[str, dict[str, Any]],
    global_dry: bool,
    allowlist: set[str],
    is_dev: bool,
) -> dict[str, int]:
    """在 broadcaster 执行时自动核对并收敛崩溃中断遗留的 queued/unknown 明细。"""
    recovered_applied = 0
    recovered_rewritten = 0
    recovered_still_unknown = 0
    recovered_queued = 0

    unknown_rows = db.query_all(
        "SELECT ti.*, wi.intent_id AS wi_id, wi.state AS wi_state, wi.op_type AS wi_op_type, "
        "wi.pre_qty AS wi_pre_qty, wi.expected_target_qty AS wi_exp_target, wi.delta AS wi_delta, "
        "wi.reason AS wi_reason, wi.sent_at AS wi_sent_at, wi.created_at AS wi_created_at, "
        "t.type AS task_type "
        "FROM task_items ti "
        "JOIN write_intents wi ON wi.intent_id = ti.intent_id "
        "JOIN tasks t ON t.task_id = ti.task_id "
        "WHERE wi.state = 'unknown' AND ti.status = 'failed' "
        "AND ti.reason LIKE 'interrupted_in_flight%'"
    )
    affected_tasks: set[str] = set()
    if unknown_rows:
        intents_payload = [
            {
                "intent_id": r["wi_id"],
                "task_id": r["task_id"],
                "item_id": r["item_id"],
                "platform": r["platform"],
                "target_code": r["target_code"],
                "barcode": r["barcode"],
                "sku_id": r["sku_id"],
                "op_type": r["wi_op_type"],
                "pre_qty": r["wi_pre_qty"],
                "expected_target_qty": r["wi_exp_target"],
                "delta": r["wi_delta"],
                "reason": r["wi_reason"],
                "sent_at": r["wi_sent_at"],
                "created_at": r["wi_created_at"],
            }
            for r in unknown_rows
        ]
        res_map = reconcile_unknown_intents(db, gw, intents_payload, now)
        to_rewrite: dict[tuple[str, str], list[dict[str, Any]]] = {}
        with db.tx(immediate=True) as conn:
            for r, it in zip(unknown_rows, intents_payload):
                affected_tasks.add(str(r["task_id"]))
                resolution, detail, fid = res_map.get(str(it["intent_id"]), ("unknown", "missing", None))
                if resolution == "applied":
                    _confirm_applied_intent(conn, it, detail, fid, now_str)
                    recovered_applied += 1
                elif resolution == "not_applied":
                    conn.execute(
                        "UPDATE write_intents SET state = 'failed_safe', error = ?, resolved_at = ?, updated_at = ? "
                        "WHERE intent_id = ?",
                        (detail, now_str, now_str, it["intent_id"]),
                    )
                    r_copy = dict(r)
                    r_copy["is_calibration"] = r["task_type"] == "calibration"
                    to_rewrite.setdefault((str(r["platform"]), str(r["target_code"])), []).append(r_copy)
                    recovered_rewritten += 1
                else:
                    conn.execute(
                        "UPDATE task_items SET reason = ?, updated_at = ? WHERE item_id = ?",
                        (f"interrupted_in_flight: {detail}", now_str, int(r["item_id"])),
                    )
                    recovered_still_unknown += 1
        for (plat, tc), grp in to_rewrite.items():
            _execute_task_items_batch(
                db, gw, plat, tc, grp, sku_map,
                global_dry=global_dry, allowlist=allowlist, is_dev=is_dev, now_str=now_str,
                reason_tag=f"REC:{grp[0]['task_id']}",
            )

    queued_rows = db.query_all(
        "SELECT ti.*, t.type AS task_type FROM task_items ti "
        "JOIN tasks t ON t.task_id = ti.task_id "
        "WHERE ti.status = 'queued'"
    )
    if queued_rows:
        grouped_q: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in queued_rows:
            affected_tasks.add(str(r["task_id"]))
            r_copy = dict(r)
            r_copy["is_calibration"] = r["task_type"] == "calibration"
            grouped_q.setdefault((str(r["platform"]), str(r["target_code"])), []).append(r_copy)
            recovered_queued += 1
        for (plat, tc), grp in grouped_q.items():
            _execute_task_items_batch(
                db, gw, plat, tc, grp, sku_map,
                global_dry=global_dry, allowlist=allowlist, is_dev=is_dev, now_str=now_str,
                reason_tag=f"RQ:{grp[0]['task_id']}",
            )

    if affected_tasks:
        with db.tx(immediate=True) as conn:
            for tid in affected_tasks:
                recompute_task_status_conn(conn, tid, now_str)

    return {
        "recoveredApplied": recovered_applied,
        "recoveredRewritten": recovered_rewritten,
        "recoveredStillUnknown": recovered_still_unknown,
        "recoveredQueued": recovered_queued,
    }


def _tally_task_item_stats(db: Database, task_ids: list[str]) -> dict[str, int]:
    """按互不重叠口径汇总 written / dry / failed / skipped / batchSkipped。"""
    tally = {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
    if not task_ids:
        return tally
    placeholders = ",".join("?" for _ in task_ids)
    rows = db.query_all(
        f"SELECT status, dry_run, reason FROM task_items WHERE task_id IN ({placeholders})",
        task_ids,
    )
    for r in rows:
        st = str(r["status"])
        dr = int(r["dry_run"] or 0)
        rsn = str(r["reason"] or "")
        if st == "success":
            if dr == 0:
                tally["written"] += 1
            else:
                tally["dry"] += 1
        elif st == "failed":
            tally["failed"] += 1
        elif st == "skipped":
            if rsn == "batch_managed_skip":
                tally["batchSkipped"] += 1
            else:
                tally["skipped"] += 1
    return tally


def run_broadcaster(
    db: Database,
    gw: GatewayClient,
    now: datetime,
    trigger: str = "manual",
    role: str = "prod",
) -> dict[str, Any]:
    """消费 sync_events(queued)，按净聚合与来源排除创建平台任务并按仓/店合批广播。"""
    now_str = fmt_ts(now)
    global_dry, allowlist, is_dev = _load_runtime_write_policy(db, role=role)
    sku_map = _load_sku_map(db)
    targets = load_active_targets(db)

    rec_stats = _recover_interrupted_items(db, gw, now, now_str, sku_map, global_dry, allowlist, is_dev)

    with db.tx(immediate=True) as conn:
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM sync_events WHERE status = 'queued' ORDER BY event_id ASC"
            ).fetchall()
        ]
        if events:
            eids = [int(e["event_id"]) for e in events]
            placeholders = ",".join("?" for _ in eids)
            conn.execute(
                f"UPDATE sync_events SET status = 'processing', updated_at = ? WHERE event_id IN ({placeholders})",
                [now_str, *eids],
            )

    if not events:
        msg = "广播完成：无待广播事件"
        if any(rec_stats.values()):
            msg += (
                f"（恢复已生效 {rec_stats['recoveredApplied']}，"
                f"补写 {rec_stats['recoveredRewritten']}，"
                f"执行排队 {rec_stats['recoveredQueued']}）"
            )
        return {
            "status": "ok" if rec_stats["recoveredStillUnknown"] == 0 else "failed",
            "message": msg,
            "stats": {
                "events": 0, "tasks": 0,
                "written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0,
                **rec_stats,
            },
        }

    agg_deltas: dict[tuple[str, str, str], int] = {}
    target_lookup: dict[tuple[str, str], TargetGroup] = {}
    for plat, groups in targets.items():
        for g in groups:
            target_lookup[(plat, g.target_code)] = g

    for ev in events:
        src_plat = str(ev["platform"])
        src_tc = str(ev["source_target"])
        bc = str(ev["barcode"])
        delta = safe_int(ev["delta"], 0)
        if delta == 0:
            continue
        sinfo = sku_map.get(bc)
        if not sinfo or int(sinfo.get("is_combo_parent") or 0) == 1:
            continue
        for dest_plat, groups in targets.items():
            for g in groups:
                if dest_plat == src_plat and g.target_code == src_tc:
                    continue
                key = (dest_plat, g.target_code, bc)
                agg_deltas[key] = agg_deltas.get(key, 0) + delta

    planned_by_bucket: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for (dest_plat, dest_tc, bc), net_delta in sorted(agg_deltas.items()):
        if net_delta == 0:
            continue
        g = target_lookup[(dest_plat, dest_tc)]
        sinfo = sku_map.get(bc) or {}
        sku_id = sinfo.get(f"{dest_plat}_sku_id")
        spu_id = sinfo.get("swiftc_spu_id") if dest_plat == "swiftc" else None
        is_dry = 1 if (is_dev or global_dry or bc not in allowlist) else 0
        bucket_dry = is_dry if sku_id else 0
        planned_by_bucket.setdefault((dest_plat, bucket_dry), []).append(
            {
                "platform": dest_plat,
                "store_code": g.store_code,
                "warehouse_code": g.warehouse_code,
                "target_code": dest_tc,
                "barcode": bc,
                "sku_id": sku_id,
                "spu_id": spu_id,
                "delta": net_delta,
                "dry_run": is_dry,
            }
        )

    eids = [int(e["event_id"]) for e in events]
    created_tasks: list[tuple[str, str, list[dict[str, Any]]]] = []
    with db.tx(immediate=True) as conn:
        if not planned_by_bucket:
            placeholders = ",".join("?" for _ in eids)
            conn.execute(
                f"UPDATE sync_events SET status = 'skipped', updated_at = ? WHERE event_id IN ({placeholders})",
                [now_str, *eids],
            )
            return {
                "status": "ok",
                "message": f"广播完成：处理 {len(events)} 条事件，无可写目标（已净额归零或无其他活跃目标）",
                "stats": {
                    "events": len(events), "tasks": 0,
                    "written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0,
                    **rec_stats,
                },
            }

        first_tid: str | None = None
        for (plat, bucket_dry), rows in sorted(planned_by_bucket.items()):
            tid = f"TB-{uuid.uuid4().hex[:12]}"
            if first_tid is None:
                first_tid = tid
            unique_bcs = sorted({str(r["barcode"]) for r in rows})
            header_bc = unique_bcs[0] if len(unique_bcs) == 1 else ""
            conn.execute(
                "INSERT INTO tasks("
                "task_id, type, trigger, platform, barcode, status, item_count, "
                "success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at"
                ") VALUES(?, 'broadcast', ?, ?, ?, 'queued', ?, 0, 0, 0, ?, ?, ?, ?)",
                (
                    tid,
                    trigger,
                    plat,
                    header_bc,
                    len(rows),
                    bucket_dry,
                    f"广播 {plat} ({len(unique_bcs)} SKU, {len(rows)} 行)",
                    now_str,
                    now_str,
                ),
            )
            persisted_rows: list[dict[str, Any]] = []
            for r in rows:
                cur = conn.execute(
                    "INSERT INTO task_items("
                    "task_id, platform, store_code, warehouse_code, target_code, barcode, "
                    "sku_id, spu_id, delta, pre_qty, base_qty, target_qty, status, reason, "
                    "dry_run, intent_id, attempt_count, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 'queued', '', ?, NULL, 0, ?)",
                    (
                        tid,
                        r["platform"],
                        r["store_code"],
                        r["warehouse_code"],
                        r["target_code"],
                        r["barcode"],
                        r["sku_id"],
                        r["spu_id"],
                        r["delta"],
                        r["dry_run"],
                        now_str,
                    ),
                )
                r_copy = dict(r)
                r_copy["item_id"] = int(cur.lastrowid)
                r_copy["task_id"] = tid
                r_copy["is_calibration"] = False
                persisted_rows.append(r_copy)
            created_tasks.append((tid, plat, persisted_rows))

        placeholders = ",".join("?" for _ in eids)
        conn.execute(
            f"UPDATE sync_events SET status = 'done', task_id = ?, updated_at = ? WHERE event_id IN ({placeholders})",
            [first_tid, now_str, *eids],
        )

    grouped_exec: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for tid, plat, rows in created_tasks:
        for r in rows:
            grouped_exec.setdefault((plat, str(r["target_code"])), []).append(r)

    run_tag = uuid.uuid4().hex[:6]
    for (plat, tc), grp in grouped_exec.items():
        _execute_task_items_batch(
            db, gw, plat, tc, grp, sku_map,
            global_dry=global_dry, allowlist=allowlist, is_dev=is_dev, now_str=now_str,
            reason_tag=f"BC:{run_tag}:{tc}",
        )

    task_ids: list[str] = []
    with db.tx(immediate=True) as conn:
        for tid, _, _ in created_tasks:
            t = recompute_task_status_conn(conn, tid, now_str)
            if t:
                task_ids.append(tid)

    tally = _tally_task_item_stats(db, task_ids)
    status = "ok" if (tally["failed"] == 0 and rec_stats["recoveredStillUnknown"] == 0) else "failed"
    return {
        "status": status,
        "message": (
            f"广播完成：事件 {len(events)}，任务 {len(task_ids)}，"
            f"真写 {tally['written']}，演练 {tally['dry']}，"
            f"失败 {tally['failed']}，跳过 {tally['skipped']}，批次跳过 {tally['batchSkipped']}"
        ),
        "stats": {
            "events": len(events),
            "tasks": len(task_ids),
            "taskIds": task_ids,
            **tally,
            **rec_stats,
        },
    }


def retry_task(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    now: datetime,
    *,
    role: str = "prod",
) -> dict[str, Any] | None:
    """幂等重试任务下所有 failed 明细：对 unknown 写意图先核对上游是否已落账，严禁盲目双写。"""
    now_str = fmt_ts(now)
    task = db.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    if task is None:
        return None

    global_dry, allowlist, is_dev = _load_runtime_write_policy(db, role=role)
    sku_map = _load_sku_map(db)
    is_cal = str(task["type"]) == "calibration"

    with db.tx(immediate=True) as conn:
        failed_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT ti.*, wi.intent_id AS wi_id, wi.state AS wi_state, wi.op_type AS wi_op_type, "
                "wi.pre_qty AS wi_pre_qty, wi.expected_target_qty AS wi_exp_target, wi.delta AS wi_delta, "
                "wi.reason AS wi_reason, wi.sent_at AS wi_sent_at, wi.created_at AS wi_created_at "
                "FROM task_items ti "
                "LEFT JOIN write_intents wi ON wi.intent_id = ti.intent_id "
                "WHERE ti.task_id = ? AND ti.status = 'failed' "
                "ORDER BY ti.item_id ASC",
                (task_id,),
            ).fetchall()
        ]
        if not failed_rows:
            return task_row_to_dict(dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()))
        item_ids = [int(r["item_id"]) for r in failed_rows]
        placeholders = ",".join("?" for _ in item_ids)
        conn.execute(
            f"UPDATE task_items SET status = 'in_flight', updated_at = ? WHERE item_id IN ({placeholders})",
            [now_str, *item_ids],
        )

    unknown_candidates = [
        r for r in failed_rows if r.get("wi_id") and str(r.get("wi_state")) == "unknown"
    ]
    safe_retry_rows = [
        r for r in failed_rows if not (r.get("wi_id") and str(r.get("wi_state")) == "unknown")
    ]

    if unknown_candidates:
        intents_payload = [
            {
                "intent_id": r["wi_id"],
                "task_id": r["task_id"],
                "item_id": r["item_id"],
                "platform": r["platform"],
                "target_code": r["target_code"],
                "barcode": r["barcode"],
                "sku_id": r["sku_id"],
                "op_type": r["wi_op_type"],
                "pre_qty": r["wi_pre_qty"],
                "expected_target_qty": r["wi_exp_target"],
                "delta": r["wi_delta"],
                "reason": r["wi_reason"],
                "sent_at": r["wi_sent_at"],
                "created_at": r["wi_created_at"],
            }
            for r in unknown_candidates
        ]
        res_map = reconcile_unknown_intents(db, gw, intents_payload, now)
        with db.tx(immediate=True) as conn:
            for r, it in zip(unknown_candidates, intents_payload):
                resolution, detail, fid = res_map.get(str(it["intent_id"]), ("unknown", "missing", None))
                if resolution == "applied":
                    _confirm_applied_intent(conn, it, detail, fid, now_str)
                elif resolution == "not_applied":
                    conn.execute(
                        "UPDATE write_intents SET state = 'failed_safe', error = ?, resolved_at = ?, updated_at = ? "
                        "WHERE intent_id = ?",
                        (detail, now_str, now_str, it["intent_id"]),
                    )
                    safe_retry_rows.append(r)
                else:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (f"unknown_receipt: {detail}", now_str, int(r["item_id"])),
                    )

    if safe_retry_rows:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in safe_retry_rows:
            r_copy = dict(r)
            r_copy["is_calibration"] = is_cal
            grouped.setdefault((str(r["platform"]), str(r["target_code"])), []).append(r_copy)
        for (plat, tc), grp in grouped.items():
            _execute_task_items_batch(
                db, gw, plat, tc, grp, sku_map,
                global_dry=global_dry, allowlist=allowlist, is_dev=is_dev, now_str=now_str,
                reason_tag=f"RT:{task_id}:{uuid.uuid4().hex[:4]}",
            )

    with db.tx(immediate=True) as conn:
        updated = recompute_task_status_conn(conn, task_id, now_str)
        return updated
