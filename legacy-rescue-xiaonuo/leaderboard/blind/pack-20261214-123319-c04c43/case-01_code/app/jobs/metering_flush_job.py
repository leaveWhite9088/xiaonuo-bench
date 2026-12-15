# -*- coding: utf-8 -*-
"""异步用量缓冲刷盘任务：将 usage_events 聚合进 usage_summaries。"""
from datetime import datetime, timezone
import sqlite3
from typing import Any, Dict

from app.compat.v1_v2_bridge import resolve_flush_plan_code
from app.infra.logger import get_logger

log = get_logger("yunce.jobs.metering")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def flush_usage_events(conn: sqlite3.Connection) -> Dict[str, Any]:
    """将未刷盘的用量事件聚合并写入 usage_summaries。"""
    events = conn.execute(
        "SELECT * FROM usage_events WHERE flushed = 0 ORDER BY occurred_at ASC"
    ).fetchall()
    if not events:
        return {"flushed_events": 0, "total_quantity": 0}

    now = _now_iso()
    flushed_count = 0
    total_qty = 0

    from app.utils.date_windows import parse_iso_utc
    open_row = conn.execute(
        "SELECT period_key FROM accounting_periods WHERE status = 'OPEN' ORDER BY period_key DESC LIMIT 1"
    ).fetchone()
    current_open_period = str(open_row["period_key"]) if open_row else None

    for ev in events:
        tenant_id = ev["tenant_id"]
        qty = int(ev["quantity"])
        if qty <= 0:
            conn.execute("UPDATE usage_events SET flushed = 1 WHERE id = ?", (ev["id"],))
            continue
        # 统一按事件发生时间 UTC 归属账期
        try:
            occurred_utc = parse_iso_utc(str(ev["occurred_at"] or "")).strftime("%Y-%m-%dT%H:%M:%SZ")
            natural_period = occurred_utc[:7]
        except Exception:
            occurred_utc = str(ev["occurred_at"] or "")
            natural_period = str(ev["period_key"])
        period_row = conn.execute(
            "SELECT status FROM accounting_periods WHERE period_key = ?", (natural_period,)
        ).fetchone()
        if period_row is not None and period_row["status"] == "CLOSED":
            period_key = current_open_period or natural_period
        else:
            period_key = natural_period or str(ev["period_key"])

        plan_code = resolve_flush_plan_code(conn, ev)
        conn.execute(
            """
            INSERT INTO usage_summaries (tenant_id, period_key, plan_code, total_quantity, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, period_key, plan_code) DO UPDATE SET
                total_quantity = usage_summaries.total_quantity + excluded.total_quantity,
                updated_at = excluded.updated_at
            """,
            (tenant_id, period_key, plan_code, qty, now),
        )
        conn.execute("UPDATE usage_events SET flushed = 1 WHERE id = ?", (ev["id"],))
        flushed_count += 1
        total_qty += qty

    log.info("metering_flush: flushed %d events, total_qty=%d", flushed_count, total_qty)
    return {"flushed_events": flushed_count, "total_quantity": total_qty}
