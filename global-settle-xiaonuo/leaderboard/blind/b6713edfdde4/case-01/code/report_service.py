# -*- coding: utf-8 -*-
"""多视角审计报表服务：组织账本汇总、骑手收入对账单与商家月度税务发票预览（#26–#28）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from money import ValidationError, ZERO, fmt_amount, to_sortable_ts
from org_service import (
    assert_can_access_entity,
    assert_can_access_org,
    get_org_tree,
    get_rider_profile,
    resolve_store_attribution,
)
from rule_service import get_currency_decimals


def get_org_ledger(
    conn: sqlite3.Connection,
    actor_id: str,
    org_id: str,
    *,
    period: str | None = None,
    as_of: str | None = None,
    attribution_mode: str = "OCCURRENCE",
) -> dict:
    mode = (attribution_mode or "OCCURRENCE").strip().upper()
    if mode not in {"OCCURRENCE", "CURRENT"}:
        raise ValidationError(f"Invalid attribution_mode: {mode}")

    snap = assert_can_access_org(conn, actor_id, org_id, as_of=as_of)
    node = snap[org_id]
    is_hq = node["node_type"] == "HQ"

    tree = get_org_tree(conn, actor_id, org_id, as_of=as_of)
    subtree_ids = set(tree["descendant_ids"]) | {org_id}

    clauses: list[str] = []
    params: list[str] = []
    if period:
        clauses.append("le.period = ?")
        params.append(period.strip())
    if as_of:
        clauses.append("le.recorded_at <= ?")
        params.append(to_sortable_ts(as_of))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    rows = conn.execute(
        f"""
        SELECT le.*, o.store_id AS order_store_id
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        {where}
        ORDER BY le.seq ASC
        """,
        params,
    ).fetchall()

    # 缓存门店当前归属避免重复遍历组织树
    store_cur_cache: dict[str, tuple[str, str]] = {}

    def _matches(r: sqlite3.Row) -> bool:
        if is_hq:
            return True
        store_id = r["order_store_id"]
        if mode == "CURRENT" and store_id:
            if store_id not in store_cur_cache:
                store_cur_cache[store_id] = resolve_store_attribution(conn, store_id, at=None, as_of=as_of)
            cur_m, cur_a = store_cur_cache[store_id]
            return store_id in subtree_ids or cur_m in subtree_ids or cur_a in subtree_ids
        if store_id and store_id in subtree_ids:
            return True
        return r["merchant_id"] in subtree_ids or r["agent_id"] in subtree_ids

    totals_raw: dict[str, dict[str, Decimal]] = {}
    entries_out: list[dict] = []

    for r in rows:
        if not _matches(r):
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
        agg = totals_raw[ccy]
        agg["merchant_delta"] += Decimal(r["merchant_delta"])
        agg["platform_delta"] += Decimal(r["platform_delta"])
        agg["agent_delta"] += Decimal(r["agent_delta"])
        agg["rider_delta"] += Decimal(r["rider_delta"])
        agg["tax_delta"] += Decimal(r["tax_delta"])
        agg["customer_cash_delta"] += Decimal(r["customer_cash_delta"])

        entries_out.append(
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
                "occurred_at": r["occurred_at_raw"],
                "recorded_at": r["recorded_at_raw"],
                "explanation": r["explanation"],
            }
        )

    totals_by_currency: dict[str, dict[str, str]] = {}
    for ccy, agg in totals_raw.items():
        dec = get_currency_decimals(conn, ccy)
        totals_by_currency[ccy] = {k: fmt_amount(v, dec) for k, v in agg.items()}

    return {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": mode,
        "entry_count": len(entries_out),
        "totals_by_currency": totals_by_currency,
        "entries": entries_out,
    }


def get_rider_statement(
    conn: sqlite3.Connection,
    actor_id: str,
    rider_id: str,
    *,
    currency: str | None = None,
    period: str | None = None,
    as_of: str | None = None,
) -> dict:
    assert_can_access_entity(conn, actor_id, rider_id, as_of=as_of)

    ccy = (currency or "").strip().upper()
    if not ccy:
        row = conn.execute(
            "SELECT currency FROM ledger_entries WHERE rider_id = ? ORDER BY seq DESC LIMIT 1",
            (rider_id,),
        ).fetchone()
        if row:
            ccy = row["currency"]
        else:
            prof = get_rider_profile(conn, rider_id, as_of=as_of)
            c_code = prof.get("country")
            if c_code:
                r_row = conn.execute(
                    "SELECT settlement_currency FROM country_rules WHERE country = ? ORDER BY seq DESC LIMIT 1",
                    (c_code,),
                ).fetchone()
                ccy = r_row["settlement_currency"] if r_row else "EUR"
            else:
                ccy = "EUR"

    decimals = get_currency_decimals(conn, ccy)
    as_of_ts = to_sortable_ts(as_of) if as_of else None

    clauses = ["le.rider_id = ?", "le.currency = ?"]
    params: list[str] = [rider_id, ccy]
    if period:
        clauses.append("le.period = ?")
        params.append(period.strip())
    if as_of_ts:
        clauses.append("le.recorded_at <= ?")
        params.append(as_of_ts)

    rows = conn.execute(
        f"""
        SELECT le.order_id, le.entry_type, le.rider_delta, le.is_released_direct,
               o.status AS order_status, o.funds_stage, o.released_recorded_at
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        WHERE {' AND '.join(clauses)}
        """,
        params,
    ).fetchall()

    pending_bal = ZERO
    settled_bal = ZERO
    completed_orders: set[str] = set()
    cancelled_comp_orders: set[str] = set()

    for r in rows:
        d = Decimal(r["rider_delta"])
        is_rel = int(r["is_released_direct"] or 0) == 1 or (
            r["funds_stage"] == "RELEASED"
            and (as_of_ts is None or (r["released_recorded_at"] and r["released_recorded_at"] <= as_of_ts))
        )
        if is_rel:
            settled_bal += d
        else:
            pending_bal += d

        if r["entry_type"] == "SETTLEMENT":
            completed_orders.add(r["order_id"])
        elif r["entry_type"] == "CANCEL_SETTLEMENT" and d > ZERO:
            cancelled_comp_orders.add(r["order_id"])

    total_earned = pending_bal + settled_bal
    return {
        "ok": True,
        "rider_id": rider_id,
        "currency": ccy,
        "pending_balance": fmt_amount(pending_bal, decimals),
        "settled_balance": fmt_amount(settled_bal, decimals),
        "total_earned": fmt_amount(total_earned, decimals),
        "completed_orders_count": len(completed_orders),
        "cancelled_comp_count": len(cancelled_comp_orders),
    }


def get_merchant_invoice_preview(
    conn: sqlite3.Connection,
    actor_id: str,
    merchant_id: str,
    *,
    period: str,
    currency: str,
    as_of: str | None = None,
) -> dict:
    if not period or not currency:
        raise ValidationError("period and currency are required")
    assert_can_access_entity(conn, actor_id, merchant_id, as_of=as_of)

    ccy = currency.strip().upper()
    decimals = get_currency_decimals(conn, ccy)
    as_of_ts = to_sortable_ts(as_of) if as_of else None

    clauses = ["le.merchant_id = ?", "le.period = ?", "le.currency = ?"]
    params: list[str] = [merchant_id, period.strip(), ccy]
    if as_of_ts:
        clauses.append("le.recorded_at <= ?")
        params.append(as_of_ts)

    rows = conn.execute(
        f"""
        SELECT le.*, o.tax_breakdown_json AS order_tax_bd_json
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        WHERE {' AND '.join(clauses)}
        ORDER BY le.seq ASC
        """,
        params,
    ).fetchall()

    gross_customer_paid = ZERO
    total_order_tax = ZERO
    tax_by_cat: dict[str, Decimal] = {}
    vas_ex_tax = ZERO
    vas_tax = ZERO
    net_merchant_revenue = ZERO

    for r in rows:
        etype = r["entry_type"]
        net_merchant_revenue += Decimal(r["merchant_delta"])

        if etype == "VALUE_ADDED_FEE":
            vas_ex_tax += Decimal(r["vas_ex_tax"] or "0")
            vas_tax += Decimal(r["vas_tax"] or "0")
            continue

        gross_customer_paid += Decimal(r["customer_cash_delta"])
        total_order_tax += Decimal(r["tax_delta"])

        bd_raw = json.loads(r["tax_breakdown_json"] or "{}")
        # 兼容第 1 轮历史老订单（ledger_entries.tax_breakdown_json 为空时回退读取 orders.tax_breakdown_json）
        if not bd_raw and etype in ("SETTLEMENT", "CANCEL_SETTLEMENT") and r["order_tax_bd_json"]:
            bd_raw = json.loads(r["order_tax_bd_json"] or "{}")
        for cat, val in bd_raw.items():
            tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + Decimal(str(val))

    tax_by_cat_fmt = {
        cat: fmt_amount(val, decimals)
        for cat, val in sorted(tax_by_cat.items())
        if val != ZERO or True
    }

    return {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period.strip(),
        "currency": ccy,
        "gross_customer_paid": fmt_amount(gross_customer_paid, decimals),
        "total_tax": fmt_amount(total_order_tax, decimals),
        "tax_by_category": tax_by_cat_fmt,
        "value_added_fees_ex_tax": fmt_amount(vas_ex_tax, decimals),
        "value_added_tax": fmt_amount(vas_tax, decimals),
        "net_merchant_revenue": fmt_amount(net_merchant_revenue, decimals),
    }
