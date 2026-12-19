# -*- coding: utf-8 -*-
"""逾期账单催收升级批处理任务。"""
import sqlite3
from typing import Any, Dict

from app.domain.dunning_engine import evaluate_overdue_portfolio
from app.domain.pricing import compute_late_fee_cents
from app.domain.reconcile import get_period_status
from app.repos.dunning_repo import has_active_dispute_freeze, reactivate_tenant_if_clear, upsert_dunning_case


def run_dunning_escalation_job(conn: sqlite3.Connection, as_of_iso: str) -> Dict[str, Any]:
    # 先对已结清全部逾期欠款（或仅剩争议冻结单）的已停机现代租户执行自动复机
    susp_rows = conn.execute("SELECT id FROM tenants WHERE status = 'SUSPENDED'").fetchall()
    reactivated_tenants = 0
    for sr in susp_rows:
        if reactivate_tenant_if_clear(conn, sr["id"], as_of_iso=as_of_iso):
            reactivated_tenants += 1

    rep = evaluate_overdue_portfolio(conn, as_of_iso=as_of_iso, persist_cases=True)
    suspended_tenants = 0
    late_fees_accrued = 0

    for item in rep["cases"]:
        inv_id = item["invoice_id"]
        tenant_id = item["tenant_id"]
        inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (inv_id,)).fetchone()
        if not inv or has_active_dispute_freeze(conn, inv_id):
            continue

        # 1. 在开放账期按未付本金单次计提 5% 逾期违约滞纳金（严禁复利累加）
        if (
            get_period_status(conn, inv["period_key"]) == "OPEN"
            and inv["currency_unit"] == "CENTS"
            and int(inv["late_fee_cents"] or 0) == 0
        ):
            unpaid_principal = max(
                0,
                int(inv["total_cents"] or 0) - int(inv["late_fee_cents"] or 0) - int(inv["paid_cents"] or 0),
            )
            fee = compute_late_fee_cents(unpaid_principal, is_overdue=True)
            if fee > 0:
                new_total = int(inv["total_cents"] or 0) + fee
                new_unpaid = max(0, new_total - int(inv["paid_cents"] or 0))
                conn.execute(
                    "UPDATE invoices SET late_fee_cents = ?, total_cents = ?, updated_at = ? WHERE id = ?",
                    (fee, new_total, as_of_iso, inv_id),
                )
                upsert_dunning_case(
                    conn,
                    {
                        "id": item["case_id"],
                        "tenant_id": tenant_id,
                        "invoice_id": inv_id,
                        "stage": item["stage"],
                        "overdue_days": item["overdue_days"],
                        "unpaid_cents": new_unpaid,
                        "last_notified_at": as_of_iso,
                        "status": "OPEN",
                        "updated_at": as_of_iso,
                    },
                )
                late_fees_accrued += 1

        # 2. 逾期超过 30 天（SUSPENDED 阶段）且未受授信豁免保护时，执行停机管控（老租户 ACTIVE_LEGACY 除外）
        if item["stage"] == "SUSPENDED" and int(item["effective_throttle_pct"]) >= 100:
            cur = conn.execute(
                "UPDATE tenants SET status = 'SUSPENDED' WHERE id = ? AND status = 'ACTIVE'",
                (tenant_id,),
            )
            conn.execute(
                "UPDATE subscriptions SET status = 'SUSPENDED' WHERE tenant_id = ? AND status = 'ACTIVE'",
                (tenant_id,),
            )
            suspended_tenants += cur.rowcount

    return {
        "evaluated_overdue_cases": rep["overdue_count"],
        "total_overdue_cents": rep["total_overdue_cents"],
        "late_fees_accrued": late_fees_accrued,
        "suspended_tenants": suspended_tenants,
        "reactivated_tenants": reactivated_tenants,
        "stage_distribution": rep["stage_distribution"],
    }
