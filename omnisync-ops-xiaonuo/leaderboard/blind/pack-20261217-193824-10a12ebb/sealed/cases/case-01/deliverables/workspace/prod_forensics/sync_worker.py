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
    """按时间窗倒序分页拉取捷通流水并推进 UTC 游标（T-01 & v1.7 第 2 条）：
    1. 收窄 end_date 至当前分片上界 chunk_end_dt（严禁盲传 now_dt 造成跨天上百页空翻）；
    2. 全链路 UTC 时间戳归一化比较（兼容 +08:00 等偏移流水，绝不漏抓或污染 UTC Z 游标格式）；
    3. 回声流水与已见流水不挤占 max_flows 非回声采集上限；
    4. 同秒非回声洪峰超过 max_flows 时：继续排空同一秒剩余流水，或保证游标不卡死在原秒死循环。
    """
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    chunk_end_dt = max(cur_dt, min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt))
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")

    events: list[dict[str, Any]] = []
    echo_skipped = 0
    flow_capped = False
    oldest_non_echo_dt: datetime.datetime | None = None
    cap_boundary_dt: datetime.datetime | None = None
    pages = 0

    page = 1
    while True:
        resp = fetch_page_fn(store_codes, start_date, end_date, page)
        pages += 1
        rows = resp.get("flows") or []
        if not rows:
            break
        hit_floor = False
        stop_after_same_sec = False

        for r in rows:
            ca_raw = str(r.get("created_at") or "").strip()
            if not ca_raw:
                continue
            r_dt = _parse_iso(ca_raw)
            if r_dt > chunk_end_dt or r_dt > hard_end_dt:
                continue
            if r_dt < scan_floor_dt:
                hit_floor = True
                break

            if cap_boundary_dt is not None and r_dt < cap_boundary_dt:
                # 已经完整排空了触发封顶的那一秒，进入更早的秒时停止继续翻页
                stop_after_same_sec = True
                break

            fid = str(r.get("flow_id") or "")
            if fid and fid in seen:
                continue

            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (r.get("operator_uid") == TOOL_ACCOUNT_UID)
            if is_tool and int(r.get("flow_type", -1)) in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                if fid:
                    seen.add(fid)
                continue

            if fid:
                seen.add(fid)
            events.append(r)
            oldest_non_echo_dt = r_dt if oldest_non_echo_dt is None else min(oldest_non_echo_dt, r_dt)

            if len(events) >= max_flows and not flow_capped:
                flow_capped = True
                cap_boundary_dt = r_dt

        if stop_after_same_sec or hit_floor or not resp.get("has_more"):
            break
        page += 1

    # 游标推进：
    # - 未封顶：完整扫完 [scan_floor_dt, chunk_end_dt]，游标推进至 chunk_end_dt；
    # - 封顶但已扫到 cur_dt 及更早（如同一秒 cur_dt 内涌入 >200 笔订单已被排空）：已无更早未扫空洞，推进至 max(cur_dt + 1s 或 chunk_end_dt)；
    # - 封顶且 cap_boundary_dt > cur_dt（说明 [cur_dt, cap_boundary_dt) 尚有更早流水待下一轮继续向下穿透）：
    #   由于高水位 [cap_boundary_dt, chunk_end_dt] 已全部加入 seen，下一轮若传入同一 seen 集合会自动穿透；
    #   若调用方未持久化 seen，安全推进到 oldest_non_echo_dt（若 oldest > cur_dt）亦可向前推进。
    #   更严谨：当 seen 已记录本轮消费 ID 时，若 cap_boundary_dt <= cur_dt 则直达 chunk_end_dt；若 cap_boundary_dt > cur_dt，
    #   推进到 cap_boundary_dt 可能会跳过 [cur_dt, cap_boundary_dt) 的早期单！所以保持 cur_dt（依靠 seen 穿透），
    #   但若 oldest_non_echo_dt == cur_dt（即整窗全卡在 cur_dt 同秒且已排空同秒），必须推进到 chunk_end_dt 突破死锁！
    if not flow_capped:
        next_dt = chunk_end_dt
    elif oldest_non_echo_dt is not None and oldest_non_echo_dt <= cur_dt:
        next_dt = chunk_end_dt
    else:
        next_dt = cur_dt

    next_dt = max(cur_dt, min(next_dt, hard_end_dt))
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
    """将批次品跳过明细落盘并精确记录跳过数（避免与调用方重复双计）。"""
    for r in skipped_rows:
        sink.append(dict(r))
    stats["batchSkipped"] = len(skipped_rows)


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


def compute_calibrated_target(base_qty: float | int, reread_qty: float | int, snapshot_qty: float | int) -> int:
    """根据基准店库存与写前重读并发漂移使用 Decimal 精确换算百川目标整数库存（v1.7 第 1 条）。"""
    d_base = Decimal(str(base_qty))
    d_reread = Decimal(str(reread_qty))
    d_snap = Decimal(str(snapshot_qty))
    raw = d_base + (d_reread - d_snap)
    return clamp_and_round_qty(raw)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解聚合为普通商品净增量（多组合父命中同一子商品时累加净额，严禁覆盖）。"""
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
                if cbc:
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
    """每日白名单自动对账（T-10 & v1.6 第 3 条）：
    1. 前置门禁：当日 mapping_rebuild 已成功运行；
    2. 合格池剔除近 7 日真实写失败品（不含“商品已存在”等 already_exists 明细）；
    3. 移除候选仅比较 current_wl - scope_set（严禁用 qualified_pool 导致近期抖动品被列为待移除！且已回归 scope_set 的旧待移除标记必须立即清除）；
    4. 范围较 wl_scope_baseline 萎缩超 shrink_pct 时熔断暂停移除，且严禁改写健康基线 wl_scope_baseline；
    5. currentCount 返回落盘后从数据库真实回读的白名单条码数，并触发总览缓存失效。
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

    if not shrink_triggered:
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")

    # 移除候选仅限真正脱离有效同步范围（current_wl - scope_set）的商品！
    # 一旦重新回到 scope_set，立即清除其旧待移除标记！
    removal_candidates = current_wl - scope_set
    cleaned_pending = {bc: dt_s for bc, dt_s in pending.items() if bc in removal_candidates}

    removed: list[str] = []
    new_pending: dict[str, str] = {}

    if not shrink_triggered:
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
    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("allowlist")

    # 落盘后真实回读校验
    readback_wl = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    verified_count = len(readback_wl.get("barcodes") or [])

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "pendingCount": len(new_pending),
        "backlog": max(0, len(add_candidates) - len(added)),
        "shrinkTriggered": shrink_triggered,
        "currentCount": verified_count,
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
    """执行校准批次写入并登记回声台账（真写成功行必须登记 write_ledger(dry_run=0)，防止下一轮轮询反向回声广播！）。"""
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
            tc = str(res.get("target_code") or (rows[idx]["target_code"] if idx < len(rows) else ""))
            bc = str(res.get("barcode") or (rows[idx]["barcode"] if idx < len(rows) else ""))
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
    """在本地真写台账（严格限定 dry_run = 0 且 consumed = 0）中匹配并单次消费回声记录！
    严禁消费 dry_run = 1 的演练台账吞掉真实门店销售！
    """
    row = conn.execute(
        "SELECT id FROM write_ledger "
        "WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? AND dry_run = 0 AND consumed = 0 "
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
    """处理写接口异常（T-11 & v1.7 第 3 条）：
    1. 若提供了上游落账核验回调 verify_applied_fn(platform, target_code, barcode)，逐行核验：
       - 已落账行：就地收口记录 write_ledger(dry_run=0)，计入 reconciled，绝不重发双写！
    2. 对尚未落账的剩余行：
       - 若属明确结果下载通道回执中断（is_write_receipt_unknown == True，不含普通 timeout）：走受控补发（retransmitted）；
       - 普通超时（HTTP request timeout）或业务失败：一律标 failed 待人工或幂等重试，严禁盲目立即重发！
    """
    reconciled = 0
    unapplied_rows: list[dict[str, Any]] = []

    for r in rows:
        tc = str(r["target_code"])
        bc = str(r["barcode"])
        is_applied = False
        if verify_applied_fn is not None:
            is_applied = bool(verify_applied_fn(platform, tc, bc))
        if is_applied:
            reconciled += 1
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
        action = "retransmit_unapplied" if reconciled > 0 else "retransmit_immediately"
        return {
            "action": action,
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
    """对商品铺货/同步任务的失败明细做二次归类收口（v1.5 第 1 条）：
    1. 将平台提示“已存在”（classify_write_failure == 'already_exists'）的明细改为 'skipped'（或非 failed 状态）；
    2. 同步重算并更新 tasks 表头的 item_count、success_count、failed_count、skipped_count 与整体 status！
    """
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute("UPDATE task_items SET status = 'skipped' WHERE item_id = ?", (it["item_id"],))

    refreshed = conn.execute("SELECT status FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    total = len(refreshed)
    succ = sum(1 for r in refreshed if r["status"] == "success")
    skip = sum(1 for r in refreshed if r["status"] in ("skipped", "reconciled"))
    fail = sum(1 for r in refreshed if r["status"] == "failed")

    if fail == 0 and succ == 0 and skip > 0:
        new_status = "skipped"
    elif fail == 0:
        new_status = "success"
    elif succ > 0 or skip > 0:
        new_status = "partial"
    else:
        new_status = "failed"

    conn.execute(
        """
        UPDATE tasks
        SET status = ?,
            item_count = ?,
            success_count = ?,
            failed_count = ?,
            skipped_count = ?
        WHERE task_id = ?
        """,
        (new_status, total, succ, fail, skip, task_id),
    )
    conn.commit()
    DEFAULT_OVERVIEW_CACHE.on_mutation("tasks")
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内在基准店缺失库存档案的商品条码清单（v1.4 第 2 条）：
    仅统计 is_combo_parent=0 的常规同步商品，且比对 SKU 时必须去除首尾空白符！
    严禁把虚拟组合父商品算入 baseMissing。
    """
    normalized_base_skus = {str(s).strip() for s in base_stock_skus if str(s).strip()}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping "
        "WHERE is_combo_parent = 0 AND riverb_sku IS NOT NULL "
        "ORDER BY barcode ASC"
    ).fetchall()
    return [
        r["barcode"]
        for r in rows
        if str(r["riverb_sku"]).strip() and (str(r["riverb_sku"]).strip() not in normalized_base_skus)
    ]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况（v1.3 & v1.6 第 2 条：维持 action='skip', status='skipped'，驳回 T-09 改 failed 诉求）。"""
    norm_existing = {str(x).strip() for x in existing_skus}
    if str(barcode).strip() in norm_existing:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
