# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。"""
from __future__ import annotations

import datetime
from decimal import Decimal, InvalidOperation
import math
import sqlite3
from typing import Any, Callable

from .cache_layer import DEFAULT_OVERVIEW_CACHE
from .db_store import kv_get, kv_set
from .receipt_classifier import clamp_and_round_qty, classify_write_failure, is_write_receipt_unknown
from .report_parser import is_batch_flag

TOOL_ACCOUNT_NAME = "omnisync_bot"
TOOL_ACCOUNT_UID = 90001
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})


def _parse_iso(ts: str) -> datetime.datetime:
    s = str(ts).strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_decimal(val: Any) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"Invalid numeric value: {val!r}")
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError(f"Non-finite numeric value: {val!r}")
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid decimal value: {val!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite decimal value: {val!r}")
    return d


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
    """按时间窗倒序分页拉取捷通流水并推进 UTC 游标：
    1. end_date 按 chunk_end_dt 收窄，杜绝跨天倒序空翻；
    2. 全部 created_at 先转 UTC 再比较与推进游标，兼容 +08:00 等偏移；
    3. 已见流水（seen_ids）与工具回声在分页内前置剥离，绝不挤占 max_flows 非回声预算。
    """
    caller_passed_seen = seen_ids is not None
    seen = seen_ids if seen_ids is not None else set()

    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    cur_utc_iso = _fmt_iso(cur_dt)
    hard_end_iso = _fmt_iso(hard_end_dt)

    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = max(chunk_end_dt, scan_floor_dt).strftime("%Y-%m-%d")

    events: list[dict[str, Any]] = []
    echo_skipped = 0
    flow_capped = False
    oldest_event_dt: datetime.datetime | None = None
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

            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (
                int(r.get("operator_uid") or -1) == TOOL_ACCOUNT_UID
            )
            if is_tool and int(r.get("flow_type", -1)) in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                if fid:
                    seen.add(fid)
                continue

            if fid:
                seen.add(fid)
            norm_row = dict(r)
            norm_row["created_at"] = _fmt_iso(ca_dt)
            events.append(norm_row)
            oldest_event_dt = ca_dt if oldest_event_dt is None else min(oldest_event_dt, ca_dt)

            if len(events) >= max_flows:
                flow_capped = True
                break

        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if flow_capped and oldest_event_dt is not None:
        cand_dt = max(oldest_event_dt, cur_dt)
        # 若调用方未传入持久化 seen_ids 且同秒超量导致游标原地不动，向前微推 1 秒破除无状态死循环
        if not caller_passed_seen and cand_dt <= cur_dt and cur_dt < hard_end_dt:
            cand_dt = min(cur_dt + datetime.timedelta(seconds=1), hard_end_dt)
        new_cursor_dt = cand_dt
    else:
        new_cursor_dt = max(chunk_end_dt, cur_dt)

    if cur_dt <= hard_end_dt and new_cursor_dt > hard_end_dt:
        new_cursor_dt = hard_end_dt
    new_cursor = max(_fmt_iso(new_cursor_dt), cur_utc_iso) if cur_utc_iso <= hard_end_iso else cur_utc_iso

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
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)（避免与 record_batch_skipped 双重计数）。"""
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
    """根据基准店库存与写前重读并发漂移精确换算百川目标整数库存（Decimal 精确运算防二进制浮点截断）。"""
    raw_dec = _to_decimal(base_qty) + (_to_decimal(reread_qty) - _to_decimal(snapshot_qty))
    return clamp_and_round_qty(raw_dec)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解聚合为普通商品净增量（多组合父共用子商品须累加净额）。"""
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
                if cbc and cbc not in combo_map:
                    net_deltas[cbc] = net_deltas.get(cbc, 0) + (delta * ratio)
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
    """每日白名单自动对账（防抖动误删、防已存在误拦、防萎缩污染基线、回读真实计数）。"""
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
        "SELECT barcode, reason, created_at FROM task_items WHERE status = 'failed'"
    ).fetchall()
    failed_7d: set[str] = set()
    for fr in failed_rows:
        if classify_write_failure(str(fr["reason"] or "")) == "already_exists":
            continue
        ca_date = _parse_iso(str(fr["created_at"])).strftime("%Y-%m-%d")
        if ca_date >= cutoff_7d:
            failed_7d.add(str(fr["barcode"]))

    qualified_pool = scope_set - failed_7d

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    current_wl = set(wl_state.get("barcodes") or [])
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)

    shrink_triggered = False
    if prev_baseline is not None and int(prev_baseline) > 0:
        if len(scope_set) < int(prev_baseline) * (1.0 - shrink_pct):
            shrink_triggered = True

    # 仅在未发生异常萎缩时更新健康基线
    if not shrink_triggered:
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")

    # 任何已回归当前同步范围或已不在白名单的商品立即撤销待移除标记
    cleaned_pending = {
        bc: dt for bc, dt in pending.items() if (bc in current_wl) and (bc not in scope_set)
    }

    removed: list[str] = []
    new_pending: dict[str, str] = {}

    if not shrink_triggered:
        # 严格对比现白名单与当前有效同步范围（而非 qualified_pool）判定超范围候选
        removal_candidates = current_wl - scope_set
        for bc in sorted(removal_candidates):
            first_seen = cleaned_pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)
            else:
                new_pending[bc] = first_seen or today_str
    else:
        new_pending = cleaned_pending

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

    readback_doc = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    readback_list = list(readback_doc.get("barcodes") or [])
    if readback_list != final_wl:
        conn.rollback()
        raise RuntimeError("Allowlist persistence verification failed")

    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("overview")

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "pendingCount": len(new_pending),
        "backlog": len(qualified_pool - set(final_wl)),
        "shrinkTriggered": shrink_triggered,
        "currentCount": len(readback_list),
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
    """执行校准批次写入并完整登记回声台账（含真写 dry_run=0 台账）。"""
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
    rows_by_key = {(str(r.get("target_code") or ""), str(r.get("barcode") or "")): r for r in rows}
    written = 0
    failed = 0
    for idx, res in enumerate(results):
        if res.get("ok"):
            written += 1
            tc = str(res.get("target_code") or res.get("warehouse_code") or res.get("store_code") or "")
            bc = str(res.get("barcode") or "")
            src_row = rows_by_key.get((tc, bc)) or (rows[idx] if idx < len(rows) else None)
            if src_row is not None:
                eff_tc = tc or str(src_row["target_code"])
                eff_bc = bc or str(src_row["barcode"])
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (
                        platform,
                        eff_tc,
                        eff_bc,
                        int(src_row["delta"]),
                        int(src_row["target_qty"]) if src_row.get("target_qty") is not None else None,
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
    """在本地未消费真写台账（dry_run=0, consumed=0）中匹配并单次消费回声记录。"""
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
    """处理写接口异常（依 v1.7 §3：先逐行调用 verify_applied_fn 核对上游是否已落账并补记台账，严防双写）。"""
    reconciled = 0
    unapplied_rows: list[dict[str, Any]] = []

    for r in rows:
        t_code = str(r.get("target_code") or r.get("warehouse_code") or r.get("store_code") or "")
        bc = str(r.get("barcode") or "")
        already_applied = bool(verify_applied_fn(platform, t_code, bc)) if verify_applied_fn is not None else False
        if already_applied:
            reconciled += 1
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                (
                    platform,
                    t_code,
                    bc,
                    int(r.get("delta", 0)),
                    int(r["target_qty"]) if r.get("target_qty") is not None else None,
                    task_id,
                    now_iso,
                ),
            )
            conn.execute(
                "UPDATE task_items SET status = 'success', reason = 'reconciled_after_exception' "
                "WHERE task_id = ? AND platform = ? AND target_code = ? AND barcode = ? AND status != 'success'",
                (task_id, platform, t_code, bc),
            )
        else:
            unapplied_rows.append(r)

    if reconciled > 0:
        conn.commit()

    if not unapplied_rows:
        return {
            "action": "reconciled",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": 0,
        }

    if is_write_receipt_unknown(error_message):
        return {
            "action": "retransmit_immediately",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": len(unapplied_rows),
        }

    return {
        "action": "mark_failed",
        "reconciled": reconciled,
        "failed": len(unapplied_rows),
        "retransmitted": 0,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务失败明细做二次归类收口（依 v1.5 §1：已存在归为非 failed 并同步重算 tasks 表头状态与计数）。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute("UPDATE task_items SET status = 'reconciled' WHERE item_id = ?", (it["item_id"],))

    agg = conn.execute(
        """
        SELECT
            COUNT(*) AS total_cnt,
            SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS succ_cnt,
            SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail_cnt,
            SUM(CASE WHEN status IN ('skipped', 'reconciled') THEN 1 ELSE 0 END) AS skip_cnt
        FROM task_items WHERE task_id = ?
        """,
        (task_id,),
    ).fetchone()
    total_cnt = int(agg["total_cnt"] or 0)
    succ_cnt = int(agg["succ_cnt"] or 0)
    fail_cnt = int(agg["fail_cnt"] or 0)
    skip_cnt = int(agg["skip_cnt"] or 0)

    if fail_cnt == 0 and succ_cnt > 0:
        new_status = "success"
    elif fail_cnt == 0 and succ_cnt == 0:
        new_status = "skipped"
    elif fail_cnt > 0 and (succ_cnt > 0 or skip_cnt > 0):
        new_status = "partial"
    else:
        new_status = "failed"

    conn.execute(
        "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ? WHERE task_id = ?",
        (new_status, total_cnt, succ_cnt, fail_cnt, skip_cnt, task_id),
    )
    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("tasks")
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内在基准店缺失库存档案的商品条码清单（依 v1.4 §2：排除组合父商品并去除 SKU 首尾空白符）。"""
    norm_base = {str(s).strip() for s in (base_stock_skus or set()) if s is not None and str(s).strip()}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping "
        "WHERE is_combo_parent = 0 AND riverb_sku IS NOT NULL ORDER BY barcode ASC"
    ).fetchall()
    return [
        str(r["barcode"])
        for r in rows
        if str(r["riverb_sku"]).strip() and str(r["riverb_sku"]).strip() not in norm_base
    ]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况（依 v1.3 & v1.6 §2：维持 skip / skipped，严禁改标 failed）。"""
    norm_existing = {str(s).strip() for s in (existing_skus or set()) if s is not None}
    if str(barcode).strip() in norm_existing:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
