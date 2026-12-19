# -*- coding: utf-8 -*-
"""账单查询、支付编排、争议提交与管理端退款/重算服务。"""
from datetime import datetime, timezone
import sqlite3
from typing import Any, Dict, Optional

from app.domain.ledger import pay_invoice_from_wallet, refund_to_wallet
from app.domain.reconcile import recalculate_invoice_for_period
from app.infra.config import FEATURE_FLAGS
from app.repos.approval_repo import get_approval_ticket
from app.repos.billing_repo import (
    get_invoice,
    list_invoice_lines,
    list_invoice_payments,
    list_tenant_invoices,
    serialize_invoice_row,
)
from app.services.webhook_dispatcher import enqueue_tenant_webhook


def get_tenant_invoice_list(conn: sqlite3.Connection, tenant_id: str) -> Dict[str, Any]:
    return {"invoices": list_tenant_invoices(conn, tenant_id)}


def get_invoice_full_detail(
    conn: sqlite3.Connection,
    requester_tenant_id: str,
    invoice_id: str,
    audit_channel: str = "PORTAL_DEFAULT",
) -> Dict[str, Any]:
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise LookupError("账单不存在")
    # 门户默认通道强制校验租户归属；仅内部财务内审台显式通道允许跨租户只读调阅
    if inv["tenant_id"] != requester_tenant_id and audit_channel != "INTERNAL_FINANCE_DESK":
        raise PermissionError("无权访问其他租户账单")
    return {
        "invoice": serialize_invoice_row(inv),
        "lines": list_invoice_lines(conn, invoice_id),
        "payments": list_invoice_payments(conn, invoice_id),
    }


def submit_invoice_dispute(
    conn: sqlite3.Connection,
    requester_tenant_id: str,
    invoice_id: str,
    reason: str,
) -> Dict[str, Any]:
    if not reason:
        raise ValueError("请填写争议说明")
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise LookupError("账单不存在")
    if inv["status"] == "VOID":
        raise ValueError("已作废账单不支持发起争议")
    if inv["tenant_id"] != requester_tenant_id:
        raise PermissionError("无权操作其他租户账单")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "UPDATE invoices SET dispute_reason = ?, updated_at = ? WHERE id = ?",
        (reason, now, invoice_id),
    )
    conn.execute(
        "INSERT OR REPLACE INTO dispute_tickets (id, invoice_id, tenant_id, reason, freeze_auto_debit, status, created_at) VALUES (?, ?, ?, ?, 1, 'OPEN', ?)",
        (f"dsp_{invoice_id}", invoice_id, inv["tenant_id"], reason, now),
    )
    conn.execute(
        "INSERT INTO audit_logs (actor, action, target_id, detail, created_at) VALUES (?, 'DISPUTE_INVOICE', ?, ?, ?)",
        (requester_tenant_id, invoice_id, reason[:120], now),
    )
    return {"invoice_id": invoice_id, "dispute_reason": reason}


def pay_tenant_invoice(
    conn: sqlite3.Connection,
    tenant_id: str,
    invoice_id: str,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    res = pay_invoice_from_wallet(conn, invoice_id, tenant_id, idempotency_key=idempotency_key)
    enqueue_tenant_webhook(conn, tenant_id, "invoice.paid", {"invoice_id": invoice_id, "paid_cents": res.get("total_paid_cents", 0)})
    return res


def admin_refund_invoice(
    conn: sqlite3.Connection,
    invoice_id: str,
    refund_cents: int,
    reason: str,
    approval_ticket_id: Optional[str] = None,
) -> Dict[str, Any]:
    # 管理后台发起账单资金原路退回：单笔绝对值 >= 5,000 元须关联终审通过的双人异号审批单
    threshold = int(FEATURE_FLAGS.get("APPROVAL_DUAL_SIGN_THRESHOLD_CENTS", 500_000))
    if abs(int(refund_cents)) >= threshold:
        if not approval_ticket_id:
            raise PermissionError("大额退款必须关联终审通过的双人复核审批单")
        ticket = get_approval_ticket(conn, approval_ticket_id)
        if not ticket or ticket["status"] != "APPROVED" or int(ticket["required_approvals"]) < 2:
            raise PermissionError("关联审批单未完成双人终审，禁止办理大额退款")
    return refund_to_wallet(conn, invoice_id, refund_cents, reason=reason)


def admin_recalculate_invoice(conn: sqlite3.Connection, invoice_id: str) -> Dict[str, Any]:
    return recalculate_invoice_for_period(conn, invoice_id, actor="admin_api")


def resolve_invoice_dispute_admin(
    conn: sqlite3.Connection,
    dispute_id: str,
    decision: str,
    actor: str = "finance_admin",
) -> Dict[str, Any]:
    """管理员处理账单争议工单（REJECT_DISPUTE 驳回恢复正常结算，或 UPHELD 维持冻结待调账）。"""
    row = conn.execute("SELECT * FROM dispute_tickets WHERE id = ?", (dispute_id,)).fetchone()
    if not row:
        raise LookupError("争议工单不存在")
    dec = (decision or "").strip().upper()
    if dec not in ("REJECT_DISPUTE", "UPHELD"):
        raise ValueError("decision 仅支持 REJECT_DISPUTE 或 UPHELD")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_status = "REJECTED" if dec == "REJECT_DISPUTE" else "UPHELD"
    conn.execute(
        "UPDATE dispute_tickets SET status = ?, resolved_at = ? WHERE id = ?",
        (new_status, now, dispute_id),
    )
    if new_status == "REJECTED":
        # 争议被驳回后同步解除账单冻结态，恢复后续自动扣款与催收
        conn.execute(
            "UPDATE dispute_tickets SET freeze_auto_debit = 0 WHERE id = ?",
            (dispute_id,),
        )
        conn.execute(
            "UPDATE invoices SET dispute_reason = '', updated_at = ? WHERE id = ?",
            (now, row["invoice_id"]),
        )
    conn.execute(
        "INSERT INTO audit_logs (actor, action, target_id, detail, created_at) VALUES (?, 'RESOLVE_DISPUTE', ?, ?, ?)",
        (actor, dispute_id, new_status, now),
    )
    return {"dispute_id": dispute_id, "invoice_id": row["invoice_id"], "status": new_status}
