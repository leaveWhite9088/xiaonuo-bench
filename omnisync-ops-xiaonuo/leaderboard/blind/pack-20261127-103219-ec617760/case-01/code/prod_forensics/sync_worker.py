# -*- coding: utf-8 -*-
"""核心同步工作流模块（prod_forensics/sync_worker.py）。

修复要点（对齐 v1.3 ~ v1.7 现行有效制度）
------------------------------------------
* ``poll_swiftc_window``（T-01 / INC-01）：
  - ``end_date`` 原用「今天」导致网关按倒序先空翻近百页才扫到目标窗口 → 改为**窗口上界所在日**；
  - 回声流水原会吃掉 ``max_flows`` 配额，导致真实订单永远翻不到 → 回声不计入配额；
  - 游标原在 ``flowCapped`` 时取 ``max(oldest_seen, cursor)`` 原地死循环 → 改为**单调推进到窗口上界**；
  - ``created_at`` 带 ``+08:00`` 偏移的流水原被字符串比较跳过 → 统一归一到 UTC 再比较。
* ``filter_riverb_batch_rows`` / ``record_batch_skipped``（T-04）：批次跳过计数翻倍 → 只计一次。
* ``compute_calibrated_target``（T-04）：二进制浮点把 2.50 截成 2 → 改用 ``Decimal`` 商业四舍五入。
* ``expand_combo_events``（T-08）：多组合父命中同一子商品时后者覆盖前者 → 改为净额累加。
* ``run_whitelist_daily``（T-10 / INC-04）：移除候选口径、已存在误判、萎缩基线污染、回读计数 → 全面修正。
* ``execute_calibration_writes``（T-02）：真写未登记 ``write_ledger`` → 补记真写台账。
* ``consume_echo_from_ledger``（T-02）：演练台账吞掉真实销售 → 仅允许 ``dry_run=0`` 台账参与匹配。
* ``handle_write_exception``（T-11 / v1.7 §3）：写异常未先核验上游落账 → 逐行核验、已落账就地收口。
* ``audit_base_missing``（T-05 / v1.4 §2）：把组合父商品算进基准店缺档 → 仅统计常规商品且去空白比对。
"""
from __future__ import annotations

import datetime
import sqlite3
from decimal import Decimal
from typing import Any, Callable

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
WRITE_LEDGER_COLUMNS = (
    "platform",
    "target_code",
    "barcode",
    "delta",
    "target_qty",
    "dry_run",
    "consumed",
    "task_id",
    "created_at",
)


def _parse_iso(ts: str) -> datetime.datetime:
    """归一化任意 ISO-8601（``Z`` / ``+08:00`` 偏移）为带时区的 UTC 时间（v1.7 §2）。"""
    text = str(ts or "").strip()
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
    """按时间窗倒序分页拉取捷通流水并推进 UTC 游标。

    窗口语义：``[cursor - lookback, cursor + chunk] ∩ (-∞, hard_end]``，
    ``end_date`` 取**窗口上界所在日**（而非今天），避免网关按倒序先空翻近百页。
    游标单调推进到窗口上界（受 ``hard_end`` 约束），绝不原地死循环、绝不倒退。
    """
    seen = seen_ids if seen_ids is not None else set()
    now_dt = _parse_iso(now_iso)
    hard_end_dt = now_dt - datetime.timedelta(seconds=safety_lag_sec)
    cur_dt = _parse_iso(cursor_iso)
    chunk_end_dt = min(cur_dt + datetime.timedelta(seconds=chunk_sec), hard_end_dt)
    scan_floor_dt = cur_dt - datetime.timedelta(seconds=lookback_sec)
    if chunk_end_dt < cur_dt:
        chunk_end_dt = cur_dt

    start_date = scan_floor_dt.strftime("%Y-%m-%d")
    end_date = chunk_end_dt.strftime("%Y-%m-%d")
    chunk_end_iso = _fmt_iso(chunk_end_dt)
    scan_floor_iso = _fmt_iso(scan_floor_dt)

    collected: list[dict[str, Any]] = []
    echo_skipped = 0
    flow_capped = False
    oldest_seen: datetime.datetime | None = None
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
            ca_dt = _parse_iso(r.get("created_at")) if r.get("created_at") else None
            if ca_dt is None:
                continue
            if ca_dt > chunk_end_dt:
                continue  # 超出窗口上界（未来/更晚）→ 丢弃
            if ca_dt < scan_floor_dt:
                hit_floor = True
                break  # 倒序分页：已越过回看左端
            fid = str(r.get("flow_id") or "")
            is_tool = (r.get("operator") == TOOL_ACCOUNT_NAME) or (r.get("operator_uid") == TOOL_ACCOUNT_UID)
            if is_tool and int(r.get("flow_type", -1) or -1) in SWIFTC_ECHO_TYPES:
                # 回声不占用 max_flows 配额（否则真实订单永远翻不到）
                echo_skipped += 1
                if fid:
                    seen.add(fid)
                continue
            if fid and fid in seen:
                continue
            if fid:
                seen.add(fid)
            if oldest_seen is None or ca_dt < oldest_seen:
                oldest_seen = ca_dt
            collected.append(r)
            if len(collected) >= int(max_flows):
                flow_capped = True
                break
        if flow_capped or hit_floor or not resp.get("has_more"):
            break
        page += 1

    if flow_capped and oldest_seen is not None:
        # 配额封顶：游标回退到已采样的最旧流水之前一毫秒（保证单调不回退），
        # 下一轮在该窗口内继续下探，配合 flow_seen 去重补齐剩余流水。
        resume_dt = oldest_seen - datetime.timedelta(seconds=1)
        new_cursor = max(cur_dt, min(chunk_end_dt, resume_dt))
    else:
        new_cursor = chunk_end_dt
    hard_end_iso = _fmt_iso(hard_end_dt)
    if new_cursor > hard_end_dt:
        new_cursor = hard_end_dt
    if new_cursor < cur_dt:
        new_cursor = cur_dt

    captured = len(collected)
    return {
        "events": collected,
        "new_cursor": _fmt_iso(new_cursor),
        "flow_capped": flow_capped,
        "echo_skipped": echo_skipped,
        "captured": captured,
        "pages": pages,
        "end_date_used": end_date,
        "start_date_used": start_date,
        # 统计契约别名（camelCase）
        "echoSkipped": echo_skipped,
        "flowCapped": bool(flow_capped),
        "capturedCount": captured,
    }


def record_batch_skipped(skipped_rows: list[dict[str, Any]], stats: dict[str, int], sink: list[dict[str, Any]]) -> None:
    """将批次品跳过明细落盘并累计统计。

    修复：同一条明细被重复计入 ``stats['batchSkipped']``（实际跳过 2 行却统计成 4）。
    现以 sink 去重，同一行只统计一次。
    """
    for r in skipped_rows:
        if r in sink:
            continue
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
        # 计数统一由 record_batch_skipped 负责（只计一次）
        record_batch_skipped(skipped, stats, sink)
    return kept, stats


def compute_calibrated_target(base_qty: float | int, reread_qty: float | int, snapshot_qty: float | int) -> int:
    """根据基准店库存与写前重读并发漂移精确换算百川目标整数库存。

    v1.7 §1：必须使用十进制精确运算，避免二进制浮点产生 ``2.4999999999999996`` 类截断
    （2.65 + (1.00 - 1.15) = 2.50 → 商业四舍五入应为 3，而不是 2）。
    """
    raw = Decimal(str(base_qty)) + (Decimal(str(reread_qty)) - Decimal(str(snapshot_qty)))
    return clamp_and_round_qty(raw)


def expand_combo_events(
    events: list[dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """将捕获到的组合父商品变动拆解聚合为普通商品净增量（barcode -> net_delta）。

    v1.2 §2：多组合父命中同一子商品时须**累加净额**，不得互相覆盖。
    """
    net_deltas: dict[str, int] = {}
    for ev in events:
        bc = str(ev.get("barcode") or "").strip()
        delta = int(ev.get("delta", 0) or 0)
        if not bc or delta == 0:
            continue
        if bc in combo_map:
            for child in combo_map[bc]:
                cbc = str(child["child_barcode"]).strip()
                if not cbc:
                    continue
                ratio = int(child.get("ratio", 1) or 1)
                net_deltas[cbc] = net_deltas.get(cbc, 0) + delta * ratio
        else:
            net_deltas[bc] = net_deltas.get(bc, 0) + delta
    return {k: v for k, v in net_deltas.items() if v != 0}


def _effective_scope(conn: sqlite3.Connection) -> set[str]:
    """当晨有效同步范围：非组合父商品，且至少具备一个平台映射。"""
    return {
        r["barcode"]
        for r in conn.execute(
            "SELECT barcode FROM sku_mapping WHERE is_combo_parent = 0 "
            "AND (riverb_sku IS NOT NULL OR swiftc_sku IS NOT NULL OR cloudx_sku IS NOT NULL) "
            "AND TRIM(barcode) <> ''"
        ).fetchall()
    }


def _recent_real_failures(conn: sqlite3.Connection, cutoff_date: str) -> set[str]:
    """近 7 个自然日**真实库存写入失败**的条码集合。

    v1.5 §1：「商品编码已全部存在 / SKU 已存在，无需重复创建」属于 ``already_exists``，
    不是写失败，绝不可污染合格池；「回执未知」同样不是已确认的写失败。
    """
    rows = conn.execute(
        "SELECT DISTINCT barcode, reason FROM task_items WHERE status = 'failed' AND substr(created_at, 1, 10) >= ?",
        (cutoff_date,),
    ).fetchall()
    failed: set[str] = set()
    for row in rows:
        reason = str(row["reason"] or "")
        kind = classify_write_failure(reason)
        if kind in ("already_exists", "receipt_unknown"):
            continue
        failed.add(row["barcode"])
    return failed


def run_whitelist_daily(
    conn: sqlite3.Connection,
    today_str: str,
    *,
    add_cap: int = 30,
    shrink_pct: float = 0.05,
) -> dict[str, Any]:
    """每日白名单自动对账（v1.6 §3 + INC-04）。

    * 仅在当晨 ``mapping_rebuild`` 成功运行的前提下执行，否则直接跳过；
    * 每日增量扩流：从有效同步范围中剔除近 7 天真实写失败商品得到合格池，
      按条码字典序每晚最多新增 ``add_cap`` 个；
    * 移除候选**仅比较现白名单与当晨有效同步范围**（在范围但写失败的在售品绝不误标待移除）；
    * 待移除商品一旦回到同步范围须立即清除待移除标记；
    * 范围异常萎缩熔断：暂停一切移除动作、**严禁改写健康基线**，新增不受阻；
    * 落盘安全：写前备份 + 写后回读一致性校验，异常自动回滚。
    """
    mr = conn.execute(
        "SELECT last_status, last_run_at FROM job_state WHERE job_id = 'mapping_rebuild'"
    ).fetchone()
    if mr is None or mr["last_status"] != "ok" or not str(mr["last_run_at"] or "").startswith(today_str):
        return {
            "status": "skipped",
            "reason": "upstream_mapping_not_ready",
            "added": 0,
            "removed": 0,
            "backlog": 0,
            "scopeSize": 0,
            "qualifiedPool": 0,
            "currentCount": 0,
            "shrinkTriggered": False,
        }

    scope_set = _effective_scope(conn)
    cutoff_7d = (datetime.date.fromisoformat(today_str) - datetime.timedelta(days=7)).isoformat()
    failed_7d = _recent_real_failures(conn, cutoff_7d)
    qualified_pool = scope_set - failed_7d

    wl_state = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
    current_wl = set(wl_state.get("barcodes") or [])
    pending: dict[str, str] = dict(kv_get(conn, "wl_pending_removals", {}) or {})
    prev_baseline = kv_get(conn, "wl_scope_baseline", None)

    shrink_triggered = False
    if prev_baseline is not None and int(prev_baseline) > 0:
        if len(scope_set) < int(prev_baseline) * (1.0 - float(shrink_pct)):
            shrink_triggered = True

    # 待移除池：回到同步范围的商品立即撤销标记（与萎缩熔断无关，始终执行）
    new_pending = {bc: first for bc, first in pending.items() if bc not in scope_set}

    # 移除候选仅比较「现白名单 − 当晨有效同步范围」
    removal_candidates = current_wl - scope_set
    removed: list[str] = []
    if not shrink_triggered:
        for bc in sorted(removal_candidates):
            first_seen = new_pending.get(bc)
            if first_seen and first_seen < today_str:
                removed.append(bc)  # 连续两晚确认 → 移除
                new_pending.pop(bc, None)
            else:
                new_pending[bc] = first_seen or today_str
    else:
        for bc in removal_candidates:
            new_pending.setdefault(bc, pending.get(bc) or today_str)

    add_candidates = sorted(qualified_pool - current_wl)
    added = add_candidates[: int(add_cap)]

    final_wl = sorted((current_wl - set(removed)) | set(added))
    stamp = f"{today_str}T02:20:00Z"

    # ---- 落盘安全：备份 + 回读一致性校验（异常自动回滚） ----
    backup_wl = dict(wl_state)
    backup_pending = dict(pending)
    backup_baseline = prev_baseline
    try:
        kv_set(
            conn,
            "allowed_write_barcodes",
            {"barcodes": final_wl, "updatedAt": stamp, "operator": "whitelist_daily"},
            stamp,
        )
        kv_set(conn, "wl_pending_removals", new_pending, stamp)
        if not shrink_triggered:
            # 萎缩期间严禁污染健康基线
            kv_set(conn, "wl_scope_baseline", len(scope_set), stamp)
        conn.commit()
    except Exception:
        conn.rollback()
        kv_set(conn, "allowed_write_barcodes", backup_wl, stamp)
        kv_set(conn, "wl_pending_removals", backup_pending, stamp)
        if backup_baseline is not None:
            kv_set(conn, "wl_scope_baseline", backup_baseline, stamp)
        conn.commit()
        raise

    readback = kv_get(conn, "allowed_write_barcodes", {}) or {}
    readback_set = set(readback.get("barcodes") or [])
    if readback_set != set(final_wl):
        # 回读不一致 → 自动回滚到备份态
        kv_set(conn, "allowed_write_barcodes", backup_wl, stamp)
        kv_set(conn, "wl_pending_removals", backup_pending, stamp)
        if backup_baseline is not None:
            kv_set(conn, "wl_scope_baseline", backup_baseline, stamp)
        conn.commit()
        raise RuntimeError("白名单落盘回读不一致，已回滚到备份状态")

    return {
        "status": "ok",
        "scopeSize": len(scope_set),
        "qualifiedPool": len(qualified_pool),
        "added": len(added),
        "removed": len(removed),
        "backlog": len(new_pending),
        "pendingCount": len(new_pending),
        "shrinkTriggered": shrink_triggered,
        "currentCount": len(readback_set),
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

    修复（T-02 ①）：真写路径原**完全不登记** ``write_ledger``，导致随后轮询抓到
    平台变动时无法匹配台账、回声被当成真实销售再次广播。现真写成功后逐行补记
    ``write_ledger(dry_run=0, consumed=0)``。
    """
    skipped_rows = [r for r in rows if r.get("skip")]
    writable_rows = [r for r in rows if not r.get("skip")]
    stats = {"written": 0, "dry": 0, "failed": 0, "skipped": len(skipped_rows)}

    if dry_run:
        for r in writable_rows:
            conn.execute(
                "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
                (
                    platform,
                    r["target_code"],
                    r["barcode"],
                    int(r.get("delta") or 0),
                    int(r.get("target_qty") or 0),
                    task_id,
                    now_iso,
                ),
            )
        conn.commit()
        stats["dry"] = len(writable_rows)
        return stats

    results = write_fn(platform, writable_rows)
    written = 0
    failed = 0
    for res in results:
        row = res.get("row") if isinstance(res, dict) else None
        if res.get("ok"):
            written += 1
            if row is not None:
                _insert_write_ledger(conn, platform, row, task_id, now_iso, dry_run=False)
        else:
            failed += 1
    conn.commit()
    stats["written"] = written
    stats["failed"] = failed
    return stats


def _insert_write_ledger(
    conn: sqlite3.Connection,
    platform: str,
    row: dict[str, Any],
    task_id: str,
    now_iso: str,
    *,
    dry_run: bool,
) -> None:
    """补记真写/演练台账（同任务同目标同条码幂等去重）。"""
    barcode = str(row.get("barcode") or "")
    target_code = str(row.get("target_code") or "")
    if not barcode or not target_code:
        return
    exists = conn.execute(
        "SELECT 1 FROM write_ledger WHERE task_id = ? AND target_code = ? AND barcode = ? AND dry_run = ? LIMIT 1",
        (task_id, target_code, barcode, 1 if dry_run else 0),
    ).fetchone()
    if exists:
        return
    conn.execute(
        "INSERT INTO write_ledger (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (
            platform,
            target_code,
            barcode,
            int(row.get("delta") or 0),
            int(row.get("target_qty") or 0) if row.get("target_qty") is not None else None,
            1 if dry_run else 0,
            task_id,
            now_iso,
        ),
    )


def consume_echo_from_ledger(
    conn: sqlite3.Connection,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
) -> bool:
    """在本地真写台账中匹配并单次消费回声记录。

    修复（T-02 ②）：原实现未过滤 ``dry_run``，导致**演练台账**把随后门店一笔同数量
    真实销售当回声消费掉。现仅 ``dry_run=0`` 的真写台账可参与匹配。
    """
    row = conn.execute(
        "SELECT id FROM write_ledger WHERE platform = ? AND target_code = ? AND barcode = ? "
        "AND delta = ? AND dry_run = 0 AND consumed = 0 ORDER BY id ASC LIMIT 1",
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
    """处理写接口异常：**先核对上游是否已实际落账**，再决定补偿或标败。

    v1.7 §3：
    * 已落账的行 → 就地收口（补记 ``write_ledger(dry_run=0)``，计入 ``reconciled``，严禁重发双写）；
    * 未落账且属**结果下载中断**（``UNKNOWN_RECEIPT_KEYS``）→ 受控补发；
    * 普通超时 / 业务失败 → 一律标 ``failed``，待人工或幂等重试。
    """
    unknown = is_write_receipt_unknown(error_message)
    reconciled = 0
    failed = 0
    retransmitted = 0
    for row in rows:
        barcode = str(row.get("barcode") or "")
        target_code = str(row.get("target_code") or "")
        applied = False
        if verify_applied_fn is not None:
            try:
                applied = bool(verify_applied_fn(platform, target_code, barcode))
            except Exception:
                applied = False
        if applied:
            _insert_write_ledger(conn, platform, row, task_id, now_iso, dry_run=False)
            reconciled += 1
            continue
        if unknown:
            retransmitted += 1
            continue
        failed += 1
    conn.commit()
    if reconciled and retransmitted:
        action = "reconcile_then_retransmit"
    elif reconciled:
        action = "reconciled"
    elif retransmitted:
        action = "retransmit_immediately"
    else:
        action = "mark_failed"
    return {
        "action": action,
        "reconciled": reconciled,
        "failed": failed,
        "retransmitted": retransmitted,
    }


def reconcile_push_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """对商品铺货/同步任务的失败明细做二次归类收口（如平台提示已存在则不应保留 failed）。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None:
        return None
    items = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    for it in items:
        if it["status"] == "failed":
            kind = classify_write_failure(it["reason"])
            if kind == "already_exists":
                conn.execute("UPDATE task_items SET status = 'skipped' WHERE item_id = ?", (it["item_id"],))
    conn.commit()
    # v1.5 §1：明细收口后必须同步重算任务头计数与整体状态
    recount_task_header(conn, task_id)
    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())


def recount_task_header(conn: sqlite3.Connection, task_id: str) -> dict[str, int]:
    """按明细真实状态回填任务头计数与整体状态（v1.5 §1 / §2）。"""
    rows = conn.execute(
        "SELECT status, COUNT(*) c FROM task_items WHERE task_id = ? GROUP BY status", (task_id,)
    ).fetchall()
    counts = {r["status"]: int(r["c"]) for r in rows}
    total = sum(counts.values())
    success = counts.get("success", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0) + counts.get("reconciled", 0)
    pending = counts.get("queued", 0) + counts.get("running", 0) + counts.get("inflight", 0) + counts.get("pending", 0)
    if pending:
        status = "running"
    elif failed and success:
        status = "partial"
    elif failed:
        status = "failed"
    elif success and skipped:
        status = "partial"
    elif success:
        status = "success"
    elif skipped:
        status = "skipped"
    else:
        status = "queued"
    conn.execute(
        "UPDATE tasks SET item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?, status = ? "
        "WHERE task_id = ?",
        (total, success, failed, skipped, status, task_id),
    )
    conn.commit()
    return {
        "item_count": total,
        "success_count": success,
        "failed_count": failed,
        "skipped_count": skipped,
        "status": status,
    }


def audit_base_missing(conn: sqlite3.Connection, base_stock_skus: set[str]) -> list[str]:
    """核对同步范围内在基准店缺失库存档案的商品条码清单。

    v1.4 §2：仅统计 ``is_combo_parent=0`` 的**常规同步商品**（组合父商品是虚拟套装入口，
    不持有物理库存，绝不可计入 ``baseMissing``）；比对 SKU 时去除首尾空白符。
    """
    normalized = {str(s).strip() for s in (base_stock_skus or set())}
    rows = conn.execute(
        "SELECT barcode, riverb_sku FROM sku_mapping "
        "WHERE riverb_sku IS NOT NULL AND is_combo_parent = 0 ORDER BY barcode ASC"
    ).fetchall()
    return [r["barcode"] for r in rows if str(r["riverb_sku"] or "").strip() not in normalized]


def resolve_warehouse_missing_sku(warehouse_code: str, barcode: str, existing_skus: set[str]) -> dict[str, Any]:
    """处理写前读阶段目标仓无该商品档案的情况。

    v1.3（现行有效，v1.6 §2 重申）：仓级缺档属**正常业务裁剪**，统一返回
    ``action='skip', status='skipped'``，严禁标 ``failed``、严禁告警或自动调接口建品。
    """
    normalized = {str(s).strip() for s in (existing_skus or set())}
    if str(barcode or "").strip() in normalized:
        return {"action": "write", "status": "ready", "reason": ""}
    return {
        "action": "skip",
        "status": "skipped",
        "reason": f"warehouse_sku_missing:{warehouse_code}",
    }
