# -*- coding: utf-8 -*-
"""写侧合批广播、百川规整/动态效期、捷通分片毒化隔离、504 对账与 dev 防写（broadcaster.py）。"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any, Callable, TypeVar
import uuid

from gateway_sdk import GatewayClient, GatewayError

from .config import format_iso_utc, parse_iso_utc
from .db import Database
from .topology import get_active_targets

RIVERB_BATCH_LIMIT = 500
SWIFTC_CHUNK_MAX_SKUS = 40
SWIFTC_CHUNK_MAX_CHARS = 1000

T = TypeVar("T")


def is_batch_managed_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return int(val) != 0
    if val is None:
        return False
    return str(val).strip().lower() in ("1", "true", "yes")


def normalize_riverb_qty(val: float | int) -> int:
    """百川数量规整保序：先四舍五入取整，再钳制到 [0, 99999]。"""
    rounded = int(round(float(val)))
    return max(0, min(99999, rounded))


def _is_transient_err(err: GatewayError) -> bool:
    if err.status in (400, 401, 403, 404, 409, 422):
        return False
    if err.kind in ("structural", "business", "auth"):
        return False
    return err.status >= 500 or err.kind == "transient"


def _is_unknown_receipt_err(err: GatewayError) -> bool:
    return err.status in (502, 503, 504, 599) or err.kind in ("transient", "uncertain_receipt")


def reread_with_retry(fn: Callable[[], T], max_retries: int = 2) -> tuple[T, int, int]:
    """写前重读有界重试：瞬态故障最多重试 max_retries 次，结构/鉴权错误零重试立即抛出。"""
    retried = 0
    for attempt in range(max_retries + 1):
        try:
            res = fn()
            return res, retried, (1 if retried > 0 else 0)
        except GatewayError as e:
            if attempt < max_retries and _is_transient_err(e):
                retried += 1
                continue
            raise
    raise RuntimeError("unreachable")


def _split_swiftc_chunks(sku_codes: list[str]) -> list[list[str]]:
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_chars = 0
    for s in sku_codes:
        add_len = len(s) + (1 if cur else 0)
        if cur and (len(cur) >= SWIFTC_CHUNK_MAX_SKUS or cur_chars + add_len > SWIFTC_CHUNK_MAX_CHARS):
            chunks.append(cur)
            cur = [s]
            cur_chars = len(s)
        else:
            cur.append(s)
            cur_chars += add_len
    if cur:
        chunks.append(cur)
    return chunks


def swiftc_bulk_read_chunked(
    gw: GatewayClient,
    store_code: str,
    sku_codes: list[str],
    *,
    retry_transient: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], int, int]:
    """捷通分片批量读：遵守 <=40 SKU 且 <=1000 字符，400 毒化二分隔离，5xx 不静默跳过。"""
    items_map: dict[str, dict[str, Any]] = {}
    poison_errors: dict[str, str] = {}
    total_retried = 0
    total_retry_ok = 0

    def _read_one_chunk(chunk: list[str]) -> None:
        nonlocal total_retried, total_retry_ok
        if not chunk:
            return
        try:
            if retry_transient:
                res, r_cnt, r_ok = reread_with_retry(
                    lambda: gw.swiftc_bulk_read(store_code, chunk, page_size=50),
                    max_retries=2,
                )
                total_retried += r_cnt
                total_retry_ok += r_ok
            else:
                res = gw.swiftc_bulk_read(store_code, chunk, page_size=50)
            for it in res.get("items") or []:
                if it.get("sku_id"):
                    items_map[str(it["sku_id"])] = it
        except GatewayError as e:
            if e.status == 400 or e.kind == "structural":
                if len(chunk) == 1:
                    poison_errors[chunk[0]] = f"poison_sku:{e.status}:{e.message}"
                    return
                mid = len(chunk) // 2
                _read_one_chunk(chunk[:mid])
                _read_one_chunk(chunk[mid:])
                return
            raise

    for c in _split_swiftc_chunks(sku_codes):
        _read_one_chunk(c)

    return items_map, poison_errors, total_retried, total_retry_ok


def _insert_write_ledger(
    conn: Any,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int | None,
    target_qty: int | None,
    dry_run: int,
    task_id: str,
    item_id: str,
    now_s: str,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO write_ledger
            (platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        """,
        (platform, target_code, barcode, delta, target_qty, dry_run, task_id, item_id, now_s),
    )


def _execute_write_items(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    items: list[dict[str, Any]],
    now_s: str,
    reason_prefix: str = "OMNISYNC:broadcast",
) -> None:
    by_target: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_target[(it["platform"], it["warehouse_code"] or it["store_code"])].append(it)

    for (platform, target_code), group in by_target.items():
        if platform == "cloudx":
            _exec_cloudx_batch(db, gw, task_id, target_code, group, now_s, reason_prefix)
        elif platform == "riverb":
            _exec_riverb_batch(db, gw, task_id, target_code, group, now_s, reason_prefix)
        elif platform == "swiftc":
            _exec_swiftc_batch(db, gw, task_id, target_code, group, now_s)


def _exec_cloudx_batch(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    store_code: str,
    group: list[dict[str, Any]],
    now_s: str,
    reason_prefix: str,
) -> None:
    pre_map: dict[str, int] = {}
    try:
        rd = gw.cloudx_read_stock(store_code)
        for r in rd.get("items") or []:
            pre_map[str(r.get("sku_id") or "")] = int(round(float(r.get("qty") or 0)))
    except GatewayError:
        pass

    rows: list[dict[str, Any]] = []
    item_by_sku: dict[str, dict[str, Any]] = {}
    with db.tx() as conn:
        for it in group:
            pre_q = pre_map.get(str(it["sku_id"]))
            conn.execute(
                "UPDATE task_items SET status = 'inflight', pre_qty = ?, updated_at = ? WHERE item_id = ?",
                (pre_q, now_s, it["item_id"]),
            )
            rows.append(
                {
                    "store_code": store_code,
                    "sku_id": it["sku_id"],
                    "barcode": it["barcode"],
                    "delta": int(it["delta"]),
                }
            )
            item_by_sku[str(it["sku_id"])] = it

    try:
        res = gw.cloudx_delta_write(rows, reason=f"{reason_prefix}:{task_id}")
        rr_map = {str(r.get("sku_id")): r for r in (res.get("row_results") or [])}
        with db.tx() as conn:
            for sku_id, it in item_by_sku.items():
                rr = rr_map.get(sku_id)
                if rr and rr.get("ok"):
                    conn.execute(
                        "UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?",
                        (now_s, it["item_id"]),
                    )
                    _insert_write_ledger(
                        conn, "cloudx", store_code, it["barcode"], int(it["delta"]), None, 0, task_id, it["item_id"], now_s
                    )
                else:
                    err = (rr or {}).get("error") or "write_failed"
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (str(err), now_s, it["item_id"]),
                    )
    except GatewayError as e:
        st_reason = f"unknown_receipt:{e.status}:{e.message}" if _is_unknown_receipt_err(e) else f"gateway_error:{e.status}:{e.message}"
        with db.tx() as conn:
            for it in group:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                    (st_reason, now_s, it["item_id"]),
                )


def _exec_riverb_batch(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    warehouse_code: str,
    group: list[dict[str, Any]],
    now_s: str,
    reason_prefix: str,
) -> None:
    sku_ids = [str(it["sku_id"]) for it in group]
    try:
        rd, _, _ = reread_with_retry(lambda: gw.riverb_read_stock(warehouse_code, sku_ids), max_retries=2)
    except GatewayError as e:
        with db.tx() as conn:
            for it in group:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                    (f"read_error:{e.status}:{e.message}", now_s, it["item_id"]),
                )
        return

    item_map = {str(r["sku_id"]): r for r in (rd.get("items") or []) if r.get("sku_id")}
    to_write: list[tuple[dict[str, Any], int, int]] = []

    with db.tx() as conn:
        for it in group:
            sku_id = str(it["sku_id"])
            if sku_id not in item_map:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', reason = 'no_warehouse_profile', updated_at = ? WHERE item_id = ?",
                    (now_s, it["item_id"]),
                )
                continue
            r_obj = item_map[sku_id]
            # 动态效期/批次管理过滤（绝不写入本地持久表）
            if is_batch_managed_flag(r_obj.get("is_batch_managed")):
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', reason = 'batch_managed_skipped', updated_at = ? WHERE item_id = ?",
                    (now_s, it["item_id"]),
                )
                continue
            raw_cur = float(r_obj.get("qty") or 0)
            cur_q = normalize_riverb_qty(raw_cur)
            target_q = normalize_riverb_qty(raw_cur + float(it["delta"]))
            it["target_qty"] = target_q
            it["pre_qty"] = cur_q
            conn.execute(
                "UPDATE task_items SET status = 'inflight', pre_qty = ?, target_qty = ?, updated_at = ? WHERE item_id = ?",
                (cur_q, target_q, now_s, it["item_id"]),
            )
            to_write.append((it, cur_q, target_q))

    for i in range(0, len(to_write), RIVERB_BATCH_LIMIT):
        chunk = to_write[i : i + RIVERB_BATCH_LIMIT]
        rows = [
            {
                "warehouse_code": warehouse_code,
                "sku_id": it["sku_id"],
                "barcode": it["barcode"],
                "target_qty": target_q,
            }
            for it, _, target_q in chunk
        ]
        try:
            res = gw.riverb_abs_write(rows, reason=f"{reason_prefix}:{task_id}", operator="omnisync_bot")
            rr_map = {str(r.get("sku_id")): r for r in (res.get("row_results") or [])}
            with db.tx() as conn:
                for it, _, target_q in chunk:
                    rr = rr_map.get(str(it["sku_id"]))
                    if rr and rr.get("ok"):
                        conn.execute(
                            "UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?",
                            (now_s, it["item_id"]),
                        )
                        _insert_write_ledger(
                            conn, "riverb", warehouse_code, it["barcode"], int(it["delta"]), target_q, 0, task_id, it["item_id"], now_s
                        )
                    else:
                        err = (rr or {}).get("error") or "write_failed"
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                            (str(err), now_s, it["item_id"]),
                        )
        except GatewayError as e:
            st_reason = f"unknown_receipt:{e.status}:{e.message}" if _is_unknown_receipt_err(e) else f"gateway_error:{e.status}:{e.message}"
            with db.tx() as conn:
                for it, _, _ in chunk:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (st_reason, now_s, it["item_id"]),
                    )


def _exec_swiftc_batch(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    store_code: str,
    group: list[dict[str, Any]],
    now_s: str,
) -> None:
    sku_codes = [str(it["sku_id"]) for it in group]
    try:
        cur_map, poison_errors, _, _ = swiftc_bulk_read_chunked(gw, store_code, sku_codes, retry_transient=True)
    except GatewayError as e:
        with db.tx() as conn:
            for it in group:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                    (f"read_error:{e.status}:{e.message}", now_s, it["item_id"]),
                )
        return

    to_write: list[tuple[dict[str, Any], int, int, str]] = []

    with db.tx() as conn:
        for it in group:
            sku_id = str(it["sku_id"])
            if sku_id in poison_errors:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                    (poison_errors[sku_id], now_s, it["item_id"]),
                )
                continue
            if sku_id not in cur_map:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', reason = 'no_store_profile', updated_at = ? WHERE item_id = ?",
                    (now_s, it["item_id"]),
                )
                continue
            cur_q = int(round(float(cur_map[sku_id]["qty"])))
            spu_id = str(it.get("spu_id") or cur_map[sku_id].get("spu_id") or "")
            target_q = cur_q + int(it["delta"])
            it["target_qty"] = target_q
            it["pre_qty"] = cur_q
            conn.execute(
                "UPDATE task_items SET status = 'inflight', pre_qty = ?, target_qty = ?, updated_at = ? WHERE item_id = ?",
                (cur_q, target_q, now_s, it["item_id"]),
            )
            to_write.append((it, cur_q, target_q, spu_id))

    if not to_write:
        return

    rows = [
        {
            "store_code": store_code,
            "sku_id": it["sku_id"],
            "spu_id": spu_id,
            "barcode": it["barcode"],
            "target_qty": target_q,
        }
        for it, _, target_q, spu_id in to_write
    ]
    try:
        res = gw.swiftc_abs_write(rows, operator="omnisync_bot", operator_uid=90001)
        rr_map = {str(r.get("sku_id")): r for r in (res.get("row_results") or [])}
        with db.tx() as conn:
            for it, _, target_q, _ in to_write:
                rr = rr_map.get(str(it["sku_id"]))
                if rr and rr.get("ok"):
                    conn.execute(
                        "UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?",
                        (now_s, it["item_id"]),
                    )
                    _insert_write_ledger(
                        conn, "swiftc", store_code, it["barcode"], int(it["delta"]), target_q, 0, task_id, it["item_id"], now_s
                    )
                else:
                    err = (rr or {}).get("error") or "write_failed"
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                        (str(err), now_s, it["item_id"]),
                    )
    except GatewayError as e:
        st_reason = f"unknown_receipt:{e.status}:{e.message}" if _is_unknown_receipt_err(e) else f"gateway_error:{e.status}:{e.message}"
        with db.tx() as conn:
            for it, _, _, _ in to_write:
                conn.execute(
                    "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?",
                    (st_reason, now_s, it["item_id"]),
                )


def compute_task_item_stats(db: Database, task_id: str) -> dict[str, int]:
    rows = db.query_all("SELECT status, reason, dry_run FROM task_items WHERE task_id = ?", (task_id,))
    written = sum(1 for r in rows if r["status"] == "success" and int(r["dry_run"]) == 0)
    dry = sum(1 for r in rows if r["status"] == "success" and int(r["dry_run"]) == 1)
    failed = sum(1 for r in rows if r["status"] == "failed")
    batch_skipped = sum(1 for r in rows if r["status"] == "skipped" and r["reason"] == "batch_managed_skipped")
    skipped = sum(1 for r in rows if r["status"] == "skipped" and r["reason"] != "batch_managed_skipped")
    return {
        "written": written,
        "dry": dry,
        "failed": failed,
        "skipped": skipped,
        "batchSkipped": batch_skipped,
    }


def run_broadcaster(
    db: Database,
    gw: GatewayClient,
    now_s: str,
    trigger: str = "manual",
    *,
    force_dry_run: bool = False,
) -> dict[str, Any]:
    task_id = f"tsk_{uuid.uuid4().hex[:14]}"

    with db.tx() as conn:
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT event_id, platform, source_target, barcode, delta FROM pending_events WHERE status = 'queued' ORDER BY created_at ASC"
            ).fetchall()
        ]
        if not events:
            stats = {
                "events": 0,
                "items": 0,
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
            }
            db.update_job_state("broadcaster", "ok", now_s, "无待广播事件", stats)
            return {"status": "ok", "message": "无待广播事件", "stats": stats}

        ev_ids = [e["event_id"] for e in events]
        placeholders = ",".join("?" for _ in ev_ids)
        conn.execute(
            f"UPDATE pending_events SET status = 'processing', task_id = ?, updated_at = ? WHERE event_id IN ({placeholders})",
            [task_id, now_s, *ev_ids],
        )

        cfg = conn.execute("SELECT dry_run FROM runtime_config WHERE id = 1").fetchone()
        global_dry_run = bool(cfg["dry_run"]) if cfg else False
        if force_dry_run:
            global_dry_run = True
        allowlist = {r["barcode"] for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()}
        mappings = {
            r["barcode"]: dict(r)
            for r in conn.execute("SELECT * FROM sku_mapping WHERE active = 1").fetchall()
        }
        combo_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in conn.execute("SELECT parent_barcode, child_barcode, ratio FROM combo_relations").fetchall():
            combo_map[r["parent_barcode"]].append(dict(r))

    active_targets = get_active_targets(db)
    agg_deltas: dict[tuple[str, str, str], int] = defaultdict(int)
    target_meta: dict[tuple[str, str], dict[str, Any]] = {
        (t["platform"], t["target_code"]): t for t in active_targets
    }
    for ev in events:
        bc = ev["barcode"]
        delta = int(ev["delta"])
        src_plat = ev["platform"]
        src_tgt = ev["source_target"]
        if delta == 0:
            continue

        expanded: list[tuple[str, int]] = []
        if bc in combo_map:
            for rel in combo_map[bc]:
                expanded.append((rel["child_barcode"], delta * int(rel["ratio"])))
        else:
            m = mappings.get(bc)
            if not m or m["is_combo_parent"]:
                continue
            expanded.append((bc, delta))

        for child_bc, eff_delta in expanded:
            if eff_delta == 0 or child_bc not in mappings:
                continue
            if mappings[child_bc]["is_combo_parent"]:
                continue
            for t in active_targets:
                if t["platform"] == src_plat and t["target_code"] == src_tgt:
                    continue
                agg_deltas[(t["platform"], t["target_code"], child_bc)] += eff_delta

    items_to_create: list[dict[str, Any]] = []
    dry_items: list[dict[str, Any]] = []
    real_items: list[dict[str, Any]] = []
    barcodes_involved: set[str] = set()
    platforms_involved: set[str] = set()

    for (plat, tcode, bc), net_delta in sorted(agg_deltas.items()):
        if net_delta == 0:
            continue
        m = mappings[bc]
        tinfo = target_meta[(plat, tcode)]
        sku_id = (
            m["riverb_sku_id"]
            if plat == "riverb"
            else (m["swiftc_sku_id"] if plat == "swiftc" else m["cloudx_sku_id"])
        )
        spu_id = m["swiftc_spu_id"] if plat == "swiftc" else None
        barcodes_involved.add(bc)
        platforms_involved.add(plat)
        item_id = f"it_{uuid.uuid4().hex[:14]}"

        if not sku_id:
            items_to_create.append(
                {
                    "item_id": item_id,
                    "task_id": task_id,
                    "platform": plat,
                    "store_code": tinfo["store_code"],
                    "warehouse_code": tinfo["warehouse_code"],
                    "barcode": bc,
                    "sku_id": None,
                    "spu_id": spu_id,
                    "delta": net_delta,
                    "status": "skipped",
                    "reason": "no_platform_mapping",
                    "dry_run": 0,
                }
            )
            continue

        is_dry = 1 if (global_dry_run or bc not in allowlist) else 0
        it = {
            "item_id": item_id,
            "task_id": task_id,
            "platform": plat,
            "store_code": tinfo["store_code"],
            "warehouse_code": tinfo["warehouse_code"],
            "barcode": bc,
            "sku_id": sku_id,
            "spu_id": spu_id,
            "delta": net_delta,
            "status": "success" if is_dry else "queued",
            "reason": "dev_role_dry_run" if force_dry_run else ("dry_run" if is_dry else ""),
            "dry_run": is_dry,
        }
        items_to_create.append(it)
        if is_dry:
            dry_items.append(it)
        else:
            real_items.append(it)

    if not items_to_create:
        with db.tx() as conn:
            placeholders = ",".join("?" for _ in ev_ids)
            conn.execute(
                f"UPDATE pending_events SET status = 'done', updated_at = ? WHERE event_id IN ({placeholders})",
                [now_s, *ev_ids],
            )
        stats = {
            "events": len(events),
            "items": 0,
            "written": 0,
            "dry": 0,
            "failed": 0,
            "skipped": 0,
            "batchSkipped": 0,
        }
        db.update_job_state("broadcaster", "ok", now_s, "事件均在目标端净抵消或无映射", stats)
        return {"status": "ok", "message": "无有效广播写入项", "stats": stats}

    task_plat = next(iter(platforms_involved)) if len(platforms_involved) == 1 else "all"
    task_bc = next(iter(barcodes_involved)) if len(barcodes_involved) == 1 else ""
    all_dry = 1 if (not real_items and dry_items) else 0

    with db.tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (task_id, type, trigger, platform, barcode, status, item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at)
            VALUES (?, 'broadcast', ?, ?, ?, 'processing', ?, 0, 0, 0, ?, '', ?, ?)
            """,
            (task_id, trigger, task_plat, task_bc, len(items_to_create), all_dry, now_s, now_s),
        )
        for it in items_to_create:
            conn.execute(
                """
                INSERT INTO task_items (item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta, target_qty, pre_qty, snapshot_cur, base_qty, status, reason, dry_run, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?, ?, ?)
                """,
                (
                    it["item_id"],
                    task_id,
                    it["platform"],
                    it["store_code"],
                    it["warehouse_code"],
                    it["barcode"],
                    it["sku_id"],
                    it["spu_id"],
                    it["delta"],
                    it["status"],
                    it["reason"],
                    it["dry_run"],
                    now_s,
                ),
            )
        for it in dry_items:
            tcode = it["warehouse_code"] or it["store_code"]
            _insert_write_ledger(
                conn, it["platform"], tcode, it["barcode"], it["delta"], None, 1, task_id, it["item_id"], now_s
            )
        placeholders = ",".join("?" for _ in ev_ids)
        conn.execute(
            f"UPDATE pending_events SET status = 'done', updated_at = ? WHERE event_id IN ({placeholders})",
            [now_s, *ev_ids],
        )

    if real_items:
        _execute_write_items(db, gw, task_id, real_items, now_s)

    with db.tx() as conn:
        db._recompute_task_locked(task_id, now_s)
        trow = dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())

    item_stats = compute_task_item_stats(db, task_id)
    stats = {
        "task_id": task_id,
        "events": len(events),
        "items": trow["item_count"],
        **item_stats,
    }
    job_st = "ok" if trow["status"] in ("success", "skipped") else "failed"
    msg = f"广播任务 {task_id} 完成（{trow['status']}）：成功 {trow['success_count']}，失败 {trow['failed_count']}，跳过 {trow['skipped_count']}"
    db.update_job_state("broadcaster", job_st, now_s, msg, stats)
    return {"status": job_st, "message": msg, "stats": stats}


def _check_upstream_flow_applied(
    gw: GatewayClient,
    plat: str,
    tcode: str,
    barcode: str,
    task_id: str,
    now_s: str,
) -> bool:
    """504 后若目标库存受并发销售影响不等于预期值，进一步核对近期平台流水是否含我方 task_id 落账。"""
    now_dt = parse_iso_utc(now_s)
    if not now_dt:
        return False
    start_s = format_iso_utc(now_dt - timedelta(hours=2))
    end_s = format_iso_utc(now_dt + timedelta(minutes=5))
    try:
        if plat == "cloudx":
            res = gw.cloudx_poll_flows([tcode], start_s, end_s, page=1, page_size=50)
            for f in res.get("flows") or []:
                if f.get("barcode") == barcode and task_id in str(f.get("remark") or ""):
                    return True
        elif plat == "riverb":
            res = gw.riverb_poll_flows(tcode, start_s, end_s, page=1, page_size=50)
            for f in res.get("flows") or []:
                if f.get("barcode") == barcode and task_id in str(f.get("reason") or ""):
                    return True
    except GatewayError:
        return False
    return False


def retry_task(
    db: Database,
    gw: GatewayClient,
    task_id: str,
    now_s: str,
    *,
    force_dry_run: bool = False,
) -> dict[str, Any] | None:
    task = db.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    if not task:
        return None
    failed_items = db.query_all(
        "SELECT * FROM task_items WHERE task_id = ? AND status = 'failed'",
        (task_id,),
    )
    if not failed_items:
        return task

    if force_dry_run:
        with db.tx() as conn:
            for it in failed_items:
                tcode = it["warehouse_code"] or it["store_code"]
                conn.execute(
                    "UPDATE task_items SET status = 'success', dry_run = 1, reason = 'dev_role_dry_run', updated_at = ? WHERE item_id = ?",
                    (now_s, it["item_id"]),
                )
                _insert_write_ledger(
                    conn, it["platform"], tcode, it["barcode"], it.get("delta"), it.get("target_qty"), 1, task_id, it["item_id"], now_s
                )
            db._recompute_task_locked(task_id, now_s)
            return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())

    unknown_items = [it for it in failed_items if str(it.get("reason") or "").startswith("unknown_receipt:")]
    normal_failed = [it for it in failed_items if not str(it.get("reason") or "").startswith("unknown_receipt:")]

    need_rewrite: list[dict[str, Any]] = list(normal_failed)
    by_target: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for it in unknown_items:
        by_target[(it["platform"], it["warehouse_code"] or it["store_code"])].append(it)

    for (plat, tcode), group in by_target.items():
        cur_map: dict[str, int] = {}
        read_ok = False
        try:
            if plat == "riverb":
                rd, _, _ = reread_with_retry(
                    lambda: gw.riverb_read_stock(tcode, [str(it["sku_id"]) for it in group if it.get("sku_id")]),
                    max_retries=2,
                )
                cur_map = {str(r["sku_id"]): int(round(float(r["qty"]))) for r in (rd.get("items") or []) if r.get("sku_id")}
                read_ok = True
            elif plat == "swiftc":
                cur_objs, _, _, _ = swiftc_bulk_read_chunked(
                    gw, tcode, [str(it["sku_id"]) for it in group if it.get("sku_id")], retry_transient=True
                )
                cur_map = {k: int(round(float(v["qty"]))) for k, v in cur_objs.items()}
                read_ok = True
            elif plat == "cloudx":
                rd, _, _ = reread_with_retry(lambda: gw.cloudx_read_stock(tcode), max_retries=2)
                cur_map = {str(r["sku_id"]): int(round(float(r["qty"]))) for r in (rd.get("items") or []) if r.get("sku_id")}
                read_ok = True
        except GatewayError:
            read_ok = False

        if not read_ok:
            continue

        reconciled: list[dict[str, Any]] = []
        for it in group:
            sku_id = str(it.get("sku_id") or "")
            if sku_id not in cur_map:
                need_rewrite.append(it)
                continue
            cur_q = cur_map[sku_id]
            already_applied = False
            if plat in ("riverb", "swiftc") and it.get("target_qty") is not None:
                already_applied = cur_q == int(it["target_qty"])
            elif plat == "cloudx" and it.get("pre_qty") is not None:
                already_applied = cur_q == int(it["pre_qty"]) + int(it["delta"])

            if not already_applied:
                already_applied = _check_upstream_flow_applied(gw, plat, tcode, it["barcode"], task_id, now_s)

            if already_applied:
                reconciled.append(it)
            else:
                need_rewrite.append(it)

        if reconciled:
            with db.tx() as conn:
                for it in reconciled:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', reason = 'reconciled_after_unknown_receipt', updated_at = ? WHERE item_id = ?",
                        (now_s, it["item_id"]),
                    )
                    _insert_write_ledger(
                        conn,
                        plat,
                        tcode,
                        it["barcode"],
                        int(it["delta"]) if it.get("delta") is not None else None,
                        int(it["target_qty"]) if it.get("target_qty") is not None else None,
                        0,
                        task_id,
                        it["item_id"],
                        now_s,
                    )

    if need_rewrite:
        _execute_write_items(db, gw, task_id, need_rewrite, now_s, reason_prefix="OMNISYNC:retry")

    with db.tx() as conn:
        db._recompute_task_locked(task_id, now_s)
        updated = dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())
    return updated
