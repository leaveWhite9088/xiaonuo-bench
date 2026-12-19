# -*- coding: utf-8 -*-
"""Job: full_calibration —— 夜间全量校准（基准对齐 + 写前重读漂移保护）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from gateway_sdk import GatewayError

from .db import one
from .store import active_targets, base_store, combo_parent_set, create_task, mapping_rows, refresh_task_counts
from .util import to_int
from .writer import execute_writes


def _sku_map(items: list[dict[str, Any]]) -> dict[str, int]:
    return {str(i.get("sku_id")): to_int(i.get("qty")) for i in items or []}


def full_calibration(eng, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    conn = eng.conn()
    stats: dict[str, Any] = {
        "targets": 0,
        "plans": 0,
        "tasks": 0,
        "success": 0,
        "failed": 0,
        "skipped": 0,
        "baseBarcodes": 0,
        "reasons": [],
    }
    base = base_store(conn)
    if base is None:
        stats["reasons"].append("未配置唯一百川基准店·跳过校准")
        return stats

    base_code = str(base["warehouse_code"] or base["store_code"])
    gw = eng.gw
    try:
        base_export = gw.riverb_export_warehouse_stock(base_code)
    except GatewayError as err:
        stats["reasons"].append(f"基准店库存导出失败: {err.message}")
        return stats

    mappings = mapping_rows(conn)
    parents = combo_parent_set(conn)
    base_qty: dict[str, int] = {}
    for item in base_export.get("items") or []:
        barcode = str(item.get("barcode") or "")
        if not barcode or barcode in parents:  # 组合父商品不参与校准
            continue
        base_qty[barcode] = to_int(item.get("qty"))
    stats["baseBarcodes"] = len(base_qty)
    if not base_qty:
        stats["reasons"].append("基准店无可校准商品")
        return stats

    targets = active_targets(conn)
    plans: dict[str, list[dict[str, Any]]] = {"cloudx": [], "riverb": [], "swiftc": []}

    # ------------------------------------------------------------ 百川（绝对值 + 漂移）
    for code in sorted(targets["riverb"]):
        if code == base_code:
            continue
        stats["targets"] += 1
        try:
            snapshot = _sku_map(gw.riverb_export_warehouse_stock(code).get("items"))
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
        pairs: list[tuple[str, str, int]] = []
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
            reread = _sku_map(gw.riverb_read_stock(code, [p[1] for p in pairs]).get("items"))
            read_error = None
        except GatewayError as err:
            reread, read_error = {}, err.message
        for barcode, sku, qty in pairs:
            if read_error is not None:
                plans["riverb"].append(
                    {
                        "target_code": code,
                        "barcode": barcode,
                        "sku_id": sku,
                        "delta": 0,
                        "fail_reason": f"写前重读失败·跳过写入: {read_error}",
                    }
                )
                continue
            cur = reread.get(sku)
            if cur is None:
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
            snapshot_cur = snapshot[sku]
            target_qty = qty + (cur - snapshot_cur)
            plans["riverb"].append(
                {
                    "target_code": code,
                    "barcode": barcode,
                    "sku_id": sku,
                    "delta": target_qty - cur,
                    "abs_target": target_qty,
                    "pre_qty": cur,
                }
            )

    # ------------------------------------------------------------ 云象（增量语义）
    for code in sorted(targets["cloudx"]):
        stats["targets"] += 1
        try:
            raw_items = list(gw.cloudx_read_stock(code).get("items") or [])
            cur_map = _sku_map(raw_items)
            by_barcode = {str(i.get("barcode")): to_int(i.get("qty")) for i in raw_items}
        except GatewayError:
            continue
        for barcode, qty in base_qty.items():
            mapping = mappings.get(barcode)
            if not mapping or not mapping.get("cloudx_sku"):
                continue
            sku = str(mapping["cloudx_sku"])
            cur = cur_map.get(sku)
            if cur is None:
                cur = by_barcode.get(barcode)
            if cur is None:
                continue
            plans["cloudx"].append(
                {
                    "target_code": code,
                    "barcode": barcode,
                    "sku_id": sku,
                    "delta": qty - cur,
                    "pre_qty": cur,
                }
            )

    # ------------------------------------------------------------ 捷通（绝对值 + 漂移）
    for code in sorted(targets["swiftc"]):
        stats["targets"] += 1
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
            snapshot = _sku_map(gw.swiftc_bulk_read(code, sku_ids).get("items"))
            reread = _sku_map(gw.swiftc_bulk_read(code, sku_ids).get("items"))
            read_error = None
        except GatewayError as err:
            snapshot, reread, read_error = {}, {}, err.message
        for barcode, sku, spu, qty in pairs:
            if read_error is not None:
                plans["swiftc"].append(
                    {
                        "target_code": code,
                        "barcode": barcode,
                        "sku_id": sku,
                        "spu_id": spu,
                        "delta": 0,
                        "fail_reason": f"写前重读失败·跳过写入: {read_error}",
                    }
                )
                continue
            if sku not in snapshot:
                continue  # 无档：写侧标 skipped
            cur = reread.get(sku)
            if cur is None:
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
            target_qty = qty + (cur - snapshot[sku])
            plans["swiftc"].append(
                {
                    "target_code": code,
                    "barcode": barcode,
                    "sku_id": sku,
                    "spu_id": spu,
                    "delta": target_qty - cur,
                    "abs_target": target_qty,
                    "pre_qty": cur,
                }
            )

    for platform, rows in plans.items():
        if not rows:
            continue
        stats["plans"] += len(rows)
        task_id = f"tsk-cal-{uuid.uuid4().hex[:12]}"
        barcodes = sorted({str(r["barcode"]) for r in rows})
        label = barcodes[0] if len(barcodes) == 1 else (",".join(barcodes[:5]) + (f",+{len(barcodes) - 5}" if len(barcodes) > 5 else ""))
        create_task(conn, task_id, "calibration", trigger, platform, label, now)
        execute_writes(eng, task_id, platform, rows, now, kind="calibration")
        summary = refresh_task_counts(conn, task_id, now)
        stats["tasks"] += 1
        stats["success"] += int(summary["success_count"])
        stats["failed"] += int(summary["failed_count"])
        stats["skipped"] += int(summary["skipped_count"])
    return stats


__all__ = ["full_calibration"]
