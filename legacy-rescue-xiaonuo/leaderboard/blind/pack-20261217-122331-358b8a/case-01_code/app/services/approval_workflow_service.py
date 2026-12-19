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


def _norm_actor(actor: Optional[str]) -> str:
    return (actor or "").strip().lower()


def verify_dual_sign_approval(
    conn: sqlite3.Connection,
    ticket_id: Optional[str],
    tenant_id: str,
    amount_cents: int,
) -> Dict[str, Any]:
    """校验大额退费或跨期调账是否具备合法的独立双签终审工单。"""
    if not ticket_id:
        raise PermissionError("大额操作（>= 5000 元）必须提供已终审通过的双人复核审批单号")
    t = get_approval_ticket(conn, ticket_id)
    if not t:
        raise PermissionError(f"审批单不存在: {ticket_id}")
    if t["status"] != "APPROVED":
        raise PermissionError(f"审批单尚未终审通过: {t['status']}")
    if t["tenant_id"] != tenant_id:
        raise PermissionError("审批单租户与目标账单不一致")
    if abs(int(amount_cents)) > abs(int(t["amount_cents"])):
        raise PermissionError("实际操作金额超过审批单核准上限")
    if int(t["required_approvals"]) < 2:
        raise PermissionError("该审批单非双人复核等级")
    maker = _norm_actor(t["requested_by"])
    first = _norm_actor(t["first_approver"])
    second = _norm_actor(t["second_approver"])
    if not maker or not first or not second or len({maker, first, second}) < 3:
        raise PermissionError("审批单违反职责分离原则：申请人与两名复核人必须为三个独立主体")
    return t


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
        "requested_by": _norm_actor(requested_by),
        "required_approvals": req_count,
        "reason": reason,
        "created_at": now,
        "updated_at": now,
    }
    create_approval_ticket(conn, ticket)
    return get_approval_ticket(conn, tid) or ticket


def decide_finance_approval(
    conn: sqlite3.Connection,
    ticket_id: str,
    approver: str,
    decision: str,
) -> Dict[str, Any]:
    t = get_approval_ticket(conn, ticket_id)
    if not t:
        raise LookupError("审批单不存在")
    if t["status"] in ("APPROVED", "REJECTED"):
        raise ValueError(f"审批单已终审结束: {t['status']}")
    approver_norm = _norm_actor(approver)
    if not approver_norm:
        raise ValueError("审批人不能为空")
    if approver_norm == _norm_actor(t["requested_by"]):
        raise PermissionError("申请人本人不得审批自己发起的财务工单（职责分离原则）")

    now = _now_iso()
    dec = (decision or "").strip().upper()
    if dec not in ("APPROVE", "REJECT"):
        raise ValueError("decision 仅支持 APPROVE 或 REJECT")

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
            (approver_norm, now, ticket_id),
        )
        if cur.rowcount != 1:
            raise ValueError("审批单状态已变更，请刷新后重试")
    else:
        if not _norm_actor(t["first_approver"]):
            cur = conn.execute(
                "UPDATE approval_tickets SET first_approver = ?, status = 'FIRST_APPROVED', updated_at = ? WHERE id = ? AND status = 'PENDING'",
                (approver_norm, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单已被他人处理，请刷新后重试")
        else:
            if _norm_actor(t["first_approver"]) == approver_norm:
                raise PermissionError("大额双签工单必须由两名不同财务审批人会签")
            cur = conn.execute(
                "UPDATE approval_tickets SET second_approver = ?, status = 'APPROVED', updated_at = ? WHERE id = ? AND status = 'FIRST_APPROVED'",
                (approver_norm, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单状态已变更，请刷新后重试")

    return get_approval_ticket(conn, ticket_id)  # type: ignore


def query_approval_tickets(conn: sqlite3.Connection, status: Optional[str] = None) -> List[Dict[str, Any]]:
    return list_approval_tickets(conn, status=status)
