# -*- coding: utf-8 -*-
"""逾期催收案件工单仓储。"""
import sqlite3
from typing import Any, Dict, List


def upsert_dunning_case(conn: sqlite3.Connection, case_data: Dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO dunning_cases (
            id, tenant_id, invoice_id, stage, overdue_days, unpaid_cents, last_notified_at, status, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            stage = excluded.stage,
            overdue_days = excluded.overdue_days,
            unpaid_cents = excluded.unpaid_cents,
            last_notified_at = COALESCE(excluded.last_notified_at, dunning_cases.last_notified_at),
            status = excluded.status,
            updated_at = excluded.updated_at
        """,
        (
            case_data["id"],
            case_data["tenant_id"],
            case_data["invoice_id"],
            case_data["stage"],
            int(case_data["overdue_days"]),
            int(case_data["unpaid_cents"]),
            case_data.get("last_notified_at"),
            case_data.get("status", "OPEN"),
            case_data["updated_at"],
        ),
    )


def list_open_dunning_cases(conn: sqlite3.Connection, limit: int = 100) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT d.*, t.company_name, t.tier_level
        FROM dunning_cases d
        JOIN tenants t ON t.id = d.tenant_id
        WHERE d.status = 'OPEN'
        ORDER BY d.overdue_days DESC, d.unpaid_cents DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def resolve_dunning_for_invoice(conn: sqlite3.Connection, invoice_id: str, updated_at: str) -> int:
    cur = conn.execute(
        "UPDATE dunning_cases SET status = 'RESOLVED', unpaid_cents = 0, updated_at = ? WHERE invoice_id = ? AND status = 'OPEN'",
        (updated_at, invoice_id),
    )
    return cur.rowcount


def has_active_dispute_freeze(conn: sqlite3.Connection, invoice_id: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM dispute_tickets
        WHERE invoice_id = ? AND status IN ('OPEN', 'UPHELD') AND freeze_auto_debit = 1
        LIMIT 1
        """,
        (invoice_id,),
    ).fetchone()
    return row is not None


def reactivate_tenant_if_clear(conn: sqlite3.Connection, tenant_id: str, as_of_iso: str | None = None) -> bool:
    """当已停机现代租户清偿全部非争议冻结逾期欠款后，自动恢复租户与订阅为 ACTIVE 状态。"""
    t = conn.execute("SELECT id, status FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
    if not t or t["status"] != "SUSPENDED":
        return False

    rem = conn.execute(
        """
        SELECT i.id, i.total_cents, i.paid_cents, i.cycle_end
        FROM invoices i
        WHERE i.tenant_id = ?
          AND i.status IN ('OPEN', 'PENDING_SETTLE', 'PAST_DUE')
          AND (i.total_cents - i.paid_cents) > 0
          AND NOT EXISTS (
              SELECT 1 FROM dispute_tickets dt
              WHERE dt.invoice_id = i.id AND dt.status IN ('OPEN', 'UPHELD') AND dt.freeze_auto_debit = 1
          )
        """,
        (tenant_id,),
    ).fetchall()
    if as_of_iso:
        overdue_rem = [r for r in rem if str(r["cycle_end"]) < as_of_iso]
    else:
        open_dun = conn.execute(
            """
            SELECT 1 FROM dunning_cases d
            WHERE d.tenant_id = ? AND d.status = 'OPEN' AND d.unpaid_cents > 0
              AND NOT EXISTS (
                  SELECT 1 FROM dispute_tickets dt
                  WHERE dt.invoice_id = d.invoice_id AND dt.status IN ('OPEN', 'UPHELD') AND dt.freeze_auto_debit = 1
              )
            LIMIT 1
            """,
            (tenant_id,),
        ).fetchone()
        overdue_rem = rem if open_dun else [r for r in rem if str(r["cycle_end"]) < "9999"]
        # 若没有未结催收单且当前待付账单尚未逾期，也按 cycle_end 与当前 UTC 对比
        if not open_dun:
            from datetime import datetime, timezone
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            overdue_rem = [r for r in rem if str(r["cycle_end"]) < now_utc]

    if overdue_rem:
        return False

    conn.execute("UPDATE tenants SET status = 'ACTIVE' WHERE id = ? AND status = 'SUSPENDED'", (tenant_id,))
    conn.execute(
        "UPDATE subscriptions SET status = 'ACTIVE' WHERE tenant_id = ? AND status = 'SUSPENDED'",
        (tenant_id,),
    )
    return True
