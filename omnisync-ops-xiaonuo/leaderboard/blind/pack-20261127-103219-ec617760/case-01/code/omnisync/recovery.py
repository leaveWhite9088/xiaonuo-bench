# -*- coding: utf-8 -*-
"""恢复域：未知写回执（504/超时）对账、中途崩溃重启自愈与任务重试。

核心语义：**绝不盲目重发导致库存双扣**。
重试前必须核对上游平台最新库存或流水是否已生效：
1. 写前重读到的当前库存 == 期望目标值 → 已生效，直接收口为成功并补齐 ``write_ledger(dry_run=0)``；
2. 或上游流水中存在我方写入回声（``omnisync_bot`` / ``OMNISYNC:`` 标记）→ 已生效；
3. 否则视为未生效，按当前库存重算目标值补写（收敛），绝不把待同步事件永久卡死。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from . import ledger, poll, tasks, util, writer
from .db import tx

EPS = 1e-6


def _read_one(gw: Any, platform: str, target_code: str, sku_id: str | None, barcode: str) -> float | None:
    items = []
    if platform == "riverb":
        payload = gw.riverb_read_stock(target_code, [sku_id or barcode])
        items = payload.get("items") or []
    elif platform == "swiftc":
        payload = gw.swiftc_bulk_read(target_code, [sku_id or barcode])
        items = payload.get("items") or []
    else:
        payload = gw.cloudx_read_stock(target_code)
        items = payload.get("items") or []
    for item in items:
        if str(item.get("barcode") or "") == barcode:
            return util.as_float(item.get("qty"), 0.0)
        if sku_id and str(item.get("sku_id") or "") == str(sku_id):
            return util.as_float(item.get("qty"), 0.0)
    return None


def upstream_echo_exists(
    gw: Any, platform: str, target_code: str, barcode: str, delta: float, now: str
) -> bool:
    """核对上游流水：是否存在我方写入的回声（已生效的直接收口为成功）。"""
    hard_end = util.iso(util.get_now())
    start = util.iso(util.get_now() - util.timedelta(days=2))
    try:
        if platform == "riverb":
            payload = gw.riverb_poll_flows(target_code, start, hard_end, page=1, page_size=100)
        elif platform == "cloudx":
            payload = gw.cloudx_poll_flows([target_code], start, hard_end, page=1, page_size=100)
        else:
            payload = gw.swiftc_poll_flows(
                [target_code], util.day_of(util.get_now() - util.timedelta(days=2)), util.day_of(util.get_now()), page=1, page_size=100
            )
    except Exception:
        return False
    for flow in payload.get("flows") or []:
        if str(flow.get("barcode") or "") != barcode:
            continue
        if not poll.is_platform_echo(platform, flow):
            continue
        amount = None
        if platform == "riverb":
            amount = util.as_float(flow.get("change_qty"), 0.0)
        elif platform == "cloudx":
            amount = util.as_float(flow.get("moving_cnt"), 0.0)
        else:
            amount = util.as_float(flow.get("change_num"), 0.0)
        if amount is None:
            continue
        if abs(abs(amount) - abs(delta)) <= EPS:
            return True
    return False


def _record_ledger_if_missing(
    conn: sqlite3.Connection,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    delta: float,
    target_qty: float | None,
    task_id: str | None,
    item_id: str | None,
    now: str,
) -> None:
    existing = conn.execute(
        "SELECT 1 FROM write_ledger WHERE item_id = ? AND dry_run = 0 LIMIT 1", (item_id,)
    ).fetchone()
    if existing:
        return
    ledger.record_write(
        conn,
        platform=platform,
        target_code=target_code,
        barcode=barcode,
        delta=delta,
        target_qty=target_qty,
        dry_run=False,
        task_id=task_id,
        item_id=item_id,
        now=now,
    )


def _rewrite(
    conn: sqlite3.Connection,
    gw: Any,
    *,
    intent: sqlite3.Row,
    item: sqlite3.Row,
    cur_qty: float,
    now: str,
    role: str = "prod",
) -> tuple[str, str]:
    """未生效 → 正常补写收敛（绝不丢单，也绝不双扣）。

    补写**就地更新原明细行与原在途意图**，不新建明细，保证一笔写入只对应一条明细。
    """
    platform = intent["platform"]
    target_code = intent["target_code"]
    delta = util.as_float(intent["delta"], 0.0)
    mode = "delta" if platform == "cloudx" else "abs"
    if mode == "abs":
        new_target = writer.clamp_and_round_qty(round(cur_qty + delta, 6))
    else:
        new_target = round(cur_qty + delta, 6)
    return writer.write_single(
        conn,
        gw,
        platform=platform,
        target_code=target_code,
        barcode=intent["barcode"],
        sku_id=intent["sku_id"],
        spu_id=None,
        delta=delta,
        target_qty=new_target,
        mode=mode,
        task_id=intent["task_id"],
        item_id=item["item_id"],
        intent_id=intent["id"],
        now=now,
        role=role,
    )


def reconcile_item(
    conn: sqlite3.Connection, gw: Any, item_id: str, now: str, role: str = "prod"
) -> tuple[str, str]:
    """对账并收敛单条明细；返回 ``(status, reason)``。"""
    item = conn.execute("SELECT * FROM task_items WHERE item_id = ?", (item_id,)).fetchone()
    if item is None:
        return "failed", "item_not_found"
    intent = ledger.intent_for_item(conn, item_id)
    if intent is None:
        # 无在途意图的失败明细（例如读失败）：直接按失败保留，交由人工或再次重试
        return item["status"], item["reason"] or "no_intent"

    platform = intent["platform"]
    target_code = intent["target_code"]
    barcode = intent["barcode"]
    delta = util.as_float(intent["delta"], 0.0)
    target_qty = intent["target_qty"]
    base_qty = intent["base_qty"]

    if intent["dry_run"]:
        with tx(conn):
            conn.execute(
                "UPDATE task_items SET status = 'skipped', reason = 'dry_run' WHERE item_id = ?", (item_id,)
            )
            conn.execute("UPDATE write_intent SET state = 'applied', updated_at = ? WHERE id = ?", (now, intent["id"]))
        return "skipped", "dry_run"

    expected = util.as_float(target_qty, 0.0)
    if platform == "cloudx" and base_qty is not None:
        expected = util.as_float(base_qty, 0.0) + delta

    cur_qty: float | None = None
    try:
        cur_qty = _read_one(gw, platform, target_code, intent["sku_id"], barcode)
    except Exception as exc:  # noqa: BLE001
        return "failed", f"reconcile_read_failed: {exc}"

    applied = False
    if cur_qty is not None and abs(cur_qty - expected) <= EPS:
        applied = True
    elif upstream_echo_exists(gw, platform, target_code, barcode, delta, now):
        applied = True

    if applied:
        with tx(conn):
            conn.execute(
                "UPDATE task_items SET status = 'success', reason = 'already_applied' WHERE item_id = ?",
                (item_id,),
            )
            conn.execute(
                "UPDATE write_intent SET state = 'applied', reason = 'already_applied', updated_at = ? WHERE id = ?",
                (now, intent["id"]),
            )
        _record_ledger_if_missing(
            conn,
            platform=platform,
            target_code=target_code,
            barcode=barcode,
            delta=delta,
            target_qty=target_qty,
            task_id=intent["task_id"],
            item_id=item_id,
            now=now,
        )
        return "success", "already_applied"

    if cur_qty is None:
        # 目标仓/店已无该 SKU 档案 → 跳过而非失败
        with tx(conn):
            conn.execute(
                "UPDATE task_items SET status = 'skipped', reason = 'no_archive' WHERE item_id = ?", (item_id,)
            )
            conn.execute("UPDATE write_intent SET state = 'applied', reason = 'no_archive', updated_at = ? WHERE id = ?", (now, intent["id"]))
        return "skipped", "no_archive"

    status, reason = _rewrite(conn, gw, intent=intent, item=item, cur_qty=cur_qty, now=now, role=role)
    if status == "success":
        with tx(conn):
            conn.execute(
                "UPDATE write_intent SET state = 'applied', reason = 'retry_applied', updated_at = ? WHERE id = ?",
                (now, intent["id"]),
            )
    return status, reason


def retry_task(conn: sqlite3.Connection, gw: Any, task_id: str, now: str, role: str = "prod") -> dict[str, Any]:
    """仅重试该任务下 ``status == 'failed'`` 的明细行。"""
    task = tasks.get_task(conn, task_id)
    if task is None:
        return {"task_id": task_id, "status": "not_found", "retried": 0, "success": 0, "failed": 0, "skipped": 0}
    items = conn.execute(
        "SELECT item_id FROM task_items WHERE task_id = ? AND status = 'failed' ORDER BY rowid ASC",
        (task_id,),
    ).fetchall()
    counts = {"retried": 0, "success": 0, "failed": 0, "skipped": 0}
    for row in items:
        status, _reason = reconcile_item(conn, gw, row["item_id"], now, role=role)
        counts["retried"] += 1
        if status in counts:
            counts[status] += 1
    status = tasks.recount(conn, task_id, now)
    tasks.set_task_message(conn, task_id, f"重试完成（{status}）", now)
    summary = tasks.task_to_dict(conn, tasks.get_task(conn, task_id))
    summary.update(counts)
    summary["status"] = status
    return summary


def recover_on_startup(conn: sqlite3.Connection, gw: Any, now: str, role: str = "prod") -> dict[str, Any]:
    """进程重启后收敛任何异常中断遗留的在途写入（零双写、零丢单）。"""
    stats = {"intents": 0, "applied": 0, "retried": 0, "failed": 0, "skipped": 0}
    intents = ledger.open_intents(conn)
    for intent in intents:
        stats["intents"] += 1
        item_id = intent["item_id"]
        if not item_id:
            with tx(conn):
                conn.execute(
                    "UPDATE write_intent SET state = 'failed', reason = 'orphan_intent', updated_at = ? WHERE id = ?",
                    (now, intent["id"]),
                )
            stats["failed"] += 1
            continue
        status, _reason = reconcile_item(conn, gw, item_id, now, role=role)
        if status == "success":
            stats["applied"] += 1
        elif status == "skipped":
            stats["skipped"] += 1
        else:
            stats["failed"] += 1
    # 任务头状态归集
    task_ids = conn.execute(
        "SELECT DISTINCT task_id FROM task_items WHERE status IN ('pending','inflight')"
    ).fetchall()
    for row in task_ids:
        if row["task_id"]:
            tasks.recount(conn, row["task_id"], now)
    return stats
