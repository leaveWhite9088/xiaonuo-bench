# -*- coding: utf-8 -*-
"""Multi-perspective audit reports: org ledger, rider statement, merchant invoice preview."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from ledger import get_account_balance, get_currency_decimals
from money import D, fmt_amount, parse_iso
from orgs import can_access_entity, get_descendant_ids, get_org_snapshot, resolve_store_ancestry


def get_org_ledger(
    conn: sqlite3.Connection,
    org_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    period = query.get("period")
    as_of = query.get("as_of")
    attribution_mode = (query.get("attribution_mode") or "OCCURRENCE").upper()

    if not can_access_entity(conn, actor_id, org_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    nodes = get_org_snapshot(conn, as_of=as_of)
    if org_id not in nodes and org_id != "HQ":
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

    scope_ids = {org_id} | set(get_descendant_ids(nodes, org_id))
    as_of_dt = parse_iso(as_of) if as_of else None

    rows = conn.execute(
        """
        SELECT le.*, o.store_id
        FROM ledger_entries le
        LEFT JOIN orders o ON le.order_id = o.order_id
        ORDER BY le.recorded_at ASC, le.entry_id ASC
        """
    ).fetchall()

    matched_entries = []
    totals: dict[str, dict[str, Decimal]] = {}

    for r in rows:
        if period and r["period"] != period:
            continue
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue

        in_scope = False
        if org_id == "HQ" or (org_id in nodes and nodes[org_id]["node_type"] == "HQ"):
            in_scope = True
        elif attribution_mode == "CURRENT" and r["store_id"]:
            cur_m, cur_a = resolve_store_ancestry(conn, r["store_id"], at=None, as_of=as_of)
            if r["store_id"] in scope_ids or (cur_m and cur_m in scope_ids) or (cur_a and cur_a in scope_ids):
                in_scope = True
        else:
            if (
                (r["merchant_id"] and r["merchant_id"] in scope_ids)
                or (r["agent_id"] and r["agent_id"] in scope_ids)
                or (r["store_id"] and r["store_id"] in scope_ids)
            ):
                in_scope = True

        if not in_scope:
            continue

        ccy = r["currency"]
        if ccy not in totals:
            totals[ccy] = {
                "merchant_delta": Decimal("0"),
                "platform_delta": Decimal("0"),
                "agent_delta": Decimal("0"),
                "rider_delta": Decimal("0"),
                "tax_delta": Decimal("0"),
                "customer_cash_delta": Decimal("0"),
            }
        for k in totals[ccy]:
            totals[ccy][k] += D(r[k])

        matched_entries.append(
            {
                "entry_id": r["entry_id"],
                "order_id": r["order_id"],
                "entry_type": r["entry_type"],
                "period": r["period"],
                "currency": ccy,
                "merchant_id": r["merchant_id"],
                "agent_id": r["agent_id"],
                "rider_id": r["rider_id"],
                "merchant_delta": r["merchant_delta"],
                "platform_delta": r["platform_delta"],
                "agent_delta": r["agent_delta"],
                "rider_delta": r["rider_delta"],
                "tax_delta": r["tax_delta"],
                "customer_cash_delta": r["customer_cash_delta"],
                "occurred_at": r["occurred_at"],
                "recorded_at": r["recorded_at"],
                "explanation": r["explanation"],
            }
        )

    totals_formatted = {}
    for ccy, t in totals.items():
        dec = get_currency_decimals(conn, ccy)
        totals_formatted[ccy] = {k: fmt_amount(v, dec) for k, v in t.items()}

    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": attribution_mode,
        "entry_count": len(matched_entries),
        "totals_by_currency": totals_formatted,
        "entries": matched_entries,
    }


def get_rider_statement(
    conn: sqlite3.Connection,
    rider_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    currency = query.get("currency")
    period = query.get("period")
    as_of = query.get("as_of")

    if not can_access_entity(conn, actor_id, rider_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of_dt = parse_iso(as_of) if as_of else None
    rows = conn.execute(
        """
        SELECT le.*, o.status AS order_status
        FROM ledger_entries le
        LEFT JOIN orders o ON le.order_id = o.order_id
        WHERE le.rider_id = ?
        """,
        (rider_id,),
    ).fetchall()

    if not currency:
        currency = rows[0]["currency"] if rows else "EUR"
    decimals = get_currency_decimals(conn, currency)

    total_earned = Decimal("0")
    completed_orders = set()
    cancelled_comp_orders = set()

    for r in rows:
        if r["currency"] != currency:
            continue
        if period and r["period"] != period:
            continue
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        rd = D(r["rider_delta"])
        total_earned += rd
        if r["entry_type"] == "SETTLEMENT" and r["order_id"]:
            completed_orders.add(r["order_id"])
        elif r["entry_type"] == "CANCEL_SETTLEMENT" and rd > 0 and r["order_id"]:
            cancelled_comp_orders.add(r["order_id"])

    bal_q = {"currency": currency}
    if as_of:
        bal_q["as_of"] = as_of
    _, bal = get_account_balance(conn, rider_id, bal_q, actor_id)

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": bal["pending_balance"],
        "settled_balance": bal["settled_balance"],
        "total_earned": fmt_amount(total_earned, decimals),
        "completed_orders_count": len(completed_orders),
        "cancelled_comp_count": len(cancelled_comp_orders),
    }


def get_merchant_invoice_preview(
    conn: sqlite3.Connection,
    merchant_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    period = query.get("period")
    currency = query.get("currency")
    as_of = query.get("as_of")
    if not period or not currency:
        return 400, {"ok": False, "error": "MISSING_PARAMS"}

    if not can_access_entity(conn, actor_id, merchant_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = get_currency_decimals(conn, currency)
    as_of_dt = parse_iso(as_of) if as_of else None

    rows = conn.execute(
        """
        SELECT * FROM ledger_entries
        WHERE merchant_id = ? AND currency = ? AND period = ?
        """,
        (merchant_id, currency, period),
    ).fetchall()

    gross_cust_paid = Decimal("0")
    total_tax = Decimal("0")
    net_merch_rev = Decimal("0")
    order_ids = set()

    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        gross_cust_paid += D(r["customer_cash_delta"])
        total_tax += D(r["tax_delta"])
        net_merch_rev += D(r["merchant_delta"])
        if r["order_id"]:
            order_ids.add(r["order_id"])

    # Category tax breakdown from orders in this period
    tax_by_cat: dict[str, Decimal] = {}
    if order_ids:
        placeholders = ",".join("?" for _ in order_ids)
        orows = conn.execute(
            f"SELECT tax_breakdown_json FROM orders WHERE order_id IN ({placeholders})",
            tuple(order_ids),
        ).fetchall()
        for o in orows:
            tb = json.loads(o["tax_breakdown_json"] or "{}")
            for cat, val in tb.items():
                tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + D(val)

    # Value-added charges in this period
    vas_rows = conn.execute(
        """
        SELECT amount_ex_tax, tax_amount, recorded_at FROM value_added_charges
        WHERE merchant_id = ? AND currency = ? AND substr(occurred_at, 1, 7) = ?
        """,
        (merchant_id, currency, period),
    ).fetchall()
    vas_ex = Decimal("0")
    vas_tax = Decimal("0")
    for v in vas_rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(v["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        vas_ex += D(v["amount_ex_tax"])
        vas_tax += D(v["tax_amount"])

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_amount(gross_cust_paid, decimals),
        "total_tax": fmt_amount(total_tax, decimals),
        "tax_by_category": {k: fmt_amount(v, decimals) for k, v in tax_by_cat.items()},
        "value_added_fees_ex_tax": fmt_amount(vas_ex, decimals),
        "value_added_tax": fmt_amount(vas_tax, decimals),
        "net_merchant_revenue": fmt_amount(net_merch_rev, decimals),
    }
