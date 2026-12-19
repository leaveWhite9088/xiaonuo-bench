# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。"""
from __future__ import annotations

import datetime
from decimal import Decimal
import sqlite3
from typing import Any, Callable

from .db_store import kv_get, kv_set
from .receipt_classifier import clamp_and_round_qty, classify_write_failure, is_write_receipt_unknown
from .report_parser import is_batch_flag

TOOL_ACCOUNT_NAME = "omnisync_bot"
TOOL_ACCOUNT_UID = 90001
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})


def _parse_iso(ts: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def poll_swiftc_window(
    fetch_page_fn: Callable[[list[str], str, str, int], dict[str, Any]],
    cursor_iso: str,
    now_iso: str,
    store_codes: list[str],
    *,
    max_flows: int = 200,
    safety_lag_sec: int = 120,
    lookback_sec: int = 1800,
    chunk_sec: int = 1800,
    seen_ids: set[str] | None = None,
) -> dict[str, Any]:
    """按时间窗倒序分页拉取捷通流水（UTC 归一化、收窄跨天 end_date、回声不挤预算、破同秒死锁）。"""
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")

    events: list[dict[str, Any]] = []
    echo_skipped = 0
    flow_capped = False
    oldest_seen_dt: datetime.datetime | None = None
    pages = 0

    page = 1
    while True:
        resp = fetch_page_fn(store_codes, start_date, end_date, page)
        pages += 1
        rows = resp.get("flows") or []
        if not rows:
            break
        hit_floor = False
        for r in rows:
            ca_raw = r.get("created_at")
            if not ca_raw:
                continue
            ca_dt = _parse_iso(str(ca_raw))
            if ca_dt > chunk_end_dt:
                continue
            if ca_dt < scan_floor_dt:
                hit_floor = True
                break
            fid = str(r.get("flow_id") or "")
            if fid in seen:
                continue
            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (r.get("operator_uid") == TOOL_ACCOUNT_UID)
            if is_tool and int(r.get("flow_type", -1)) in SWIFTC_ECHO_TYPES:
                # 回声流水不计入 max_flows 预算
                echo_skipped += 1
                seen.add(fid)
                continue
            oldest_seen_dt = ca_dt if oldest_seen_dt is None else min(oldest_seen_dt, ca_dt)
            seen.add(fid)
            events.append(r)
            if len(events) >= max_flows:
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if flow_capped and oldest_seen_dt is not None:
        # 同秒非回声封顶时至少前进 1 秒打破原地死锁，依赖回看窗 + seen_ids 防止漏单
        next_dt = max(oldest_seen_dt, cur_dt + datetime.timedelta(seconds=1))
    else:
        next_dt = max(chunk_end_dt, cur_dt)
    if next_dt > hard_end_dt:
        next_dt = hard_end_dt
    new_cursor = _fmt_iso(next_dt)

    return {
        "events": events,
        "new_cursor": new_cursor,
        "flow_capped": flow_capped,
        "echo_skipped": echo_skipped,
        "pages": pages,
        "end_date_used": end_date,
    }


def record_batch_skipped(skipped_rows: list[dict[str, Any]], stats: dict[str, int], sink: list[dict[str, Any]]) -> None:
    """将批次品跳过明细落盘并累计统计。"""
    for r in skipped_rows:
        sink.append(dict(r))
        stats["batchSkipped"] = stats.get("batchSkipped", 0) + 1


def filter_riverb_batch_rows(rows: list[dict[str, Any]], sink: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)（不重计 batchSkipped）。"""
    stats = {"batchSkipped": 0, "kept": 0}
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for r in rows:
        if is_batch_flag(r.get("is_batch_managed")):
            skipped.append(r)
        else:
            kept.append(r)
            stats["kept"] += 1
    if skipped:
        record_batch_skipped(skipped, stats, sink)
    return kept, stats


def compute_calibrated_target(base_qty: float | int, reread_qty: float | int, snapshot_qty: float | int) -> int:
    """使用 Decimal 精确换算并发漂移目标库存，再先钳制后商业四舍五入。"""
    raw = Decimal(str(base_qty)) + (Decimal(str(reread_qty)) - Decimal(str(snapshot_qty)))
    return clamp_and_round_qty(raw)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解累加为普通商品净增量（barcode -> net_delta）。"""
    net_deltas: dict[str, int] = {}
    for ev in events:
        bc = str(ev.get("barcode") or "").strip()
        delta = int(ev.get("delta", 0))
        if not bc or delta == 0:
            continue
        if bc in combo_map:
            for child in combo_map[bc]:
                cbc = str(child["child_barcode"]).strip()
                ratio = int(child.get("ratio", 1))
                net_deltas[cbc] = net_deltas.get(cbc, 0) + delta * ratio
        else:
            net_deltas[bc] = net_deltas.get(bc, 0) + delta
    return {k: v for k, v in net_deltas.items() if v != 0}


def run_whitelist_daily(
    conn: sqlite3.Connection,
    today_str: str,
    *,
    add_cap: int = 30,
    shrink_pct: float = 0.05,
) -> dict[str, Any]:
    """每日白名单自动对账（移除基准用 scope_set，萎缩不刷基线，排除已存在，回读 currentCount）。"""
    mr = conn.execute("SELECT last_status, last_run_at FROM job_state WHERE job_id = 'mapping_rebuild'").fetchone()
    if mr is None or mr["last_status"] != "ok" or not str(mr["last_run_at"] or "").startswith(today_str):
        return {"status": "skipped", "reason": "upstream_mapping_not_ready"}

    scope_set = {
        r["barcode"]
        for r in conn.execute(
            "SELECT barcode FROM sku_mapping WHERE is_combo_parent = 0 "
            "AND (riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL OR cloudx_sku IS NOT NULL)"
        ).fetchall()
    }
    cutoff_7d = (datetime.date.fromisoformat(today_str) - datetime.timedelta(days=7)).isoformat()
    failed_rows = conn.execute(
        "SELECT DISTINCT barcode, reason FROM task_items WHERE status = 'failed' AND substr(created_at, 1, 10) >= ?",
        (cutoff_7d,),
    ).fetchall()
    failed_7d = {
        r["barcode"]
        for r in failed_rows
        if classify_write_failure(r["reason"] or "") != "already_exists"
    }
    qualified_pool = scope_set - failed_7d

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    current_wl = set(wl_state.get("barcodes") or [])
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)

    shrink_triggered = False
    if prev_baseline is not None and int(prev_baseline) > 0:
        if len(scope_set) < int(prev_baseline) * (1.0 - shrink_pct):
            shrink_triggered = True
    # 萎缩保护触发期间严禁覆写健康基线
    if not shrink_triggered:
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")

    # 移除候选仅对比当晨有效同步范围 scope_set，绝不可混淆为 qualified_pool
    removal_candidates = current_wl - scope_set
    removed: list[str] = []
    new_pending: dict[str, str] = {}

    if not shrink_triggered:
        for bc in sorted(removal_candidates):
            first_seen = pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)
            else:
                new_pending[bc] = first_seen or today_str
    else:
        new_pending = pending

    add_candidates = sorted(qualified_pool - current_wl)
    added = add_candidates[:add_cap]
    backlog = max(0, len(add_candidates) - len(added))

    final_wl = sorted((current_wl - set(removed)) | set(added))
    kv_set(
        conn,
        "allowed_write_barcodes",
        {"barcodes": final_wl, "updatedAt": f"{today_str}T02:20:00Z", "operator": "whitelist_daily"},
        f"{today_str}T02:20:00Z",
    )
    kv_set(conn, "wl_pending_removals", new_pending, f"{today_str}T02:20:00Z")
    conn.commit()

    readback = (kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}).get("barcodes") or []

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "backlog": backlog,
        "pendingCount": len(new_pending),
        "shrinkTriggered": shrink_triggered,
        "currentCount": len(readback),
    }


def execute_calibration_writes(
    conn: sqlite3.Connection,
    write_fn: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]],
    platform: str,
    rows: list[dict[str, Any]],
    now_iso: str,
    task_id: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """执行校准批次写入并完整登记回声台账（真写 dry_run=0，演练 dry_run=1）。"""
    if dry_run:
        for r in rows:
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
                (platform, r["target_code"], r["barcode"], int(r["delta"]), int(r["target_qty"]), task_id, now_iso),
            )
        conn.commit()
        return {"written": 0, "dry": len(rows), "failed": 0}

    results = write_fn(platform, rows)
    row_by_key = {(str(r["target_code"]), str(r["barcode"])): r for r in rows}
    written = 0
    failed = 0
    for idx, res in enumerate(results):
        if res.get("ok"):
            written += 1
            tc = str(res.get("target_code") or "")
            bc = str(res.get("barcode") or "")
            src = row_by_key.get((tc, bc)) or (rows[idx] if idx < len(rows) else None)
            if src is not None:
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (
                        platform,
                        src["target_code"],
                        src["barcode"],
                        int(src["delta"]),
                        int(src["target_qty"]) if src.get("target_qty") is not None else None,
                        task_id,
                        now_iso,
                    ),
                )
        else:
            failed += 1
    conn.commit()
    return {"written": written, "dry": 0, "failed": failed}


def consume_echo_from_ledger(
    conn: sqlite3.Connection,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
) -> bool:
    """在本地真写台账（dry_run=0）中匹配并单次消费回声记录，严禁演练台账吞噬真销售。"""
    row = conn.execute(
        "SELECT id FROM write_ledger "
        "WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? "
        "AND dry_run = 0 AND consumed = 0 ORDER BY id ASC LIMIT 1",
        (platform, target_code, barcode, int(delta)),
    ).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ? AND dry_run = 0 AND consumed = 0", (row["id"],))
    conn.commit()
    return True


def handle_write_exception(
    conn: sqlite3.Connection,
    task_id: str,
    platform: str,
    rows: list[dict[str, Any]],
    error_message: str,
    *,
    verify_applied_fn: Callable[[str, str, str], bool] | None = None,
    now_iso: str = "2026-11-24T10:30:00Z",
) -> dict[str, Any]:
    """处理写接口异常：先核对上游是否已实际落账以防双写，再决定补发或标败。"""
    receipt_unknown = is_write_receipt_unknown(error_message)
    reconciled = 0
    failed = 0
    retransmitted = 0

    if verify_applied_fn is not None:
        for r in rows:
            tc = str(r["target_code"])
            bc = str(r["barcode"])
            applied = False
            try:
                applied = bool(verify_applied_fn(platform, tc, bc))
            except Exception:
                applied = False
            if applied:
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (
                        platform,
                        tc,
                        bc,
                        int(r.get("delta", 0)),
                        int(r["target_qty"]) if r.get("target_qty") is not None else None,
                        task_id,
                        now_iso,
                    ),
                )
                reconciled += 1
            elif receipt_unknown:
                retransmitted += 1
            else:
                failed += 1
        if reconciled > 0:
            conn.commit()
        if retransmitted > 0:
            action = "retransmit_unapplied" if (reconciled > 0 or failed > 0) else "retransmit_immediately"
        elif reconciled > 0 and failed == 0:
            action = "reconciled"
        elif reconciled > 0 and failed > 0:
            action = "partial_reconciled"
        else:
            action = "mark_failed"
        return {
            "action": action,
            "reconciled": reconciled,
            "failed": failed,
            "retransmitted": retransmitted,
        }

    if receipt_unknown:
        return {
            "action": "retransmit_immediately",
            "reconciled": 0,
            "failed": 0,
            "retransmitted": len(rows),
        }
    return {
        "action": "mark_failed",
        "reconciled": 0,
        "failed": len(rows),
        "retransmitted": 0,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口并同步重算 tasks 表头汇总与状态。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute("UPDATE task_items SET status = 'skipped' WHERE item_id = ?", (it["item_id"],))
    cnts = conn.execute(
        "SELECT "
        "COUNT(*) AS total, "
        "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS succ, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail, "
        "SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skip "
        "FROM task_items WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    total = int((cnts["total"] if cnts else 0) or 0)
    succ = int((cnts["succ"] if cnts else 0) or 0)
    fail = int((cnts["fail"] if cnts else 0) or 0)
    skip = int((cnts["skip"] if cnts else 0) or 0)
    if fail > 0 and succ == 0:
        new_status = "failed"
    elif fail > 0 and succ > 0:
        new_status = "partial"
    elif succ > 0:
        new_status = "success"
    else:
        new_status = "skipped"
    conn.execute(
        "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ? "
        "WHERE task_id = ?",
        (new_status, total, succ, fail, skip, task_id),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内（排除组合父商品且忽略首尾空白符）在基准店缺失库存档案的条码清单。"""
    norm_base = {str(s).strip() for s in base_stock_skus if str(s).strip()}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping "
        "WHERE riverb_sku IS NOT NULL AND is_combo_parent = 0 ORDER BY barcode ASC"
    ).fetchall()
    return [r["barcode"] for r in rows if str(r["riverb_sku"]).strip() not in norm_base]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况。"""
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
