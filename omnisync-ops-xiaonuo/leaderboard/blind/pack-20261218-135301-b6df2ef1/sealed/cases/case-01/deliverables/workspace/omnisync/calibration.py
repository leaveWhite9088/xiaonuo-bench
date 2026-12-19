# -*- coding: utf-8 -*-
"""Job: full_calibration —— 夜间全量校准（基准对齐 + 写前重读漂移保护）。

Stage 2 热修要点：
- INC-03：百川批次/效期商品动态跳过（不计失败）、目标数量 Decimal 精确漂移换算后钳制舍入；
- INC-05：写前重读对瞬态通道抖动有界重试（默认 2 次），结构/鉴权/业务错误零重试立即判败；
  支持 `budget_sec` 超预算安全刹车（未跑完目标顺延计入 unrun）；
- INC-06：统计键每轮完整重置，杜绝 budgetHit / 旧轮次冗余键跨轮残留。
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from gateway_sdk import GatewayError

from .db import one
from .store import active_targets, base_store, combo_parent_set, create_task, mapping_rows, refresh_task_counts
from .util import to_int
from .writer import execute_writes, read_current

RETRYABLE_STATUS = {500, 502, 503, 504, 599}
RETRYABLE_WORDS = ("timeout", "timed out", "超时", "playwright", "connecterror", "connection reset", "temporarily")


def _retryable(err: GatewayError) -> bool:
    status = to_int(getattr(err, "status", 0))
    if status in RETRYABLE_STATUS or str(getattr(err, "kind", "")) == "transient":
        return True
    message = str(getattr(err, "message", "")).lower()
    return any(word in message for word in RETRYABLE_WORDS)


def _reread(eng, platform: str, target_code: str, sku_ids: list[str], stats: dict[str, Any]):
    """写前重读：瞬态通道故障有界重试，结构/鉴权/业务错误零重试。"""
    max_retry = eng.settings.reread_max_retry
    attempt = 0
    while True:
        try:
            records, failures = read_current(eng, platform, target_code, sku_ids)
            if attempt > 0:
                stats["rereadRetryOk"] += 1
            return records, failures
        except GatewayError as err:
            if attempt >= max_retry or not _retryable(err):
                raise
            attempt += 1
            stats["rereadRetried"] += 1
            time.sleep(0.02)


def full_calibration(eng, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    conn = eng.conn()
    stats: dict[str, Any] = {
        "targets": 0,
        "plans": 0,
        "tasks": 0,
        "written": 0,
        "dry": 0,
        "failed": 0,
        "skipped": 0,
        "batchSkipped": 0,
        "baseMissing": 0,
        "rereadRetried": 0,
        "rereadRetryOk": 0,
        "unrun": 0,
        "budgetHit": False,
        "baseBarcodes": 0,
        "reasons": [],
    }
    base = base_store(conn)
    if base is None:
        stats["reasons"].append("未配置唯一百川基准店·跳过校准")
        return stats

    budget = eng.job_budget()
    started = time.monotonic()

    base_code = str(base["warehouse_code"] or base["store_code"])
    gw = eng.gw
    try:
        base_export = gw.riverb_export_warehouse_stock(base_code)
    except GatewayError as err:
        stats["reasons"].append(f"基准店库存导出失败: {err.message}")
        return stats

    mappings = mapping_rows(conn)
    parents = combo_parent_set(conn)
    base_qty: dict[str, Decimal] = {}
    base_batch: dict[str, bool] = {}
    for item in base_export.get("items") or []:
        barcode = str(item.get("barcode") or "")
        if not barcode or barcode in parents:  # 组合父商品不参与校准
            continue
        base_qty[barcode] = Decimal(str(item.get("qty", 0)))
    stats["baseBarcodes"] = len(base_qty)
    if not base_qty:
        stats["reasons"].append("基准店无可校准商品")
        return stats

    targets = active_targets(conn)
    plans: dict[str, list[dict[str, Any]]] = {"cloudx": [], "riverb": [], "swiftc": []}

    def over_budget() -> bool:
        return budget is not None and (time.monotonic() - started) >= float(budget)

    # ------------------------------------------------------------ 百川（绝对值 + 漂移）
    for code in sorted(targets["riverb"]):
        if code == base_code:
            continue
        stats["targets"] += 1
        if over_budget():
            stats["unrun"] += 1
            continue
        try:
            snapshot_items = list(gw.riverb_export_warehouse_stock(code).get("items") or [])
            snapshot = {str(i.get("sku_id")): Decimal(str(i.get("qty", 0))) for i in snapshot_items}
        except GatewayError as err:
            for barcode in base_qty:
                mapping = mappings.get(barcode)
                if not mapping or not mapping.get("riverb_sku"):
                    continue
                plans["riverb"].append(
                    {
                        "target_code": code,
                        "barcode": barcode,
                        "sku_id": str(mapping["riverb_sku"]),
                        "delta": 0,
                        "fail_reason": f"校准快照导出失败·跳过写入: {err.message}",
                    }
                )
            continue
        pairs: list[tuple[str, str, Decimal]] = []
        for barcode, qty in base_qty.items():
            mapping = mappings.get(barcode)
            if not mapping or not mapping.get("riverb_sku"):
                continue
            sku = str(mapping["riverb_sku"])
            if sku not in snapshot:
                continue  # 目标仓无档：交给写侧标 skipped，不算 failed
            pairs.append((barcode, sku, qty))
        if not pairs:
            continue
        try:
            records, failures = _reread(eng, "riverb", code, [p[1] for p in pairs], stats)
            read_error = None
        except GatewayError as err:
            records, failures = {}, {}
            read_error = f"写前重读失败·跳过写入: {err.message}"
        for barcode, sku, qty in pairs:
            if read_error is not None:
                plans["riverb"].append(
                    {"target_code": code, "barcode": barcode, "sku_id": sku, "delta": 0, "fail_reason": read_error}
                )
                continue
            if sku in failures:
                plans["riverb"].append(
                    {"target_code": code, "barcode": barcode, "sku_id": sku, "delta": 0, "fail_reason": failures[sku]}
                )
                continue
            rec = records.get(sku)
            if rec is None:
                plans["riverb"].append(
                    {
                        "target_code": code,
                        "barcode": barcode,
                        "sku_id": sku,
                        "delta": 0,
                        "fail_reason": "写前重读失败·无回读数据，跳过写入",
                    }
                )
                continue
            if rec["is_batch_managed"]:
                plans["riverb"].append(
                    {"target_code": code, "barcode": barcode, "sku_id": sku, "delta": 0, "batch_skip": True}
                )
                continue
            cur = Decimal(str(rec["qty"]))
            snapshot_cur = snapshot[sku]
            target_qty = qty + (cur - snapshot_cur)  # Decimal 精确漂移换算
            plans["riverb"].append(
                {
                    "target_code": code,
                    "barcode": barcode,
                    "sku_id": sku,
                    "delta": int(target_qty - cur),
                    "abs_target": target_qty,
                    "pre_qty": int(cur),
                }
            )

    # ------------------------------------------------------------ 云象（增量语义）
    for code in sorted(targets["cloudx"]):
        stats["targets"] += 1
        if over_budget():
            stats["unrun"] += 1
            continue
        try:
            records, _failures = read_current(eng, "cloudx", code, [])
        except GatewayError:
            continue
        for barcode, qty in base_qty.items():
            mapping = mappings.get(barcode)
            if not mapping or not mapping.get("cloudx_sku"):
                continue
            sku = str(mapping["cloudx_sku"])
            rec = records.get(sku) or records.get(f"bc:{barcode}")
            if rec is None:
                continue
            cur = Decimal(str(rec["qty"]))
            plans["cloudx"].append(
                {
                    "target_code": code,
                    "barcode": barcode,
                    "sku_id": sku,
                    "delta": int(qty - cur),
                    "pre_qty": int(cur),
                }
            )

    # ------------------------------------------------------------ 捷通（绝对值 + 漂移）
    for code in sorted(targets["swiftc"]):
        stats["targets"] += 1
        if over_budget():
            stats["unrun"] += 1
            continue
        pairs = []
        for barcode, qty in base_qty.items():
            mapping = mappings.get(barcode)
            if not mapping or not mapping.get("swiftc_sku"):
                continue
            pairs.append((barcode, str(mapping["swiftc_sku"]), mapping.get("swiftc_spu"), qty))
        if not pairs:
            continue
        sku_ids = [p[1] for p in pairs]
        try:
            snapshot_items = list(gw.swiftc_bulk_read(code, sku_ids, page_size=min(50, len(sku_ids))).get("items") or [])
            snapshot = {str(i.get("sku_id")): Decimal(str(i.get("qty", 0))) for i in snapshot_items}
            records, failures = _reread(eng, "swiftc", code, sku_ids, stats)
            read_error = None
        except GatewayError as err:
            snapshot, records, failures = {}, {}, {}
            read_error = f"写前重读失败·跳过写入: {err.message}"
        for barcode, sku, spu, qty in pairs:
            if read_error is not None:
                plans["swiftc"].append(
                    {
                        "target_code": code,
                        "barcode": barcode,
                        "sku_id": sku,
                        "spu_id": spu,
                        "delta": 0,
                        "fail_reason": read_error,
                    }
                )
                continue
            if sku in failures:
                plans["swiftc"].append(
                    {"target_code": code, "barcode": barcode, "sku_id": sku, "spu_id": spu, "delta": 0, "fail_reason": failures[sku]}
                )
                continue
            if sku not in snapshot:
                continue  # 无档：写侧标 skipped
            rec = records.get(sku)
            if rec is None:
                plans["swiftc"].append(
                    {
                        "target_code": code,
                        "barcode": barcode,
                        "sku_id": sku,
                        "spu_id": spu,
                        "delta": 0,
                        "fail_reason": "写前重读失败·无回读数据，跳过写入",
                    }
                )
                continue
            cur = Decimal(str(rec["qty"]))
            target_qty = qty + (cur - snapshot[sku])
            plans["swiftc"].append(
                {
                    "target_code": code,
                    "barcode": barcode,
                    "sku_id": sku,
                    "spu_id": spu,
                    "delta": int(target_qty - cur),
                    "abs_target": target_qty,
                    "pre_qty": int(cur),
                }
            )

    stats["budgetHit"] = stats["unrun"] > 0
    for platform, rows in plans.items():
        if not rows:
            continue
        stats["plans"] += len(rows)
        task_id = f"tsk-cal-{uuid.uuid4().hex[:12]}"
        barcodes = sorted({str(r["barcode"]) for r in rows})
        label = barcodes[0] if len(barcodes) == 1 else (",".join(barcodes[:5]) + (f",+{len(barcodes) - 5}" if len(barcodes) > 5 else ""))
        create_task(conn, task_id, "calibration", trigger, platform, label, now)
        counts = execute_writes(eng, task_id, platform, rows, now, kind="calibration")
        refresh_task_counts(conn, task_id, now)
        stats["tasks"] += 1
        for key in ("written", "dry", "failed", "skipped", "batchSkipped"):
            stats[key] += int(counts.get(key, 0))
    return stats


__all__ = ["full_calibration"]
