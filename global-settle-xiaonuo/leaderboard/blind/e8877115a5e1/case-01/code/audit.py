# -*- coding: utf-8 -*-
"""总部全量双时间线审计快照：按知晓时点导出订单、总账、账户、活动、关账、提现、水单与乱序池。"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import campaigns
import ledger
from money import ZERO, fmt, parse_amount


def _dec(value: Any) -> Decimal:
    return parse_amount(value, "snapshot", allow_negative=True)


def snapshot(conn, as_of: str | None, decimals_for) -> dict:
    order_sql = "SELECT * FROM orders"
    order_params: list[Any] = []
    if as_of:
        order_sql += " WHERE recorded_at <= ?"
        order_params.append(as_of)
    order_sql += " ORDER BY order_id ASC"
    orders = [{
        "order_id": row["order_id"],
        "country": row["country"],
        "store_id": row["store_id"],
        "status": row["status"],
        "funds_stage": row["funds_stage"],
        "settlement_currency": row["settlement_currency"],
    } for row in conn.execute(order_sql, order_params).fetchall()]

    entry_sql = "SELECT * FROM ledger_entries"
    entry_params: list[Any] = []
    if as_of:
        entry_sql += " WHERE recorded_at <= ?"
        entry_params.append(as_of)
    entry_sql += " ORDER BY id ASC"
    entries = []
    for row in conn.execute(entry_sql, entry_params).fetchall():
        decimals = decimals_for(row["currency"] or "")
        entries.append({
            "entry_id": row["entry_id"],
            "order_id": row["order_id"],
            "entry_type": row["entry_type"],
            "country": row["country"],
            "period": row["period"],
            "currency": row["currency"],
            "merchant_id": row["merchant_id"],
            "agent_id": row["agent_id"],
            "rider_id": row["rider_id"],
            "merchant_delta": fmt(_dec(row["merchant_delta"]), decimals),
            "platform_delta": fmt(_dec(row["platform_delta"]), decimals),
            "agent_delta": fmt(_dec(row["agent_delta"]), decimals),
            "rider_delta": fmt(_dec(row["rider_delta"]), decimals),
            "tax_delta": fmt(_dec(row["tax_delta"]), decimals),
            "customer_cash_delta": fmt(_dec(row["customer_cash_delta"]), decimals),
            "occurred_at": row["occurred_at"],
            "recorded_at": row["recorded_at"],
        })

    account_sql = "SELECT * FROM accounts"
    account_params: list[Any] = []
    if as_of:
        account_sql += " WHERE updated_at <= ?"
        account_params.append(as_of)
    account_sql += " ORDER BY entity_id ASC, currency ASC"
    accounts = []
    for row in conn.execute(account_sql, account_params).fetchall():
        decimals = decimals_for(row["currency"])
        accounts.append(ledger.account_balance(conn, row["entity_id"], row["currency"],
                                              decimals, as_of))

    campaign_rows = conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall()
    campaigns_out = []
    for row in campaign_rows:
        decimals = decimals_for(row["currency"] or "")
        status = campaigns.campaign_status(conn, row["campaign_id"], as_of, decimals)
        campaigns_out.append({
            "campaign_id": row["campaign_id"],
            "currency": row["currency"],
            "budget_cap": status["budget_cap"],
            "budget_used": status["budget_used"],
            "budget_remaining": status["budget_remaining"],
        })

    closure_sql = "SELECT * FROM period_closures"
    closure_params: list[Any] = []
    if as_of:
        closure_sql += " WHERE closed_at <= ?"
        closure_params.append(as_of)
    closure_sql += " ORDER BY country ASC, period ASC"
    closed_periods = [{
        "country": row["country"], "period": row["period"], "closed_at": row["closed_at"],
    } for row in conn.execute(closure_sql, closure_params).fetchall()]

    withdrawal_sql = "SELECT * FROM withdrawals"
    withdrawal_params: list[Any] = []
    if as_of:
        withdrawal_sql += " WHERE recorded_at <= ?"
        withdrawal_params.append(as_of)
    withdrawal_sql += " ORDER BY requested_at ASC, withdrawal_id ASC"
    withdrawals = [{
        "withdrawal_id": row["withdrawal_id"],
        "entity_id": row["entity_id"],
        "amount": fmt(_dec(row["amount"]), decimals_for(row["currency"])),
        "currency": row["currency"],
        "payout_currency": row["payout_currency"],
        "payout_amount": fmt(_dec(row["payout_amount"]), decimals_for(row["payout_currency"])),
        "status": row["status"],
    } for row in conn.execute(withdrawal_sql, withdrawal_params).fetchall()]

    statement_sql = "SELECT * FROM bank_statements"
    statement_params: list[Any] = []
    if as_of:
        statement_sql += " WHERE recorded_at <= ?"
        statement_params.append(as_of)
    statement_sql += " ORDER BY paid_at ASC, bank_txn_id ASC"
    bank_statements = [{
        "bank_txn_id": row["bank_txn_id"],
        "entity_id": row["entity_id"],
        "currency": row["currency"],
        "paid_amount": fmt(_dec(row["paid_amount"]), decimals_for(row["currency"] or "")),
        "bank_fee": fmt(_dec(row["bank_fee"]), decimals_for(row["currency"] or "")),
        "status": row["status"],
    } for row in conn.execute(statement_sql, statement_params).fetchall()]

    staged_sql = "SELECT * FROM staged_events WHERE applied = 0"
    staged_params: list[Any] = []
    if as_of:
        staged_sql += " AND recorded_at <= ?"
        staged_params.append(as_of)
    staged_sql += " ORDER BY id ASC"
    pending_out_of_order = [{
        "order_id": row["order_id"],
        "event_type": row["event_type"],
        "event_id": row["event_id"],
        "recorded_at": row["recorded_at"],
    } for row in conn.execute(staged_sql, staged_params).fetchall()]

    return {
        "ok": True,
        "as_of": as_of,
        "orders": orders,
        "ledger_entries": entries,
        "accounts": accounts,
        "campaigns": campaigns_out,
        "closed_periods": closed_periods,
        "withdrawals": withdrawals,
        "bank_statements": bank_statements,
        "pending_out_of_order": pending_out_of_order,
    }
