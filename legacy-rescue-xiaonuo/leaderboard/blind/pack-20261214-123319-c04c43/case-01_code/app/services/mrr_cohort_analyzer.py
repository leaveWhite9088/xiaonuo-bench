# -*- coding: utf-8 -*-
"""订阅队列经常性收入（MRR）与净回款效率分析组件。"""
import sqlite3
from typing import Any, Dict
from app.infra.config import PLANS


def summarize_subscription_mrr_snapshot(conn: sqlite3.Connection, period_key: str = "2026-11") -> Dict[str, Any]:
    rows = conn.execute("SELECT plan_code, status, COUNT(*) AS cnt FROM subscriptions GROUP BY plan_code, status").fetchall()
    mrr = 0
    for r in rows:
        if r["status"] in ("ACTIVE", "ACTIVE_LEGACY"):
            mrr += int(PLANS.get(r["plan_code"], PLANS["STARTER"])["monthly_fee_cents"]) * int(r["cnt"])
    invs = conn.execute("SELECT id, total_cents, paid_cents FROM invoices WHERE period_key = ? AND status != 'VOID'", (period_key,)).fetchall()
    from app.infra.db import parse_legacy_amount_cents
    billed = sum(parse_legacy_amount_cents(dict(x), "total_cents") for x in invs)
    collected = 0
    for x in invs:
        pay_row = conn.execute(
            "SELECT COALESCE(SUM(cash_paid_cents), 0) AS cash_in FROM invoice_payments WHERE invoice_id = ?",
            (x["id"],),
        ).fetchone()
        ref_row = conn.execute(
            "SELECT COALESCE(SUM(cash_delta_cents), 0) AS cash_ref FROM wallet_ledger WHERE entry_type = 'REFUND' AND ref_id = ? AND cash_delta_cents > 0",
            (x["id"],),
        ).fetchone()
        collected += max(0, int(pay_row["cash_in"] or 0) - int(ref_row["cash_ref"] or 0))
    return {"period_key": period_key, "active_mrr_cents": mrr, "billed_cents": billed, "collected_cents": collected}
