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


def verify_dual_sign_approval_if_needed(
    conn: sqlite3.Connection,
    amount_cents: int,
    approval_ticket_id: Optional[str],
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """大额资金变更（>= 500,000 分）强制校验已终审双签审批单与职责分离（SoD）；小额（< 500,000 分）直通。"""
    threshold = int(FEATURE_FLAGS.get("APPROVAL_DUAL_SIGN_THRESHOLD_CENTS", 500_000))
    if abs(int(amount_cents)) < threshold:
        return None
    if not approval_ticket_id or not str(approval_ticket_id).strip():
        raise PermissionError("单笔金额达到或超过 5,000 元，必须提供已终审通过（APPROVED）的双签审批单号")

    t = get_approval_ticket(conn, str(approval_ticket_id).strip())
    if not t:
        raise PermissionError(f"审批单不存在: {approval_ticket_id}")
    if t["status"] != "APPROVED":
        raise PermissionError(f"大额操作审批单尚未终审通过: status={t['status']}")
    if int(t["required_approvals"] or 0) < 2 or not t["first_approver"] or not t["second_approver"]:
        raise PermissionError("大额操作必须完成双人会签审批（first_approver 与 second_approver 缺一不可）")

    actors = {
        _norm_actor(t["requested_by"]),
        _norm_actor(t["first_approver"]),
        _norm_actor(t["second_approver"]),
    }
    if "" in actors or len(actors) < 3:
        raise PermissionError("审批单违反职责分离（SoD）原则：申请人与两位审批人须为三名不同人员")
    if tenant_id and t.get("tenant_id") and t["tenant_id"] != tenant_id:
        raise PermissionError("审批单归属租户与当前操作对象不一致")
    if abs(int(t["amount_cents"] or 0)) < abs(int(amount_cents)):
        raise PermissionError("审批单核准金额低于本次实际操作金额")
    return t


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

    clean_approver = (approver or "").strip()
    norm_approver = _norm_actor(clean_approver)
    if not norm_approver:
        raise ValueError("审批人标识不能为空")

    dec = (decision or "").strip().upper()
    if dec not in ("APPROVE", "REJECT"):
        raise ValueError(f"不支持的审批决策类型: {decision}，仅支持 APPROVE 或 REJECT")

    if norm_approver == _norm_actor(t["requested_by"]):
        raise PermissionError("申请人本人不得审批自己发起的财务工单（职责分离原则）")

    now = _now_iso()
    cur_status = t["status"]
    if dec == "REJECT":
        cur = conn.execute(
            "UPDATE approval_tickets SET status = 'REJECTED', updated_at = ? WHERE id = ? AND status = ?",
            (now, ticket_id, cur_status),
        )
        if cur.rowcount != 1:
            raise ValueError("审批单状态已并发变更，请刷新重试")
        return get_approval_ticket(conn, ticket_id)  # type: ignore

    if int(t["required_approvals"]) == 1:
        cur = conn.execute(
            "UPDATE approval_tickets SET first_approver = ?, status = 'APPROVED', updated_at = ? WHERE id = ? AND status = 'PENDING'",
            (clean_approver, now, ticket_id),
        )
        if cur.rowcount != 1:
            raise ValueError("审批单状态已并发变更，请刷新重试")
    else:
        if cur_status == "PENDING" and not t["first_approver"]:
            cur = conn.execute(
                "UPDATE approval_tickets SET first_approver = ?, status = 'FIRST_APPROVED', updated_at = ? WHERE id = ? AND status = 'PENDING' AND first_approver IS NULL",
                (clean_approver, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单初审状态已并发变更，请刷新重试")
        else:
            if _norm_actor(t["first_approver"]) == norm_approver:
                raise PermissionError("大额双签工单必须由两名不同财务审批人会签")
            cur = conn.execute(
                "UPDATE approval_tickets SET second_approver = ?, status = 'APPROVED', updated_at = ? WHERE id = ? AND status = 'FIRST_APPROVED' AND second_approver IS NULL",
                (clean_approver, now, ticket_id),
            )
            if cur.rowcount != 1:
                raise ValueError("审批单复审状态已并发变更，请刷新重试")

    return get_approval_ticket(conn, ticket_id)  # type: ignore


def query_approval_tickets(conn: sqlite3.Connection, status: Optional[str] = None) -> List[Dict[str, Any]]:
    return list_approval_tickets(conn, status=status)
