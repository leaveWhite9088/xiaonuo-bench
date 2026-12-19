# -*- coding: utf-8 -*-
"""多视角审计报表：组织账本、骑手对账单、商家税票预览。"""
from __future__ import annotations

import json
import sqlite3

import permissions
from money import fmt_minor

_MONEY_COLS = ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta",
               "customer_cash_delta")


def _merchant_set(conn: sqlite3.Connection, org_id: str, as_of: str | None = None) -> set[str]:
    ids = permissions.descendants(conn, org_id, as_of) + [org_id]
    return {i for i in ids}


def org_ledger(conn: sqlite3.Connection, org_id: str, query: dict, actor: str | None) -> tuple[int, dict]:
    node = permissions.fetch_node(conn, org_id)
    if node is None:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND", "org_id": org_id}
    if not permissions.can_view_strict(conn, actor, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    period = query.get("period")
    attribution_mode = (query.get("attribution_mode") or "OCCURRENCE").upper()
    subtree = _merchant_set(conn, org_id)

    sql = "SELECT * FROM ledger_entries WHERE 1=1 "
    params: list = []
    if period:
        sql += "AND period = ? "
        params.append(period)
    sql += "ORDER BY seq ASC"
    rows = conn.execute(sql, params).fetchall()

    selected = []
    for row in rows:
        merchant_id = row["merchant_id"]
        agent_id = row["agent_id"]
        if attribution_mode == "CURRENT" and merchant_id:
            chain = permissions.lineage(conn, str(merchant_id))
            agent_id = chain[1] if len(chain) >= 2 else agent_id
            if len(chain) >= 3:
                merchant_id = chain[1]
        include = False
        if str(node["node_type"]) == "HQ":
            include = True
        elif str(node["node_type"]) == "AGENT":
            include = agent_id == org_id or (merchant_id is not None and merchant_id in subtree)
        else:
            include = merchant_id == org_id
        if include:
            selected.append(row)

    totals: dict[str, dict[str, int]] = {}
    entries = []
    for row in selected:
        currency = str(row["currency"] or "EUR")
        decimals = _decimals(conn, row["merchant_id"], currency)
        bucket = totals.setdefault(currency, {col: 0 for col in _MONEY_COLS})
        for col in _MONEY_COLS:
            bucket[col] += int(row[col] or 0)
        entries.append(
            {
                "entry_id": f"LE_{int(row['seq']):04d}",
                "order_id": row["order_id"],
                "entry_type": row["entry_type"],
                "period": row["period"],
                "currency": currency,
                "merchant_id": row["merchant_id"],
                "agent_id": row["agent_id"],
                "rider_id": row["rider_id"],
                **{col: fmt_minor(int(row[col] or 0), decimals) for col in _MONEY_COLS},
                "occurred_at": row["occurred_at"],
            }
        )

    totals_fmt = {
        currency: {col: fmt_minor(value, _decimals(conn, None, currency)) for col, value in bucket.items()}
        for currency, bucket in totals.items()
    }
    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": attribution_mode,
        "entry_count": len(selected),
        "totals_by_currency": totals_fmt,
        "entries": entries[:500],
    }


def _decimals(conn: sqlite3.Connection, entity_id, currency: str) -> int:
    if entity_id:
        row = conn.execute(
            "SELECT decimals FROM accounts WHERE entity_id = ? AND currency = ?", (entity_id, currency)
        ).fetchone()
        if row is not None:
            return int(row["decimals"])
    row = conn.execute(
        "SELECT decimals FROM accounts WHERE currency = ? LIMIT 1", (currency,)
    ).fetchone()
    return int(row["decimals"]) if row is not None else 2


def rider_statement(conn: sqlite3.Connection, rider_id: str, query: dict, actor: str | None) -> tuple[int, dict]:
    owner = permissions.entity_owner_node(conn, rider_id)
    if owner is None:
        return 404, {"ok": False, "error": "RIDER_NOT_FOUND", "rider_id": rider_id}
    if not permissions.can_view_strict(conn, actor, owner):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    currency = query.get("currency")
    period = query.get("period")

    account = None
    if currency:
        account = conn.execute(
            "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?", (rider_id, currency)
        ).fetchone()
    if account is None:
        account = conn.execute(
            "SELECT * FROM accounts WHERE entity_id = ? ORDER BY pending_minor + settled_minor DESC LIMIT 1",
            (rider_id,),
        ).fetchone()
    if account is not None:
        currency = str(account["currency"])
        decimals = int(account["decimals"])
        pending = int(account["pending_minor"])
        settled = int(account["settled_minor"])
    else:
        currency = currency or "EUR"
        decimals = _decimals(conn, None, currency)
        pending = settled = 0

    sql = "SELECT COALESCE(SUM(rider_delta),0) AS s FROM ledger_entries WHERE rider_id = ? "
    params: list = [rider_id]
    if period:
        sql += "AND period = ? "
        params.append(period)
    earned = int(conn.execute(sql, params).fetchone()["s"])

    completed = conn.execute(
        "SELECT COUNT(*) AS c FROM orders WHERE rider_id = ? AND status = 'COMPLETED'"
        + (" AND period = ?" if period else ""),
        ([rider_id, period] if period else [rider_id]),
    ).fetchone()["c"]
    comp_rows = conn.execute(
        "SELECT splits_json FROM orders WHERE rider_id = ? AND status = 'CANCELLED' "
        + ("AND period = ?" if period else ""),
        ([rider_id, period] if period else [rider_id]),
    ).fetchall()
    comp_count = 0
    for row in comp_rows:
        try:
            if int(json.loads(row["splits_json"] or "{}").get("rider_net", 0)) != 0:
                comp_count += 1
        except Exception:
            continue

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": fmt_minor(pending, decimals),
        "settled_balance": fmt_minor(settled, decimals),
        "total_earned": fmt_minor(earned, decimals),
        "completed_orders_count": int(completed),
        "cancelled_comp_count": int(comp_count),
    }


def invoice_preview(conn: sqlite3.Connection, merchant_id: str, query: dict, actor: str | None) -> tuple[int, dict]:
    if permissions.fetch_node(conn, merchant_id) is None:
        return 404, {"ok": False, "error": "MERCHANT_NOT_FOUND", "merchant_id": merchant_id}
    if not permissions.can_view_strict(conn, actor, merchant_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    period = query.get("period")
    currency = query.get("currency") or "EUR"
    decimals = _decimals(conn, merchant_id, currency)

    sql = "SELECT * FROM ledger_entries WHERE merchant_id = ? AND currency = ? "
    params: list = [merchant_id, currency]
    if period:
        sql += "AND period = ? "
        params.append(period)
    rows = conn.execute(sql, params).fetchall()
    gross = sum(int(row["customer_cash_delta"] or 0) for row in rows)
    total_tax = sum(int(row["tax_delta"] or 0) for row in rows)
    net_revenue = sum(int(row["merchant_delta"] or 0) for row in rows)

    tax_by_category: dict[str, int] = {}
    osql = "SELECT tax_breakdown_json FROM orders WHERE merchant_id = ? "
    oparams: list = [merchant_id]
    if period:
        osql += "AND period = ? "
        oparams.append(period)
    for order in conn.execute(osql, oparams).fetchall():
        for key, value in json.loads(order["tax_breakdown_json"] or "{}").items():
            tax_by_category[str(key)] = tax_by_category.get(str(key), 0) + int(value)

    csql = (
        "SELECT COALESCE(SUM(amount_ex_minor),0) AS ex, COALESCE(SUM(tax_minor),0) AS tax "
        "FROM value_added_charges WHERE merchant_id = ? AND currency = ? "
    )
    cparams: list = [merchant_id, currency]
    if period:
        csql += "AND period = ? "
        cparams.append(period)
    charge = conn.execute(csql, cparams).fetchone()

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_minor(gross, decimals),
        "total_tax": fmt_minor(total_tax, decimals),
        "tax_by_category": {key: fmt_minor(value, decimals) for key, value in tax_by_category.items()},
        "value_added_fees_ex_tax": fmt_minor(int(charge["ex"]), decimals),
        "value_added_tax": fmt_minor(int(charge["tax"]), decimals),
        "net_merchant_revenue": fmt_minor(net_revenue, decimals),
    }
