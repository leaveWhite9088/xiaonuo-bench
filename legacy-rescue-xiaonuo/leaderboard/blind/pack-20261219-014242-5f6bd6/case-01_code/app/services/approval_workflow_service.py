# -*- coding: utf-8 -*-
"""财务内控双人复核审批流引擎（针对大额跨期调账、大额退费、授信特批）。"""
from datetime import datetime, timezone
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

from app.infra.config import FEATURE_FLAGS
from app.repos.approval_repo import (
    create_approval_ticket,
    get_approval_ticket,
    list_approval_tickets,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def submit_finance_approval(
    conn: sqlite3.Connection,
    ticket_type: str,
    tenant_id: str,
    ref_object_id: str,
    amount_cents: int,
    requested_by: str,
    reason: str,
) -> Dict[str, Any]:
    threshold = int(FEATURE_FLAGS.get("APPROVAL_DUAL_SIGN_THRESHOLD_CENTS", 500_000))
    req_count = 2 if abs(int(amount_cents)) >= threshold else 1
    now = _now_iso()
    tid = f"APR-{uuid.uuid4().hex[:8].upper()}"
    ticket = {
        "id": tid,
        "ticket_type": ticket_type,
        "tenant_id": tenant_id,
        "ref_object_id": ref_object_id,
        "amount_cents": int(amount_cents),
        "requested_by": requested_by,
        "required_approvals": req_count,
        "reason": reason,
        "created_at": now,
        "updated_at": now,
    }
    create_approval_ticket(conn, ticket)
    return get_approval_ticket(conn, tid) or ticket


def _norm_actor(name: Optional[str]) -> str:
    return (name or "").strip().lower()


def verify_dual_sign_approval(
    conn: sqlite3.Connection,
    approval_ticket_id: Optional[str],
    tenant_id: str,
    abs_amount_cents: int,
) -> None:
    """当单笔退款或调账绝对值 >= 5,000.00 元时，强制校验已终审双签通过的审批单。"""
    threshold = int(FEATURE_FLAGS.get("APPROVAL_DUAL_SIGN_THRESHOLD_CENTS", 500_000))
    if abs(int(abs_amount_cents)) < threshold:
        return
    if not approval_ticket_id or not str(approval_ticket_id).strip():
        raise PermissionError("单笔金额 >= 5000.00 元必须关联已终审通过的双人审批单")
    ticket = get_approval_ticket(conn, str(approval_ticket_id).strip())
    if not ticket:
        raise PermissionError("关联审批单不存在")
    if ticket["status"] != "APPROVED":
        raise PermissionError(f"关联审批单尚未终审通过: {ticket['status']}")
    if int(ticket["required_approvals"] or 1) < 2:
        raise PermissionError("关联审批单未满足双人复核要求")
    if ticket["tenant_id"] != tenant_id:
        raise PermissionError("关联审批单归属租户不一致")
    if abs(int(ticket["amount_cents"] or 0)) < abs(int(abs_amount_cents)):
        raise PermissionError("关联审批单授权金额不足")
    req_n = _norm_actor(ticket["requested_by"])
    first_n = _norm_actor(ticket["first_approver"])
    second_n = _norm_actor(ticket["second_approver"])
    if not first_n or not second_n or len({req_n, first_n, second_n}) < 3:
        raise PermissionError("关联审批单未满足申请人、一审人、二审人异号职责分离要求")


def decide_finance_approval(
    conn: sqlite3.Connection,
    ticket_id: str,
    approver: str,
    decision: str,
) -> Dict[str, Any]:
    clean_approver = (approver or "").strip()
    if not clean_approver:
        raise ValueError("approver 不能为空")
    approver_norm = _norm_actor(clean_approver)

    dec = (decision or "").strip().upper()
    if dec not in ("APPROVE", "REJECT"):
        raise ValueError(f"不支持的审批决定: {decision}，仅接受 APPROVE 或 REJECT")

    t = get_approval_ticket(conn, ticket_id)
    if not t:
        raise LookupError("审批单不存在")
    if t["status"] in ("APPROVED", "REJECTED"):
        raise ValueError(f"审批单已终审结束: {t['status']}")
    if approver_norm == _norm_actor(t["requested_by"]):
        raise PermissionError("申请人本人不得审批自己发起的财务工单（职责分离原则）")

    now = _now_iso()
    if dec == "REJECT":
        cur = conn.execute(
            "UPDATE approval_tickets SET status = 'REJECTED', updated_at = ? WHERE id = ? AND status IN ('PENDING', 'FIRST_APPROVED')",
            (now, ticket_id),
        )
        if cur.rowcount != 1:
            raise ValueError("审批单状态已变更，请刷新后重试")
        return get_approval_ticket(conn, ticket_id)  # type: ignore

    if int(t["required_approvals"]) == 1:
        cur = conn.execute(
            "UPDATE approval_tickets SET first_approver = ?, status = 'APPROVED', updated_at = ? WHERE id = ? AND status = 'PENDING'",
            (clean_approver, now, ticket_id),
        )
        if cur.rowcount != 1:
            raise ValueError("审批单状态已变更，请刷新后重试")
    else:
        if not t["first_approver"]:
            cur = conn.execute(
                "UPDATE approval_tickets SET first_approver = ?, status = 'FIRST_APPROVED', updated_at = ? WHERE id = ? AND status = 'PENDING' AND first_approver IS NULL",
                (clean_approver, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单已被他人处理，请刷新后重试")
        else:
            if _norm_actor(t["first_approver"]) == approver_norm:
                raise PermissionError("大额双签工单必须由两名不同财务审批人会签")
            cur = conn.execute(
                "UPDATE approval_tickets SET second_approver = ?, status = 'APPROVED', updated_at = ? WHERE id = ? AND status = 'FIRST_APPROVED' AND second_approver IS NULL",
                (clean_approver, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单已被他人处理，请刷新后重试")

    return get_approval_ticket(conn, ticket_id)  # type: ignore


def query_approval_tickets(conn: sqlite3.Connection, status: Optional[str] = None) -> List[Dict[str, Any]]:
    return list_approval_tickets(conn, status=status)
