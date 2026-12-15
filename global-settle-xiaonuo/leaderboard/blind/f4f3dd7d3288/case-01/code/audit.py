# -*- coding: utf-8 -*-
"""总部全量双时间线审计快照导出（#38，仅 HQ）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import accounts
from money import fmt_money, parse_decimal
from orgs import _actor_is_hq
from timeutil import parse_ts


def audit_snapshot(conn: sqlite3.Connection, actor: str, query: dict) -> tuple[int, dict]:
    if not _actor_is_hq(conn, actor):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    as_of = query.get("as_of") or None
    as_of_dt = parse_ts(as_of) if as_of else None

    def visible(recorded_at: str | None) -> bool:
        if as_of_dt is None:
            return True
        if not recorded_at:
            return False
        return parse_ts(recorded_at) <= as_of_dt

    orders_out = []
    released_map: dict[str, bool] = {}
    for row in conn.execute(
        "SELECT order_id, released FROM ledger_entries", ()
    ).fetchall():
        released_map[row["order_id"]] = released_map.get(row["order_id"], False) or bool(row["released"])
    for o in conn.execute("SELECT * FROM orders ORDER BY rowid").fetchall():
        if not visible(o["recorded_at"]):
            continue
        if o["status"] in ("COMPLETED", "CANCELLED"):
            funds = "RELEASED" if released_map.get(o["order_id"]) else "PENDING"
        else:
            funds = "UNSETTLED"
        orders_out.append({
            "order_id": o["order_id"],
            "country": o["country"],
            "store_id": o["store_id"],
            "status": o["status"],
            "funds_stage": funds,
            "settlement_currency": o["settlement_currency"],
        })

    ledger_out = []
    for e in conn.execute("SELECT * FROM ledger_entries ORDER BY rowid").fetchall():
        if not visible(e["recorded_at"]):
            continue
        ledger_out.append({
            "entry_id": e["entry_id"], "order_id": e["order_id"],
            "entry_type": e["entry_type"], "country": e["country"],
            "period": e["period"], "currency": e["currency"],
            "merchant_id": e["merchant_id"], "agent_id": e["agent_id"],
            "rider_id": e["rider_id"],
            "merchant_delta": e["merchant_delta"], "platform_delta": e["platform_delta"],
            "agent_delta": e["agent_delta"], "rider_delta": e["rider_delta"],
            "tax_delta": e["tax_delta"], "customer_cash_delta": e["customer_cash_delta"],
            "occurred_at": e["occurred_at"], "recorded_at": e["recorded_at"],
        })

    accounts_out = []
    entities = conn.execute(
        "SELECT DISTINCT entity_id, currency FROM account_movements"
    ).fetchall()
    for row in sorted(entities, key=lambda r: (r["entity_id"], r["currency"])):
        sums = accounts.all_bucket_sums(conn, row["entity_id"], row["currency"], as_of)
        decimals = accounts.currency_decimals(conn, row["currency"])
        available = sums["SETTLED"] - sums["FROZEN"] - sums["PENDING_WITHDRAWAL"]
        if available < 0:
            available = Decimal("0")
        accounts_out.append({
            "entity_id": row["entity_id"], "currency": row["currency"],
            "pending_balance": fmt_money(sums["PENDING"], decimals),
            "settled_balance": fmt_money(sums["SETTLED"], decimals),
            "frozen_balance": fmt_money(sums["FROZEN"], decimals),
            "debt_balance": fmt_money(sums["DEBT"], decimals),
            "withdrawn_total": fmt_money(sums["WITHDRAWN"], decimals),
            "pending_withdrawal": fmt_money(sums["PENDING_WITHDRAWAL"], decimals),
            "available_balance": fmt_money(available, decimals),
        })

    campaigns_out = []
    for c in conn.execute("SELECT * FROM campaigns ORDER BY campaign_id").fetchall():
        if not visible(c["recorded_at"]):
            continue
        cap = parse_decimal(c["budget_cap"])
        used = parse_decimal(c["budget_used"])
        decimals = accounts.currency_decimals(conn, c["currency"])
        campaigns_out.append({
            "campaign_id": c["campaign_id"], "currency": c["currency"],
            "budget_cap": fmt_money(cap, decimals),
            "budget_used": fmt_money(used, decimals),
            "budget_remaining": fmt_money(cap - used, decimals),
        })

    closed_out = []
    for p in conn.execute("SELECT * FROM closed_periods ORDER BY country, period").fetchall():
        if not visible(p["closed_at"]):
            continue
        closed_out.append({"country": p["country"], "period": p["period"],
                           "closed_at": p["closed_at"]})

    withdrawals_out = []
    for w in conn.execute("SELECT * FROM withdrawals ORDER BY rowid").fetchall():
        if not visible(w["recorded_at"]):
            continue
        withdrawals_out.append({
            "withdrawal_id": w["withdrawal_id"], "entity_id": w["entity_id"],
            "amount": w["amount"], "currency": w["currency"],
            "payout_currency": w["payout_currency"], "payout_amount": w["payout_amount"],
            "status": w["status"],
        })

    statements_out = []
    for s in conn.execute("SELECT * FROM bank_statements ORDER BY rowid").fetchall():
        if not visible(s["recorded_at"]):
            continue
        statements_out.append({
            "bank_txn_id": s["bank_txn_id"], "entity_id": s["entity_id"],
            "currency": s["currency"], "paid_amount": s["paid_amount"],
            "bank_fee": s["bank_fee"], "status": s["status"],
        })

    pending_out = []
    for p in conn.execute("SELECT * FROM pending_events ORDER BY rowid").fetchall():
        if not visible(p["recorded_at"]):
            continue
        pending_out.append({
            "event_id": p["event_id"], "order_id": p["order_id"],
            "event_type": p["event_type"], "occurred_at": p["occurred_at"],
            "recorded_at": p["recorded_at"],
        })

    return 200, {
        "ok": True,
        "as_of": as_of,
        "orders": orders_out,
        "ledger_entries": ledger_out,
        "accounts": accounts_out,
        "campaigns": campaigns_out,
        "closed_periods": closed_out,
        "withdrawals": withdrawals_out,
        "bank_statements": statements_out,
        "pending_out_of_order": pending_out,
    }
