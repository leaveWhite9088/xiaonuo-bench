# -*- coding: utf-8 -*-
"""每日逾期账单违约金计提与欠费停机批处理执行器。"""
import sqlite3
from typing import Any, Dict
from app.domain.pricing import compute_late_fee_cents


def execute_daily_dunning_sweep(conn: sqlite3.Connection, as_of_iso: str) -> Dict[str, Any]:
    rows = conn.execute(
        """
        SELECT i.id, i.tenant_id, i.total_cents, i.paid_cents, i.late_fee_cents, i.period_key
        FROM invoices i
        LEFT JOIN accounting_periods ap ON ap.period_key = i.period_key
        WHERE i.status = 'OPEN'
          AND i.cycle_end < ?
          AND COALESCE(ap.status, 'OPEN') = 'OPEN'
          AND COALESCE(i.late_fee_cents, 0) = 0
          AND NOT EXISTS (
              SELECT 1 FROM dispute_tickets dt
              WHERE dt.invoice_id = i.id AND dt.status IN ('OPEN', 'UPHELD') AND dt.freeze_auto_debit = 1
          )
        """,
        (as_of_iso,),
    ).fetchall()
    accrued = 0
    for r in rows:
        unpaid_principal = max(0, int(r["total_cents"] or 0) - int(r["late_fee_cents"] or 0) - int(r["paid_cents"] or 0))
        fee = compute_late_fee_cents(unpaid_principal, is_overdue=True)
        if fee > 0:
            conn.execute(
                "UPDATE invoices SET late_fee_cents = ?, total_cents = total_cents + ?, updated_at = ? WHERE id = ?",
                (fee, fee, as_of_iso, r["id"]),
            )
            accrued += 1
    return {"scanned": len(rows), "late_fees_accrued": accrued}
