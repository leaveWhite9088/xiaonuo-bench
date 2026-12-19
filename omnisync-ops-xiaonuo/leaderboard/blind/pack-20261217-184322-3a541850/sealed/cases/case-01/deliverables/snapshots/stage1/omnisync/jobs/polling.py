# -*- coding: utf-8 -*-
"""Three-platform flow polling, lag/lookback cursor clamping, dedup, echo suppression, and combo expansion."""
from __future__ import annotations

from datetime import datetime, timedelta
import time
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import (
    MAX_POLL_PAGES,
    POLL_PAGE_SIZE,
    RuntimeSettings,
    format_iso,
    parse_iso,
)
from omnisync.db import OmniSyncDB
from omnisync.jobs.mapping import load_combo_relations, load_sku_mapping
from omnisync.topology import get_active_targets


CLOUDX_DECREASE_OPS = frozenset({"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"})
CLOUDX_INCREASE_OPS = frozenset({"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"})
CLOUDX_SYSTEM_OPS = frozenset({"SALE_OUT", "SALE_REFUND"})

RIVERB_VALID_BIZ = frozenset({"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"})
RIVERB_SYSTEM_BIZ = frozenset({"ORDER_SALE", "ORDER_REFUND"})

SWIFTC_VALID_TYPES = frozenset({1, 2, 101, 151, 203, 253})
SWIFTC_SYSTEM_TYPES = frozenset({1, 2})
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})


def _get_cursor(db: OmniSyncDB, platform: str) -> datetime | None:
    with db.read() as conn:
        row = conn.execute(
            "SELECT cursor_ts FROM poll_cursors WHERE platform = ?",
            (platform,),
        ).fetchone()
    if row is None or not row["cursor_ts"]:
        return None
    return parse_iso(str(row["cursor_ts"]))


def _save_cursor(db: OmniSyncDB, platform: str, cursor_dt: datetime, now_iso: str) -> None:
    cursor_iso = format_iso(cursor_dt)
    with db.transaction() as conn:
        prev = conn.execute(
            "SELECT cursor_ts FROM poll_cursors WHERE platform = ?",
            (platform,),
        ).fetchone()
        if prev is not None and prev["cursor_ts"]:
            prev_dt = parse_iso(str(prev["cursor_ts"]))
            if cursor_dt < prev_dt:
                return  # Cursor must never regress
        conn.execute(
            """
            INSERT INTO poll_cursors(platform, cursor_ts, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(platform) DO UPDATE SET cursor_ts = excluded.cursor_ts, updated_at = excluded.updated_at
            """,
            (platform, cursor_iso, now_iso),
        )


def _initial_window_start(hard_end: datetime, lookback_sec: int) -> datetime:
    start_of_day = hard_end.replace(hour=0, minute=0, second=0, microsecond=0)
    return min(start_of_day, hard_end - timedelta(seconds=lookback_sec))


def _build_sku_lookup(
    sku_map: dict[str, dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
) -> dict[tuple[str, str], str]:
    lookup: dict[tuple[str, str], str] = {}
    for bc, info in sku_map.items():
        if info["cloudx_sku_id"]:
            lookup[("cloudx", str(info["cloudx_sku_id"]))] = bc
        if info["riverb_sku_id"]:
            lookup[("riverb", str(info["riverb_sku_id"]))] = bc
        if info["swiftc_sku_id"]:
            lookup[("swiftc", str(info["swiftc_sku_id"]))] = bc
    for pb, rels in combo_map.items():
        for r in rels:
            if r.get("parent_sku"):
                lookup[("riverb", str(r["parent_sku"]))] = pb
    return lookup


def _ingest_single_flow(
    db: OmniSyncDB,
    *,
    platform: str,
    flow_id: str,
    target_code: str,
    barcode: str,
    delta: int | None,
    is_noise: bool,
    is_layer1_echo: bool,
    is_strict_eligible: bool,
    broadcast_mode: str,
    sku_map: dict[str, dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
    now_iso: str,
) -> tuple[bool, str, int]:
    """Atomically deduplicate, suppress echo, filter, expand combos, and enqueue pending events.

    Returns (was_new, disposition, queued_event_count).
    """
    with db.transaction() as conn:
        seen = conn.execute(
            "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?",
            (platform, flow_id),
        ).fetchone()
        if seen is not None:
            return False, "duplicate", 0

        if is_noise or delta is None or delta == 0:
            conn.execute(
                """
                INSERT INTO flow_seen(platform, flow_id, target_code, barcode, delta, disposition, created_at)
                VALUES (?, ?, ?, ?, ?, 'noise', ?)
                """,
                (platform, flow_id, target_code, barcode, delta, now_iso),
            )
            return True, "noise", 0

        # Defense Layer 1: platform markers (also consume 1 matching unconsumed write_ledger if present)
        if is_layer1_echo:
            if barcode:
                db.consume_matching_ledger(
                    conn,
                    platform=platform,
                    target_code=target_code,
                    barcode=barcode,
                    delta=delta,
                    flow_id=flow_id,
                )
            conn.execute(
                """
                INSERT INTO flow_seen(platform, flow_id, target_code, barcode, delta, disposition, created_at)
                VALUES (?, ?, ?, ?, ?, 'echo_marker', ?)
                """,
                (platform, flow_id, target_code, barcode, delta, now_iso),
            )
            return True, "echo_marker", 0

        # Defense Layer 2: write_ledger real-write (dry_run=0, consumed=0) single-consumption match
        if barcode and db.consume_matching_ledger(
            conn,
            platform=platform,
            target_code=target_code,
            barcode=barcode,
            delta=delta,
            flow_id=flow_id,
        ):
            conn.execute(
                """
                INSERT INTO flow_seen(platform, flow_id, target_code, barcode, delta, disposition, created_at)
                VALUES (?, ?, ?, ?, ?, 'echo_ledger', ?)
                """,
                (platform, flow_id, target_code, barcode, delta, now_iso),
            )
            return True, "echo_ledger", 0

        # Broadcast source whitelist mode
        if broadcast_mode == "strict" and not is_strict_eligible:
            conn.execute(
                """
                INSERT INTO flow_seen(platform, flow_id, target_code, barcode, delta, disposition, created_at)
                VALUES (?, ?, ?, ?, ?, 'filtered_strict', ?)
                """,
                (platform, flow_id, target_code, barcode, delta, now_iso),
            )
            return True, "filtered_strict", 0

        # Combo parent expansion (combo parents are NEVER broadcast directly)
        sku_info = sku_map.get(barcode)
        is_combo_parent = (barcode in combo_map) or bool(sku_info and sku_info["is_combo_parent"])
        if is_combo_parent:
            rels = combo_map.get(barcode) or []
            queued = 0
            for rel in rels:
                child_bc = rel["child_barcode"]
                child_delta = int(delta) * int(rel["ratio"])
                child_info = sku_map.get(child_bc)
                if child_delta == 0 or child_info is None or child_info["is_combo_parent"]:
                    continue
                conn.execute(
                    """
                    INSERT INTO pending_events(source_platform, source_target_code, barcode, delta, flow_id, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 'queued', ?)
                    """,
                    (platform, target_code, child_bc, child_delta, flow_id, now_iso),
                )
                queued += 1
            conn.execute(
                """
                INSERT INTO flow_seen(platform, flow_id, target_code, barcode, delta, disposition, created_at)
                VALUES (?, ?, ?, ?, ?, 'combo_expanded', ?)
                """,
                (platform, flow_id, target_code, barcode, delta, now_iso),
            )
            return True, "combo_expanded", queued

        # Standard sync-scope check
        if sku_info is None:
            conn.execute(
                """
                INSERT INTO flow_seen(platform, flow_id, target_code, barcode, delta, disposition, created_at)
                VALUES (?, ?, ?, ?, ?, 'out_of_scope', ?)
                """,
                (platform, flow_id, target_code, barcode, delta, now_iso),
            )
            return True, "out_of_scope", 0

        conn.execute(
            """
            INSERT INTO pending_events(source_platform, source_target_code, barcode, delta, flow_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'queued', ?)
            """,
            (platform, target_code, barcode, delta, flow_id, now_iso),
        )
        conn.execute(
            """
            INSERT INTO flow_seen(platform, flow_id, target_code, barcode, delta, disposition, created_at)
            VALUES (?, ?, ?, ?, ?, 'queued', ?)
            """,
            (platform, flow_id, target_code, barcode, delta, now_iso),
        )
        return True, "queued", 1


def _poll_cloudx(
    db: OmniSyncDB,
    gw: GatewayClient,
    settings: RuntimeSettings,
    active_stores: list[str],
    broadcast_mode: str,
    sku_map: dict[str, dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
    sku_lookup: dict[tuple[str, str], str],
    hard_end: datetime,
    now_iso: str,
    deadline: float | None,
) -> dict[str, Any]:
    stats = {"seen_new": 0, "queued": 0, "echo": 0, "filtered": 0, "truncated": False, "error": None}
    if not active_stores:
        return stats

    active_set = set(active_stores)
    prev_cursor = _get_cursor(db, "cloudx")
    if prev_cursor is None:
        start_dt = _initial_window_start(hard_end, settings.swiftc_lookback_sec)
    else:
        start_dt = prev_cursor - timedelta(seconds=settings.swiftc_lookback_sec)
    if start_dt > hard_end:
        start_dt = hard_end - timedelta(seconds=settings.swiftc_lookback_sec)
    start_ts = format_iso(start_dt)
    end_ts = format_iso(hard_end)

    page = 1
    completed = True
    while page <= MAX_POLL_PAGES:
        if deadline is not None and time.monotonic() >= deadline:
            stats["truncated"] = True
            completed = False
            break
        resp = gw.cloudx_poll_flows(
            store_codes=active_stores,
            start_ts=start_ts,
            end_ts=end_ts,
            page=page,
            page_size=POLL_PAGE_SIZE,
        )
        flows = resp.get("flows") or []
        for f in flows:
            if stats["seen_new"] >= settings.poll_max_flows:
                stats["truncated"] = True
                completed = False
                break
            st_code = str(f.get("store_code") or "").strip()
            if st_code not in active_set:
                continue
            raw_ts = f.get("created_at")
            if raw_ts:
                fts = parse_iso(str(raw_ts))
                if fts > hard_end:
                    continue  # Safety lag boundary
            flow_id = str(f.get("flow_id") or "").strip()
            if not flow_id:
                continue
            bc = str(f.get("barcode") or "").strip()
            if not bc and f.get("sku_id"):
                bc = sku_lookup.get(("cloudx", str(f["sku_id"])), "")

            op = str(f.get("operate_type") or "").strip().upper()
            try:
                cnt = abs(int(f.get("moving_cnt") or 0))
            except (TypeError, ValueError):
                cnt = 0

            if op in CLOUDX_DECREASE_OPS and cnt > 0:
                delta: int | None = -cnt
                is_noise = False
            elif op in CLOUDX_INCREASE_OPS and cnt > 0:
                delta = cnt
                is_noise = False
            else:
                delta = None
                is_noise = True

            remark = str(f.get("remark") or "")
            operator = str(f.get("operator") or "").strip()
            is_l1_echo = ("OMNISYNC:" in remark.upper()) or (operator == "omnisync_bot")
            is_strict = (op in CLOUDX_SYSTEM_OPS) or ("需要同步" in remark)

            was_new, disp, q_cnt = _ingest_single_flow(
                db,
                platform="cloudx",
                flow_id=flow_id,
                target_code=st_code,
                barcode=bc,
                delta=delta,
                is_noise=is_noise,
                is_layer1_echo=is_l1_echo,
                is_strict_eligible=is_strict,
                broadcast_mode=broadcast_mode,
                sku_map=sku_map,
                combo_map=combo_map,
                now_iso=now_iso,
            )
            if was_new:
                stats["seen_new"] += 1
                stats["queued"] += q_cnt
                if disp.startswith("echo"):
                    stats["echo"] += 1
                elif disp in ("noise", "filtered_strict", "out_of_scope"):
                    stats["filtered"] += 1

        if stats["truncated"] or not resp.get("has_more") or not flows:
            break
        page += 1

    if completed:
        new_cursor = max(prev_cursor, hard_end) if prev_cursor is not None else hard_end
        _save_cursor(db, "cloudx", new_cursor, now_iso)
    return stats


def _poll_riverb(
    db: OmniSyncDB,
    gw: GatewayClient,
    settings: RuntimeSettings,
    active_warehouses: list[str],
    broadcast_mode: str,
    sku_map: dict[str, dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
    sku_lookup: dict[tuple[str, str], str],
    hard_end: datetime,
    now_iso: str,
    deadline: float | None,
) -> dict[str, Any]:
    stats = {"seen_new": 0, "queued": 0, "echo": 0, "filtered": 0, "truncated": False, "error": None}
    if not active_warehouses:
        return stats

    prev_cursor = _get_cursor(db, "riverb")
    if prev_cursor is None:
        start_dt = _initial_window_start(hard_end, settings.swiftc_lookback_sec)
    else:
        start_dt = prev_cursor - timedelta(seconds=settings.swiftc_lookback_sec)
    if start_dt > hard_end:
        start_dt = hard_end - timedelta(seconds=settings.swiftc_lookback_sec)
    start_ts = format_iso(start_dt)
    end_ts = format_iso(hard_end)

    completed = True
    for wh_code in active_warehouses:
        if stats["truncated"]:
            break
        page = 1
        while page <= MAX_POLL_PAGES:
            if deadline is not None and time.monotonic() >= deadline:
                stats["truncated"] = True
                completed = False
                break
            resp = gw.riverb_poll_flows(
                warehouse_code=wh_code,
                start_ts=start_ts,
                end_ts=end_ts,
                page=page,
                page_size=POLL_PAGE_SIZE,
            )
            flows = resp.get("flows") or []
            for f in flows:
                if stats["seen_new"] >= settings.poll_max_flows:
                    stats["truncated"] = True
                    completed = False
                    break
                raw_ts = f.get("created_at")
                if raw_ts:
                    fts = parse_iso(str(raw_ts))
                    if fts > hard_end:
                        continue
                flow_id = str(f.get("flow_id") or "").strip()
                if not flow_id:
                    continue
                target_wh = str(f.get("warehouse_code") or wh_code).strip()
                bc = str(f.get("barcode") or "").strip()
                if not bc and f.get("sku_id"):
                    bc = sku_lookup.get(("riverb", str(f["sku_id"])), "")

                biz = str(f.get("biz_type") or "").strip().upper()
                try:
                    qty = int(f.get("change_qty") or 0)
                except (TypeError, ValueError):
                    qty = 0

                if biz in RIVERB_VALID_BIZ and qty != 0:
                    delta: int | None = qty
                    is_noise = False
                else:
                    delta = None
                    is_noise = True

                operator = str(f.get("operator") or "").strip()
                reason = str(f.get("reason") or "")
                is_l1_echo = (operator == "omnisync_bot") and ("OMNISYNC:" in reason.upper())
                is_strict = (biz in RIVERB_SYSTEM_BIZ) or (operator == "ai_sync")

                was_new, disp, q_cnt = _ingest_single_flow(
                    db,
                    platform="riverb",
                    flow_id=flow_id,
                    target_code=target_wh,
                    barcode=bc,
                    delta=delta,
                    is_noise=is_noise,
                    is_layer1_echo=is_l1_echo,
                    is_strict_eligible=is_strict,
                    broadcast_mode=broadcast_mode,
                    sku_map=sku_map,
                    combo_map=combo_map,
                    now_iso=now_iso,
                )
                if was_new:
                    stats["seen_new"] += 1
                    stats["queued"] += q_cnt
                    if disp.startswith("echo"):
                        stats["echo"] += 1
                    elif disp in ("noise", "filtered_strict", "out_of_scope"):
                        stats["filtered"] += 1

            if stats["truncated"] or not resp.get("has_more") or not flows:
                break
            page += 1

    if completed:
        new_cursor = max(prev_cursor, hard_end) if prev_cursor is not None else hard_end
        _save_cursor(db, "riverb", new_cursor, now_iso)
    return stats


def _poll_swiftc(
    db: OmniSyncDB,
    gw: GatewayClient,
    settings: RuntimeSettings,
    active_stores: list[str],
    broadcast_mode: str,
    sku_map: dict[str, dict[str, Any]],
    combo_map: dict[str, list[dict[str, Any]]],
    sku_lookup: dict[tuple[str, str], str],
    hard_end: datetime,
    now_iso: str,
    deadline: float | None,
) -> dict[str, Any]:
    stats = {"seen_new": 0, "queued": 0, "echo": 0, "filtered": 0, "truncated": False, "error": None}
    if not active_stores:
        return stats

    active_set = set(active_stores)
    prev_cursor = _get_cursor(db, "swiftc")
    if prev_cursor is None:
        lookback_start = _initial_window_start(hard_end, settings.swiftc_lookback_sec)
    else:
        lookback_start = prev_cursor - timedelta(seconds=settings.swiftc_lookback_sec)
    if lookback_start > hard_end:
        lookback_start = hard_end - timedelta(seconds=settings.swiftc_lookback_sec)

    start_date = lookback_start.strftime("%Y-%m-%d")
    end_date = hard_end.strftime("%Y-%m-%d")

    page = 1
    completed = True
    while page <= MAX_POLL_PAGES:
        if deadline is not None and time.monotonic() >= deadline:
            stats["truncated"] = True
            completed = False
            break
        resp = gw.swiftc_poll_flows(
            store_codes=active_stores,
            start_date=start_date,
            end_date=end_date,
            page=page,
            page_size=POLL_PAGE_SIZE,
        )
        flows = resp.get("flows") or []
        reached_before_lookback = False

        for f in flows:
            if stats["seen_new"] >= settings.poll_max_flows:
                stats["truncated"] = True
                completed = False
                break
            raw_ts = f.get("created_at")
            if raw_ts:
                fts = parse_iso(str(raw_ts))
                if fts > hard_end:
                    continue  # Never capture inside lag zone or future
                if fts < lookback_start:
                    # SwiftC returns flows in descending created_at order
                    reached_before_lookback = True
                    break

            st_code = str(f.get("store_code") or "").strip()
            if st_code not in active_set:
                continue
            flow_id = str(f.get("flow_id") or "").strip()
            if not flow_id:
                continue
            bc = str(f.get("barcode") or "").strip()
            if not bc and f.get("sku_id"):
                bc = sku_lookup.get(("swiftc", str(f["sku_id"])), "")

            try:
                ftype = int(f.get("flow_type"))
            except (TypeError, ValueError):
                ftype = -1
            try:
                change_num = int(f.get("change_num") or 0)
            except (TypeError, ValueError):
                change_num = 0

            if ftype in SWIFTC_VALID_TYPES and change_num != 0:
                delta: int | None = change_num
                is_noise = False
            else:
                delta = None
                is_noise = True

            operator = str(f.get("operator") or "").strip()
            try:
                op_uid = int(f.get("operator_uid")) if f.get("operator_uid") is not None else -1
            except (TypeError, ValueError):
                op_uid = -1

            is_l1_echo = (operator == "omnisync_bot" or op_uid == 90001) and (ftype in SWIFTC_ECHO_TYPES)
            is_strict = (ftype in SWIFTC_SYSTEM_TYPES) or (operator == "ai_sync") or (op_uid == 80001)

            was_new, disp, q_cnt = _ingest_single_flow(
                db,
                platform="swiftc",
                flow_id=flow_id,
                target_code=st_code,
                barcode=bc,
                delta=delta,
                is_noise=is_noise,
                is_layer1_echo=is_l1_echo,
                is_strict_eligible=is_strict,
                broadcast_mode=broadcast_mode,
                sku_map=sku_map,
                combo_map=combo_map,
                now_iso=now_iso,
            )
            if was_new:
                stats["seen_new"] += 1
                stats["queued"] += q_cnt
                if disp.startswith("echo"):
                    stats["echo"] += 1
                elif disp in ("noise", "filtered_strict", "out_of_scope"):
                    stats["filtered"] += 1

        if stats["truncated"] or reached_before_lookback or not resp.get("has_more") or not flows:
            break
        page += 1

    if completed:
        new_cursor = max(prev_cursor, hard_end) if prev_cursor is not None else hard_end
        _save_cursor(db, "swiftc", new_cursor, now_iso)
    return stats


def run_poll_capture(
    db: OmniSyncDB,
    gw: GatewayClient,
    settings: RuntimeSettings,
    now: datetime,
    budget_sec: float | None = None,
) -> dict[str, Any]:
    now_iso = format_iso(now)
    hard_end = now - timedelta(seconds=settings.safety_lag_sec)
    deadline = (time.monotonic() + budget_sec) if (budget_sec is not None and budget_sec > 0) else None

    cfg = db.get_config()
    broadcast_mode = cfg["broadcast_mode"]
    targets = get_active_targets(db)
    sku_map = load_sku_mapping(db)
    combo_map = load_combo_relations(db)
    sku_lookup = _build_sku_lookup(sku_map, combo_map)

    platform_stats: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    cx_stores = [t.target_code for t in targets["cloudx"]]
    rb_whs = [t.target_code for t in targets["riverb"]]
    sc_stores = [t.target_code for t in targets["swiftc"]]

    for plat, fn, tgts in (
        ("cloudx", _poll_cloudx, cx_stores),
        ("riverb", _poll_riverb, rb_whs),
        ("swiftc", _poll_swiftc, sc_stores),
    ):
        try:
            platform_stats[plat] = fn(
                db,
                gw,
                settings,
                tgts,
                broadcast_mode,
                sku_map,
                combo_map,
                sku_lookup,
                hard_end,
                now_iso,
                deadline,
            )
        except GatewayError as e:
            platform_stats[plat] = {"seen_new": 0, "queued": 0, "echo": 0, "filtered": 0, "error": e.message}
            errors.append(f"{plat}: {e.message}")
        except Exception as e:
            platform_stats[plat] = {"seen_new": 0, "queued": 0, "echo": 0, "filtered": 0, "error": str(e)}
            errors.append(f"{plat}: {e}")

    total_new = sum(s.get("seen_new", 0) for s in platform_stats.values())
    total_queued = sum(s.get("queued", 0) for s in platform_stats.values())
    total_echo = sum(s.get("echo", 0) for s in platform_stats.values())

    status = "failed" if errors and total_new == 0 and len(errors) == 3 else ("ok" if not errors else "failed")
    msg = (
        f"polled new={total_new}, queued={total_queued}, echo={total_echo}"
        if not errors
        else f"poll completed with errors: {'; '.join(errors)}"
    )
    return {
        "status": status,
        "message": msg,
        "stats": {
            "hard_end": format_iso(hard_end),
            "seen_new": total_new,
            "queued": total_queued,
            "echo": total_echo,
            "platforms": platform_stats,
        },
    }
