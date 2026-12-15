# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。"""
from __future__ import annotations

import datetime
from decimal import Decimal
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
    txt = str(ts).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(txt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_utc_iso(ts: str) -> str:
    if not ts or not str(ts).strip():
        return ""
    return _fmt_iso(_parse_iso(ts))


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
    """按时间窗倒序分页拉取捷通流水并推进 UTC 游标。
    - 跨天收窄 end_date：使用 chunk_end_dt 的 UTC 日期（而非 now_dt），避免从最新日期倒序空翻数十页；
    - 全链路 UTC 时间戳归一化：将带 +08:00 等偏移的 created_at 先转为 UTC Z 字符串再做窗口裁剪与比较；
    - 回声不占配额：omnisync_bot / 90001 且 flow_type in {151,203,253} 的回声流水在翻页循环内直接过滤，不计入 max_flows；
    - 同秒洪峰突破死锁：当非回声有效流水达到 max_flows 触发 flow_capped 时，若 oldest_seen <= prev_cursor_iso，游标至少推进 +1s 突破原地死循环。
    """
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    prev_cursor_utc = _fmt_iso(cur_dt)
    hard_end_iso = _fmt_iso(hard_end_dt)

    if cur_dt > hard_end_dt:
        cur_dt = hard_end_dt
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")
    chunk_end_iso = _fmt_iso(chunk_end_dt)
    scan_floor_iso = _fmt_iso(scan_floor_dt)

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
            ca = _norm_utc_iso(raw_ca)
            if ca > chunk_end_iso:
                continue
            if ca < scan_floor_iso:
                hit_floor = True
                break

            fid = str(r.get("flow_id") or "").strip()
            if fid and fid in seen:
                continue

            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (r.get("operator_uid") == TOOL_ACCOUNT_UID)
            try:
                ft_int = int(r.get("flow_type", -1))
            except Exception:
                ft_int = -1
            if is_tool and ft_int in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                if fid:
                    seen.add(fid)
                continue

            if fid:
                seen.add(fid)
            item = dict(r)
            item["created_at"] = ca
            events.append(item)
            oldest_seen = ca if oldest_seen is None else min(oldest_seen, ca)

            if len(events) >= max_flows:
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if flow_capped and oldest_seen is not None:
        new_cursor = max(oldest_seen, prev_cursor_utc)
        if new_cursor <= prev_cursor_utc:
            bumped_dt = min(cur_dt + datetime.timedelta(seconds=1), chunk_end_dt, hard_end_dt)
            new_cursor = _fmt_iso(bumped_dt)
    else:
        new_cursor = max(chunk_end_iso, prev_cursor_utc)

    if new_cursor > hard_end_iso:
        new_cursor = hard_end_iso
    if new_cursor < prev_cursor_utc:
        new_cursor = prev_cursor_utc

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
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)（避免与 record_batch_skipped 重复累加导致计数翻倍）。"""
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
    """根据基准店库存与写前重读并发漂移精确换算百川目标整数库存（v1.7 铁律：Decimal 十进制精确运算 + 先钳制再商业四舍五入）。"""
    b = Decimal(str(base_qty))
    r = Decimal(str(reread_qty))
    s = Decimal(str(snapshot_qty))
    raw_dec = b + (r - s)
    return clamp_and_round_qty(raw_dec)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解聚合为普通商品净增量（barcode -> net_delta，多组合父命中同一子商品时须累加净额）。"""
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
    """每日白名单自动对账（v1.6 铁律）：
    - 当晨 mapping_rebuild 成功才执行；
    - 合格池剔除近 7 天真实写失败（排除 '已全部存在' / 'SKU 已存在' 类伪失败）；
    - 移除候选仅比较 current_wl - scope_set（绝不把因近 7 天抖动暂未进 qualified_pool 的在围商品列为待移除！），且已回归 scope_set 的商品立即清除待移除标记；
    - 范围萎缩超 shrink_pct 时暂停移除且严禁改写污染 wl_scope_baseline；
    - currentCount 必须为落盘后真实回读的白名单商品数。
    """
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
    fail_rows = conn.execute(
        "SELECT barcode, reason FROM task_items WHERE status = 'failed' AND substr(created_at, 1, 10) >= ?",
        (cutoff_7d,),
    ).fetchall()
    failed_7d = {
        r["barcode"]
        for r in fail_rows
        if classify_write_failure(r["reason"]) != "already_exists"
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

    # 仅对已不在当前有效同步范围内的白名单商品做待移除/确认移除，回归同步范围的商品立即清除待移除标记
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
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")
    else:
        # 萎缩保护期间暂停移除且严禁改写 wl_scope_baseline，但仍清理已回归 scope_set 的误标项
        for bc, fs in pending.items():
            if bc in removal_candidates:
                new_pending[bc] = fs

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
    DEFAULT_OVERVIEW_CACHE.on_mutation("/api/overview")

    readback_wl = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    post_write_count = len(readback_wl.get("barcodes") or [])

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "backlog": max(0, len(add_candidates) - len(added)),
        "pendingCount": len(new_pending),
        "shrinkTriggered": shrink_triggered,
        "currentCount": post_write_count,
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
    """执行校准批次写入并登记回声台账（真写成功行必须登记 write_ledger(dry_run=0, consumed=0)）。"""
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
    row_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    by_bc: dict[str, dict[str, Any]] = {}
    for r in rows:
        tc = str(r.get("target_code") or "")
        bc = str(r.get("barcode") or "")
        row_lookup[(tc, bc)] = r
        by_bc[bc] = r

    written = 0
    failed = 0
    for idx, res in enumerate(results):
        if res.get("ok"):
            written += 1
            tc = str(res.get("target_code") or res.get("warehouse_code") or res.get("store_code") or "")
            bc = str(res.get("barcode") or "")
            src_row = row_lookup.get((tc, bc)) or by_bc.get(bc) or (rows[idx] if idx < len(rows) else None)
            if src_row is not None:
                eff_tc = tc or str(src_row.get("target_code") or "")
                eff_bc = bc or str(src_row.get("barcode") or "")
                eff_delta = int(res.get("delta") if res.get("delta") is not None else src_row.get("delta", 0))
                eff_target = int(res.get("target_qty") if res.get("target_qty") is not None else src_row.get("target_qty", 0))
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (platform, eff_tc, eff_bc, eff_delta, eff_target, task_id, now_iso),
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
    """在本地真写台账中匹配并单次消费回声记录（严禁匹配 dry_run=1 的演练台账！）。"""
    row = conn.execute(
        "SELECT id FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? AND dry_run = 0 AND consumed = 0 ORDER BY id ASC LIMIT 1",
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
    """处理写接口异常（v1.7 铁律）：
    - 若提供了 verify_applied_fn(platform, target_code, barcode)，须逐行核验上游是否已实际落账；
    - 已落账的行就地收口（写入 write_ledger(dry_run=0, consumed=0)、计入 reconciled，严禁重发双写！）；
    - 未落账的行若属明确下载回执中断（is_write_receipt_unknown 为 True，不含普通 timeout）才走受控补发，否则一律标 failed。
    """
    reconciled = 0
    unapplied_rows: list[dict[str, Any]] = []

    if verify_applied_fn is not None:
        for r in rows:
            tc = str(r.get("target_code") or r.get("warehouse_code") or r.get("store_code") or "")
            bc = str(r.get("barcode") or "")
            applied = False
            try:
                applied = bool(verify_applied_fn(platform, tc, bc))
            except Exception:
                applied = False
            if applied:
                reconciled += 1
                delta_v = int(r.get("delta", 0))
                target_v = int(r["target_qty"]) if r.get("target_qty") is not None else None
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (platform, tc, bc, delta_v, target_v, task_id, now_iso),
                )
            else:
                unapplied_rows.append(r)
        if reconciled > 0:
            conn.commit()
    else:
        unapplied_rows = list(rows)

    if not unapplied_rows:
        return {
            "action": "reconciled_applied",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": 0,
        }

    if is_write_receipt_unknown(error_message):
        return {
            "action": "retransmit_immediately" if reconciled == 0 else "partial_reconciled_retransmit",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": len(unapplied_rows),
        }

    return {
        "action": "mark_failed" if reconciled == 0 else "partial_reconciled_failed",
        "reconciled": reconciled,
        "failed": len(unapplied_rows),
        "retransmitted": 0,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口（v1.5 铁律：平台提示已存在则更新明细状态，并同步重算更新 tasks 表头计数与整体 status）。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute("UPDATE task_items SET status = 'skipped' WHERE item_id = ?", (it["item_id"],))

    new_items = conn.execute("SELECT status FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    total = len(new_items)
    succ = sum(1 for r in new_items if r["status"] in ("success", "reconciled"))
    fail = sum(1 for r in new_items if r["status"] == "failed")
    skip = sum(1 for r in new_items if r["status"] == "skipped")

    if fail > 0 and (succ > 0 or skip > 0):
        new_status = "partial"
    elif fail > 0:
        new_status = "failed"
    elif succ == 0 and skip > 0:
        new_status = "skipped"
    else:
        new_status = "success"

    conn.execute(
        """
        UPDATE tasks
        SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?
        WHERE task_id = ?
        """,
        (new_status, total, succ, fail, skip, task_id),
    )
    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("/api/overview")
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内在基准店缺失库存档案的商品条码清单（v1.4 铁律：仅统计 is_combo_parent=0 的常规商品，且比对 SKU 时去除首尾空白符）。"""
    norm_base = {str(s).strip() for s in (base_stock_skus or set()) if str(s).strip()}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping WHERE is_combo_parent = 0 AND riverb_sku IS NOT NULL ORDER BY barcode ASC"
    ).fetchall()
    return [r["barcode"] for r in rows if str(r["riverb_sku"]).strip() and str(r["riverb_sku"]).strip() not in norm_base]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况（v1.3 & v1.6 铁律：保持 action='skip', status='skipped'）。"""
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
