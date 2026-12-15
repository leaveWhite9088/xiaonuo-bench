# -*- coding: utf-8 -*-
"""组织账本汇总、骑手收入对账单与商家月度发票预览报表模块（#26–#28）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import get_actor_id
from money import ZERO, fmt_amount, parse_decimal, ts_le
from orgs import (
    can_actor_view_entity,
    get_descendant_ids,
    is_ancestor_or_self,
    resolve_org_snapshot,
    resolve_store_lineage,
)
from rules import get_currency_decimals


def get_org_ledger(conn: sqlite3.Connection, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    period = query.get("period")
    attribution_mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()

    snapshot = resolve_org_snapshot(conn, as_of=as_of)
    if org_id != "HQ" and org_id not in snapshot:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

    actor_id = get_actor_id()
    if actor_id != "HQ" and not is_ancestor_or_self(snapshot, actor_id, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    scope_ids = {org_id} | set(get_descendant_ids(snapshot, org_id))

    rows = conn.execute(
        """
        SELECT le.*, o.store_id AS ord_store_id
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        ORDER BY le.id ASC
        """
    ).fetchall()

    store_lineage_cache: dict[str, tuple[str | None, str | None]] = {}
    entries: list[dict[str, Any]] = []
    totals_raw: dict[str, dict[str, Decimal]] = {}

    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        if period and r["period"] != period:
            continue

        if org_id != "HQ":
            if attribution_mode == "CURRENT" and r["ord_store_id"]:
                sid = r["ord_store_id"]
                if sid not in store_lineage_cache:
                    store_lineage_cache[sid] = resolve_store_lineage(conn, sid, as_of=as_of)
                cur_m, cur_a = store_lineage_cache[sid]
                if cur_m not in scope_ids and cur_a not in scope_ids and sid not in scope_ids:
                    continue
            else:
                if (
                    r["merchant_id"] not in scope_ids
                    and r["agent_id"] not in scope_ids
                    and (r["ord_store_id"] not in scope_ids)
                ):
                    continue

        ccy = r["currency"]
        if ccy not in totals_raw:
            totals_raw[ccy] = {
                "merchant_delta": ZERO,
                "platform_delta": ZERO,
                "agent_delta": ZERO,
                "rider_delta": ZERO,
                "tax_delta": ZERO,
                "customer_cash_delta": ZERO,
            }
        t = totals_raw[ccy]
        t["merchant_delta"] += parse_decimal(r["merchant_delta"], "m")
        t["platform_delta"] += parse_decimal(r["platform_delta"], "p")
        t["agent_delta"] += parse_decimal(r["agent_delta"], "a")
        t["rider_delta"] += parse_decimal(r["rider_delta"], "r")
        t["tax_delta"] += parse_decimal(r["tax_delta"], "t")
        t["customer_cash_delta"] += parse_decimal(r["customer_cash_delta"], "c")

        entries.append({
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
        })

    totals_by_currency: dict[str, dict[str, str]] = {}
    for ccy, t in totals_raw.items():
        dec = get_currency_decimals(conn, ccy)
        totals_by_currency[ccy] = {k: fmt_amount(v, dec) for k, v in t.items()}

    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": attribution_mode,
        "entry_count": len(entries),
        "totals_by_currency": totals_by_currency,
        "entries": entries,
    }


def get_rider_statement(conn: sqlite3.Connection, rider_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    period = query.get("period")
    currency = (query.get("currency") or "").strip().upper()

    actor_id = get_actor_id()
    if not can_actor_view_entity(conn, actor_id, rider_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    if not currency:
        row = conn.execute("SELECT currency FROM ledger_entries WHERE rider_id = ? LIMIT 1", (rider_id,)).fetchone()
        currency = row["currency"] if row else "EUR"

    decimals = get_currency_decimals(conn, currency)
    rows = conn.execute(
        """
        SELECT le.*, o.funds_stage, o.release_recorded_at
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        WHERE le.rider_id = ? AND le.currency = ?
        ORDER BY le.id ASC
        """,
        (rider_id, currency),
    ).fetchall()

    pending_bal = ZERO
    settled_bal = ZERO
    completed_orders = set()
    cancelled_comp_orders = set()

    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        if period and r["period"] != period:
            continue

        delta = parse_decimal(r["rider_delta"], "rider_delta")
        is_released = r["funds_stage"] == "RELEASED" if r["funds_stage"] is not None else True
        if is_released and as_of is not None and r["release_recorded_at"]:
            is_released = ts_le(r["release_recorded_at"], as_of)

        if is_released:
            settled_bal += delta
        else:
            pending_bal += delta

        if r["entry_type"] == "SETTLEMENT":
            completed_orders.add(r["order_id"])
        elif r["entry_type"] == "CANCEL_SETTLEMENT" and delta > ZERO:
            cancelled_comp_orders.add(r["order_id"])

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": fmt_amount(pending_bal, decimals),
        "settled_balance": fmt_amount(settled_bal, decimals),
        "total_earned": fmt_amount(pending_bal + settled_bal, decimals),
        "completed_orders_count": len(completed_orders),
        "cancelled_comp_count": len(cancelled_comp_orders),
    }


def preview_merchant_invoice(conn: sqlite3.Connection, merchant_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    period = (query.get("period") or "").strip()
    currency = (query.get("currency") or "").strip().upper()
    if not period or not currency:
        return 400, {"ok": False, "error": "MISSING_PERIOD_OR_CURRENCY"}

    actor_id = get_actor_id()
    if not can_actor_view_entity(conn, actor_id, merchant_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = get_currency_decimals(conn, currency)
    rows = conn.execute(
        """
        SELECT entry_type, order_id, merchant_delta, tax_delta, customer_cash_delta, recorded_at
        FROM ledger_entries
        WHERE merchant_id = ? AND period = ? AND currency = ?
        ORDER BY id ASC
        """,
        (merchant_id, period, currency),
    ).fetchall()

    gross_cust = ZERO
    total_tax = ZERO
    net_merch_rev = ZERO
    order_ids = set()

    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        net_merch_rev += parse_decimal(r["merchant_delta"], "m")
        if r["entry_type"] in {"SETTLEMENT", "CANCEL_SETTLEMENT", "REFUND"}:
            gross_cust += parse_decimal(r["customer_cash_delta"], "c")
            total_tax += parse_decimal(r["tax_delta"], "t")
            order_ids.add(r["order_id"])

    # 按品类汇总税额（若发生整单/部分退税则按总税额比例缩减，保证之和等于 total_tax）
    cat_tax_raw: dict[str, Decimal] = {}
    for oid in order_ids:
        orow = conn.execute("SELECT tax_breakdown_json, recorded_at FROM orders WHERE order_id = ?", (oid,)).fetchone()
        if orow is None or (as_of is not None and not ts_le(orow["recorded_at"], as_of)):
            continue
        bd = json.loads(orow["tax_breakdown_json"] or "{}")
        for cat, amt in bd.items():
            cat_tax_raw[cat] = cat_tax_raw.get(cat, ZERO) + parse_decimal(amt, "cat_tax")

    raw_sum = sum(cat_tax_raw.values())
    tax_by_category: dict[str, str] = {}
    if raw_sum > ZERO and total_tax != raw_sum:
        ratio = total_tax / raw_sum
        cats = list(cat_tax_raw.keys())
        running = ZERO
        for idx, c in enumerate(cats):
            if idx == len(cats) - 1:
                val = total_tax - running
            else:
                val = (cat_tax_raw[c] * ratio).quantize(Decimal("1" if decimals <= 0 else "0." + "0" * (decimals - 1) + "1"))
                running += val
            tax_by_category[c] = fmt_amount(val, decimals)
    else:
        for c, v in cat_tax_raw.items():
            tax_by_category[c] = fmt_amount(v, decimals)

    vas_rows = conn.execute(
        """
        SELECT amount_ex_tax, tax_amount, recorded_at
        FROM value_added_charges
        WHERE merchant_id = ? AND currency = ? AND substr(occurred_at, 1, 7) = ?
        """,
        (merchant_id, currency, period),
    ).fetchall()
    vas_ex_tax = ZERO
    vas_tax = ZERO
    for vr in vas_rows:
        if as_of is not None and not ts_le(vr["recorded_at"], as_of):
            continue
        vas_ex_tax += parse_decimal(vr["amount_ex_tax"], "vas_ex")
        vas_tax += parse_decimal(vr["tax_amount"], "vas_tx")

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_amount(gross_cust, decimals),
        "total_tax": fmt_amount(total_tax, decimals),
        "tax_by_category": tax_by_category,
        "value_added_fees_ex_tax": fmt_amount(vas_ex_tax, decimals),
        "value_added_tax": fmt_amount(vas_tax, decimals),
        "net_merchant_revenue": fmt_amount(net_merch_rev, decimals),
    }
