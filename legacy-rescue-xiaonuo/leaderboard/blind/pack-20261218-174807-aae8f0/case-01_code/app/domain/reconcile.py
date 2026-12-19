# -*- coding: utf-8 -*-
"""账期关账、总账生成、对账核验与账单重算引擎。"""
from datetime import datetime, timezone
import sqlite3
import uuid
from typing import Any, Dict

from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.pricing import calculate_cycle_bill
from app.infra.db import parse_legacy_amount_cents
from app.repos.billing_repo import get_invoice


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_period_status(conn: sqlite3.Connection, period_key: str) -> str:
    row = conn.execute(
        "SELECT status FROM accounting_periods WHERE period_key = ?",
        (period_key,),
    ).fetchone()
    return row["status"] if row else "OPEN"


def close_accounting_period(
    conn: sqlite3.Connection,
    period_key: str,
    actor: str = "admin",
) -> Dict[str, Any]:
    status = get_period_status(conn, period_key)
    if status == "CLOSED":
        raise ValueError(f"账期 {period_key} 已经关账")

    rows = conn.execute(
        "SELECT * FROM invoices WHERE period_key = ? AND status != 'VOID'",
        (period_key,),
    ).fetchall()
    archived_total = sum(parse_legacy_amount_cents(dict(r), "total_cents") for r in rows)
    now = _now_iso()

    conn.execute(
        """
        INSERT INTO accounting_periods (period_key, status, closed_at, closed_by, archived_total_cents)
        VALUES (?, 'CLOSED', ?, ?, ?)
        ON CONFLICT(period_key) DO UPDATE SET
            status = 'CLOSED',
            closed_at = excluded.closed_at,
            closed_by = excluded.closed_by,
            archived_total_cents = excluded.archived_total_cents
        """,
        (period_key, now, actor, archived_total),
    )
    gl_summary = generate_gl_entries_for_period(conn, period_key)
    conn.execute(
        """
        INSERT INTO audit_logs (actor, action, target_id, detail, created_at)
        VALUES (?, 'CLOSE_PERIOD', ?, ?, ?)
        """,
        (actor, period_key, f"archived_total_cents={archived_total}, gl_entries={gl_summary['entry_count']}", now),
    )
    return {
        "period_key": period_key,
        "status": "CLOSED",
        "archived_total_cents": archived_total,
        "gl_balanced": gl_summary["balanced"],
        "closed_at": now,
    }


def recalculate_invoice_for_period(
    conn: sqlite3.Connection,
    invoice_id: str,
    actor: str = "system",
) -> Dict[str, Any]:
    """根据当期最新汇总重算账单各项金额；已封账期严禁原位覆盖，自动生成当前开放期跨期调账单。"""
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise ValueError(f"Invoice not found: {invoice_id}")

    bill = calculate_cycle_bill(conn, inv["tenant_id"], inv["period_key"], inv["plan_code"])
    new_total = bill["total_cents"] + int(inv["late_fee_cents"])
    now = _now_iso()

    if get_period_status(conn, inv["period_key"]) == "CLOSED":
        open_row = conn.execute(
            "SELECT period_key FROM accounting_periods WHERE status = 'OPEN' ORDER BY period_key DESC LIMIT 1"
        ).fetchone()
        applied_period = open_row["period_key"] if open_row else "2026-11"
        old_total = parse_legacy_amount_cents(dict(inv), "total_cents")
        delta = new_total - old_total
        adj_id = f"adj_{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO billing_adjustments
                (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key,
                 adjustment_type, delta_cents, reason, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'RECALC_DELTA', ?, ?, 'PENDING', ?)
            """,
            (adj_id, inv["tenant_id"], invoice_id, inv["period_key"], applied_period, delta, f"封账期 {inv['period_key']} 重算差额跨期调整", now),
        )
        conn.execute(
            "INSERT INTO audit_logs (actor, action, target_id, detail, created_at) VALUES (?, 'CREATE_CLOSED_RECALC_ADJ', ?, ?, ?)",
            (actor, invoice_id, f"adj={adj_id}, target_period={inv['period_key']}, applied_period={applied_period}, delta={delta}", now),
        )
        return {
            "invoice_id": invoice_id,
            "period_key": inv["period_key"],
            "mode": "CROSS_PERIOD_ADJUSTMENT",
            "adjustment_id": adj_id,
            "applied_period_key": applied_period,
            "delta_cents": delta,
        }

    conn.execute(
        """
        UPDATE invoices
        SET base_fee_cents = ?, overage_fee_cents = ?, tax_cents = ?, total_cents = ?, updated_at = ?
        WHERE id = ?
        """,
        (bill["base_fee_cents"], bill["overage_fee_cents"], bill["tax_cents"], new_total, now, invoice_id),
    )
    conn.execute(
        "INSERT INTO audit_logs (actor, action, target_id, detail, created_at) VALUES (?, 'RECALC_INVOICE', ?, ?, ?)",
        (actor, invoice_id, f"period={inv['period_key']}, new_total={new_total}", now),
    )
    return {
        "invoice_id": invoice_id,
        "period_key": inv["period_key"],
        "mode": "DIRECT_OVERWRITE",
        "new_total_cents": new_total,
    }


def build_reconciliation_report(conn: sqlite3.Connection, period_key: str) -> Dict[str, Any]:
    period = conn.execute(
        "SELECT * FROM accounting_periods WHERE period_key = ?",
        (period_key,),
    ).fetchone()
    invoices = conn.execute(
        "SELECT * FROM invoices WHERE period_key = ? AND status != 'VOID'",
        (period_key,),
    ).fetchall()
    computed_total = sum(parse_legacy_amount_cents(dict(r), "total_cents") for r in invoices)
    tax_total = sum(int(r["tax_cents"] or 0) for r in invoices)
    paid_total = sum(int(r["paid_cents"]) for r in invoices)
    refunded_total = sum(int(r["refunded_cents"]) for r in invoices)

    adjustments = conn.execute(
        "SELECT * FROM billing_adjustments WHERE target_period_key = ? OR applied_period_key = ?",
        (period_key, period_key),
    ).fetchall()

    return {
        "period_key": period_key,
        "status": period["status"] if period else "OPEN",
        "archived_total_cents": period["archived_total_cents"] if period else None,
        "computed_invoice_total_cents": computed_total,
        "tax_total_cents": tax_total,
        "paid_total_cents": paid_total,
        "refunded_total_cents": refunded_total,
        "invoice_count": len(invoices),
        "discrepancy_vs_archive_cents": (
            None if (not period or period["archived_total_cents"] is None)
            else computed_total - int(period["archived_total_cents"])
        ),
        "adjustments": [dict(a) for a in adjustments],
    }


def apply_adjustment_to_open_invoice(
    conn: sqlite3.Connection,
    adjustment_id: str,
    target_invoice_id: str,
    actor: str = "finance_ops",
    approval_ticket_id: str | None = None,
) -> Dict[str, Any]:
    """将待处理跨期调账单（billing_adjustments）冲抵至租户当期 OPEN 账单应付总额。
    注意：依据《产品与账务规则》，delta_cents < 0 代表贷项减免（冲减客户应付），delta_cents > 0 代表补收。
    """
    adj = conn.execute("SELECT * FROM billing_adjustments WHERE id = ?", (adjustment_id,)).fetchone()
    if not adj:
        raise LookupError("调账单不存在")
    if adj["status"] != "PENDING":
        raise ValueError(f"仅允许核销 PENDING 状态的调账单，当前状态: {adj['status']}")

    inv = get_invoice(conn, target_invoice_id)
    if not inv:
        raise LookupError("目标账单不存在")
    if inv["tenant_id"] != adj["tenant_id"]:
        raise PermissionError("调账单与目标账单租户不一致")
    if get_period_status(conn, inv["period_key"]) == "CLOSED" or inv["status"] != "OPEN":
        raise ValueError("仅允许冲抵处于 OPEN 账期且未结清的 OPEN 账单")

    from app.infra.config import FEATURE_FLAGS

    delta = int(adj["delta_cents"])
    threshold = int(FEATURE_FLAGS.get("APPROVAL_DUAL_SIGN_THRESHOLD_CENTS", 500_000))
    if abs(delta) >= threshold:
        if not approval_ticket_id:
            raise PermissionError("大额调账（>= 5,000.00 元）必须关联终审通过的双人审批单")
        tk = conn.execute("SELECT * FROM approval_tickets WHERE id = ?", (approval_ticket_id,)).fetchone()
        if not tk or tk["status"] != "APPROVED" or int(tk["required_approvals"] or 1) < 2:
            raise PermissionError("关联审批单不存在或未完成双人终审")
        req_by = str(tk["requested_by"] or "").strip().upper()
        first_ap = str(tk["first_approver"] or "").strip().upper()
        second_ap = str(tk["second_approver"] or "").strip().upper()
        if not first_ap or not second_ap or len({req_by, first_ap, second_ap}) < 3:
            raise PermissionError("关联审批单不符合双人异号及职责分离要求")
        if tk["tenant_id"] != adj["tenant_id"] or abs(int(tk["amount_cents"])) < abs(delta):
            raise PermissionError("审批单租户或批准金额与调账单不匹配")

    now = _now_iso()
    cur = conn.execute(
        "UPDATE billing_adjustments SET status = 'APPLIED', applied_period_key = ? WHERE id = ? AND status = 'PENDING'",
        (inv["period_key"], adjustment_id),
    )
    if cur.rowcount != 1:
        raise ValueError("调账单已被核销，禁止重复应用")

    # 依据《产品与账务规则》：delta_cents < 0 为减免（冲减应付），> 0 为补收（增加应付）
    new_total = max(0, int(inv["total_cents"]) + delta)
    conn.execute(
        "UPDATE invoices SET total_cents = ?, updated_at = ? WHERE id = ?",
        (new_total, now, target_invoice_id),
    )
    conn.execute(
        "INSERT INTO audit_logs (actor, action, target_id, detail, created_at) VALUES (?, 'APPLY_ADJUSTMENT', ?, ?, ?)",
        (actor, target_invoice_id, f"adj={adjustment_id}, delta={delta}, new_total={new_total}", now),
    )
    return {
        "adjustment_id": adjustment_id,
        "target_invoice_id": target_invoice_id,
        "delta_cents": delta,
        "new_total_cents": new_total,
        "status": "APPLIED",
    }
