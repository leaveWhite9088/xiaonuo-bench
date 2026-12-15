# -*- coding: utf-8 -*-
"""广播域：``broadcaster`` —— 事件聚合 → 按仓/店合批 → 平台写入。

广播语义
--------
* 事件按「来源门店/仓」聚合净变动（同商品多笔增量净额累加）；
* 每个**活跃目标仓/店**收拢全部「非自身来源」的净变动，合并为一次批量读 + 一次批量写；
* 组合父商品严禁直写：按 ``ratio`` 展开为子商品增量净额（多父命中同一子商品累加不覆盖）；
* 缺映射的平台直接裁剪（计 ``skipped``，不算 ``failed``）；
* Stage 2：按平台白名单灰度、``dry_run``、dev 角色防写、单轮预算顺延（INC-03/04/05/06）。
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from . import mapping, store, tasks, util, writer
from .db import tx


def _expand_combos(
    deltas: dict[str, float], relations: dict[str, list[dict[str, Any]]]
) -> dict[str, float]:
    """组合父展开子：父商品增量按比例拆解为子商品增量；多父命中同一子商品净额累加。"""
    out: dict[str, float] = {}
    for barcode, delta in deltas.items():
        children = relations.get(barcode)
        if not children:
            out[barcode] = out.get(barcode, 0.0) + delta
            continue
        # 组合父商品严禁直接写入任何平台
        for rel in children:
            child = rel["child_barcode"]
            child_delta = delta * float(rel.get("ratio") or 1.0)
            out[child] = out.get(child, 0.0) + child_delta
    return {k: v for k, v in out.items() if abs(v) > 1e-9}


def broadcast(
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
        "events_queued": 0,
        "groups": 0,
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
    }
    rows = conn.execute(
        "SELECT * FROM events WHERE status = 'queued' ORDER BY id ASC"
    ).fetchall()
    stats["events_queued"] = len(rows)
    if not rows:
        stats["success"] = stats["written"]
        return stats

    relations = mapping.combo_relations(conn)
    mapping_index = mapping.mapping_by_barcode(conn)

    # ---- 1) 按「来源门店/仓」聚合净变动，并展开组合父 ----
    groups: dict[tuple[str, str], dict[str, float]] = {}
    for event in rows:
        key = (event["platform"], event["source_target"])
        bucket = groups.setdefault(key, {})
        barcode = event["barcode"]
        bucket[barcode] = bucket.get(barcode, 0.0) + util.as_float(event["delta"], 0.0)
    expanded_groups: list[tuple[str, str, dict[str, float]]] = []
    for (src_platform, src_target), deltas in groups.items():
        expanded = _expand_combos(deltas, relations)
        if expanded:
            expanded_groups.append((src_platform, src_target, expanded))
    stats["groups"] = len(expanded_groups)

    dry_run_global = bool(config.get("dry_run"))
    allowlist = store.allowed_barcodes(conn)
    started = time.monotonic()

    # ---- 2) 按平台 → 目标仓/店 合批 ----
    for platform in ("riverb", "swiftc", "cloudx"):
        targets = store.active_targets(conn, platform)
        if not targets:
            continue
        plan: list[tuple[dict[str, Any], dict[str, float]]] = []
        for target in targets:
            merged: dict[str, float] = {}
            for src_platform, src_target, deltas in expanded_groups:
                if src_platform == platform and src_target == target["target_code"]:
                    continue  # 来源目标本身已发生该变动，不重复再写
                for barcode, delta in deltas.items():
                    merged[barcode] = merged.get(barcode, 0.0) + delta
            merged = {b: d for b, d in merged.items() if abs(d) > 1e-9}
            if merged:
                plan.append((target, merged))
        if not plan:
            continue

        task_id = tasks.create_task(
            conn,
            type="broadcast",
            trigger=trigger,
            platform=platform,
            barcode=None,
            dry_run=dry_run_global,
            message=f"{platform} 广播：{len(plan)} 个目标",
            now=now,
        )
        stats["tasks"] += 1

        missing: dict[str, float] = {}
        for index, (target, merged) in enumerate(plan):
            # INC-05：单轮预算控制——超时后未跑完的目标按顺延收口
            if budget_sec is not None and (time.monotonic() - started) > float(budget_sec):
                stats["unrun"] += len(plan) - index
                stats["budgetHit"] = True
                break
            batch_rows: list[dict[str, Any]] = []
            for barcode, delta in merged.items():
                info = mapping_index.get(barcode, {}).get(platform)
                if not info:
                    missing[barcode] = missing.get(barcode, 0.0) + delta
                    continue
                batch_rows.append(
                    {
                        "barcode": barcode,
                        "sku_id": info.get("sku_id"),
                        "spu_id": info.get("spu_id"),
                        "delta": delta,
                    }
                )
            if not batch_rows:
                continue
            mode = "delta" if platform == "cloudx" else "abs"
            result = writer.perform_batch(
                conn,
                gw,
                task_id=task_id,
                platform=platform,
                target_code=target["target_code"],
                store_code=target.get("store_code"),
                warehouse_code=target.get("warehouse_code"),
                rows=batch_rows,
                mode=mode,
                dry_run_global=dry_run_global,
                allowlist=allowlist,
                now=now,
                stats=stats,
                role=role,
            )
            stats["items"] += result["written"] + result["dry"] + result["failed"] + result["skipped"] + result["batchSkipped"]

        # 缺映射的平台维度裁剪（计 skipped，不算 failed）
        for barcode, delta in missing.items():
            tasks.add_item(
                conn,
                task_id=task_id,
                platform=platform,
                store_code=None,
                warehouse_code=None,
                barcode=barcode,
                sku_id=None,
                delta=delta,
                target_qty=None,
                base_qty=None,
                status="skipped",
                reason="mapping_missing",
                dry_run=dry_run_global,
                batch_key=None,
                now=now,
            )
            stats["skipped"] += 1
            stats["items"] += 1

        status = tasks.recount(conn, task_id, now)
        tasks.set_task_message(conn, task_id, f"{platform} 广播完成（{status}）", now)

    # ---- 3) 事件出队（避免重复广播；失败明细走任务重试通道） ----
    with tx(conn):
        conn.execute("UPDATE events SET status = 'broadcast' WHERE status = 'queued'")
    stats["success"] = stats["written"]
    return stats
