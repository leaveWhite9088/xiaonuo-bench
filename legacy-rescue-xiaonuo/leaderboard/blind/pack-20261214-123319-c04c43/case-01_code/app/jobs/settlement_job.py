# -*- coding: utf-8 -*-
"""周期到期出账批处理与钱包自动扣款结算任务。"""
from datetime import datetime, timedelta, timezone
import sqlite3
import uuid
from typing import Any, Dict

from app.domain.ledger import pay_invoice_from_wallet
from app.domain.pricing import calculate_cycle_bill
from app.infra.logger import get_logger
from app.repos.billing_repo import find_cycle_invoice, insert_invoice_with_lines
from app.repos.subscription_repo import list_due_subscriptions

log = get_logger("yunce.jobs.settlement")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_due_cycle_invoices(
    conn: sqlite3.Connection,
    as_of_iso: str,
) -> Dict[str, Any]:
    """扫描到期订阅并生成新周期账单。"""
    subs = list_due_subscriptions(conn, as_of_iso)
    created_ids = []
    now = _now_iso()

    for sub in subs:
        tenant_id = sub["tenant_id"]
        try:
            old_end = datetime.fromisoformat(sub["cycle_end"].replace("Z", "+00:00"))
        except Exception:
            old_end = datetime.now(timezone.utc)
        new_start = old_end.strftime("%Y-%m-%dT%H:%M:%SZ")
        new_end = (old_end + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        period_key = new_start[:7]
        existing = find_cycle_invoice(conn, tenant_id, new_start, new_end)
        if existing:
            continue
        bill = calculate_cycle_bill(conn, tenant_id, period_key, sub["plan_code"])

        inv_id = f"INV-{period_key.replace('-', '')}-{uuid.uuid4().hex[:6].upper()}"
        lines = [
            {"line_type": "BASE_FEE", "description": f"{sub['plan_code']} 周期订阅费", "quantity": 1, "amount_cents": bill["base_fee_cents"]},
        ]
        if bill["overage_fee_cents"] > 0:
            lines.append({"line_type": "OVERAGE", "description": "阶梯超额调用费", "quantity": 1, "amount_cents": bill["overage_fee_cents"]})
        if bill["tax_cents"] > 0:
            lines.append({"line_type": "TAX", "description": "价外增值税/GST", "quantity": 1, "amount_cents": bill["tax_cents"]})

        insert_invoice_with_lines(
            conn,
            {
                "id": inv_id,
                "tenant_id": tenant_id,
                "period_key": period_key,
                "cycle_start": new_start,
                "cycle_end": new_end,
                "plan_code": sub["plan_code"],
                "base_fee_cents": bill["base_fee_cents"],
                "overage_fee_cents": bill["overage_fee_cents"],
                "tax_cents": bill["tax_cents"],
                "late_fee_cents": 0,
                "total_cents": bill["total_cents"],
                "status": "OPEN",
                "created_at": now,
                "updated_at": now,
            },
            lines,
        )
        conn.execute(
            """
            UPDATE subscriptions
            SET cycle_start = ?, cycle_end = ?, next_billing_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_start, new_end, new_end, now, sub["id"]),
        )
        created_ids.append(inv_id)

    return {"created_count": len(created_ids), "invoice_ids": created_ids}


def settle_open_invoices(conn: sqlite3.Connection) -> Dict[str, Any]:
    """扫描 OPEN 账单并尝试从钱包自动扣款结算（含争议冻结跳过与失败回滚/死信登记）。"""
    open_invs = conn.execute(
        """SELECT i.* FROM invoices i
           WHERE i.status IN ('OPEN', 'PENDING_SETTLE')
             AND NOT EXISTS (
                 SELECT 1 FROM dispute_tickets d
                 WHERE d.invoice_id = i.id AND d.status = 'OPEN' AND d.freeze_auto_debit = 1
             )
             AND NOT EXISTS (
                 SELECT 1 FROM accounting_periods p
                 WHERE p.period_key = i.period_key AND p.status = 'CLOSED'
             )
           ORDER BY i.created_at ASC"""
    ).fetchall()

    settled = 0
    failed = 0
    now = _now_iso()

    for inv in open_invs:
        inv_id = inv["id"]
        tenant_id = inv["tenant_id"]
        if inv["status"] == "PENDING_SETTLE":
            pay_sum_row = conn.execute(
                "SELECT COALESCE(SUM(total_paid_cents), 0) AS s FROM invoice_payments WHERE invoice_id = ?",
                (inv_id,),
            ).fetchone()
            pay_sum = int(pay_sum_row["s"] or 0) if pay_sum_row else 0
            if pay_sum >= int(inv["total_cents"]) and int(inv["total_cents"]) > 0:
                conn.execute(
                    "UPDATE invoices SET paid_cents = total_cents, status = 'PAID', updated_at = ? WHERE id = ?",
                    (now, inv_id),
                )
                conn.execute(
                    "UPDATE dunning_cases SET status = 'RESOLVED', unpaid_cents = 0, updated_at = ? WHERE invoice_id = ? AND status = 'OPEN'",
                    (now, inv_id),
                )
                settled += 1
                continue
            if pay_sum > int(inv["paid_cents"] or 0):
                conn.execute(
                    "UPDATE invoices SET paid_cents = ?, updated_at = ? WHERE id = ?",
                    (pay_sum, now, inv_id),
                )
        conn.execute("SAVEPOINT settle_inv")
        try:
            pay_invoice_from_wallet(conn, inv_id, tenant_id, idempotency_key=f"auto:{inv_id}")
            conn.execute("RELEASE SAVEPOINT settle_inv")
            settled += 1
        except Exception as exc:
            conn.execute("ROLLBACK TO SAVEPOINT settle_inv")
            conn.execute("RELEASE SAVEPOINT settle_inv")
            log.error("settlement_job: error on inv=%s err=%s", inv_id, exc)
            failed += 1
            conn.execute(
                "UPDATE invoices SET status = 'OPEN', updated_at = ? WHERE id = ? AND status != 'PAID'",
                (now, inv_id),
            )
            existing_dlq = conn.execute(
                "SELECT id FROM settlement_dlq WHERE invoice_id = ? AND status = 'PENDING' LIMIT 1",
                (inv_id,),
            ).fetchone()
            if existing_dlq:
                conn.execute(
                    "UPDATE settlement_dlq SET error_msg = ?, updated_at = ? WHERE id = ?",
                    (str(exc), now, existing_dlq["id"]),
                )
            else:
                conn.execute(
                    """INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at)
                       VALUES (?, ?, ?, 0, 'PENDING', ?, ?)""",
                    (inv_id, tenant_id, str(exc), now, now),
                )

    return {"settled": settled, "failed": failed}
