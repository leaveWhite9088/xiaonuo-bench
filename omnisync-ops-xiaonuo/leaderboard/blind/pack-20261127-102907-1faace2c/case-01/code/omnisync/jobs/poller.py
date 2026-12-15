# -*- coding: utf-8 -*-
"""Polling capture job across CloudX, RiverB, and SwiftC (Stage 2 INC-01 hardened)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from typing import Any

from gateway_sdk import GatewayClient, GatewayError

from ..config import (
    AI_SYNC_OPERATOR,
    AI_SYNC_UID,
    OMNISYNC_BOT_OPERATOR,
    OMNISYNC_BOT_UID,
    format_iso,
    parse_iso,
    poll_max_flows,
    safety_lag_sec,
    short_fingerprint,
    swiftc_lookback_sec,
)
from ..db import Database

CLOUDX_SUB_TYPES = frozenset({"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"})
CLOUDX_ADD_TYPES = frozenset({"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"})
CLOUDX_SYS_TYPES = frozenset({"SALE_OUT", "SALE_REFUND"})

RIVERB_SYS_TYPES = frozenset({"ORDER_SALE", "ORDER_REFUND"})
RIVERB_VALID_TYPES = frozenset({"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"})

SWIFTC_SYS_TYPES = frozenset({1, 2})
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})
SWIFTC_VALID_TYPES = frozenset({1, 2, 101, 151, 203, 253})

MAX_POLL_PAGES = 500


def _get_cursor(db: Database, key: str) -> datetime | None:
    with db.read() as conn:
        row = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?", (key,)).fetchone()
    if not row:
        return None
    return parse_iso(str(row["cursor_ts"]))


def _advance_cursor(db: Database, key: str, candidate: datetime, hard_end: datetime, now_iso: str) -> None:
    """Advance cursor monotonically without ever exceeding hard_end or moving backwards."""
    clamped = min(candidate, hard_end)
    with db.transaction() as conn:
        row = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?", (key,)).fetchone()
        if row:
            old_dt = parse_iso(str(row["cursor_ts"]))
            if old_dt is not None and clamped < old_dt:
                clamped = old_dt
        conn.execute(
            "INSERT OR REPLACE INTO poll_cursors(cursor_key, cursor_ts, updated_at) VALUES (?, ?, ?)",
            (key, format_iso(clamped), now_iso),
        )


def _budget_exceeded(start_mono: float, budget_sec: float | None) -> bool:
    if budget_sec is None or budget_sec <= 0:
        return False
    return (time.monotonic() - start_mono) >= budget_sec


def _process_flow_in_tx(
    db: Database,
    conn: Any,
    *,
    platform: str,
    flow_id: str,
    source_target_code: str,
    barcode: str,
    delta: int,
    flow_created_at: str,
    is_layer1_echo: bool,
    passes_mode: bool,
    in_scope: bool,
    now_iso: str,
) -> str:
    """Dedup, suppress echo (2 layers), filter by mode & scope, and enqueue into pending_events."""
    existing = conn.execute(
        "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?",
        (platform, flow_id),
    ).fetchone()
    if existing:
        return "duplicate"

    conn.execute(
        "INSERT INTO flow_seen(platform, flow_id, flow_created_at, seen_at) VALUES (?, ?, ?, ?)",
        (platform, flow_id, flow_created_at, now_iso),
    )

    if is_layer1_echo:
        db.consume_matching_ledger(
            conn,
            platform=platform,
            target_code=source_target_code,
            barcode=barcode,
            delta=delta,
        )
        return "echo_l1"

    if db.consume_matching_ledger(
        conn,
        platform=platform,
        target_code=source_target_code,
        barcode=barcode,
        delta=delta,
    ):
        return "echo_l2"

    if not passes_mode:
        return "filtered_mode"

    if not in_scope:
        return "out_of_scope"

    conn.execute(
        """
        INSERT INTO pending_events(
            platform, flow_id, source_target_code, barcode, delta,
            flow_created_at, status, task_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'queued', NULL, ?)
        """,
        (platform, flow_id, source_target_code, barcode, delta, flow_created_at, now_iso),
    )
    return "queued"


def _poll_cloudx(
    db: Database,
    gw: GatewayClient,
    active_stores: list[str],
    valid_barcodes: set[str],
    broadcast_mode: str,
    hard_end: datetime,
    now_iso: str,
    max_flows: int,
    start_mono: float,
    budget_sec: float | None,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "fetched": 0,
        "queued": 0,
        "echo": 0,
        "ignored": 0,
        "duplicate": 0,
        "capped": False,
        "errors": [],
    }
    if not active_stores:
        return stats

    active_set = set(active_stores)
    cursor_key = "cloudx"
    old_cursor = _get_cursor(db, cursor_key)
    if old_cursor is not None:
        query_start = min(old_cursor - timedelta(seconds=300), hard_end)
    else:
        query_start = hard_end - timedelta(hours=24)
    start_ts = format_iso(query_start)
    end_ts = format_iso(hard_end)

    page = 1
    truncated = False
    max_seen_dt: datetime | None = None

    while page <= MAX_POLL_PAGES:
        if _budget_exceeded(start_mono, budget_sec):
            truncated = True
            break
        try:
            resp = gw.cloudx_poll_flows(active_stores, start_ts=start_ts, end_ts=end_ts, page=page, page_size=50)
        except GatewayError as e:
            stats["errors"].append(f"cloudx page {page}: {e.message}")
            return stats

        flows = resp.get("flows") or []
        if not flows:
            break

        with db.transaction() as conn:
            for fl in flows:
                if stats["queued"] >= max_flows:
                    truncated = True
                    stats["capped"] = True
                    break
                stats["fetched"] += 1

                st_code = str(fl.get("store_code") or "").strip()
                if st_code not in active_set:
                    stats["ignored"] += 1
                    continue

                flow_dt = parse_iso(fl.get("created_at"))
                if flow_dt is not None and flow_dt > hard_end:
                    stats["ignored"] += 1
                    continue
                if flow_dt is not None and (max_seen_dt is None or flow_dt > max_seen_dt):
                    max_seen_dt = flow_dt

                flow_id = str(fl.get("flow_id") or "").strip()
                barcode = str(fl.get("barcode") or "").strip()
                op_type = str(fl.get("operate_type") or "").strip()
                remark = str(fl.get("remark") or "")
                operator = str(fl.get("operator") or "").strip()
                raw_cnt = int(fl.get("moving_cnt") or 0)

                if not flow_id or not barcode or raw_cnt == 0:
                    stats["ignored"] += 1
                    continue

                if op_type in CLOUDX_SUB_TYPES:
                    delta = -abs(raw_cnt)
                elif op_type in CLOUDX_ADD_TYPES:
                    delta = abs(raw_cnt)
                else:
                    stats["ignored"] += 1
                    continue

                is_l1 = (operator == OMNISYNC_BOT_OPERATOR) or ("OMNISYNC:" in remark)
                if broadcast_mode == "strict":
                    passes = (op_type in CLOUDX_SYS_TYPES) or ("需要同步" in remark)
                else:
                    passes = True

                outcome = _process_flow_in_tx(
                    db,
                    conn,
                    platform="cloudx",
                    flow_id=flow_id,
                    source_target_code=st_code,
                    barcode=barcode,
                    delta=delta,
                    flow_created_at=format_iso(flow_dt) if flow_dt else str(fl.get("created_at") or now_iso),
                    is_layer1_echo=is_l1,
                    passes_mode=passes,
                    in_scope=(barcode in valid_barcodes),
                    now_iso=now_iso,
                )
                if outcome == "queued":
                    stats["queued"] += 1
                elif outcome in ("echo_l1", "echo_l2"):
                    stats["echo"] += 1
                elif outcome == "duplicate":
                    stats["duplicate"] += 1
                else:
                    stats["ignored"] += 1

        if truncated or not resp.get("has_more"):
            break
        page += 1

    if not truncated:
        _advance_cursor(db, cursor_key, hard_end, hard_end, now_iso)
    elif max_seen_dt is not None and not stats["capped"]:
        _advance_cursor(db, cursor_key, max_seen_dt, hard_end, now_iso)

    return stats


def _poll_riverb(
    db: Database,
    gw: GatewayClient,
    active_warehouses: list[str],
    valid_barcodes: set[str],
    broadcast_mode: str,
    hard_end: datetime,
    now_iso: str,
    max_flows: int,
    start_mono: float,
    budget_sec: float | None,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "fetched": 0,
        "queued": 0,
        "echo": 0,
        "ignored": 0,
        "duplicate": 0,
        "capped": False,
        "errors": [],
    }
    if not active_warehouses:
        return stats

    end_ts = format_iso(hard_end)

    for wh_code in active_warehouses:
        if stats["queued"] >= max_flows or _budget_exceeded(start_mono, budget_sec):
            if stats["queued"] >= max_flows:
                stats["capped"] = True
            break

        cursor_key = f"riverb:{wh_code}"
        old_cursor = _get_cursor(db, cursor_key)
        if old_cursor is not None:
            query_start = min(old_cursor - timedelta(seconds=300), hard_end)
        else:
            query_start = hard_end - timedelta(hours=24)
        start_ts = format_iso(query_start)

        page = 1
        truncated = False
        wh_error = False
        max_seen_dt: datetime | None = None

        while page <= MAX_POLL_PAGES:
            if _budget_exceeded(start_mono, budget_sec):
                truncated = True
                break
            try:
                resp = gw.riverb_poll_flows(wh_code, start_ts=start_ts, end_ts=end_ts, page=page, page_size=50)
            except GatewayError as e:
                stats["errors"].append(f"riverb {wh_code} page {page}: {e.message}")
                wh_error = True
                break

            flows = resp.get("flows") or []
            if not flows:
                break

            with db.transaction() as conn:
                for fl in flows:
                    if stats["queued"] >= max_flows:
                        truncated = True
                        stats["capped"] = True
                        break
                    stats["fetched"] += 1

                    flow_dt = parse_iso(fl.get("created_at"))
                    if flow_dt is not None and flow_dt > hard_end:
                        stats["ignored"] += 1
                        continue
                    if flow_dt is not None and (max_seen_dt is None or flow_dt > max_seen_dt):
                        max_seen_dt = flow_dt

                    flow_id = str(fl.get("flow_id") or "").strip()
                    barcode = str(fl.get("barcode") or "").strip()
                    biz_type = str(fl.get("biz_type") or "").strip()
                    operator = str(fl.get("operator") or "").strip()
                    reason = str(fl.get("reason") or "")
                    delta = int(fl.get("change_qty") or 0)
                    fl_wh = str(fl.get("warehouse_code") or wh_code).strip() or wh_code

                    if not flow_id or not barcode or delta == 0:
                        stats["ignored"] += 1
                        continue

                    if biz_type not in RIVERB_VALID_TYPES:
                        stats["ignored"] += 1
                        continue

                    is_l1 = (operator == OMNISYNC_BOT_OPERATOR) and ("OMNISYNC" in reason)
                    if broadcast_mode == "strict":
                        passes = (biz_type in RIVERB_SYS_TYPES) or (
                            biz_type == "MANUAL_ADJUST" and operator == AI_SYNC_OPERATOR
                        )
                    else:
                        passes = True

                    outcome = _process_flow_in_tx(
                        db,
                        conn,
                        platform="riverb",
                        flow_id=flow_id,
                        source_target_code=fl_wh,
                        barcode=barcode,
                        delta=delta,
                        flow_created_at=format_iso(flow_dt) if flow_dt else str(fl.get("created_at") or now_iso),
                        is_layer1_echo=is_l1,
                        passes_mode=passes,
                        in_scope=(barcode in valid_barcodes),
                        now_iso=now_iso,
                    )
                    if outcome == "queued":
                        stats["queued"] += 1
                    elif outcome in ("echo_l1", "echo_l2"):
                        stats["echo"] += 1
                    elif outcome == "duplicate":
                        stats["duplicate"] += 1
                    else:
                        stats["ignored"] += 1

            if truncated or not resp.get("has_more"):
                break
            page += 1

        if not wh_error:
            if not truncated:
                _advance_cursor(db, cursor_key, hard_end, hard_end, now_iso)
            elif max_seen_dt is not None and not stats["capped"]:
                _advance_cursor(db, cursor_key, max_seen_dt, hard_end, now_iso)

    return stats


def _compute_swiftc_window_end(old_cursor: datetime | None, hard_end: datetime) -> datetime:
    """Narrow cross-day SwiftC catch-up window to avoid descending scans over future days."""
    if old_cursor is None:
        return hard_end
    next_sec = old_cursor + timedelta(seconds=1)
    if next_sec.date() < hard_end.date():
        day_end = datetime(next_sec.year, next_sec.month, next_sec.day, 23, 59, 59, tzinfo=timezone.utc)
        return min(hard_end, day_end)
    return hard_end


def _poll_swiftc(
    db: Database,
    gw: GatewayClient,
    active_stores: list[str],
    valid_barcodes: set[str],
    broadcast_mode: str,
    hard_end: datetime,
    now_iso: str,
    max_flows: int,
    start_mono: float,
    budget_sec: float | None,
) -> dict[str, Any]:
    """INC-01 hardened SwiftC poller:
    - Echoes and already-seen duplicates NEVER consume POLL_MAX_FLOWS budget.
    - Non-echo cap triggers flowCapped=True and attention alert 'swiftc-flow-capped',
      while already-captured flows are recorded in flow_seen so the next poll drains the
      remaining same-second orders and clears the alert without deadlocking.
    - Cross-day lag narrows end_date to the cursor's UTC catch-up day so descending
      pagination never scans dozens of future-day pages.
    - All timestamps (including +08:00 offsets) are normalized to UTC before comparison.
    """
    stats: dict[str, Any] = {
        "fetched": 0,
        "queued": 0,
        "echo": 0,
        "ignored": 0,
        "duplicate": 0,
        "capped": False,
        "errors": [],
    }
    if not active_stores:
        return stats

    active_set = set(active_stores)
    cursor_key = "swiftc"
    old_cursor = _get_cursor(db, cursor_key)
    lookback = swiftc_lookback_sec()
    window_end = _compute_swiftc_window_end(old_cursor, hard_end)
    base_left = old_cursor if old_cursor is not None else window_end
    lookback_start = base_left - timedelta(seconds=lookback)

    start_date = lookback_start.strftime("%Y-%m-%d")
    end_date = window_end.strftime("%Y-%m-%d")
    if start_date > end_date:
        start_date = end_date

    page = 1
    truncated = False
    passed_lookback = False
    non_echo_budget_used = 0

    while page <= MAX_POLL_PAGES:
        if _budget_exceeded(start_mono, budget_sec):
            truncated = True
            break
        try:
            resp = gw.swiftc_poll_flows(
                active_stores,
                start_date=start_date,
                end_date=end_date,
                page=page,
                page_size=50,
            )
        except GatewayError as e:
            stats["errors"].append(f"swiftc page {page}: {e.message}")
            return stats

        flows = resp.get("flows") or []
        if not flows:
            break

        with db.transaction() as conn:
            for fl in flows:
                flow_dt = parse_iso(fl.get("created_at"))
                if flow_dt is not None and flow_dt > window_end:
                    # Above current window_end / safety lag; skip without marking flow_seen.
                    stats["ignored"] += 1
                    continue

                if old_cursor is not None and flow_dt is not None and flow_dt < lookback_start:
                    # SwiftC returns flows sorted descending by created_at.
                    passed_lookback = True
                    break

                st_code = str(fl.get("store_code") or "").strip()
                if st_code not in active_set:
                    stats["ignored"] += 1
                    continue

                flow_id = str(fl.get("flow_id") or "").strip()
                barcode = str(fl.get("barcode") or "").strip()
                try:
                    flow_type = int(fl.get("flow_type"))
                except (TypeError, ValueError):
                    stats["ignored"] += 1
                    continue
                delta = int(fl.get("change_num") or 0)
                operator = str(fl.get("operator") or "").strip()
                try:
                    operator_uid = int(fl.get("operator_uid") or 0)
                except (TypeError, ValueError):
                    operator_uid = 0

                if not flow_id or not barcode or delta == 0:
                    stats["ignored"] += 1
                    continue

                if flow_type not in SWIFTC_VALID_TYPES:
                    stats["ignored"] += 1
                    continue

                is_l1 = (
                    (operator == OMNISYNC_BOT_OPERATOR or operator_uid == OMNISYNC_BOT_UID)
                    and flow_type in SWIFTC_ECHO_TYPES
                )

                # Check non-echo cap BEFORE marking flow_seen so capped flows are picked up next run!
                if not is_l1 and non_echo_budget_used >= max_flows:
                    # Peek whether this flow is already seen; duplicates do not trigger cap!
                    seen_row = conn.execute(
                        "SELECT 1 FROM flow_seen WHERE platform = 'swiftc' AND flow_id = ?",
                        (flow_id,),
                    ).fetchone()
                    if seen_row:
                        stats["duplicate"] += 1
                        continue
                    truncated = True
                    stats["capped"] = True
                    break

                stats["fetched"] += 1
                if broadcast_mode == "strict":
                    passes = (flow_type in SWIFTC_SYS_TYPES) or (
                        operator == AI_SYNC_OPERATOR or operator_uid == AI_SYNC_UID
                    )
                else:
                    passes = True

                outcome = _process_flow_in_tx(
                    db,
                    conn,
                    platform="swiftc",
                    flow_id=flow_id,
                    source_target_code=st_code,
                    barcode=barcode,
                    delta=delta,
                    flow_created_at=format_iso(flow_dt) if flow_dt else str(fl.get("created_at") or now_iso),
                    is_layer1_echo=is_l1,
                    passes_mode=passes,
                    in_scope=(barcode in valid_barcodes),
                    now_iso=now_iso,
                )
                if outcome == "queued":
                    stats["queued"] += 1
                    non_echo_budget_used += 1
                elif outcome in ("echo_l1", "echo_l2"):
                    stats["echo"] += 1
                elif outcome == "duplicate":
                    stats["duplicate"] += 1
                else:
                    stats["ignored"] += 1

        if passed_lookback or truncated or not resp.get("has_more"):
            break
        page += 1

    # Update swiftc-flow-capped attention alert and cursor
    with db.transaction() as conn:
        if stats["capped"]:
            rev = short_fingerprint([f"swiftc-capped:{end_date}:{stats['queued']}"], 12)
            conn.execute(
                """
                INSERT OR REPLACE INTO attention_alerts(
                    ack_key, ack_revision, severity, title, message, count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "swiftc-flow-capped",
                    rev,
                    "high",
                    "捷通单轮非回声流水触发封顶",
                    f"本轮捷通已捕获 {stats['queued']} 条非回声有效流水达到上限 {max_flows}，剩余流水将在后续轮次自动续扫。",
                    stats["queued"],
                    now_iso,
                ),
            )
        else:
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = 'swiftc-flow-capped'")

    if not truncated:
        _advance_cursor(db, cursor_key, window_end, hard_end, now_iso)

    return stats


def run_poll_capture(
    db: Database,
    gw: GatewayClient,
    now_dt: datetime,
    budget_sec: float | None = None,
) -> dict[str, Any]:
    now_iso = format_iso(now_dt)
    start_mono = time.monotonic()
    hard_end = now_dt - timedelta(seconds=safety_lag_sec())
    max_flows = poll_max_flows()

    cfg = db.get_config()
    broadcast_mode = cfg["broadcast_mode"]
    targets = db.get_active_targets()
    mapping = db.get_sku_mapping()
    combos = db.get_combo_relations()
    valid_barcodes = set(mapping.keys()) | set(combos.keys())

    cx_stores = [t["store_code"] for t in targets["cloudx"]]
    rb_whs = [t["target_code"] for t in targets["riverb"]]
    sc_stores = [t["store_code"] for t in targets["swiftc"]]

    cx_stats = _poll_cloudx(
        db, gw, cx_stores, valid_barcodes, broadcast_mode, hard_end, now_iso, max_flows, start_mono, budget_sec
    )
    rb_stats = _poll_riverb(
        db, gw, rb_whs, valid_barcodes, broadcast_mode, hard_end, now_iso, max_flows, start_mono, budget_sec
    )
    sc_stats = _poll_swiftc(
        db, gw, sc_stores, valid_barcodes, broadcast_mode, hard_end, now_iso, max_flows, start_mono, budget_sec
    )

    all_errors = cx_stats["errors"] + rb_stats["errors"] + sc_stats["errors"]
    total_queued = cx_stats["queued"] + rb_stats["queued"] + sc_stats["queued"]
    total_fetched = cx_stats["fetched"] + rb_stats["fetched"] + sc_stats["fetched"]
    total_echo = cx_stats["echo"] + rb_stats["echo"] + sc_stats["echo"]
    flow_capped = bool(sc_stats["capped"] or cx_stats["capped"] or rb_stats["capped"])

    status = "ok" if not all_errors else "failed"
    msg = (
        f"captured={total_queued} echoSkipped={total_echo} flowCapped={flow_capped}"
        + (f" errors={len(all_errors)}" if all_errors else "")
    )
    return {
        "status": status,
        "message": msg,
        "stats": {
            "hard_end": format_iso(hard_end),
            "fetched": total_fetched,
            "captured": total_queued,
            "queued": total_queued,
            "echoSkipped": total_echo,
            "echo": total_echo,
            "flowCapped": flow_capped,
            "cloudx": cx_stats,
            "riverb": rb_stats,
            "swiftc": sc_stats,
        },
    }
