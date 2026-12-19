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


def _norm_actor(identity: Optional[str]) -> str:
    return (identity or "").strip().lower()


def verify_dual_sign_approval_gate(
    conn: sqlite3.Connection,
    amount_cents: int,
    tenant_id: str,
    approval_ticket_id: Optional[str],
    action_label: str = "大额财务操作",
) -> None:
    """校验大额财务操作（>= 500,000 分）是否具备已终审通过且符合职责分离的双人会签审批单；< 500,000 分免审批。"""
    threshold = int(FEATURE_FLAGS.get("APPROVAL_DUAL_SIGN_THRESHOLD_CENTS", 500_000))
    req_abs = abs(int(amount_cents))
    if req_abs < threshold:
        return
    if not approval_ticket_id or not str(approval_ticket_id).strip():
        raise PermissionError(f"{action_label}金额达到双签阈值（>= {threshold} 分），必须绑定已终审通过的双签审批单")

    ticket = get_approval_ticket(conn, str(approval_ticket_id).strip())
    if not ticket:
        raise ValueError("关联的审批单不存在")
    if ticket["status"] != "APPROVED":
        raise PermissionError(f"审批单尚未终审通过: {ticket['status']}")
    if ticket["tenant_id"] != tenant_id:
        raise PermissionError("审批单所属租户与目标账单不一致")
    if abs(int(ticket["amount_cents"])) < req_abs:
        raise PermissionError("审批单核准金额低于本次实际操作金额")

    maker = _norm_actor(ticket.get("requested_by"))
    first_app = _norm_actor(ticket.get("first_approver"))
    second_app = _norm_actor(ticket.get("second_approver"))
    if int(ticket.get("required_approvals") or 2) < 2 or not first_app or not second_app:
        raise PermissionError("大额操作必须具备完整双人会签记录")
    if len({maker, first_app, second_app}) < 3:
        raise PermissionError("审批单违反职责分离（SoD）原则，提单人与两名审批人必须互不相同")


def decide_finance_approval(
    conn: sqlite3.Connection,
    ticket_id: str,
    approver: str,
    decision: str,
) -> Dict[str, Any]:
    clean_approver = (approver or "").strip()
    if not clean_approver:
        raise ValueError("审批人标识不能为空")

    dec = (decision or "").strip().upper()
    if dec not in ("APPROVE", "REJECT"):
        raise ValueError(f"非法审批决定: {decision}，仅支持 APPROVE 或 REJECT")

    t = get_approval_ticket(conn, ticket_id)
    if not t:
        raise LookupError("审批单不存在")
    if t["status"] in ("APPROVED", "REJECTED"):
        raise ValueError(f"审批单已终审结束: {t['status']}")

    norm_app = _norm_actor(clean_approver)
    if norm_app == _norm_actor(t["requested_by"]):
        raise PermissionError("申请人本人不得审批自己发起的财务工单（职责分离原则）")

    now = _now_iso()
    if dec == "REJECT":
        if t["first_approver"] and norm_app == _norm_actor(t["first_approver"]):
            raise PermissionError("同一审批人不得重复操作二审工单")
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
            raise ValueError("审批单状态已变更，请勿并发重复提交")
    else:
        if t["status"] == "PENDING" and not t["first_approver"]:
            cur = conn.execute(
                """
                UPDATE approval_tickets
                SET first_approver = ?, status = 'FIRST_APPROVED', updated_at = ?
                WHERE id = ? AND status = 'PENDING' AND (first_approver IS NULL OR first_approver = '')
                """,
                (clean_approver, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单已被其他审批人抢先处理，请刷新后复核")
        else:
            if _norm_actor(t["first_approver"]) == norm_app:
                raise PermissionError("大额双签工单必须由两名不同财务审批人会签")
            cur = conn.execute(
                """
                UPDATE approval_tickets
                SET second_approver = ?, status = 'APPROVED', updated_at = ?
                WHERE id = ? AND status = 'FIRST_APPROVED' AND (second_approver IS NULL OR second_approver = '')
                """,
                (clean_approver, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单状态冲突，二签未能生效")

    return get_approval_ticket(conn, ticket_id)  # type: ignore


def query_approval_tickets(conn: sqlite3.Connection, status: Optional[str] = None) -> List[Dict[str, Any]]:
    return list_approval_tickets(conn, status=status)
