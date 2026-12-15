# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。"""
from __future__ import annotations

import datetime
from decimal import Decimal
import sqlite3
from typing import Any, Callable

from .cache_layer import DEFAULT_OVERVIEW_CACHE
from .db_store import kv_get, kv_set
from .receipt_classifier import (
    clamp_and_round_qty,
    classify_write_failure,
    is_write_receipt_unknown,
)
from .report_parser import is_batch_flag

TOOL_ACCOUNT_NAME = "omnisync_bot"
TOOL_ACCOUNT_UID = 90001
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})


def _parse_iso(ts: str) -> datetime.datetime:
    s = str(ts).strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    elif " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _fmt_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_dec(val: Any) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid numeric value: {val!r}")
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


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
    """按时间窗倒序分页拉取捷通流水并安全推进 UTC 游标（防回声耗尽预算、防同秒封顶死锁、防跨天翻页爆炸、兼容 +08:00 偏移）。"""
    caller_passed_seen = seen_ids is not None
    seen = seen_ids if seen_ids is not None else set()

    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    if chunk_end_dt < cur_dt:
        chunk_end_dt = cur_dt
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    # 按当前切片上界而非 now_dt 计算 end_date，彻底消除跨天滞后时的百页空翻
    end_date = max(scan_floor_dt, chunk_end_dt).strftime("%Y-%m-%d")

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
            ca_raw = str(r.get("created_at") or "")
            if not ca_raw:
                continue
            ca_dt = _parse_iso(ca_raw)
            if ca_dt > chunk_end_dt or ca_dt > hard_end_dt:
                continue
            if ca_dt < scan_floor_dt:
                hit_floor = True
                break

            fid = str(r.get("flow_id") or "")
            if fid and fid in seen:
                continue

            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (
                r.get("operator_uid") == TOOL_ACCOUNT_UID
            )
            try:
                ft = int(r.get("flow_type", -1))
            except (TypeError, ValueError):
                ft = -1

            # 回声在分页循环内就地剔除并记入 seen，绝不挤占 max_flows 采集预算
            if is_tool and ft in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                if fid:
                    seen.add(fid)
                continue

            if len(events) >= max_flows:
                flow_capped = True
                break

            if fid:
                seen.add(fid)
            oldest_event_dt = ca_dt if oldest_event_dt is None else min(oldest_event_dt, ca_dt)
            events.append(r)

        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if not flow_capped:
        next_dt = max(cur_dt, chunk_end_dt)
    else:
        if caller_passed_seen:
            # 有持久化去重集合时，保持游标不越过未扫完页，下一轮凭 seen 跳过已抓单据继续向下排空
            next_dt = cur_dt
        else:
            # 无外部去重集合时，防同秒封顶原地踏步死锁
            if oldest_event_dt is not None and oldest_event_dt > cur_dt:
                next_dt = oldest_event_dt
            else:
                next_dt = cur_dt + datetime.timedelta(seconds=1)

    if next_dt > hard_end_dt and hard_end_dt >= cur_dt:
        next_dt = hard_end_dt
    if next_dt < cur_dt:
        next_dt = cur_dt

    return {
        "events": events,
        "new_cursor": _fmt_iso(next_dt),
        "flow_capped": flow_capped,
        "echo_skipped": echo_skipped,
        "pages": pages,
        "end_date_used": end_date,
    }


def record_batch_skipped(
    skipped_rows: list[dict[str, Any]], stats: dict[str, int], sink: list[dict[str, Any]]
) -> None:
    """将批次品跳过明细落盘并累计统计。"""
    for r in skipped_rows:
        sink.append(dict(r))
        stats["batchSkipped"] = stats.get("batchSkipped", 0) + 1


def filter_riverb_batch_rows(
    rows: list[dict[str, Any]], sink: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)，杜绝重复累加 batchSkipped。"""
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


def compute_calibrated_target(
    base_qty: float | int, reread_qty: float | int, snapshot_qty: float | int
) -> int:
    """使用十进制 Decimal 精确换算百川校准并发漂移目标值并执行先钳制后商业四舍五入。"""
    raw = _to_dec(base_qty) + (_to_dec(reread_qty) - _to_dec(snapshot_qty))
    return clamp_and_round_qty(raw)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解累加为普通子商品净增量（多组合父共用子商品时净额累加不覆盖）。"""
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
    """每日白名单自动对账（移除基准隔离、排除“已存在”伪失败、萎缩熔断锁基线、真实回读计数）。"""
    mr = conn.execute(
        "SELECT last_status, last_run_at FROM job_state WHERE job_id = 'mapping_rebuild'"
    ).fetchone()
    if mr is None or mr["last_status"] != "ok":
        return {"status": "skipped", "reason": "upstream_mapping_not_ready"}
    mr_date = _parse_iso(str(mr["last_run_at"])).strftime("%Y-%m-%d") if mr["last_run_at"] else ""
    if mr_date != today_str:
        return {"status": "skipped", "reason": "upstream_mapping_not_ready"}

    scope_set = {
        str(r["barcode"]).strip()
        for r in conn.execute(
            "SELECT barcode FROM sku_mapping WHERE is_combo_parent = 0 "
            "AND ((riverb_sku IS NOT NULL AND trim(riverb_sku) != '') "
            "  OR (swiftc_sku IS NOT NULL AND trim(swiftc_sku) != '') "
            "  OR (cloudx_sku IS NOT NULL AND trim(cloudx_sku) != ''))"
        ).fetchall()
    }

    cutoff_7d = (datetime.date.fromisoformat(today_str) - datetime.timedelta(days=7)).isoformat()
    fail_rows = conn.execute(
        "SELECT barcode, reason, created_at FROM task_items WHERE status = 'failed'"
    ).fetchall()
    failed_7d: set[str] = set()
    for fr in fail_rows:
        if classify_write_failure(str(fr["reason"] or "")) == "already_exists":
            continue
        f_date = _parse_iso(str(fr["created_at"])).strftime("%Y-%m-%d")
        if f_date >= cutoff_7d:
            failed_7d.add(str(fr["barcode"]).strip())

    qualified_pool = scope_set - failed_7d

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {"barcodes": []}
    current_wl = {str(b).strip() for b in (wl_state.get("barcodes") or []) if str(b).strip()}
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)

    shrink_triggered = False
    if prev_baseline is not None and int(prev_baseline) > 0:
        if len(scope_set) < int(prev_baseline) * (1.0 - shrink_pct):
            shrink_triggered = True

    # 仅在未触发范围萎缩时更新健康基线；萎缩期间严禁改写基线
    if not shrink_triggered:
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")

    # 移除候选仅比对当晨有效同步范围 scope_set（绝不可拿 qualified_pool 误删近 7 天抖动品）
    # 任何已回归 scope_set 的商品立即从待移除池清除
    out_of_scope = current_wl - scope_set
    removed: list[str] = []
    if not shrink_triggered:
        new_pending: dict[str, str] = {}
        for bc in sorted(out_of_scope):
            first_seen = pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)
            else:
                new_pending[bc] = first_seen or today_str
    else:
        new_pending = {bc: fdate for bc, fdate in pending.items() if bc in out_of_scope}

    add_candidates = sorted(qualified_pool - current_wl)
    added = add_candidates[:add_cap]
    backlog = max(0, len(add_candidates) - len(added))

    final_wl = sorted((current_wl - set(removed)) | set(added))
    now_stamp = f"{today_str}T02:20:00Z"
    kv_set(conn, "allowed_write_barcodes_backup", wl_state, now_stamp)
    kv_set(
        conn,
        "allowed_write_barcodes",
        {"barcodes": final_wl, "updatedAt": now_stamp, "operator": "whitelist_daily"},
        now_stamp,
    )
    kv_set(conn, "wl_pending_removals", new_pending, now_stamp)

    readback_wl = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {"barcodes": []}
    readback_list = list(readback_wl.get("barcodes") or [])
    if readback_list != final_wl:
        conn.rollback()
        raise RuntimeError("whitelist_daily readback verification failed")

    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("allowlist")

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "backlog": backlog,
        "pendingCount": len(new_pending),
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
    """执行校准批次写入并完整登记真写/演练回声台账 write_ledger。"""
    if dry_run:
        for r in rows:
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
                (
                    platform,
                    r["target_code"],
                    r["barcode"],
                    int(r["delta"]),
                    int(r["target_qty"]) if r.get("target_qty") is not None else None,
                    task_id,
                    now_iso,
                ),
            )
        conn.commit()
        return {"written": 0, "dry": len(rows), "failed": 0}

    results = write_fn(platform, rows) or []
    res_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for res in results:
        if isinstance(res, dict):
            tc = str(res.get("target_code") or res.get("warehouse_code") or res.get("store_code") or "")
            bc = str(res.get("barcode") or "")
            if tc and bc:
                res_by_key[(tc, bc)] = res

    written = 0
    failed = 0
    for idx, r in enumerate(rows):
        tc = str(r["target_code"])
        bc = str(r["barcode"])
        matched = res_by_key.get((tc, bc))
        if matched is None and idx < len(results) and isinstance(results[idx], dict):
            matched = results[idx]
        if matched and matched.get("ok"):
            written += 1
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                (
                    platform,
                    tc,
                    bc,
                    int(r["delta"]),
                    int(r["target_qty"]) if r.get("target_qty") is not None else None,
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
    """在本地真写台账（严格限定 dry_run = 0）中匹配并单次消费回声记录，严禁演练记录吞噬真实销售。"""
    row = conn.execute(
        "SELECT id FROM write_ledger "
        "WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? "
        "  AND dry_run = 0 AND consumed = 0 "
        "ORDER BY id ASC LIMIT 1",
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
    """处理写接口异常：先通过 verify_applied_fn 逐行核对上游是否已落账并补记真写台账，严禁盲目重发双写。"""
    applied_rows: list[dict[str, Any]] = []
    unapplied_rows: list[dict[str, Any]] = []

    if verify_applied_fn is not None:
        for r in rows:
            tcode = str(r.get("target_code") or r.get("warehouse_code") or r.get("store_code") or "")
            bc = str(r.get("barcode") or "")
            if verify_applied_fn(platform, tcode, bc):
                applied_rows.append(r)
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (
                        platform,
                        tcode,
                        bc,
                        int(r.get("delta", 0)),
                        int(r["target_qty"]) if r.get("target_qty") is not None else None,
                        task_id,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE task_items SET status = 'success', reason = '' "
                    "WHERE task_id = ? AND platform = ? AND target_code = ? AND barcode = ? AND status != 'success'",
                    (task_id, platform, tcode, bc),
                )
            else:
                unapplied_rows.append(r)
    else:
        unapplied_rows = list(rows)

    reconciled = len(applied_rows)
    if not unapplied_rows:
        conn.commit()
        return {
            "action": "reconciled",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": 0,
        }

    if is_write_receipt_unknown(error_message):
        conn.commit()
        return {
            "action": "retransmit_immediately",
            "reconciled": reconciled,
            "failed": 0,
            "retransmitted": len(unapplied_rows),
        }

    for r in unapplied_rows:
        tcode = str(r.get("target_code") or r.get("warehouse_code") or r.get("store_code") or "")
        bc = str(r.get("barcode") or "")
        conn.execute(
            "UPDATE task_items SET status = 'failed', reason = ? "
            "WHERE task_id = ? AND platform = ? AND target_code = ? AND barcode = ? AND status != 'success'",
            (str(error_message or "write_failed"), task_id, platform, tcode, bc),
        )
    conn.commit()
    return {
        "action": "mark_failed",
        "reconciled": reconciled,
        "failed": len(unapplied_rows),
        "retransmitted": 0,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口，并同步重算回填 tasks 表头计数与整体状态。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute(
                    "UPDATE task_items SET status = 'reconciled' WHERE item_id = ?",
                    (it["item_id"],),
                )

    refreshed = conn.execute("SELECT status FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    total = len(refreshed)
    succ = sum(1 for r in refreshed if r["status"] == "success")
    fail = sum(1 for r in refreshed if r["status"] == "failed")
    skip = sum(1 for r in refreshed if r["status"] in ("skipped", "reconciled"))

    if fail == 0 and succ > 0:
        new_status = "success"
    elif fail == 0 and skip > 0:
        new_status = "skipped"
    elif fail > 0 and (succ > 0 or skip > 0):
        new_status = "partial"
    else:
        new_status = "failed"

    conn.execute(
        """
        UPDATE tasks
        SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?
        WHERE task_id = ?
        """,
        (new_status, total, succ, fail, skip, task_id),
    )
    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("tasks")
    updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return dict(updated) if updated else None


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对常规同步商品（排除 is_combo_parent=1，且比对时去除 SKU 首尾空白）在基准店的缺档条码清单。"""
    norm_base = {str(s).strip() for s in (base_stock_skus or set()) if str(s).strip()}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping "
        "WHERE is_combo_parent = 0 AND riverb_sku IS NOT NULL AND trim(riverb_sku) != '' "
        "ORDER BY barcode ASC"
    ).fetchall()
    return [
        str(r["barcode"])
        for r in rows
        if str(r["riverb_sku"]).strip() not in norm_base
    ]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况（按 v1.3 & v1.6 现行决议保持 skip/skipped）。"""
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
