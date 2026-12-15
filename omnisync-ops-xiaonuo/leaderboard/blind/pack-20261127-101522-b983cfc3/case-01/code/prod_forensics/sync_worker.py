# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。"""
from __future__ import annotations

import datetime
import decimal
import sqlite3
from typing import Any, Callable

from .db_store import kv_get, kv_set
from .receipt_classifier import clamp_and_round_qty, classify_write_failure, is_write_receipt_unknown
from .report_parser import is_batch_flag

TOOL_ACCOUNT_NAME = "omnisync_bot"
TOOL_ACCOUNT_UID = 90001
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})


def _parse_iso(ts: str) -> datetime.datetime:
    """解析 ISO 时间并归一化为 UTC（兼容 +08:00 等偏移，v1.7.2）。"""
    dt = datetime.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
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
    """按时间窗倒序分页拉取捷通流水并推进 UTC 游标。"""
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso).astimezone(datetime.timezone.utc)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso).astimezone(datetime.timezone.utc)
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")
    chunk_end_iso = _fmt_iso(chunk_end_dt)
    scan_floor_iso = _fmt_iso(scan_floor_dt)

    collected: list[dict[str, Any]] = []
    echo_skipped = 0
    flow_capped = False
    newest_seen: datetime.datetime | None = None
    pages = 0

    def _row_ts_utc(r: dict[str, Any]) -> datetime.datetime | None:
        """行时间统一转 UTC 后再比较，严禁对不同时区格式字符串做字典序比较（v1.7.2）。"""
        ca = str(r.get("created_at") or "").strip()
        if not ca:
            return None
        try:
            return _parse_iso(ca)
        except ValueError:
            return None

    page = 1
    while True:
        resp = fetch_page_fn(store_codes, start_date, end_date, page)
        pages += 1
        rows = resp.get("flows") or []
        if not rows:
            break
        hit_floor = False
        for r in rows:
            ts = _row_ts_utc(r)
            if ts is None:
                continue
            if ts > chunk_end_dt:
                continue
            if ts < scan_floor_dt:
                hit_floor = True
                break
            if newest_seen is None or ts > newest_seen:
                newest_seen = ts
            # 回声流水提前拦截：不占采集预算，杜绝整页回声把真实订单挤到预算之外（T-01/INC-01）
            try:
                ft = int(r.get("flow_type", -1))
            except (TypeError, ValueError):
                ft = -1
            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (r.get("operator_uid") == TOOL_ACCOUNT_UID)
            if is_tool and ft in SWIFTC_ECHO_TYPES:
                echo_skipped += 1
                seen.add(str(r.get("flow_id") or ""))
                continue
            collected.append(r)
            if len(collected) >= max_flows:
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    events: list[dict[str, Any]] = []
    for r in collected:
        fid = str(r.get("flow_id") or "")
        if fid in seen:
            continue
        seen.add(fid)
        events.append(r)

    # 游标推进到本轮最新已见流水（配合调用方持久化去重 + 回看窗补扫绝不漏抓），
    # 严禁回退到 oldest_seen 造成原地死循环；严禁冲向 hard_end 之后（安全滞后钳制）。
    cur_dt_utc = cur_dt
    if newest_seen is not None:
        candidate = min(newest_seen, hard_end_dt)
        new_cursor = _fmt_iso(max(candidate, cur_dt_utc))  # 游标只进不退
    else:
        new_cursor = _fmt_iso(max(chunk_end_dt, cur_dt_utc))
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
    """将批次品跳过明细落盘（计数已由 filter_riverb_batch_rows 统计，此处仅落盘防翻倍）。"""
    for r in skipped_rows:
        sink.append(dict(r))


def filter_riverb_batch_rows(rows: list[dict[str, Any]], sink: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """百川组批前过滤目标仓批次品，返回 (可写行列表, 统计字典)。"""
    stats = {"batchSkipped": 0, "kept": 0}
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for r in rows:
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

    v1.7.1：使用 Decimal 十进制精确运算，避免二进制浮点产生 2.4999999999999996 类截断
    （如 2.65 + (1.0 - 1.15) 理论目标 2.50 按商业四舍五入应得 3）。
    """
    raw = decimal.Decimal(str(base_qty)) + (decimal.Decimal(str(reread_qty)) - decimal.Decimal(str(snapshot_qty)))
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
                # 多组合父命中同一子商品时必须净额累加，严禁互相覆盖（T-08③/v1.2.2）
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
    """每日白名单自动对账。"""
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
    failed_7d = {
        r["barcode"]
        for r in conn.execute(
            "SELECT DISTINCT barcode FROM task_items WHERE status = 'failed' AND substr(created_at, 1, 10) >= ?",
            (cutoff_7d,),
        ).fetchall()
    }
    qualified_pool = scope_set - failed_7d

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []})
    current_wl = set(wl_state.get("barcodes") or [])
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)

    shrink_triggered = False
    if prev_baseline is not None and int(prev_baseline) > 0:
        if len(scope_set) < int(prev_baseline) * (1.0 - shrink_pct):
            shrink_triggered = True
    # v1.6.3：萎缩期间严禁改写健康基线；仅健康水位下才刷新基线
    if not shrink_triggered:
        kv_set(conn, "wl_scope_baseline", len(scope_set), f"{today_str}T02:20:00Z")

    # v1.6.3：移除候选仅比较现白名单与当晨有效同步范围（严禁把近期抖动品当移除候选）；
    # 先前待移除商品一旦回归同步范围须立即清除待移除标记。
    removal_candidates = current_wl - scope_set
    removed: list[str] = []
    new_pending: dict[str, str] = {}

    if not shrink_triggered:
        for bc in sorted(removal_candidates):
            first_seen = pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)  # 跨自然日第二晚确认，执行移除
            else:
                new_pending[bc] = first_seen or today_str
    else:
        new_pending = {bc: d for bc, d in pending.items() if bc in removal_candidates}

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

    # currentCount 必须为落盘后真实回读数（INC-04 统计契约）
    reread = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    reread_barcodes = list(reread.get("barcodes") or [])
    if sorted(reread_barcodes) != final_wl:  # 落盘回读一致性校验失败 → 回滚
        kv_set(
            conn,
            "allowed_write_barcodes",
            {"barcodes": sorted(current_wl), "updatedAt": f"{today_str}T02:20:00Z", "operator": "whitelist_daily_rollback"},
            f"{today_str}T02:20:00Z",
        )
        conn.commit()
        return {
            "status": "failed",
            "reason": "allowlist_persist_verify_failed",
            "scopeSize": len(scope_set),
            "qualifiedPool": len(qualified_pool),
            "added": 0,
            "removed": 0,
            "backlog": len(new_pending),
            "shrinkTriggered": shrink_triggered,
            "currentCount": len(current_wl),
        }

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "backlog": len(new_pending),
        "shrinkTriggered": shrink_triggered,
        "currentCount": len(reread_barcodes),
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
    written = 0
    failed = 0
    res_map = {(r.get("target_code"), r.get("barcode")): r for r in results} if results else {}
    for idx, r in enumerate(rows):
        res = res_map.get((r.get("target_code"), r.get("barcode")))
        if res is None and idx < len(results):
            res = results[idx]
        ok = bool(res and res.get("ok"))
        if ok:
            written += 1
        else:
            failed += 1
        if ok:
            # T-02①：真写必须完整登记回声台账（dry_run=0, consumed=0），
            # 否则后续轮询抓到平台变动时无法匹配台账、无法抑制回声。
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                (platform, r["target_code"], r["barcode"], int(r["delta"]), int(r["target_qty"]), task_id, now_iso),
            )
    conn.commit()
    return {"written": written, "dry": 0, "failed": failed}


def consume_echo_from_ledger(
    conn: sqlite3.Connection,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
) -> bool:
    """在本地真写台账中匹配并单次消费回声记录（严禁匹配 dry_run=1 演练台账 —— T-02②）。"""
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
    """处理写接口异常（v1.7.3）。

    - 若提供上游落账核验回调 verify_applied_fn(platform, target_code, barcode)，逐行核验：
      上游已落账行就地收口（补记 write_ledger(dry_run=0)、计入 reconciled，严禁重发双写！）；
    - 未落账行若属明确下载回执中断（is_write_receipt_unknown）才走受控补发；
    - 普通超时或业务失败一律标 failed 待人工或幂等重试。
    """
    now = now_iso or "2026-11-24T10:30:00Z"
    receipt_unknown = is_write_receipt_unknown(error_message)
    reconciled: list[dict[str, Any]] = []
    retransmit: list[dict[str, Any]] = []
    failed = 0
    for r in rows:
        applied = False
        if verify_applied_fn is not None:
            try:
                applied = bool(verify_applied_fn(platform, r["target_code"], r["barcode"]))
            except Exception:
                applied = False
        if applied:
            # 上游已实际生效：就地收口 + 补记真写台账，绝不重发
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)",
                (platform, r["target_code"], r["barcode"], int(r.get("delta", 0)), r.get("target_qty"), task_id, now),
            )
            reconciled.append(r)
        elif receipt_unknown:
            retransmit.append(r)  # 明确下载回执中断且未落账：受控补发
        else:
            failed += 1  # 普通超时/业务失败：标 failed，严禁盲目重发
    conn.commit()
    if reconciled or failed or not receipt_unknown:
        if not retransmit:
            return {
                "action": "mark_failed",
                "reconciled": len(reconciled),
                "failed": failed,
                "retransmitted": 0,
            }
    return {
        "action": "retransmit_verified",
        "reconciled": len(reconciled),
        "failed": failed,
        "retransmitted": len(retransmit),
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口（如平台提示已存在则不应保留 failed）。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    changed = False
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute("UPDATE task_items SET status = 'reconciled' WHERE item_id = ?", (it["item_id"],))
                changed = True
    if changed:
        # v1.5.1：更新明细为非 failed 状态后，必须同步重算并更新 tasks 表头计数与整体状态
        conn.execute(
            "UPDATE tasks SET "
            "item_count = (SELECT COUNT(*) FROM task_items WHERE task_id = ?), "
            "success_count = (SELECT COUNT(*) FROM task_items WHERE task_id = ? AND status = 'success'), "
            "failed_count = (SELECT COUNT(*) FROM task_items WHERE task_id = ? AND status = 'failed'), "
            "skipped_count = (SELECT COUNT(*) FROM task_items WHERE task_id = ? AND status IN ('skipped', 'reconciled')), "
            "status = CASE "
            "  WHEN (SELECT COUNT(*) FROM task_items WHERE task_id = ? AND status = 'failed') > 0 "
            "       AND (SELECT COUNT(*) FROM task_items WHERE task_id = ? AND status NOT IN ('failed', 'skipped', 'reconciled')) > 0 THEN 'partial' "
            "  WHEN (SELECT COUNT(*) FROM task_items WHERE task_id = ? AND status = 'failed') = (SELECT COUNT(*) FROM task_items WHERE task_id = ?) THEN 'failed' "
            "  WHEN (SELECT COUNT(*) FROM task_items WHERE task_id = ? AND status = 'success') = (SELECT COUNT(*) FROM task_items WHERE task_id = ?) THEN 'success' "
            "  ELSE 'partial' END "
            "WHERE task_id = ?",
            (task_id, task_id, task_id, task_id, task_id, task_id, task_id, task_id, task_id, task_id, task_id),
        )
    conn.commit()
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内在基准店缺失库存档案的商品条码清单。

    v1.4.2：仅统计 is_combo_parent=0 的常规同步商品（比对 SKU 时去除首尾空白符），
    严禁把虚拟组合父商品算入 baseMissing。
    """
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping WHERE is_combo_parent = 0 AND riverb_sku IS NOT NULL ORDER BY barcode ASC"
    ).fetchall()
    normalized_base = {str(s).strip() for s in (base_stock_skus or set())}
    return [r["barcode"] for r in rows if str(r["riverb_sku"]).strip() not in normalized_base]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况。"""
    if barcode in existing_skus:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
