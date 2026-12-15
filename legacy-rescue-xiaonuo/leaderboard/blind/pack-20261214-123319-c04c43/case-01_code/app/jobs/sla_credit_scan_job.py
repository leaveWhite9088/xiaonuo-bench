# -*- coding: utf-8 -*-
"""SLA 月度服务可用性赔付巡检任务。"""
from datetime import datetime, timezone
import sqlite3
from typing import Any, Dict

from app.domain.sla_calculator import compute_sla_breach_credit
from app.infra.config import PLANS


def run_sla_credit_scan_job(conn: sqlite3.Connection, period_key: str) -> Dict[str, Any]:
    import uuid

    rows = conn.execute(
        "SELECT * FROM sla_credit_claims WHERE period_key = ? AND status IN ('REPORTED', 'EVALUATED')",
        (period_key,),
    ).fetchall()
    evaluated = 0
    issued_notes = 0
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in rows:
        sub = conn.execute(
            "SELECT plan_code FROM subscriptions WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT 1",
            (r["tenant_id"],),
        ).fetchone()
        p_code = sub["plan_code"] if sub else "STARTER"
        base_fee = int(PLANS.get(p_code, PLANS["STARTER"])["monthly_fee_cents"])
        res = compute_sla_breach_credit(p_code, base_fee, int(r["observed_uptime_bps"]))
        credit_cents = int(res["credit_cents"])
        existing_note = None
        if credit_cents > 0:
            existing_note = conn.execute(
                """SELECT id, credit_cents FROM credit_notes
                   WHERE tenant_id = ? AND source_invoice_id = ? LIMIT 1""",
                (r["tenant_id"], f"SLA:{period_key}"),
            ).fetchone()
        if existing_note:
            # 重复巡检幂等：保留既有理赔单与已发放贷项通知单，不重复入账
            conn.execute(
                "UPDATE sla_credit_claims SET credit_cents = ?, promised_uptime_bps = ?, status = 'CREDITED', created_at = ? WHERE id = ?",
                (int(existing_note["credit_cents"] or credit_cents), int(res["promised_uptime_bps"]), now, r["id"]),
            )
            evaluated += 1
            continue
        new_status = "CREDITED" if credit_cents > 0 else "MEETS_SLA"
        conn.execute(
            "UPDATE sla_credit_claims SET credit_cents = ?, promised_uptime_bps = ?, status = ?, created_at = ? WHERE id = ?",
            (credit_cents, int(res["promised_uptime_bps"]), new_status, now, r["id"]),
        )
        if credit_cents > 0:
            cn_id = f"cn_sla_{uuid.uuid4().hex[:10]}"
            conn.execute(
                """INSERT INTO credit_notes (id, tenant_id, source_invoice_id, credit_cents, remaining_cents, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'ISSUED', ?)""",
                (cn_id, r["tenant_id"], f"SLA:{period_key}", credit_cents, credit_cents, now),
            )
            issued_notes += 1
        evaluated += 1
    return {"period_key": period_key, "evaluated_claims": evaluated, "issued_credit_notes": issued_notes}
