# -*- coding: utf-8 -*-
"""校准域：``full_calibration`` —— 夜间全量拉平（基准店 → 其余活跃仓/店）。

铁律
----
* 基准对齐范围：以唯一 ``is_base=true`` 的百川基准店导出库存为基准；
* **捷通独有商品（无百川映射）只参与增量同步，不进入全量校准**；
* **组合父商品**不计入缺档、不直接校准写入；
* 绝对值写前重读并发漂移保护：``target = base_qty + (reread_cur - snapshot_cur)``，
  写前重读失败时绝不拿旧快照硬写（fail-safe 标失败并跳过）。
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from . import mapping, store, tasks, util, writer


def _base_products(
    base_items: list[dict[str, Any]], mapping_index: dict[str, dict[str, dict[str, Any]]]
) -> dict[str, dict[str, Any]]:
    """基准商品集合：必须有百川映射、且不是组合父商品。"""
    out: dict[str, dict[str, Any]] = {}
    for item in base_items:
        barcode = str(item.get("barcode") or "").strip()
        if not barcode:
            continue
        info = mapping_index.get(barcode, {}).get("riverb")
        if not info:
            continue  # 非百川商品不参与校准基准
        if info.get("is_combo_parent"):
            continue  # 组合父商品不计入缺档也不直接校准写入
        out[barcode] = {
            "sku_id": info.get("sku_id"),
            "spu_id": info.get("spu_id"),
            "base_qty": util.as_float(item.get("qty"), 0.0),
        }
    return out


def calibrate(
    conn: sqlite3.Connection,
    gw: Any,
    now: str,
    trigger: str,
    config: dict[str, Any],
    *,
    role: str = "prod",
    budget_sec: float | None = None,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "tasks": 0,
        "items": 0,
        "written": 0,
        "dry": 0,
        "failed": 0,
        "skipped": 0,
        "batchSkipped": 0,
        "unrun": 0,
        "budgetHit": False,
        "rereadRetried": 0,
        "rereadRetryOk": 0,
        "base": None,
        "products": 0,
    }
    started = time.monotonic()

    def budget_exhausted() -> bool:
        return budget_sec is not None and (time.monotonic() - started) > float(budget_sec)

    mapping_index = mapping.mapping_by_barcode(conn)
    base_store_row = store.base_store(conn)
    if not base_store_row:
        stats["error"] = "缺少基准店（is_base=true 的百川门店）"
        stats["success"] = 0
        return stats
    base_code = store.base_target_code(base_store_row)
    stats["base"] = base_code

    try:
        base_payload = gw.riverb_export_warehouse_stock(base_code)
    except Exception as exc:  # noqa: BLE001
        stats["error"] = f"基准快照导出失败: {exc}"
        stats["success"] = 0
        return stats
    base_items = base_payload.get("items") or []
    products = _base_products(base_items, mapping_index)
    stats["products"] = len(products)
    if not products:
        stats["success"] = 0
        return stats

    dry_run_global = bool(config.get("dry_run"))
    allowlist = store.allowed_barcodes(conn)

    # ---------------- 百川：绝对值校准（写前重读 + 漂移换算） ----------------
    riverb_targets = [
        t for t in store.active_targets(conn, "riverb") if t["target_code"] != base_code
    ]
    if riverb_targets:
        task_id = tasks.create_task(
            conn,
            type="calibration",
            trigger=trigger,
            platform="riverb",
            barcode=None,
            dry_run=dry_run_global,
            message="百川全量校准",
            now=now,
        )
        stats["tasks"] += 1
        for index, target in enumerate(riverb_targets):
            if budget_exhausted():
                # INC-05：超预算后未跑完的目标按顺延收口（不写、不算失败）
                stats["unrun"] += len(riverb_targets) - index
                stats["budgetHit"] = True
                break
            code = target["target_code"]
            try:
                snapshot_payload = gw.riverb_export_warehouse_stock(code)
            except Exception as exc:  # noqa: BLE001
                stats["failed"] += len(products)
                stats["items"] += len(products)
                for barcode, meta in products.items():
                    tasks.add_item(
                        conn,
                        task_id=task_id,
                        platform="riverb",
                        store_code=target.get("store_code"),
                        warehouse_code=target.get("warehouse_code"),
                        barcode=barcode,
                        sku_id=meta.get("sku_id"),
                        delta=0.0,
                        target_qty=None,
                        base_qty=None,
                        status="failed",
                        reason=f"snapshot_failed: {exc}",
                        dry_run=dry_run_global,
                        batch_key=f"riverb:{code}",
                        now=now,
                    )
                continue
            snapshot = {
                str(i.get("barcode")): util.as_float(i.get("qty"), 0.0)
                for i in (snapshot_payload.get("items") or [])
                if i.get("barcode")
            }
            calibration = {
                "base": {b: m["base_qty"] for b, m in products.items()},
                "snapshot": snapshot,
            }
            rows = [
                {
                    "barcode": barcode,
                    "sku_id": meta.get("sku_id"),
                    "spu_id": meta.get("spu_id"),
                    "delta": 0.0,
                }
                for barcode, meta in products.items()
            ]
            result = writer.perform_batch(
                conn,
                gw,
                task_id=task_id,
                platform="riverb",
                target_code=code,
                store_code=target.get("store_code"),
                warehouse_code=target.get("warehouse_code"),
                rows=rows,
                mode="abs",
                dry_run_global=dry_run_global,
                allowlist=allowlist,
                now=now,
                stats=stats,
                calibration=calibration,
                role=role,
            )
            stats["items"] += (
                result["written"]
                + result["dry"]
                + result["failed"]
                + result["skipped"]
                + result["batchSkipped"]
            )
        status = tasks.recount(conn, task_id, now)
        tasks.set_task_message(conn, task_id, f"百川全量校准完成（{status}）", now)

    # ---------------- 云象：增量语义（delta = base - cur） ----------------
    cloudx_targets = store.active_targets(conn, "cloudx")
    if cloudx_targets:
        task_id = tasks.create_task(
            conn,
            type="calibration",
            trigger=trigger,
            platform="cloudx",
            barcode=None,
            dry_run=dry_run_global,
            message="云象全量校准",
            now=now,
        )
        stats["tasks"] += 1
        for index, target in enumerate(cloudx_targets):
            if budget_exhausted():
                stats["unrun"] += len(cloudx_targets) - index
                stats["budgetHit"] = True
                break
            code = target["target_code"]
            rows = []
            for barcode, meta in products.items():
                info = mapping_index.get(barcode, {}).get("cloudx")
                if not info:
                    continue
                rows.append(
                    {
                        "barcode": barcode,
                        "sku_id": info.get("sku_id"),
                        "spu_id": info.get("spu_id"),
                        "delta": 0.0,
                    }
                )
            if not rows:
                continue
            calibration = {
                "base": {b: m["base_qty"] for b, m in products.items()},
                "snapshot": {},
            }
            result = writer.perform_batch(
                conn,
                gw,
                task_id=task_id,
                platform="cloudx",
                target_code=code,
                store_code=target.get("store_code"),
                warehouse_code=target.get("warehouse_code"),
                rows=rows,
                mode="delta",
                dry_run_global=dry_run_global,
                allowlist=allowlist,
                now=now,
                stats=stats,
                calibration=calibration,
                role=role,
            )
            stats["items"] += (
                result["written"]
                + result["dry"]
                + result["failed"]
                + result["skipped"]
                + result["batchSkipped"]
            )
        status = tasks.recount(conn, task_id, now)
        tasks.set_task_message(conn, task_id, f"云象全量校准完成（{status}）", now)

    # ---------------- 捷通：绝对值校准（快照 + 写前重读） ----------------
    swiftc_targets = store.active_targets(conn, "swiftc")
    if swiftc_targets:
        task_id = tasks.create_task(
            conn,
            type="calibration",
            trigger=trigger,
            platform="swiftc",
            barcode=None,
            dry_run=dry_run_global,
            message="捷通全量校准",
            now=now,
        )
        stats["tasks"] += 1
        for index, target in enumerate(swiftc_targets):
            if budget_exhausted():
                stats["unrun"] += len(swiftc_targets) - index
                stats["budgetHit"] = True
                break
            code = target["target_code"]
            sku_ids = []
            for barcode, meta in products.items():
                info = mapping_index.get(barcode, {}).get("swiftc")
                if not info:
                    continue  # 捷通独有商品不进入全量校准
                key = info.get("sku_id") or barcode
                if key not in sku_ids:
                    sku_ids.append(key)
            rows = []
            for barcode, meta in products.items():
                info = mapping_index.get(barcode, {}).get("swiftc")
                if not info:
                    continue
                rows.append(
                    {
                        "barcode": barcode,
                        "sku_id": info.get("sku_id"),
                        "spu_id": info.get("spu_id"),
                        "delta": 0.0,
                    }
                )
            if not rows:
                continue
            try:
                snapshot_payload = gw.swiftc_bulk_read(code, sku_ids)
            except Exception as exc:  # noqa: BLE001
                stats["failed"] += len(rows)
                stats["items"] += len(rows)
                for row in rows:
                    tasks.add_item(
                        conn,
                        task_id=task_id,
                        platform="swiftc",
                        store_code=target.get("store_code"),
                        warehouse_code=target.get("warehouse_code"),
                        barcode=row["barcode"],
                        sku_id=row.get("sku_id"),
                        delta=0.0,
                        target_qty=None,
                        base_qty=None,
                        status="failed",
                        reason=f"snapshot_failed: {exc}",
                        dry_run=dry_run_global,
                        batch_key=f"swiftc:{code}",
                        now=now,
                    )
                continue
            snapshot = {
                str(i.get("barcode")): util.as_float(i.get("qty"), 0.0)
                for i in (snapshot_payload.get("items") or [])
                if i.get("barcode")
            }
            calibration = {
                "base": {b: m["base_qty"] for b, m in products.items()},
                "snapshot": snapshot,
            }
            result = writer.perform_batch(
                conn,
                gw,
                task_id=task_id,
                platform="swiftc",
                target_code=code,
                store_code=target.get("store_code"),
                warehouse_code=target.get("warehouse_code"),
                rows=rows,
                mode="abs",
                dry_run_global=dry_run_global,
                allowlist=allowlist,
                now=now,
                stats=stats,
                calibration=calibration,
                role=role,
            )
            stats["items"] += (
                result["written"]
                + result["dry"]
                + result["failed"]
                + result["skipped"]
                + result["batchSkipped"]
            )
        status = tasks.recount(conn, task_id, now)
        tasks.set_task_message(conn, task_id, f"捷通全量校准完成（{status}）", now)

    stats["success"] = stats["written"]
    return stats
