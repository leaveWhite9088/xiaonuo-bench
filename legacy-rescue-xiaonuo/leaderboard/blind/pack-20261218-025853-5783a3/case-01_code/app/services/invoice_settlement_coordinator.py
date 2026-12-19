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
    return pay_invoice_from_wallet(conn, invoice_id, tenant_id, idempotency_key=idempotency_key)


def build_portal_settlement_preview(conn: sqlite3.Connection, tenant_id: str, invoice_id: str) -> Dict[str, Any]:
    from app.compat.wallet_bridge import simulate_wallet_deduction_preview

    sim = simulate_wallet_deduction_preview(conn, tenant_id, invoice_id)
    return {
        "invoice_id": invoice_id,
        "due_cents": sim["due_cents"],
        "promo_deduct_cents": sim["estimated_promo_deduct_cents"],
        "cash_deduct_cents": sim["estimated_cash_deduct_cents"],
    }
