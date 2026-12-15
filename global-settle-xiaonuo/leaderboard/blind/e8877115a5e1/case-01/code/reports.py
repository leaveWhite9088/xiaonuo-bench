# -*- coding: utf-8 -*-
"""多视角审计报表：组织账本汇总、骑手对账单、商家月度税票预览。

三张报表都严格遵守 X-Actor-Id 上下级隔离，并支持 ?as_of= 还原历史知晓时点。
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import ledger
import org
from errors import bad_request
from money import ZERO, fmt, parse_amount

ATTRIBUTION_MODES = ("OCCURRENCE", "CURRENT")
TOTAL_FIELDS = ("merchant_delta", "platform_delta", "agent_delta", "rider_delta",
                "tax_delta", "customer_cash_delta")


def _dec(value: Any) -> Decimal:
    return parse_amount(value, "ledger", allow_negative=True)


def _descendants(conn, org_id: str, as_of: str | None) -> set[str]:
    nodes = org.visible_nodes(conn, as_of)
    children: dict[str, list[str]] = {}
    for row in nodes.values():
        if row["parent_id"]:
            children.setdefault(row["parent_id"], []).append(row["node_id"])
    out = {org_id}
    stack = [org_id]
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            if child not in out:
                out.add(child)
                stack.append(child)
    return out


def _entry_chain(conn, entry, order, mode: str, as_of: str | None) -> set[str]:
    if mode == "CURRENT" and order is not None:
        chain = org.parent_chain(conn, order["store_id"], as_of, as_of)
        return set(chain) if chain else {order["store_id"]}
    ids: list[str] = []
    if order is not None and order["store_id"]:
        ids.append(order["store_id"])
    if entry["merchant_id"]:
        ids.append(entry["merchant_id"])
    if entry["agent_id"]:
        ids.append(entry["agent_id"])
    chain_set: set[str] = set()
    for node_id in ids:
        chain = org.parent_chain(conn, node_id, as_of, as_of)
        chain_set.update(chain if chain else {node_id})
    return chain_set


def org_ledger(conn, org_id: str, query: dict, decimals_for) -> dict:
    mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
    if mode not in ATTRIBUTION_MODES:
        raise bad_request(f"attribution_mode 非法: {mode!r}")
    period = (query.get("period") or "").strip() or None
    as_of = query.get("_as_of")

    chain = org.parent_chain(conn, org_id, as_of, as_of)
    if chain is None:
        raise bad_request(f"组织节点不存在: {org_id}", "NOT_FOUND")

    sql = ("SELECT e.*, o.store_id AS order_store_id, o.merchant_id AS order_merchant_id,"
           " o.agent_id AS order_agent_id FROM ledger_entries e"
           " LEFT JOIN orders o ON o.order_id = e.order_id WHERE 1 = 1")
    params: list[Any] = []
    if period:
        sql += " AND e.period = ?"
        params.append(period)
    if as_of:
        sql += " AND e.recorded_at <= ? AND e.occurred_at <= ?"
        params.extend([as_of, as_of])
    if mode == "OCCURRENCE" and org_id != "HQ":
        scope = _descendants(conn, org_id, as_of)
        placeholders = ", ".join("?" for _ in scope)
        sql += (f" AND (e.merchant_id IN ({placeholders}) OR e.agent_id IN ({placeholders})"
                f" OR o.store_id IN ({placeholders}))")
        params.extend(sorted(scope))
        params.extend(sorted(scope))
        params.extend(sorted(scope))
    sql += " ORDER BY e.id ASC"

    entries: list[dict] = []
    totals: dict[str, dict[str, Decimal]] = {}
    chain_cache: dict[tuple, set[str]] = {}
    for row in conn.execute(sql, params).fetchall():
        order = None
        if row["order_id"]:
            order = {
                "store_id": row["order_store_id"],
                "merchant_id": row["order_merchant_id"],
                "agent_id": row["order_agent_id"],
            }
        if org_id != "HQ":
            cache_key = (row["order_id"], mode)
            chain = chain_cache.get(cache_key)
            if chain is None:
                chain = _entry_chain(conn, row, order, mode, as_of)
                chain_cache[cache_key] = chain
            if org_id not in chain:
                continue
        currency = row["currency"] or ""
        decimals = decimals_for(currency)
        bucket = totals.setdefault(currency, {field: ZERO for field in TOTAL_FIELDS})
        for field in TOTAL_FIELDS:
            bucket[field] += _dec(row[field])
        entries.append(ledger.entry_to_dict(row, decimals))

    return {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": mode,
        "entry_count": len(entries),
        "totals_by_currency": {
            currency: {field: fmt(value, decimals_for(currency)) for field, value in bucket.items()}
            for currency, bucket in totals.items()
        },
        "entries": entries,
    }


def rider_statement(conn, rider_id: str, query: dict, decimals_for) -> dict:
    currency = (query.get("currency") or "").strip().upper()
    period = (query.get("period") or "").strip() or None
    as_of = query.get("_as_of")

    sql = "SELECT * FROM ledger_entries WHERE rider_id = ?"
    params: list[Any] = [rider_id]
    if currency:
        sql += " AND currency = ?"
        params.append(currency)
    if period:
        sql += " AND period = ?"
        params.append(period)
    if as_of:
        sql += " AND recorded_at <= ? AND occurred_at <= ?"
        params.extend([as_of, as_of])
    sql += " ORDER BY id ASC"

    total_earned = ZERO
    completed: set[str] = set()
    cancelled_comp: set[str] = set()
    resolved_currency = currency
    for row in conn.execute(sql, params).fetchall():
        delta = _dec(row["rider_delta"])
        total_earned += delta
        if not resolved_currency:
            resolved_currency = row["currency"] or ""
        if row["entry_type"] == "SETTLEMENT" and row["order_id"]:
            completed.add(row["order_id"])
        elif row["entry_type"] == "CANCELLATION" and row["order_id"] and delta > ZERO:
            cancelled_comp.add(row["order_id"])

    if not resolved_currency:
        resolved_currency = "EUR"
    decimals = decimals_for(resolved_currency)
    balance = ledger.account_balance(conn, rider_id, resolved_currency, decimals, as_of)
    return {
        "ok": True,
        "rider_id": rider_id,
        "currency": resolved_currency,
        "pending_balance": balance["pending_balance"],
        "settled_balance": balance["settled_balance"],
        "total_earned": fmt(total_earned, decimals),
        "completed_orders_count": len(completed),
        "cancelled_comp_count": len(cancelled_comp),
    }


def invoice_preview(conn, merchant_id: str, query: dict, decimals_for) -> dict:
    period = (query.get("period") or "").strip() or None
    currency = (query.get("currency") or "").strip().upper()
    as_of = query.get("_as_of")

    sql = "SELECT * FROM ledger_entries WHERE merchant_id = ?"
    params: list[Any] = [merchant_id]
    if currency:
        sql += " AND currency = ?"
        params.append(currency)
    if period:
        sql += " AND period = ?"
        params.append(period)
    if as_of:
        sql += " AND recorded_at <= ? AND occurred_at <= ?"
        params.extend([as_of, as_of])
    sql += " ORDER BY id ASC"

    gross = ZERO
    tax = ZERO
    merchant_net = ZERO
    resolved_currency = currency
    for row in conn.execute(sql, params).fetchall():
        gross += _dec(row["customer_cash_delta"])
        tax += _dec(row["tax_delta"])
        merchant_net += _dec(row["merchant_delta"])
        if not resolved_currency:
            resolved_currency = row["currency"] or ""
    if not resolved_currency:
        resolved_currency = "EUR"
    decimals = decimals_for(resolved_currency)

    # 分类税额：订单结算时的税目结构 − 退款按税目回冲的部分
    order_sql = "SELECT order_id, tax_breakdown_json FROM orders WHERE merchant_id = ?"
    order_params: list[Any] = [merchant_id]
    if period:
        order_sql += " AND period = ?"
        order_params.append(period)
    if currency:
        order_sql += " AND settlement_currency = ?"
        order_params.append(currency)
    by_category: dict[str, Decimal] = {}
    for row in conn.execute(order_sql, order_params).fetchall():
        for category, value in json.loads(row["tax_breakdown_json"] or "{}").items():
            by_category[category] = by_category.get(category, ZERO) + _dec(value)

    refund_sql = "SELECT tax_by_category_json FROM refunds WHERE order_id IN (SELECT order_id FROM orders WHERE merchant_id = ?"
    refund_params: list[Any] = [merchant_id]
    if period:
        refund_sql += " AND period = ?"
        refund_params.append(period)
    if currency:
        refund_sql += " AND settlement_currency = ?"
        refund_params.append(currency)
    refund_sql += ") AND status = 'APPLIED'"
    if as_of:
        refund_sql += " AND recorded_at <= ?"
        refund_params.append(as_of)
    for row in conn.execute(refund_sql, refund_params).fetchall():
        for category, value in json.loads(row["tax_by_category_json"] or "{}").items():
            by_category[category] = by_category.get(category, ZERO) + _dec(value)

    vas_sql = "SELECT amount_ex_tax, tax_amount FROM value_added_charges WHERE merchant_id = ?"
    vas_params: list[Any] = [merchant_id]
    if currency:
        vas_sql += " AND currency = ?"
        vas_params.append(currency)
    if period:
        vas_sql += " AND substr(occurred_at, 1, 7) = ?"
        vas_params.append(period)
    if as_of:
        vas_sql += " AND recorded_at <= ?"
        vas_params.append(as_of)
    vas_ex_tax = ZERO
    vas_tax = ZERO
    for row in conn.execute(vas_sql, vas_params).fetchall():
        vas_ex_tax += _dec(row["amount_ex_tax"])
        vas_tax += _dec(row["tax_amount"])

    return {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": resolved_currency,
        "gross_customer_paid": fmt(gross, decimals),
        "total_tax": fmt(tax, decimals),
        "tax_by_category": {k: fmt(v, decimals) for k, v in by_category.items()},
        "value_added_fees_ex_tax": fmt(vas_ex_tax, decimals),
        "value_added_tax": fmt(vas_tax, decimals),
        "net_merchant_revenue": fmt(merchant_net, decimals),
    }
