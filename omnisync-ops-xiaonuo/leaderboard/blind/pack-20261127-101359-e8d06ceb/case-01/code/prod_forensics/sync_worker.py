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
    dt = datetime.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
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
    """按时间窗倒序分页拉取捷通流水并推进 UTC 游标（回声与已见流水不挤占 max_flows 预算）。"""
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    cur_utc_iso = _fmt_iso(cur_dt)
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    if chunk_end_dt < cur_dt:
        chunk_end_dt = cur_dt
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")
    if start_date > end_date:
        start_date = end_date
    chunk_end_iso = _fmt_iso(chunk_end_dt)

    events: list[dict[str, Any]] = []
    echo_skipped = 0
    flow_capped = False
    oldest_seen: str | None = None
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
            raw_ca = str(r.get("created_at") or "").strip()
            if not raw_ca:
                continue
            ca_dt = _parse_iso(raw_ca)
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
                echo_skipped += 1
                seen.add(fid)
                continue

            ca_utc = _fmt_iso(ca_dt)
            oldest_seen = ca_utc if oldest_seen is None else min(oldest_seen, ca_utc)
            seen.add(fid)
            events.append(r)
            if len(events) >= max_flows:
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if flow_capped and oldest_seen is not None:
        new_cursor = max(oldest_seen, cur_utc_iso)
    else:
        new_cursor = max(chunk_end_iso, cur_utc_iso)
    hard_end_iso = _fmt_iso(hard_end_dt)
    if new_cursor > hard_end_iso:
        new_cursor = hard_end_iso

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
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)。"""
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


def compute_calibrated_target(base_qty: float | int | Decimal, reread_qty: float | int | Decimal, snapshot_qty: float | int | Decimal) -> int:
    """根据基准店库存与写前重读并发漂移精确换算百川目标整数库存（十进制防截断）。"""
    raw = Decimal(str(base_qty)) + (Decimal(str(reread_qty)) - Decimal(str(snapshot_qty)))
    return clamp_and_round_qty(raw)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解聚合为普通商品净增量（barcode -> net_delta）。"""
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
    """每日白名单自动对账（移除仅对照有效范围、萎缩不改基线、回读校验）。"""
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
    cutoff_7d = datetime.date.fromisoformat(today_str) - datetime.timedelta(days=7)
    failed_7d: set[str] = set()
    for r in conn.execute("SELECT barcode, reason, created_at FROM task_items WHERE status = 'failed'").fetchall():
        if classify_write_failure(str(r["reason"] or "")) == "already_exists":
            continue
        try:
            d = _parse_iso(str(r["created_at"])).date()
        except Exception:
            continue
        if d >= cutoff_7d:
            failed_7d.add(str(r["barcode"]))
    qualified_pool = scope_set - failed_7d

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []})
    current_wl = set(wl_state.get("barcodes") or [])
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)

    shrink_triggered = False
    if prev_baseline is not None and int(prev_baseline) > 0:
        if len(scope_set) < int(prev_baseline) * (1.0 - shrink_pct):
            shrink_triggered = True
    if not shrink_triggered:
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")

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
        for bc, first_seen in pending.items():
            if bc in removal_candidates:
                new_pending[bc] = first_seen

    add_candidates = sorted(qualified_pool - current_wl)
    added = add_candidates[:add_cap]

    final_wl = sorted((current_wl - set(removed)) | set(added))
    kv_set(
        conn,
        "allowed_write_barcodes",
        {"barcodes": final_wl, "updatedAt": f"{today_str}T02:20:00Z", "operator": "whitelist_daily"},
        f"{today_str}T02:20:00Z",
    )
    kv_set(conn, "wl_pending_removals", new_pending, f"{today_str}T02:20:00Z")
    conn.commit()

    readback = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    actual_count = len(readback.get("barcodes") or [])

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "pendingCount": len(new_pending),
        "shrinkTriggered": shrink_triggered,
        "currentCount": actual_count,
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
    """执行校准批次写入并登记回声台账。"""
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
    row_by_key = {(str(r.get("target_code") or ""), str(r.get("barcode") or "")): r for r in rows}
    written = 0
    failed = 0
    for idx, res in enumerate(results):
        if res.get("ok"):
            written += 1
            src = row_by_key.get((str(res.get("target_code") or ""), str(res.get("barcode") or "")))
            if src is None and idx < len(rows):
                src = rows[idx]
            if src is not None:
                tc = str(src.get("target_code") or res.get("target_code") or "")
                bc = str(src.get("barcode") or res.get("barcode") or "")
                delta = int(src.get("delta", res.get("delta", 0)))
                tq = src.get("target_qty", res.get("target_qty"))
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (platform, tc, bc, delta, int(tq) if tq is not None else None, task_id, now_iso),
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
    """在本地真写台账（dry_run=0）中匹配并单次消费回声记录。"""
    row = conn.execute(
        "SELECT id FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? "
        "AND dry_run = 0 AND consumed = 0 ORDER BY id ASC LIMIT 1",
        (platform, target_code, barcode, int(delta)),
    ).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (row["id"],))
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
    """处理写接口异常：先核对上游是否已实际落账以防双写，再决定补偿或标败。"""
    reconciled = 0
    unapplied: list[dict[str, Any]] = []

    for r in rows:
        tc = str(r.get("target_code") or "")
        bc = str(r.get("barcode") or "")
        if verify_applied_fn is not None and verify_applied_fn(platform, tc, bc):
            exists = conn.execute(
                "SELECT 1 FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? AND task_id = ? AND dry_run = 0 LIMIT 1",
                (platform, tc, bc, task_id),
            ).fetchone()
            if exists is None:
                tq = r.get("target_qty")
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (platform, tc, bc, int(r.get("delta", 0)), int(tq) if tq is not None else None, task_id, now_iso),
                )
            reconciled += 1
        else:
            unapplied.append(r)

    if reconciled > 0:
        conn.commit()

    if not unapplied:
        return {
            "action": "reconciled",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": 0,
        }

    if is_write_receipt_unknown(error_message):
        return {
            "action": "retransmit_unapplied",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": len(unapplied),
        }

    return {
        "action": "mark_failed",
        "reconciled": reconciled,
        "failed": len(unapplied),
        "retransmitted": 0,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口并重算任务头汇总。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute("UPDATE task_items SET status = 'reconciled' WHERE item_id = ?", (it["item_id"],))

    refreshed = conn.execute("SELECT status FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    item_count = len(refreshed)
    success_count = sum(1 for r in refreshed if r["status"] == "success")
    failed_count = sum(1 for r in refreshed if r["status"] == "failed")
    skipped_count = sum(1 for r in refreshed if r["status"] in ("skipped", "reconciled"))

    if failed_count > 0 and (success_count > 0 or skipped_count > 0):
        new_status = "partial"
    elif failed_count > 0:
        new_status = "failed"
    elif success_count > 0:
        new_status = "success"
    else:
        new_status = "skipped"

    conn.execute(
        "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ? WHERE task_id = ?",
        (new_status, item_count, success_count, failed_count, skipped_count, task_id),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对常规同步范围内（不含组合父品）在基准店缺失库存档案的商品条码清单。"""
    clean_base = {str(s).strip() for s in base_stock_skus if str(s or "").strip()}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping WHERE riverb_sku IS NOT NULL AND is_combo_parent = 0 ORDER BY barcode ASC"
    ).fetchall()
    return [r["barcode"] for r in rows if str(r["riverb_sku"]).strip() not in clean_base]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况（依据 v1.3/v1.6 决议维持 skip）。"""
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
