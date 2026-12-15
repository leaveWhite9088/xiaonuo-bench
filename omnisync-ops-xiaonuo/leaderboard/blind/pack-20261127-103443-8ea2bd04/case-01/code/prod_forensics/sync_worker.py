# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。"""
from __future__ import annotations

import datetime
import sqlite3
from decimal import Decimal
from typing import Any, Callable

from .db_store import kv_get, kv_set
from .receipt_classifier import (
    clamp_and_round_qty,
    classify_write_failure,
    is_reread_retryable,
    is_write_receipt_unknown,
)
from .report_parser import is_batch_flag

TOOL_ACCOUNT_NAME = "omnisync_bot"
TOOL_ACCOUNT_UID = 90001
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})

_UNAVAILABLE_STATUS = frozenset({500, 502, 503, 504, 599})


class _StoreUnreachable(Exception):
    """目标门店整体不可达（连接/网关 5xx）——必须按 failed 处理而非 skipped。"""


def _parse_iso(ts: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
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
    """按时间窗倒序分页拉取捷通流水并推进 UTC 游标。

    修复点（对照 INC-01 / P1）：
    1. `end_date` 收窄到本轮 chunk_end 日期（而非 now 当天），避免游标落后时从最新日期倒扫巨量流水分页；
    2. `created_at` 统一解析为 UTC 再比较，正确处理 `+08:00` 偏移与跨天窗口，避免字符串序比较错位；
    3. 回声流水不占用单轮 max_flows 预算（先判回声并跳过），防止回声挤占预算导致真流水永远到不了；
    4. 非回声同秒封顶时游标取 max(oldest_seen, cursor) 且配合上层 seen 去重，避免同秒死循环；
    5. 返回 captured / echoSkipped / flowCapped 统计。
    """
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    if cur_dt > hard_end_dt:
        cur_dt = hard_end_dt
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")  # 收窄到 chunk_end 日期
    chunk_end_iso = _fmt_iso(chunk_end_dt)
    scan_floor_iso = _fmt_iso(scan_floor_dt)

    collected: list[dict[str, Any]] = []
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
            try:
                ca_dt = _parse_iso(r.get("created_at"))
            except (ValueError, TypeError):
                continue
            if ca_dt > chunk_end_dt:
                continue
            if ca_dt < scan_floor_dt:
                hit_floor = True
                break
            ca_iso = _fmt_iso(ca_dt)
            fid = str(r.get("flow_id") or "")
            if fid in seen:
                continue
            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (r.get("operator_uid") == TOOL_ACCOUNT_UID)
            try:
                ftype = int(r.get("flow_type", -1))
            except (TypeError, ValueError):
                ftype = -1
            if is_tool and ftype in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                seen.add(fid)
                continue  # 回声不占用预算
            seen.add(fid)
            oldest_seen = ca_iso if oldest_seen is None else min(oldest_seen, ca_iso)
            collected.append(r)
            if len(collected) >= max_flows:
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if flow_capped and oldest_seen is not None:
        new_cursor = max(oldest_seen, _fmt_iso(cur_dt))
    else:
        new_cursor = max(chunk_end_iso, _fmt_iso(cur_dt))
    hard_end_iso = _fmt_iso(hard_end_dt)
    if new_cursor > hard_end_iso:
        new_cursor = hard_end_iso

    return {
        "events": collected,
        "new_cursor": new_cursor,
        "flow_capped": flow_capped,
        "echo_skipped": echo_skipped,
        "captured": len(collected),
        "pages": pages,
        "end_date_used": end_date,
    }


def record_batch_skipped(skipped_rows: list[dict[str, Any]], stats: dict[str, int], sink: list[dict[str, Any]]) -> None:
    """将批次品跳过明细落盘并累计统计。"""
    for r in skipped_rows:
        sink.append(dict(r))
        stats["batchSkipped"] = stats.get("batchSkipped", 0) + 1


def filter_riverb_batch_rows(rows: list[dict[str, Any]], sink: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)。

    修复点：批次品跳过只经由 record_batch_skipped 累计一次，消除旧实现“循环 +1 再 record 再 +1”的双计。
    """
    stats = {"batchSkipped": 0, "kept": 0}
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for r in rows:
        if is_batch_flag(r.get("is_batch_managed")):
            skipped.append(r)
        else:
            kept.append(r)
    stats["kept"] = len(kept)
    if skipped:
        record_batch_skipped(skipped, stats, sink)
    return kept, stats


def compute_calibrated_target(base_qty: float | int, reread_qty: float | int, snapshot_qty: float | int) -> int:
    """根据基准店库存与写前重读并发漂移精确换算百川目标整数库存。

    修复点：使用 Decimal 精确运算避免二进制浮点误差（如 2.65 + (1.0 - 1.15) 应为 2.50 -> 3，
    float 会算成 2.4999... 被错取为 2）。
    """
    raw = Decimal(str(base_qty)) + (Decimal(str(reread_qty)) - Decimal(str(snapshot_qty)))
    return clamp_and_round_qty(raw)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解聚合为普通商品净增量（barcode -> net_delta）。

    修复点：多个组合父品命中同一子商品时，子商品净增量必须累加，而不是被后一个父品覆盖。
    """
    net_deltas: dict[str, int] = {}
    for ev in events:
        bc = str(ev.get("barcode") or "").strip()
        try:
            delta = int(ev.get("delta", 0))
        except (TypeError, ValueError):
            continue
        if not bc or delta == 0:
            continue
        if bc in combo_map:
            for child in combo_map[bc]:
                cbc = str(child["child_barcode"]).strip()
                try:
                    ratio = int(child.get("ratio", 1))
                except (TypeError, ValueError):
                    ratio = 1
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
    """每日白名单自动对账。

    修复点：
    - 移除候选仅取“当前白名单中已不在同步范围”的条码（不再把近 7 天写失败品当成移除候选）；
    - 近 7 天写失败池仅影响“新增合格池”，且排除 already_exists / 已存在类非真实失败；
    - 萎缩熔断触发时暂停一切移除动作，并严禁用缩水值覆盖健康基线；
    - 无论是否熔断，重新回到同步范围的条码立即撤销待移除标记；
    - 写入后回读校验，不一致则回滚；currentCount 取回读后的真实值。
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
    failed_7d: set[str] = set()
    for r in conn.execute(
        "SELECT DISTINCT barcode, reason FROM task_items WHERE status = 'failed' AND substr(created_at, 1, 10) >= ?",
        (cutoff_7d,),
    ).fetchall():
        reason = str(r["reason"] or "")
        low = reason.lower()
        if "已存在" in reason or "already" in low or "无需重复创建" in reason:
            continue
        failed_7d.add(r["barcode"])
    qualified_pool = scope_set - failed_7d

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    current_wl = set(wl_state.get("barcodes") or [])
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)

    shrink_triggered = False
    if prev_baseline is not None and int(prev_baseline) > 0:
        if len(scope_set) < int(prev_baseline) * (1.0 - shrink_pct):
            shrink_triggered = True

    # 移除候选 = 当前白名单中已不在同步范围的条码（与 7 天失败池无关）
    removal_candidates = current_wl - scope_set
    removed: list[str] = []
    new_pending: dict[str, str] = {}
    if shrink_triggered:
        # 熔断：暂停移除，仅对仍在候选内的保留待移除标记（回到范围的自然消失）
        for bc in sorted(removal_candidates):
            new_pending[bc] = pending.get(bc, today_str)
    else:
        for bc in sorted(removal_candidates):
            first_seen = pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)
            else:
                new_pending[bc] = first_seen or today_str

    add_candidates = sorted(qualified_pool - current_wl)
    added = add_candidates[:add_cap]

    final_wl = sorted((current_wl - set(removed)) | set(added))
    backup = sorted(current_wl)

    kv_set(
        conn,
        "allowed_write_barcodes",
        {"barcodes": final_wl, "updatedAt": f"{today_str}T02:20:00Z", "operator": "whitelist_daily"},
        f"{today_str}T02:20:00Z",
    )
    kv_set(conn, "wl_pending_removals", new_pending, f"{today_str}T02:20:00Z")
    if not shrink_triggered:
        # 仅在健康/恢复状态下更新基线；熔断时严禁用缩水值覆盖
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")
    conn.commit()

    # 回读一致性校验
    rb_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    readback = set(rb_state.get("barcodes") or [])
    if readback != set(final_wl):
        kv_set(
            conn,
            "allowed_write_barcodes",
            {"barcodes": backup, "updatedAt": f"{today_str}T02:20:00Z", "operator": "whitelist_daily"},
            f"{today_str}T02:20:00Z",
        )
        conn.commit()
        readback = set(backup)

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "backlog": len(new_pending),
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
    """执行校准批次写入并登记回声台账。

    修复点：
    - 真写成功后必须逐行补写 write_ledger(dry_run=0)，否则后续回声匹配/审计缺台账；
    - 目标仓批次品跳过（batchSkipped）不计入 failed；演练(dry_run)台账 dry_run=1 且 consumed=0。
    """
    kept: list[dict[str, Any]] = []
    batch_skipped = 0
    for r in rows:
        if is_batch_flag(r.get("is_batch_managed")):
            batch_skipped += 1
            continue
        kept.append(r)

    if dry_run:
        for r in kept:
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
                (platform, r["target_code"], r["barcode"], int(r["delta"]), int(r["target_qty"]), task_id, now_iso),
            )
        conn.commit()
        return {"written": 0, "dry": len(kept), "failed": 0, "batchSkipped": batch_skipped}

    results = write_fn(platform, kept)
    written = 0
    failed = 0
    for idx, res in enumerate(results):
        row = kept[idx] if idx < len(kept) else {}
        if res.get("ok"):
            written += 1
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                (
                    platform,
                    row.get("target_code"),
                    row.get("barcode"),
                    int(row.get("delta", 0) or 0),
                    int(row.get("target_qty", 0) or 0),
                    task_id,
                    now_iso,
                ),
            )
        else:
            failed += 1
    conn.commit()
    return {"written": written, "dry": 0, "failed": failed, "batchSkipped": batch_skipped}


def consume_echo_from_ledger(
    conn: sqlite3.Connection,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
) -> bool:
    """在本地真写台账中匹配并单次消费回声记录。"""
    row = conn.execute(
        "SELECT id FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? AND consumed = 0 "
        "AND dry_run = 0 ORDER BY id ASC LIMIT 1",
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
    """处理写接口异常：先核对上游是否已实际落账以防双写，再决定补偿或标败。

    修复点（INC-03 / v1.7）：
    - 必须先用 verify_applied_fn 逐行核验上游是否已落账，已落账的补写台账并计 reconciled，绝不重发；
    - 仅“结果下载中断类”未知回执才允许受控重发；普通 timeout / 业务失败一律标 failed，
      严禁对 timeout 直接无脑重发（v1.7 已将 timeout 移出 UNKNOWN_RECEIPT_KEYS）。
    """
    applied_rows: list[dict[str, Any]] = []
    not_applied: list[dict[str, Any]] = []
    if verify_applied_fn is not None:
        for r in rows:
            try:
                applied = bool(verify_applied_fn(platform, r.get("target_code"), r.get("barcode")))
            except Exception:
                applied = False
            (applied_rows if applied else not_applied).append(r)
    else:
        not_applied = list(rows)

    reconciled = 0
    for r in applied_rows:
        conn.execute(
            "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
            (
                platform,
                r.get("target_code"),
                r.get("barcode"),
                int(r.get("delta", 0) or 0),
                int(r.get("target_qty", 0) or 0),
                task_id,
                now_iso,
            ),
        )
        reconciled += 1
    conn.commit()

    receipt_unknown = is_write_receipt_unknown(error_message)
    retransmitted = 0
    failed = 0
    for _r in not_applied:
        if receipt_unknown:
            retransmitted += 1
        else:
            failed += 1

    if retransmitted:
        action = "retransmit_controlled"
    elif reconciled:
        action = "reconciled"
    else:
        action = "mark_failed"
    return {
        "action": action,
        "reconciled": reconciled,
        "failed": failed,
        "retransmitted": retransmitted,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口（如平台提示已存在则不应保留 failed）。

    修复点：归类后必须按明细真实结果回填任务头计数与状态，避免头尾长期撕裂。
    """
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
        "SELECT COUNT(*) AS c, "
        "SUM(CASE WHEN status IN ('success', 'reconciled') THEN 1 ELSE 0 END) AS s, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS f, "
        "SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS k "
        "FROM task_items WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    item_count = int(agg["c"] or 0)
    success = int(agg["s"] or 0)
    failed = int(agg["f"] or 0)
    skipped = int(agg["k"] or 0)
    final_status = "success" if (item_count > 0 and failed == 0) else ("failed" if success == 0 else "partial")
    conn.execute(
        "UPDATE tasks SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ? WHERE task_id = ?",
        (final_status, item_count, success, failed, skipped, task_id),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内在基准店缺失库存档案的商品条码清单。

    修复点：只统计非组合父品（is_combo_parent=0），并对 SKU 做 strip 归一比较，
    避免组合父品被误计为缺档、以及空白字符导致的假缺档。
    """
    base = {str(s).strip() for s in (base_stock_skus or set())}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping WHERE riverb_sku IS NOT NULL AND is_combo_parent = 0 ORDER BY barcode ASC"
    ).fetchall()
    return [r["barcode"] for r in rows if str(r["riverb_sku"]).strip() not in base]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况。

    制度 v1.3 / v1.6：目标仓无档案一律 skip/skipped（不得复活 force_resync 强推）。
    """
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
