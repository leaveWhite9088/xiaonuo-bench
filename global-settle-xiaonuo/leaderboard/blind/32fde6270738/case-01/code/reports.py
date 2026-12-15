# -*- coding: utf-8 -*-
"""多视角审计报表服务：组织账本汇总（#26）、骑手对账单（#27）与商家月度税票预览（#28）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from accounts import get_account_balance_api
from auth_org import (
    assert_entity_balance_access,
    assert_org_access,
    build_org_snapshot,
    get_ancestors_chain,
    is_actor_hq,
)
from errors import ApiError
from rules import get_currency_decimals
from utils import fmt_amount, iso_epoch_ms


def _collect_subtree_ids(root_id: str, nodes: dict[str, dict[str, Any]]) -> set[str]:
    subtree: set[str] = {root_id}
    changed = True
    while changed:
        changed = False
        for nid, nd in nodes.items():
            if nid not in subtree and nd.get("parent_id") in subtree:
                subtree.add(nid)
                changed = True
    return subtree


def get_org_ledger_api(
    conn: sqlite3.Connection,
    org_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    period = query.get("period")
    as_of_raw = query.get("as_of")
    attr_mode = str(query.get("attribution_mode") or "OCCURRENCE").strip().upper()
    if attr_mode not in ("OCCURRENCE", "CURRENT"):
        raise ApiError(400, "INVALID_ATTRIBUTION_MODE", f"非法归属模式: {attr_mode}")

    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None
    nodes = build_org_snapshot(conn, at_ms=as_of_ms, as_of_ms=as_of_ms)
    if org_id not in nodes:
        raise ApiError(404, "ORG_NOT_FOUND", f"组织节点不存在: {org_id}")

    assert_org_access(actor_id, org_id, nodes)
    org_type = nodes[org_id]["node_type"]
    subtree_ids = _collect_subtree_ids(org_id, nodes)

    clauses = []
    params: list[Any] = []
    if period:
        clauses.append("period = ?")
        params.append(period)
    if as_of_ms is not None:
        clauses.append("recorded_ms <= ?")
        params.append(as_of_ms)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    rows = conn.execute(
        f"SELECT * FROM ledger_entries {where_sql} ORDER BY seq ASC",
        tuple(params),
    ).fetchall()

    matched_entries: list[dict[str, Any]] = []
    totals_dec: dict[str, dict[str, Decimal]] = {}
    ccy_decimals: dict[str, int] = {}

    for le in rows:
        keep = False
        if org_type == "HQ":
            keep = True
        elif attr_mode == "OCCURRENCE":
            if org_type == "AGENT":
                keep = le["agent_id"] == org_id
            elif org_type == "MERCHANT":
                keep = le["merchant_id"] == org_id
            elif org_type == "STORE":
                keep = le["store_id"] == org_id
        else:
            # CURRENT 归属：优先按门店最新所属组织树归集，无门店分录按商家/代理当前归属归集
            if le["store_id"] and le["store_id"] in nodes:
                keep = le["store_id"] in subtree_ids
            elif le["merchant_id"] and le["merchant_id"] in nodes:
                keep = le["merchant_id"] in subtree_ids
            elif le["agent_id"] and le["agent_id"] in nodes:
                keep = le["agent_id"] in subtree_ids

        if not keep:
            continue

        ccy = le["currency"]
        ccy_decimals[ccy] = int(le["currency_decimals"])
        bucket = totals_dec.setdefault(
            ccy,
            {
                "merchant_delta": Decimal("0"),
                "platform_delta": Decimal("0"),
                "agent_delta": Decimal("0"),
                "rider_delta": Decimal("0"),
                "tax_delta": Decimal("0"),
                "customer_cash_delta": Decimal("0"),
            },
        )
        bucket["merchant_delta"] += Decimal(le["merchant_delta"])
        bucket["platform_delta"] += Decimal(le["platform_delta"])
        bucket["agent_delta"] += Decimal(le["agent_delta"])
        bucket["rider_delta"] += Decimal(le["rider_delta"])
        bucket["tax_delta"] += Decimal(le["tax_delta"])
        bucket["customer_cash_delta"] += Decimal(le["customer_cash_delta"])

        matched_entries.append(
            {
                "entry_id": le["entry_id"],
                "order_id": le["order_id"],
                "entry_type": le["entry_type"],
                "period": le["period"],
                "currency": ccy,
                "merchant_id": le["merchant_id"],
                "agent_id": le["agent_id"],
                "rider_id": le["rider_id"],
                "merchant_delta": le["merchant_delta"],
                "platform_delta": le["platform_delta"],
                "agent_delta": le["agent_delta"],
                "rider_delta": le["rider_delta"],
                "tax_delta": le["tax_delta"],
                "customer_cash_delta": le["customer_cash_delta"],
                "occurred_at": le["occurred_at"],
                "recorded_at": le["recorded_at"],
                "explanation": le["explanation"],
            }
        )

    totals_out: dict[str, dict[str, str]] = {}
    for ccy, b in totals_dec.items():
        dec = ccy_decimals.get(ccy, get_currency_decimals(conn, ccy))
        totals_out[ccy] = {k: fmt_amount(v, dec) for k, v in b.items()}

    return {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": attr_mode,
        "entry_count": len(matched_entries),
        "totals_by_currency": totals_out,
        "entries": matched_entries,
    }


def get_rider_statement_api(
    conn: sqlite3.Connection,
    rider_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    period = query.get("period")
    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    assert_entity_balance_access(conn, actor_id, rider_id, as_of_ms=as_of_ms)

    currency = str(query.get("currency") or "").strip().upper()
    if not currency:
        r_row = conn.execute("SELECT country FROM riders WHERE rider_id = ?", (rider_id,)).fetchone()
        if r_row is not None:
            rule_row = conn.execute(
                "SELECT settlement_currency FROM settlement_rules WHERE country = ? ORDER BY published_ms DESC LIMIT 1",
                (r_row["country"],),
            ).fetchone()
            if rule_row is not None:
                currency = rule_row["settlement_currency"]
        if not currency:
            acc_row = conn.execute("SELECT currency FROM accounts WHERE entity_id = ? LIMIT 1", (rider_id,)).fetchone()
            currency = acc_row["currency"] if acc_row is not None else "EUR"

    decimals = get_currency_decimals(conn, currency)
    bal_resp = get_account_balance_api(
        conn,
        rider_id,
        {"currency": currency, **({"as_of": as_of_raw} if as_of_raw else {})},
        actor_id,
    )

    le_clauses = ["rider_id = ?", "currency = ?"]
    le_params: list[Any] = [rider_id, currency]
    if period:
        le_clauses.append("period = ?")
        le_params.append(period)
    if as_of_ms is not None:
        le_clauses.append("recorded_ms <= ?")
        le_params.append(as_of_ms)
    le_rows = conn.execute(
        f"SELECT rider_delta FROM ledger_entries WHERE {' AND '.join(le_clauses)}",
        tuple(le_params),
    ).fetchall()
    total_earned = sum((Decimal(r["rider_delta"]) for r in le_rows), Decimal("0"))

    ord_clauses = ["rider_id = ?", "settlement_currency = ?", "status IN ('COMPLETED', 'CANCELLED')"]
    ord_params: list[Any] = [rider_id, currency]
    if period:
        ord_clauses.append("settled_period = ?")
        ord_params.append(period)
    if as_of_ms is not None:
        ord_clauses.append("settled_recorded_ms IS NOT NULL AND settled_recorded_ms <= ?")
        ord_params.append(as_of_ms)
    ord_rows = conn.execute(
        f"SELECT status, net_splits_json FROM orders WHERE {' AND '.join(ord_clauses)}",
        tuple(ord_params),
    ).fetchall()

    completed_cnt = 0
    cancelled_comp_cnt = 0
    for o in ord_rows:
        if o["status"] == "COMPLETED":
            completed_cnt += 1
        elif o["status"] == "CANCELLED":
            sp = json.loads(o["net_splits_json"] or "{}")
            if Decimal(str(sp.get("rider_net", "0"))) > Decimal("0"):
                cancelled_comp_cnt += 1

    return {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": bal_resp["pending_balance"],
        "settled_balance": bal_resp["settled_balance"],
        "total_earned": fmt_amount(total_earned, decimals),
        "completed_orders_count": completed_cnt,
        "cancelled_comp_count": cancelled_comp_cnt,
    }


def get_merchant_invoice_preview_api(
    conn: sqlite3.Connection,
    merchant_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    period = str(query.get("period") or "").strip()
    currency = str(query.get("currency") or "").strip().upper()
    as_of_raw = query.get("as_of")
    if not period or not currency:
        raise ApiError(400, "MISSING_PARAMS", "缺少必填查询参数 period 或 currency")

    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None
    nodes = build_org_snapshot(conn, at_ms=as_of_ms, as_of_ms=as_of_ms)
    if merchant_id not in nodes:
        raise ApiError(404, "MERCHANT_NOT_FOUND", f"商家不存在: {merchant_id}")
    assert_org_access(actor_id, merchant_id, nodes)

    decimals = get_currency_decimals(conn, currency)

    # 1. 从总账聚合 gross_customer_paid、订单净税额 total_tax 及最终净收入 net_merchant_revenue
    le_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
    le_params: list[Any] = [merchant_id, period, currency]
    if as_of_ms is not None:
        le_clauses.append("recorded_ms <= ?")
        le_params.append(as_of_ms)
    le_rows = conn.execute(
        f"SELECT entry_type, merchant_delta, tax_delta, customer_cash_delta FROM ledger_entries WHERE {' AND '.join(le_clauses)}",
        tuple(le_params),
    ).fetchall()

    gross_paid = Decimal("0")
    total_order_tax = Decimal("0")
    net_merch_rev = Decimal("0")
    for le in le_rows:
        if le["entry_type"] != "BANK_RETURN_FEE":
            gross_paid += Decimal(le["customer_cash_delta"])
        net_merch_rev += Decimal(le["merchant_delta"])
        if le["entry_type"] != "VAS_CHARGE":
            total_order_tax += Decimal(le["tax_delta"])

    # 2. 按品类汇总税额明细（订单结算/取消分类税额 + 售后退款分类税额冲减）
    tax_by_cat: dict[str, Decimal] = {}
    ord_le_clauses = [
        "le.merchant_id = ?",
        "le.period = ?",
        "le.currency = ?",
        "le.entry_type IN ('SETTLEMENT', 'CANCELLATION')",
    ]
    ord_le_params: list[Any] = [merchant_id, period, currency]
    if as_of_ms is not None:
        ord_le_clauses.append("le.recorded_ms <= ?")
        ord_le_params.append(as_of_ms)
    for orow in conn.execute(
        f"""
        SELECT o.tax_breakdown_json
        FROM ledger_entries le
        JOIN orders o ON o.order_id = le.order_id
        WHERE {' AND '.join(ord_le_clauses)}
        """,
        tuple(ord_le_params),
    ).fetchall():
        tbd = json.loads(orow["tax_breakdown_json"] or "{}")
        for cat, val in tbd.items():
            tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + Decimal(str(val))

    ref_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
    ref_params: list[Any] = [merchant_id, period, currency]
    if as_of_ms is not None:
        ref_clauses.append("recorded_ms <= ?")
        ref_params.append(as_of_ms)
    for rrow in conn.execute(
        f"SELECT tax_breakdown_delta_json FROM order_refunds WHERE {' AND '.join(ref_clauses)}",
        tuple(ref_params),
    ).fetchall():
        rbd = json.loads(rrow["tax_breakdown_delta_json"] or "{}")
        for cat, val in rbd.items():
            tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + Decimal(str(val))

    tax_by_cat_out = {
        cat: fmt_amount(val, decimals)
        for cat, val in tax_by_cat.items()
        if val != Decimal("0") or len(tax_by_cat) == 1
    }

    # 3. 聚合增值服务费（不含税费与税额）
    vas_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
    vas_params: list[Any] = [merchant_id, period, currency]
    if as_of_ms is not None:
        vas_clauses.append("recorded_ms <= ?")
        vas_params.append(as_of_ms)
    vas_rows = conn.execute(
        f"SELECT amount_ex_tax, tax_amount FROM vas_charges WHERE {' AND '.join(vas_clauses)}",
        tuple(vas_params),
    ).fetchall()
    vas_ex = sum((Decimal(r["amount_ex_tax"]) for r in vas_rows), Decimal("0"))
    vas_tax = sum((Decimal(r["tax_amount"]) for r in vas_rows), Decimal("0"))

    return {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_amount(gross_paid, decimals),
        "total_tax": fmt_amount(total_order_tax, decimals),
        "tax_by_category": tax_by_cat_out,
        "value_added_fees_ex_tax": fmt_amount(vas_ex, decimals),
        "value_added_tax": fmt_amount(vas_tax, decimals),
        "net_merchant_revenue": fmt_amount(net_merch_rev, decimals),
    }
