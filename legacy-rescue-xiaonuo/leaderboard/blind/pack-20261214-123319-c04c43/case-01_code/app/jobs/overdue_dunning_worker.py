# -*- coding: utf-8 -*-
"""每日逾期账单违约金计提与欠费停机批处理执行器。"""
import sqlite3
from typing import Any, Dict
from app.domain.pricing import compute_late_fee_cents


def execute_daily_dunning_sweep(conn: sqlite3.Connection, as_of_iso: str) -> Dict[str, Any]:
    rows = conn.execute(
        """SELECT id, tenant_id, total_cents, paid_cents, late_fee_cents
           FROM invoices i WHERE status = 'OPEN' AND cycle_end < ?
             AND COALESCE(late_fee_cents, 0) = 0
             AND NOT EXISTS (
                 SELECT 1 FROM dispute_tickets d
                 WHERE d.invoice_id = i.id AND d.status = 'OPEN' AND d.freeze_auto_debit = 1
             )""",
        (as_of_iso,),
    ).fetchall()
    accrued = 0
    for r in rows:
        principal = max(0, int(r["total_cents"]) - int(r["paid_cents"] or 0))
        fee = compute_late_fee_cents(principal, is_overdue=True)
        if fee > 0:
            conn.execute(
                "UPDATE invoices SET late_fee_cents = ?, total_cents = total_cents + ?, updated_at = ? WHERE id = ?",
                (fee, fee, as_of_iso, r["id"]),
            )
            accrued += 1
    return {"scanned": len(rows), "late_fees_accrued": accrued}
