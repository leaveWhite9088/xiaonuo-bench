# -*- coding: utf-8 -*-
"""总部全量双时间线审计快照（仅 HQ 可调用）。"""
from __future__ import annotations

import json
import sqlite3

from money import fmt_minor


def _fmt(minor: int, decimals: int) -> str:
    return fmt_minor(int(minor), int(decimals))


def snapshot(conn: sqlite3.Connection, query: dict, actor: str | None) -> tuple[int, dict]:
    if (actor or "HQ") != "HQ":
        return 403, {"ok": False, "error": "FORBIDDEN"}
    as_of = query.get("as_of")
    where = " WHERE 1=1 "
    params: list = []
    if as_of:
        where += "AND recorded_at <= ? "
        params.append(as_of)

    orders = [
        {
            "order_id": row["order_id"],
            "country": row["country"],
            "store_id": row["store_id"],
            "status": row["status"],
            "funds_stage": row["funds_stage"],
            "settlement_currency": row["settlement_currency"],
        }
        for row in conn.execute(f"SELECT * FROM orders{where} ORDER BY order_id", params).fetchall()
    ]

    ledger = []
    for row in conn.execute(
        f"SELECT * FROM ledger_entries{where} ORDER BY seq", params
    ).fetchall():
        decimals = _decimals(conn, row["currency"])
        ledger.append({
            "entry_id": f"LE_{int(row['seq']):04d}",
            "order_id": row["order_id"],
            "entry_type": row["entry_type"],
            "country": row["country"],
            "period": row["period"],
            "currency": row["currency"],
            "merchant_id": row["merchant_id"],
            "agent_id": row["agent_id"],
            "rider_id": row["rider_id"],
            "merchant_delta": _fmt(row["merchant_delta"], decimals),
            "platform_delta": _fmt(row["platform_delta"], decimals),
            "agent_delta": _fmt(row["agent_delta"], decimals),
            "rider_delta": _fmt(row["rider_delta"], decimals),
            "tax_delta": _fmt(row["tax_delta"], decimals),
            "customer_cash_delta": _fmt(row["customer_cash_delta"], decimals),
            "occurred_at": row["occurred_at"],
            "recorded_at": row["recorded_at"],
        })

    accounts = [
        {
            "entity_id": row["entity_id"],
            "currency": row["currency"],
            "pending_balance": _fmt(row["pending_minor"], row["decimals"]),
            "settled_balance": _fmt(row["settled_minor"], row["decimals"]),
            "frozen_balance": _fmt(row["frozen_minor"], row["decimals"]),
            "debt_balance": _fmt(row["debt_minor"], row["decimals"]),
            "withdrawn_total": _fmt(row["withdrawn_minor"], row["decimals"]),
            "pending_withdrawal": _fmt(row["pending_withdrawal_minor"], row["decimals"]),
            "available_balance": _fmt(
                int(row["settled_minor"]) - int(row["pending_withdrawal_minor"]), row["decimals"]
            ),
        }
        for row in conn.execute("SELECT * FROM accounts ORDER BY entity_id").fetchall()
    ]

    campaigns = [
        {
            "campaign_id": row["campaign_id"],
            "currency": row["currency"],
            "budget_cap": _fmt(row["budget_cap_minor"], row["decimals"]),
            "budget_used": _fmt(row["budget_used_minor"], row["decimals"]),
            "budget_remaining": _fmt(
                int(row["budget_cap_minor"]) - int(row["budget_used_minor"]), row["decimals"]
            ),
        }
        for row in conn.execute(f"SELECT * FROM campaigns{where} ORDER BY campaign_id", params).fetchall()
    ]

    closed = [
        {"country": row["country"], "period": row["period"], "closed_at": row["closed_at"]}
        for row in conn.execute(
            "SELECT * FROM accounting_periods WHERE closed = 1 ORDER BY country, period"
        ).fetchall()
    ]

    withdrawals = [
        {
            "withdrawal_id": row["withdrawal_id"],
            "entity_id": row["entity_id"],
            "amount": _fmt(row["amount_minor"], row["decimals"]),
            "currency": row["currency"],
            "payout_currency": row["payout_currency"],
            "payout_amount": _fmt(row["payout_minor"], row["payout_decimals"]),
            "status": row["status"],
        }
        for row in conn.execute(f"SELECT * FROM withdrawals{where} ORDER BY withdrawal_id", params).fetchall()
    ]

    statements = [
        {
            "bank_txn_id": row["bank_txn_id"],
            "entity_id": row["entity_id"],
            "currency": row["currency"],
            "paid_amount": _fmt(row["paid_minor"], row["decimals"]),
            "bank_fee": _fmt(row["fee_minor"], row["decimals"]),
            "status": row["status"],
        }
        for row in conn.execute(f"SELECT * FROM bank_statements{where} ORDER BY bank_txn_id", params).fetchall()
    ]

    pending_pool = [
        {"order_id": row["order_id"], "event_type": row["event_type"], "received_at": row["received_at"]}
        for row in conn.execute(
            "SELECT order_id, event_type, received_at FROM pending_events ORDER BY order_id"
        ).fetchall()
    ] + [
        {"order_id": row["order_id"], "event_type": "refund", "received_at": row["received_at"]}
        for row in conn.execute(
            "SELECT order_id, refund_id, received_at FROM pending_refunds ORDER BY order_id"
        ).fetchall()
    ] + [
        {"order_id": None, "event_type": "bank_statement", "received_at": row["received_at"]}
        for row in conn.execute(
            "SELECT bank_txn_id, received_at FROM pending_statements ORDER BY bank_txn_id"
        ).fetchall()
    ]

    return 200, {
        "ok": True,
        "as_of": as_of,
        "orders": orders,
        "ledger_entries": ledger,
        "accounts": accounts,
        "campaigns": campaigns,
        "closed_periods": closed,
        "withdrawals": withdrawals,
        "bank_statements": statements,
        "pending_out_of_order": pending_pool,
    }


def _decimals(conn: sqlite3.Connection, currency: str | None) -> int:
    row = conn.execute(
        "SELECT decimals FROM accounts WHERE currency = ? LIMIT 1", (currency,)
    ).fetchone()
    return int(row["decimals"]) if row is not None else 2
