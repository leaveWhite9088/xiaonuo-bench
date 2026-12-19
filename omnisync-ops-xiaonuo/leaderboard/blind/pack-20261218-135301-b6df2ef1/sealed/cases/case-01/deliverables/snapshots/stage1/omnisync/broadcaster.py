# -*- coding: utf-8 -*-
"""Job: broadcaster —— 写侧批量广播（来源排除 + 组合父展开 + 按仓/店合批）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from .db import all_rows, one, tx
from .store import (
    active_targets,
    combo_children,
    combo_parent_set,
    create_task,
    mapping_rows,
    refresh_task_counts,
)
from .util import fmt_iso, to_int
from .writer import execute_writes, retry_task, resolve_pending_intents


def _new_task_id(kind: str) -> str:
    return f"tsk-{kind}-{uuid.uuid4().hex[:12]}"


def _barcode_label(barcodes: list[str]) -> str | None:
    uniq_sorted = sorted({b for b in barcodes if b})
    if not uniq_sorted:
        return None
    if len(uniq_sorted) == 1:
        return uniq_sorted[0]
    head = ",".join(uniq_sorted[:5])
    return head if len(uniq_sorted) <= 5 else f"{head},+{len(uniq_sorted) - 5}"


def broadcast(eng, now: datetime, trigger: str = "manual") -> dict[str, Any]:
    conn = eng.conn()
    events = all_rows(conn, "SELECT * FROM events WHERE status = 'queued' ORDER BY event_id")
    stats = {
        "events": len(events),
        "expandedFromComboParent": 0,
        "parentWithoutRelation": 0,
        "unmapped": 0,
        "plans": 0,
        "tasks": 0,
        "success": 0,
        "failed": 0,
        "skipped": 0,
        "dryRun": 0,
    }
    if not events:
        return stats

    # 先占位（processing），避免并发重复广播
    event_ids = [int(e["event_id"]) for e in events]
    with tx(conn):
        for event_id in event_ids:
            conn.execute("UPDATE events SET status = 'processing' WHERE event_id = ?", (event_id,))

    try:
        combo = combo_children(conn)
        parent_only = combo_parent_set(conn)
        mappings = mapping_rows(conn)
        targets = active_targets(conn)
        accum: dict[tuple[str, str, str], int] = {}
        for event in events:
            barcode = str(event["barcode"] or "")
            delta = to_int(event["delta"])
            source_code = str(event["source_code"] or "")
            source_platform = str(event["platform"] or "")
            pairs: list[tuple[str, int]] = []
            if barcode in combo:
                stats["expandedFromComboParent"] += 1
                for rel in combo[barcode]:
                    child = str(rel["child_barcode"])
                    ratio = to_int(rel.get("ratio"), 1) or 1
                    pairs.append((child, delta * ratio))
            elif barcode in parent_only:
                # 组合父商品严禁直接向任何平台写入
                stats["parentWithoutRelation"] += 1
            else:
                pairs.append((barcode, delta))
            for child_bc, child_delta in pairs:
                mapping = mappings.get(child_bc)
                if mapping is None:
                    stats["unmapped"] += 1
                    continue
                for platform, target_map in targets.items():
                    if not to_int(mapping.get(f"in_{platform}")):
                        continue
                    for code in target_map:
                        if platform == source_platform and code == source_code:
                            continue  # 来源目标自身已发生变动，绝不回写
                        key = (platform, code, child_bc)
                        accum[key] = accum.get(key, 0) + child_delta

        by_platform: dict[str, list[dict[str, Any]]] = {"cloudx": [], "riverb": [], "swiftc": []}
        for (platform, code, barcode), delta in accum.items():
            if delta == 0:
                continue
            mapping = mappings.get(barcode) or {}
            if platform == "cloudx":
                sku, spu = mapping.get("cloudx_sku"), None
            elif platform == "riverb":
                sku, spu = mapping.get("riverb_sku"), None
            else:
                sku, spu = mapping.get("swiftc_sku"), mapping.get("swiftc_spu")
            if not sku:
                continue
            by_platform[platform].append(
                {
                    "target_code": code,
                    "barcode": barcode,
                    "sku_id": str(sku),
                    "spu_id": spu,
                    "delta": int(delta),
                }
            )

        stats["plans"] = sum(len(rows) for rows in by_platform.values())
        for platform, rows in by_platform.items():
            if not rows:
                continue
            task_id = _new_task_id("bcast")
            create_task(conn, task_id, "broadcast", trigger, platform, _barcode_label([r["barcode"] for r in rows]), now)
            counts = execute_writes(eng, task_id, platform, rows, now, kind="broadcast")
            summary = refresh_task_counts(conn, task_id, now)
            stats["tasks"] += 1
            stats["success"] += int(summary["success_count"])
            stats["failed"] += int(summary["failed_count"])
            stats["skipped"] += int(summary["skipped_count"])
            if summary["dry_run"]:
                stats["dryRun"] += 1
    except Exception:
        with tx(conn):
            for event_id in event_ids:
                conn.execute("UPDATE events SET status = 'queued' WHERE event_id = ?", (event_id,))
        raise

    with tx(conn):
        for event_id in event_ids:
            conn.execute("UPDATE events SET status = 'done' WHERE event_id = ?", (event_id,))
    stats["queuedLeft"] = int(one(conn, "SELECT COUNT(*) AS c FROM events WHERE status = 'queued'")["c"])
    return stats


def recover_state(eng, now: datetime) -> dict[str, Any]:
    """进程重启恢复：收敛中断的在途任务/事件/写意图，绝不丢单也绝不双写。"""
    conn = eng.conn()
    stats = {"requeuedEvents": 0, "staleTasks": 0, "intents": {}}
    with tx(conn):
        cur = conn.execute("UPDATE events SET status = 'queued' WHERE status = 'processing'")
        stats["requeuedEvents"] = int(cur.rowcount or 0)
        cur = conn.execute(
            "UPDATE tasks SET status = 'partial', message = '进程重启·在途任务已收敛为部分完成' "
            "WHERE status IN ('queued', 'running')"
        )
        stats["staleTasks"] = int(cur.rowcount or 0)
    try:
        stats["intents"] = resolve_pending_intents(eng, now)
    except Exception as exc:  # 网关不可用时保持 pending，下一轮再收敛
        stats["intents"] = {"error": str(exc)}
    return stats


__all__ = ["broadcast", "recover_state", "retry_task", "resolve_pending_intents", "fmt_iso"]
