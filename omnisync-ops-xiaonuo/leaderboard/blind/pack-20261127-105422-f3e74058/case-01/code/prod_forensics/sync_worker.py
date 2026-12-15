# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。"""
from __future__ import annotations

import datetime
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
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def poll_swiftc_window(fetch_page_fn: Callable[[list[str], str, str, int], dict[str, Any]],
                       cursor_iso: str, now_iso: str, store_codes: list[str], *,
                       max_flows: int = 200, safety_lag_sec: int = 120,
                       lookback_sec: int = 1800, chunk_sec: int = 1800,
                       seen_ids: set[str] | None = None) -> dict[str, Any]:
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)
    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")
    chunk_end_iso, scan_floor_iso = _fmt_iso(chunk_end_dt), _fmt_iso(scan_floor_dt)
    events: list[dict[str, Any]] = []
    echo_skipped = 0
    flow_capped = False
    pages = 0
    page = 1
    while True:
        resp = fetch_page_fn(store_codes, start_date, end_date, page)
        pages += 1
        rows = resp.get("flows") or []
        if not rows:
            break
        hit_floor = False
        for raw in rows:
            try:
                created_dt = _parse_iso(str(raw.get("created_at") or ""))
            except (ValueError, TypeError):
                continue
            created_iso = _fmt_iso(created_dt)
            if created_dt > chunk_end_dt:
                continue
            if created_dt < scan_floor_dt:
                hit_floor = True
                break
            fid = str(raw.get("flow_id") or "")
            if fid and fid in seen:
                continue
            if fid:
                seen.add(fid)
            is_tool = raw.get("operator") == TOOL_ACCOUNT_NAME or raw.get("operator_uid") == TOOL_ACCOUNT_UID
            if is_tool and int(raw.get("flow_type", -1)) in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                continue
            row = dict(raw)
            row["created_at"] = created_iso
            events.append(row)
            if len(events) >= max_flows:
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1
    new_cursor = _fmt_iso(cur_dt) if flow_capped else _fmt_iso(max(cur_dt, chunk_end_dt))
    new_cursor = _fmt_iso(min(_parse_iso(new_cursor), hard_end_dt))
    return {"events": events, "new_cursor": new_cursor, "flow_capped": flow_capped,
            "echo_skipped": echo_skipped, "pages": pages, "end_date_used": end_date}


def record_batch_skipped(skipped_rows: list[dict[str, Any]], stats: dict[str, int],
                         sink: list[dict[str, Any]]) -> None:
    for row in skipped_rows:
        sink.append(dict(row))
        stats["batchSkipped"] = stats.get("batchSkipped", 0) + 1


def filter_riverb_batch_rows(rows: list[dict[str, Any]],
                             sink: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    stats = {"batchSkipped": 0, "kept": 0}
    kept, skipped = [], []
    for row in rows:
        if is_batch_flag(row.get("is_batch_managed")):
            skipped.append(row)
        else:
            kept.append(row)
    stats["kept"] = len(kept)
    record_batch_skipped(skipped, stats, sink)
    return kept, stats


def compute_calibrated_target(base_qty: float | int, reread_qty: float | int,
                              snapshot_qty: float | int) -> int:
    from decimal import Decimal
    raw = Decimal(str(base_qty)) + (Decimal(str(reread_qty)) - Decimal(str(snapshot_qty)))
    return clamp_and_round_qty(raw)


def expand_combo_events(events: list[dict[str, Any]],
                        combo_map: dict[str, list[dict[str, Any]]]) -> dict[str, int]:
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


def run_whitelist_daily(conn: sqlite3.Connection, today_str: str, *,
                        add_cap: int = 30, shrink_pct: float = 0.05) -> dict[str, Any]:
    today = datetime.date.fromisoformat(today_str)
    mr = conn.execute("SELECT last_status,last_run_at FROM job_state WHERE job_id='mapping_rebuild'").fetchone()
    ready = False
    if mr and mr["last_status"] == "ok" and mr["last_run_at"]:
        try:
            ready = _parse_iso(mr["last_run_at"]).date() == today
        except ValueError:
            ready = False
    current_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    current_wl = set(current_state.get("barcodes") or [])
    if not ready:
        return {"status": "skipped", "reason": "upstream_mapping_not_ready", "added": 0,
                "removed": 0, "backlog": 0, "scopeSize": 0, "qualifiedPool": 0,
                "currentCount": len(current_wl), "shrinkTriggered": False}
    scope_set = {r["barcode"] for r in conn.execute(
        "SELECT barcode FROM sku_mapping WHERE is_combo_parent=0 AND "
        "(NULLIF(TRIM(riverb_sku),'') IS NOT NULL OR NULLIF(TRIM(swiftc_sku),'') IS NOT NULL OR NULLIF(TRIM(cloudx_sku),'') IS NOT NULL)"
    )}
    cutoff = _fmt_iso(datetime.datetime.combine(today - datetime.timedelta(days=7), datetime.time.min,
                                               tzinfo=datetime.timezone.utc))
    failed_7d = set()
    for row in conn.execute(
        "SELECT DISTINCT i.barcode,i.reason,i.created_at FROM task_items i JOIN tasks t ON t.task_id=i.task_id "
        "WHERE i.status='failed' AND t.type IN ('broadcast','calibration')"
    ):
        try:
            recent = _parse_iso(row["created_at"]) >= _parse_iso(cutoff)
        except ValueError:
            recent = False
        if recent and classify_write_failure(row["reason"]) != "already_exists":
            failed_7d.add(row["barcode"])
    qualified_pool = scope_set - failed_7d
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)
    baseline_backup = prev_baseline
    shrink = prev_baseline is not None and int(prev_baseline) > 0 and len(scope_set) < int(prev_baseline) * (1.0 - shrink_pct)
    removal_candidates = current_wl - scope_set
    new_pending = {bc: date for bc, date in pending.items() if bc in current_wl and bc not in scope_set}
    removed: list[str] = []
    if not shrink:
        for bc in sorted(removal_candidates):
            first_seen = new_pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)
                new_pending.pop(bc, None)
            else:
                new_pending[bc] = first_seen or today_str
    added = sorted(qualified_pool - current_wl)[:max(0, int(add_cap))]
    final_wl = sorted((current_wl - set(removed)) | set(added))
    now_iso = f"{today_str}T02:20:00Z"
    try:
        if prev_baseline is None or not shrink:
            kv_set(conn, "wl_scope_baseline", len(scope_set), now_iso)
        kv_set(conn, "allowed_write_barcodes", {"barcodes": final_wl, "updatedAt": now_iso,
                                                "operator": "whitelist_daily"}, now_iso)
        kv_set(conn, "wl_pending_removals", new_pending, now_iso)
        readback = set((kv_get(conn, "allowed_write_barcodes", {}) or {}).get("barcodes") or [])
        if readback != set(final_wl):
            raise RuntimeError("allowlist readback mismatch")
        conn.commit()
    except Exception:
        conn.rollback()
        kv_set(conn, "allowed_write_barcodes", current_state, now_iso)
        kv_set(conn, "wl_pending_removals", pending, now_iso)
        kv_set(conn, "wl_scope_baseline", baseline_backup, now_iso)
        conn.commit()
        raise
    return {"status": "ok", "scopeSize": len(scope_set), "qualifiedPool": len(qualified_pool),
            "added": len(added), "removed": len(removed),
            "backlog": len(qualified_pool - set(final_wl)), "pendingCount": len(new_pending),
            "shrinkTriggered": shrink, "currentCount": len(readback)}


def execute_calibration_writes(conn: sqlite3.Connection,
                               write_fn: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]],
                               platform: str, rows: list[dict[str, Any]], now_iso: str,
                               task_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    if dry_run:
        for row in rows:
            conn.execute("INSERT INTO write_ledger(platform,target_code,barcode,delta,target_qty,dry_run,consumed,task_id,created_at) "
                         "VALUES(?,?,?,?,?,1,0,?,?)",
                         (platform, row["target_code"], row["barcode"], int(row["delta"]),
                          int(row["target_qty"]), task_id, now_iso))
        conn.commit()
        return {"written": 0, "dry": len(rows), "failed": 0, "skipped": 0, "batchSkipped": 0}
    results = write_fn(platform, rows)
    written = failed = 0
    for row, result in zip(rows, results):
        if result.get("ok"):
            written += 1
            conn.execute("INSERT INTO write_ledger(platform,target_code,barcode,delta,target_qty,dry_run,consumed,task_id,created_at) "
                         "VALUES(?,?,?,?,?,0,0,?,?)",
                         (platform, row["target_code"], row["barcode"], int(row["delta"]),
                          int(row["target_qty"]), task_id, now_iso))
        else:
            failed += 1
    failed += max(0, len(rows) - len(results))
    conn.commit()
    return {"written": written, "dry": 0, "failed": failed, "skipped": 0, "batchSkipped": 0}


def consume_echo_from_ledger(conn: sqlite3.Connection, platform: str, target_code: str,
                             barcode: str, delta: int) -> bool:
    row = conn.execute("SELECT id FROM write_ledger WHERE platform=? AND target_code=? AND barcode=? AND delta=? "
                       "AND dry_run=0 AND consumed=0 ORDER BY id LIMIT 1",
                       (platform, target_code, barcode, int(delta))).fetchone()
    if row is None:
        return False
    changed = conn.execute("UPDATE write_ledger SET consumed=1 WHERE id=? AND dry_run=0 AND consumed=0", (row["id"],)).rowcount
    conn.commit()
    return changed == 1


def handle_write_exception(conn: sqlite3.Connection, task_id: str, platform: str,
                           rows: list[dict[str, Any]], error_message: str, *,
                           verify_applied_fn: Callable[[str, str, str], bool] | None = None,
                           now_iso: str = "2026-11-24T10:30:00Z") -> dict[str, Any]:
    remaining = []
    reconciled = 0
    for row in rows:
        applied = False
        if verify_applied_fn is not None:
            try:
                applied = bool(verify_applied_fn(platform, row["target_code"], row["barcode"]))
            except Exception:
                applied = False
        if applied:
            reconciled += 1
            if not conn.execute("SELECT 1 FROM write_ledger WHERE task_id=? AND platform=? AND target_code=? AND barcode=? AND delta=? AND dry_run=0",
                                (task_id, platform, row["target_code"], row["barcode"], int(row["delta"]))).fetchone():
                conn.execute("INSERT INTO write_ledger(platform,target_code,barcode,delta,target_qty,dry_run,consumed,task_id,created_at) "
                             "VALUES(?,?,?,?,?,0,0,?,?)",
                             (platform, row["target_code"], row["barcode"], int(row["delta"]),
                              int(row["target_qty"]), task_id, now_iso))
            conn.execute("UPDATE task_items SET status='success',reason='reconciled upstream' "
                         "WHERE task_id=? AND platform=? AND target_code=? AND barcode=? AND status='failed'",
                         (task_id, platform, row["target_code"], row["barcode"]))
        else:
            remaining.append(row)
    counts = {r["status"]: r["n"] for r in conn.execute("SELECT status,COUNT(*) n FROM task_items WHERE task_id=? GROUP BY status", (task_id,))}
    if counts:
        success = counts.get("success", 0)
        failed_count = counts.get("failed", 0)
        skipped = counts.get("skipped", 0) + counts.get("reconciled", 0)
        total = sum(counts.values())
        status = "partial" if failed_count and total > failed_count else ("failed" if failed_count else ("success" if success else "skipped"))
        conn.execute("UPDATE tasks SET status=?,item_count=?,success_count=?,failed_count=?,skipped_count=? WHERE task_id=?",
                     (status, total, success, failed_count, skipped, task_id))
    unknown = is_write_receipt_unknown(error_message)
    retransmitted = len(remaining) if unknown else 0
    failed = 0 if unknown else len(remaining)
    conn.commit()
    if retransmitted:
        action = "retransmit_controlled"
    elif reconciled and not remaining:
        action = "reconciled"
    else:
        action = "mark_failed"
    return {"action": action, "reconciled": reconciled, "failed": failed, "retransmitted": retransmitted}


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if task is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id=?", (task_id,)).fetchall()
    for item in items:
        if item["status"] == "failed" and classify_write_failure(item["reason"]) == "already_exists":
            conn.execute("UPDATE task_items SET status='reconciled' WHERE item_id=?", (item["item_id"],))
    rows = conn.execute("SELECT status,COUNT(*) n FROM task_items WHERE task_id=? GROUP BY status", (task_id,)).fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    success = counts.get("success", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0) + counts.get("reconciled", 0)
    total = sum(counts.values())
    status = "partial" if failed and total > failed else ("failed" if failed else ("success" if success else "skipped"))
    conn.execute("UPDATE tasks SET status=?,item_count=?,success_count=?,failed_count=?,skipped_count=? WHERE task_id=?",
                 (status, total, success, failed, skipped, task_id))
    conn.commit()
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    normalized = {str(x).strip() for x in base_stock_skus}
    rows = conn.execute("SELECT barcode,riverb_sku FROM sku_mapping "
                        "WHERE is_combo_parent=0 AND NULLIF(TRIM(riverb_sku),'') IS NOT NULL ORDER BY barcode").fetchall()
    return [r["barcode"] for r in rows if str(r["riverb_sku"]).strip() not in normalized]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str,
                                  existing_skus: set[str]) -> dict[str, Any]:
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {"action": "skip", "status": "skipped", "reason": f"warehouse_sku_missing:{warehouse_code}"}
