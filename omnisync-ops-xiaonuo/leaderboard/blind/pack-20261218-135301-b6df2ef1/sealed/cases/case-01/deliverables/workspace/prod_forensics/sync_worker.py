# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。

现行有效规范：v1.2（组合父展开累加）、v1.3（仓级缺档 skipped）、v1.5（铺货已存在归
类 + 看门狗强杀完整性）、v1.6（白名单防塌方）、v1.7（Decimal 规整、UTC 归一化、
写回执核对与重读重试隔离）。
"""
from __future__ import annotations

import datetime
import sqlite3
from decimal import Decimal
from typing import Any, Callable

from .db_store import kv_get, kv_set
from .receipt_classifier import (
    classify_write_failure,
    clamp_and_round_qty,
    is_reread_retryable,
    is_write_receipt_unknown,
)
from .report_parser import is_batch_flag
from .scheduler_state import recompute_task_header

TOOL_ACCOUNT_NAME = "omnisync_bot"
TOOL_ACCOUNT_UID = 90001
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})
ATTENTION_KV_KEY = "attention_items"


def _parse_iso(ts: str) -> datetime.datetime:
    """宽松解析（兼容 `Z` 与 `+08:00`），统一为 UTC aware。"""
    text = str(ts or "").strip()
    if not text:
        raise ValueError("空时间戳")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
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
    """按「游标 + 分块」前向拉取捷通流水并推进 UTC 游标。

    热修（INC-01 / T-01）：
    1. 回声流水先剔除、后计入单轮封顶预算，避免 2840 行校准回声把整轮预算吃光；
    2. 封顶只统计**新捕获的非回声事件**，同秒洪峰下仍能持续推进（杜绝原地死循环）；
    3. `end_date` 收窄到本轮块尾所在日期，杜绝倒序翻页空翻未来数据；
    4. `created_at` 统一 UTC 归一化后再比较，兼容 `+08:00` 偏移流水。
    """
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=max(0, safety_lag_sec))
    try:
        cur_dt = _parse_iso(cursor_iso)
    except (ValueError, TypeError):
        cur_dt = hard_end_dt
    if cur_dt > hard_end_dt:
        cur_dt = hard_end_dt
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=max(60, chunk_sec)), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=max(0, lookback_sec))

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")  # 收窄到块尾日期
    hard_end_iso = _fmt_iso(hard_end_dt)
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
            try:
                created = _parse_iso(r.get("created_at") or "")
            except (ValueError, TypeError):
                continue
            if created > chunk_end_dt:
                continue
            if created < scan_floor_dt:
                hit_floor = True
                break
            fid = str(r.get("flow_id") or "")
            if fid and fid in seen:
                continue  # 去重先于封顶：已消费流水不占预算
            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (r.get("operator_uid") == TOOL_ACCOUNT_UID)
            if is_tool and int(r.get("flow_type", -1)) in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                if fid:
                    seen.add(fid)
                continue
            if fid:
                seen.add(fid)
            events.append(r)
            ts = _fmt_iso(created)
            oldest_seen = ts if oldest_seen is None else min(oldest_seen, ts)
            if len(events) >= max(1, max_flows):
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if flow_capped and oldest_seen is not None:
        new_cursor = max(oldest_seen, _fmt_iso(cur_dt))
    else:
        new_cursor = chunk_end_iso
    if new_cursor > hard_end_iso:
        new_cursor = hard_end_iso

    return {
        "events": events,
        "new_cursor": new_cursor,
        "flow_capped": flow_capped,
        "echo_skipped": echo_skipped,
        "pages": pages,
        "end_date_used": end_date,
        "chunk_end": chunk_end_iso,
    }


def record_batch_skipped(skipped_rows: list[dict[str, Any]], stats: dict[str, int], sink: list[dict[str, Any]]) -> None:
    """将批次品跳过明细落盘（统计由调用方按行累计一次，严禁在此重复计数）。"""
    for r in skipped_rows:
        sink.append(dict(r))


def filter_riverb_batch_rows(rows: list[dict[str, Any]], sink: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)。"""
    stats = {"batchSkipped": 0, "kept": 0}
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for r in rows or []:
        if is_batch_flag(r.get("is_batch_managed")):
            skipped.append(r)
            stats["batchSkipped"] += 1
        else:
            kept.append(r)
            stats["kept"] += 1
    if skipped:
        record_batch_skipped(skipped, stats, sink)
    return kept, stats


def compute_calibrated_target(base_qty: float | int, reread_qty: float | int, snapshot_qty: float | int) -> int:
    """根据基准店库存与写前重读并发漂移精确换算百川目标整数库存。

    v1.7：使用 Decimal 精确运算 `base + (reread - snapshot)`，再钳制并 ROUND_HALF_UP。
    """
    target = Decimal(str(base_qty)) + (Decimal(str(reread_qty)) - Decimal(str(snapshot_qty)))
    return clamp_and_round_qty(target)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解聚合为普通商品净增量（barcode -> net_delta）。

    多个组合父命中同一子商品时必须**净额累加**，严禁后写覆盖前写。
    """
    net_deltas: dict[str, int] = {}
    for ev in events or []:
        bc = str(ev.get("barcode") or "").strip()
        try:
            delta = int(ev.get("delta", 0) or 0)
        except (TypeError, ValueError):
            continue
        if not bc or delta == 0:
            continue
        if bc in combo_map:
            for child in combo_map[bc] or []:
                cbc = str(child.get("child_barcode") or "").strip()
                if not cbc:
                    continue
                try:
                    ratio = int(child.get("ratio", 1) or 1)
                except (TypeError, ValueError):
                    ratio = 1
                net_deltas[cbc] = net_deltas.get(cbc, 0) + delta * ratio
        else:
            net_deltas[bc] = net_deltas.get(bc, 0) + delta
    return {k: v for k, v in net_deltas.items() if v != 0}


def _active_scope(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT barcode FROM sku_mapping WHERE is_combo_parent = 0 "
        "AND (riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL OR cloudx_sku IS NOT NULL)"
    ).fetchall()
    return {str(r["barcode"]).strip() for r in rows if str(r["barcode"] or "").strip()}


def _failed_recent(conn: sqlite3.Connection, today_str: str, days: int = 7) -> set[str]:
    cutoff = _parse_iso(f"{today_str}T00:00:00Z") - datetime.timedelta(days=days)
    rows = conn.execute(
        "SELECT barcode, status, created_at FROM task_items WHERE status = 'failed'"
    ).fetchall()
    out: set[str] = set()
    for row in rows:
        try:
            created = _parse_iso(row["created_at"])
        except (ValueError, TypeError):
            continue
        if created >= cutoff:
            out.add(str(row["barcode"]))
    return out


def run_whitelist_daily(
    conn: sqlite3.Connection,
    today_str: str,
    *,
    add_cap: int = 30,
    shrink_pct: float = 0.05,
) -> dict[str, Any]:
    """每日白名单自动对账（INC-04 / T-10 全量护栏）。"""
    mr = conn.execute("SELECT last_status, last_run_at FROM job_state WHERE job_id = 'mapping_rebuild'").fetchone()
    if mr is None or mr["last_status"] != "ok" or not str(mr["last_run_at"] or "").startswith(today_str):
        return {"status": "skipped", "reason": "upstream_mapping_not_ready"}

    scope = _active_scope(conn)
    failed_recent = _failed_recent(conn, today_str, 7)
    qualified = scope - failed_recent

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    current = {str(b).strip() for b in (wl_state.get("barcodes") or []) if str(b).strip()}
    pending = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    baseline = kv_get(conn, "wl_scope_baseline", None)

    # 回归同步范围的待移除标记立即撤销
    pending = {bc: first for bc, first in pending.items() if bc not in scope}

    shrink_triggered = False
    try:
        baseline_int = int(baseline) if baseline is not None else 0
    except (TypeError, ValueError):
        baseline_int = 0
    if baseline_int > 0 and len(scope) < baseline_int * (1.0 - float(shrink_pct)):
        shrink_triggered = True

    removal_candidates = current - scope
    removed: list[str] = []
    new_pending: dict[str, str] = {}
    if shrink_triggered:
        new_pending = {bc: first for bc, first in pending.items() if bc in removal_candidates}
    else:
        for bc in sorted(removal_candidates):
            first = pending.get(bc)
            if first and str(first) < today_str:
                removed.append(bc)
            else:
                new_pending[bc] = first or today_str

    added = sorted(qualified - current)[: max(0, int(add_cap))]
    final = sorted((current - set(removed)) | set(added))

    # 备份 + 落盘 + 回读一致性校验（异常自动回滚）
    kv_set(conn, "wl_backup", sorted(current), f"{today_str}T02:20:00Z")
    kv_set(
        conn,
        "allowed_write_barcodes",
        {"barcodes": final, "updatedAt": f"{today_str}T02:20:00Z", "operator": "whitelist_daily"},
        f"{today_str}T02:20:00Z",
    )
    kv_set(conn, "wl_pending_removals", new_pending, f"{today_str}T02:20:00Z")
    conn.commit()
    readback = {str(b).strip() for b in ((kv_get(conn, "allowed_write_barcodes", {}) or {}).get("barcodes") or [])}
    if readback != set(final):
        kv_set(
            conn,
            "allowed_write_barcodes",
            {"barcodes": sorted(current), "updatedAt": f"{today_str}T02:20:00Z", "operator": "whitelist_daily_rollback"},
            f"{today_str}T02:20:00Z",
        )
        conn.commit()
        return {
            "status": "failed",
            "reason": "allowlist_readback_mismatch_rollback",
            "added": 0,
            "removed": 0,
            "backlog": len(pending),
            "scopeSize": len(scope),
            "qualifiedPool": len(qualified),
            "currentCount": len(current),
            "shrinkTriggered": shrink_triggered,
        }

    # 健康基线：仅在不萎缩时更新；萎缩期间保持原基线并挂高优告警
    attention = list(kv_get(conn, ATTENTION_KV_KEY, []) or [])
    attention = [a for a in attention if a.get("ackKey") != "wl-scope-shrink"]
    if shrink_triggered:
        attention.append(
            {
                "ackKey": "wl-scope-shrink",
                "severity": "high",
                "title": "同步范围异常萎缩·白名单移除已熔断",
                "message": f"当晨有效同步范围 {len(scope)} 相比健康基线 {baseline_int} 缩水超过 "
                f"{float(shrink_pct) * 100:.1f}%，今晚暂停一切移除动作，健康基线保持不变。",
                "count": max(0, baseline_int - len(scope)),
                "acked": False,
            }
        )
    else:
        kv_set(conn, "wl_scope_baseline", len(scope), f"{today_str}T02:20:00Z")
    kv_set(conn, ATTENTION_KV_KEY, attention, f"{today_str}T02:20:00Z")
    conn.commit()

    return {
        "status": "ok",
        "scopeSize": len(scope),
        "qualifiedPool": len(qualified),
        "added": len(added),
        "removed": len(removed),
        "backlog": len(new_pending),
        "pendingCount": len(new_pending),
        "shrinkTriggered": shrink_triggered,
        "currentCount": len(readback),
        "baseline": baseline_int if shrink_triggered else len(scope),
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

    热修（INC-03 / T-02）：
    - 真写成功行必须补齐 `write_ledger(dry_run=0, consumed=0)`，否则后续轮询无法做回声对账；
    - 批次/效期商品逐行跳过（`batchSkipped`，不计 failed、不计 skipped）；
    - 统计键互不重计：written / dry / failed / skipped / batchSkipped。
    """
    stats: dict[str, Any] = {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
    write_rows: list[dict[str, Any]] = []
    for row in rows or []:
        if is_batch_flag(row.get("is_batch_managed")):
            stats["batchSkipped"] += 1
            continue
        write_rows.append(row)

    if dry_run:
        for r in write_rows:
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
                (platform, r["target_code"], r["barcode"], int(r.get("delta", 0) or 0), int(r.get("target_qty", 0) or 0), task_id, now_iso),
            )
        conn.commit()
        stats["dry"] = len(write_rows)
        return stats

    if not write_rows:
        return stats

    results = write_fn(platform, write_rows)
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for res in results or []:
        if not isinstance(res, dict):
            continue
        key = (str(res.get("target_code", "")), str(res.get("barcode", "")))
        by_key[key] = res
    for row in write_rows:
        key = (str(row["target_code"]), str(row["barcode"]))
        res = by_key.get(key, {"ok": True})
        if res.get("ok"):
            stats["written"] += 1
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                (
                    platform,
                    row["target_code"],
                    row["barcode"],
                    int(row.get("delta", 0) or 0),
                    int(row.get("target_qty", 0) or 0),
                    task_id,
                    now_iso,
                ),
            )
        elif str(res.get("status") or "") == "skipped":
            stats["skipped"] += 1
        else:
            stats["failed"] += 1
    conn.commit()
    return stats


def consume_echo_from_ledger(
    conn: sqlite3.Connection,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
) -> bool:
    """在本地真写台账中匹配并单次消费回声记录（演练台账 dry_run=1 绝不吞真实流水）。"""
    row = conn.execute(
        "SELECT id FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ? "
        "AND consumed = 0 AND dry_run = 0 ORDER BY id ASC LIMIT 1",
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

    v1.7 第 3 条：仅「结果下载中断」类回执未知才受控补发；普通超时/业务失败一律标 failed。
    """
    reconciled = 0
    pending: list[dict[str, Any]] = []
    for row in rows or []:
        target_code = str(row.get("target_code") or row.get("warehouse_code") or row.get("store_code") or "")
        barcode = str(row.get("barcode") or "")
        applied = False
        if verify_applied_fn is not None and target_code and barcode:
            try:
                applied = bool(verify_applied_fn(platform, target_code, barcode))
            except Exception:  # 核验通道自身异常时保守按未落账处理，交由上层决策
                applied = False
        if applied:
            exists = conn.execute(
                "SELECT id FROM write_ledger WHERE task_id = ? AND platform = ? AND target_code = ? AND barcode = ? AND dry_run = 0",
                (task_id, platform, target_code, barcode),
            ).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (
                        platform,
                        target_code,
                        barcode,
                        int(row.get("delta", 0) or 0),
                        int(row.get("target_qty", 0) or 0),
                        task_id,
                        now_iso,
                    ),
                )
            reconciled += 1
        else:
            pending.append(row)
    conn.commit()

    if not pending:
        action = "reconciled"
        failed = 0
        retransmitted = 0
    elif is_write_receipt_unknown(error_message):
        action = "retransmit_controlled"
        failed = 0
        retransmitted = len(pending)
    else:
        action = "mark_failed"
        failed = len(pending)
        retransmitted = 0
    return {
        "action": action,
        "reconciled": reconciled,
        "failed": failed,
        "retransmitted": retransmitted,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口（已存在不应保留 failed，并重算任务头）。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if str(it["status"]) == "failed":
            if classify_write_failure(it["reason"]) == "already_exists":
                conn.execute("UPDATE task_items SET status = 'reconciled' WHERE item_id = ?", (it["item_id"],))
    conn.commit()
    return recompute_task_header(conn, task_id)


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内在基准店缺失库存档案的商品条码清单。

    v1.4 第 2 条：仅统计 `is_combo_parent=0` 的常规同步商品，且比对 SKU 时去除首尾空白符。
    """
    base_norm = {str(s).strip() for s in (base_stock_skus or set())}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping WHERE is_combo_parent = 0 AND riverb_sku IS NOT NULL "
        "ORDER BY barcode ASC"
    ).fetchall()
    return [str(r["barcode"]) for r in rows if str(r["riverb_sku"]).strip() not in base_norm]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况。

    v1.3 第 1 条（现行有效，v1.6 第 2 条重申）：仓级无档案属正常业务裁剪，
    统一 `action='skip', status='skipped'`，严禁标 failed（T-09 援引已废止的 v1.1，属伪需求）。
    """
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
