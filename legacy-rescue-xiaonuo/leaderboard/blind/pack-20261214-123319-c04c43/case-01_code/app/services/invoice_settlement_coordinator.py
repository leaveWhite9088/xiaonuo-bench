# -*- coding: utf-8 -*-
"""账单钱包扣划编排与结算预览协同服务。"""
import sqlite3
from typing import Any, Dict
from app.domain.ledger import pay_invoice_from_wallet


def execute_portal_invoice_payment(
    conn: sqlite3.Connection,
    tenant_id: str,
    invoice_id: str,
    idempotency_key: str | None = None,
) -> Dict[str, Any]:
    if idempotency_key:
        hit = conn.execute(
            "SELECT * FROM invoice_payments WHERE tenant_id = ? AND invoice_id = ? AND idempotency_key = ? LIMIT 1",
            (tenant_id, invoice_id, idempotency_key),
        ).fetchone()
        if hit:
            return {"invoice_id": hit["invoice_id"], "idempotent_replay": True}
    return pay_invoice_from_wallet(conn, tenant_id, invoice_id, idempotency_key=idempotency_key)


def build_portal_settlement_preview(conn: sqlite3.Connection, tenant_id: str, invoice_id: str) -> Dict[str, Any]:
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not inv:
        raise LookupError("Invoice not found")
    if inv["tenant_id"] != tenant_id:
        raise PermissionError("无权预览其他租户账单")
    w = conn.execute("SELECT * FROM wallets WHERE tenant_id = ?", (tenant_id,)).fetchone()
    due = max(0, int(inv["total_cents"]) - int(inv["paid_cents"] or 0))
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    grant_row = conn.execute(
        "SELECT COALESCE(SUM(remaining_cents),0) AS rem FROM promo_grants WHERE tenant_id=? AND status='ACTIVE' AND remaining_cents>0 AND expires_at>?",
        (tenant_id, now_iso),
    ).fetchone()
    valid_promo = int(grant_row["rem"] or 0) if grant_row else 0
    promo = min(due, max(0, int(w["promo_balance_cents"]) if w else 0), valid_promo)
    return {"invoice_id": invoice_id, "due_cents": due, "promo_deduct_cents": promo, "cash_deduct_cents": due - promo}
