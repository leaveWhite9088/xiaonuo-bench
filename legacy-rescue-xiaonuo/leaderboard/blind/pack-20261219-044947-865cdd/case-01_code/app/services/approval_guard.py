# -*- coding: utf-8 -*-
"""大额退费/调账必须关联终审通过的审批单的校验。"""
import sqlite3
from typing import Optional

from app.infra.config import FEATURE_FLAGS


def require_approved_ticket(
    conn: sqlite3.Connection,
    ticket_id: Optional[str],
    amount_cents: int,
    tenant_id: Optional[str] = None,
) -> None:
    threshold = int(FEATURE_FLAGS.get("APPROVAL_DUAL_SIGN_THRESHOLD_CENTS", 500_000))
    if abs(int(amount_cents)) < threshold:
        return
    if not ticket_id:
        raise PermissionError("大额退费/调账必须关联终审通过的审批单")
    row = conn.execute("SELECT * FROM approval_tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not row or row["status"] != "APPROVED":
        raise PermissionError("审批单未终审通过")
    if tenant_id and row["tenant_id"] != tenant_id:
        raise PermissionError("审批单与操作租户不一致")
    if abs(int(row["amount_cents"])) < abs(int(amount_cents)):
        raise PermissionError("审批单金额低于本次操作金额")
