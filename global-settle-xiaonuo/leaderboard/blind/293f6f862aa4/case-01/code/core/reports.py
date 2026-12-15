# -*- coding: utf-8 -*-
"""多视角审计报表服务：组织账本汇总（OCCURRENCE / CURRENT）、骑手收入对账单与商家月度税票预览。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.accounts import get_account_balance
from core.org_rider import (
    can_actor_view_entity_account,
    can_actor_view_org,
    resolve_org_snapshot,
    resolve_store_lineage,
)
from core.rules import get_currency_decimals
from core.utils import BizError, fmt_money, parse_iso_ts
from db import TrackedConnection


def get_org_ledger(
    conn: TrackedConnection,
    actor_id: str,
    org_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    period = (query.get("period") or "").strip() or None
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None
    attr_mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
    if attr_mode not in ("OCCURRENCE", "CURRENT"):
        raise BizError(400, "INVALID_ATTRIBUTION_MODE", f"非法 attribution_mode: {attr_mode}")

    orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
    if org_id not in orgs:
        raise BizError(404, "ORG_NOT_FOUND", f"组织节点不存在: {org_id}")
    if not can_actor_view_org(orgs, actor_id, org_id):
        raise BizError(403, "FORBIDDEN", "无权查看目标组织账本")

    node_type = orgs[org_id]["node_type"]

    clauses: list[str] = []
    params: list[Any] = []
    if period:
        clauses.append("period = ?")
        params.append(period)
    if as_of_ts is not None:
        clauses.append("recorded_at_ts <= ?")
        params.append(as_of_ts)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    all_rows = conn.execute(
        f"SELECT * FROM ledger_entries {where_sql} ORDER BY seq ASC",
        tuple(params),
    ).fetchall()

    # 构建 CURRENT 模式下的门店与商家归属映射缓存
    store_curr_lineage: dict[str, tuple[str, str]] = {}
    merch_curr_agent: dict[str, str] = {}
    if attr_mode == "CURRENT":
        for nid, info in orgs.items():
            if info["node_type"] == "STORE":
                try:
                    m_id, a_id, _ = resolve_store_lineage(orgs, nid)
                    store_curr_lineage[nid] = (m_id, a_id)
                except BizError:
                    pass
            elif info["node_type"] == "MERCHANT" and info["parent_id"]:
                merch_curr_agent[nid] = str(info["parent_id"])

    matched_rows: list[Any] = []
    for r in all_rows:
        if node_type == "HQ":
            matched_rows.append(r)
        elif node_type == "STORE":
            if r["store_id"] == org_id:
                matched_rows.append(r)
        elif node_type == "MERCHANT":
            if attr_mode == "OCCURRENCE":
                if r["merchant_id"] == org_id:
                    matched_rows.append(r)
            else:
                st_id = r["store_id"]
                if st_id and st_id in store_curr_lineage:
                    if store_curr_lineage[st_id][0] == org_id:
                        matched_rows.append(r)
                elif r["merchant_id"] == org_id:
                    matched_rows.append(r)
        elif node_type == "AGENT":
            if attr_mode == "OCCURRENCE":
                if r["agent_id"] == org_id:
                    matched_rows.append(r)
            else:
                st_id = r["store_id"]
                if st_id and st_id in store_curr_lineage:
                    if store_curr_lineage[st_id][1] == org_id:
                        matched_rows.append(r)
                elif r["merchant_id"] in merch_curr_agent:
                    if merch_curr_agent[r["merchant_id"]] == org_id:
                        matched_rows.append(r)
                elif r["agent_id"] == org_id:
                    matched_rows.append(r)

    totals_accum: dict[str, dict[str, Decimal]] = {}
    decimals_by_ccy: dict[str, int] = {}
    entries_out: list[dict[str, Any]] = []

    for r in matched_rows:
        ccy = str(r["currency"])
        decimals_by_ccy[ccy] = int(r["decimals"])
        acc = totals_accum.setdefault(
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
        for k in acc:
            acc[k] += Decimal(r[k])

        entries_out.append({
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

    totals_formatted: dict[str, dict[str, str]] = {}
    for ccy, acc in totals_accum.items():
        dec = decimals_by_ccy[ccy]
        totals_formatted[ccy] = {k: fmt_money(v, dec) for k, v in acc.items()}

    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": attr_mode,
        "entry_count": len(entries_out),
        "totals_by_currency": totals_formatted,
        "entries": entries_out,
    }


def get_rider_statement(
    conn: TrackedConnection,
    actor_id: str,
    rider_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None
    period = (query.get("period") or "").strip() or None

    if not can_actor_view_entity_account(conn, actor_id, rider_id, as_of_ts):
        raise BizError(403, "FORBIDDEN", "无权查看该骑手收入对账单")

    rider_ver = conn.execute(
        "SELECT country FROM rider_versions WHERE rider_id = ? ORDER BY seq DESC LIMIT 1",
        (rider_id,),
    ).fetchone()

    ccy = (query.get("currency") or "").strip().upper()
    if not ccy:
        if rider_ver is not None:
            r_rule = conn.execute(
                "SELECT settlement_currency FROM settlement_rules WHERE country = ? ORDER BY seq DESC LIMIT 1",
                (rider_ver["country"],),
            ).fetchone()
            ccy = str(r_rule["settlement_currency"]) if r_rule else "EUR"
        else:
            ord_ccy_row = conn.execute(
                "SELECT settlement_currency FROM orders WHERE rider_id = ? AND settlement_currency IS NOT NULL LIMIT 1",
                (rider_id,),
            ).fetchone()
            if ord_ccy_row is None:
                raise BizError(404, "RIDER_NOT_FOUND", f"骑手不存在: {rider_id}")
            ccy = str(ord_ccy_row["settlement_currency"])

    decimals = get_currency_decimals(conn, ccy)
    _, bal_resp = get_account_balance(
        conn,
        "HQ",
        rider_id,
        {"currency": ccy, **({"as_of": as_of_raw} if as_of_raw else {})},
    )

    l_clauses = ["rider_id = ?", "currency = ?"]
    l_params: list[Any] = [rider_id, ccy]
    if period:
        l_clauses.append("period = ?")
        l_params.append(period)
    if as_of_ts is not None:
        l_clauses.append("recorded_at_ts <= ?")
        l_params.append(as_of_ts)

    l_rows = conn.execute(
        f"SELECT rider_delta FROM ledger_entries WHERE {' AND '.join(l_clauses)}",
        tuple(l_params),
    ).fetchall()
    total_earned = sum((Decimal(r["rider_delta"]) for r in l_rows), Decimal("0"))

    o_clauses = ["rider_id = ?", "settlement_currency = ?"]
    o_params: list[Any] = [rider_id, ccy]
    if period:
        o_clauses.append("period = ?")
        o_params.append(period)
    if as_of_ts is not None:
        o_clauses.append("settled_recorded_at_ts <= ?")
        o_params.append(as_of_ts)

    o_rows = conn.execute(
        f"SELECT status, net_splits_json FROM orders WHERE {' AND '.join(o_clauses)}",
        tuple(o_params),
    ).fetchall()
    comp_count = 0
    cancel_comp_count = 0
    for r in o_rows:
        if r["status"] == "COMPLETED":
            comp_count += 1
        elif r["status"] == "CANCELLED":
            sp = json.loads(r["net_splits_json"] or "{}")
            if Decimal(sp.get("rider_net", "0")) > Decimal("0"):
                cancel_comp_count += 1

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": ccy,
        "pending_balance": bal_resp["pending_balance"],
        "settled_balance": bal_resp["settled_balance"],
        "total_earned": fmt_money(total_earned, decimals),
        "completed_orders_count": comp_count,
        "cancelled_comp_count": cancel_comp_count,
    }


def preview_merchant_invoice(
    conn: TrackedConnection,
    actor_id: str,
    merchant_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    period = (query.get("period") or "").strip()
    currency = (query.get("currency") or "").strip().upper()
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    if not period or not currency:
        raise BizError(400, "MISSING_PARAMS", "必须提供 period 与 currency 查询参数")

    orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
    if merchant_id not in orgs or orgs[merchant_id]["node_type"] != "MERCHANT":
        raise BizError(404, "MERCHANT_NOT_FOUND", f"商家不存在: {merchant_id}")
    if not can_actor_view_org(orgs, actor_id, merchant_id):
        raise BizError(403, "FORBIDDEN", "无权查看该商家发票预览")

    decimals = get_currency_decimals(conn, currency)

    l_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
    l_params: list[Any] = [merchant_id, period, currency]
    if as_of_ts is not None:
        l_clauses.append("recorded_at_ts <= ?")
        l_params.append(as_of_ts)

    l_rows = conn.execute(
        f"SELECT * FROM ledger_entries WHERE {' AND '.join(l_clauses)} ORDER BY seq ASC",
        tuple(l_params),
    ).fetchall()

    gross_cust = Decimal("0")
    order_tax_total = Decimal("0")
    net_merch_rev = Decimal("0")
    tax_by_cat_acc: dict[str, Decimal] = {}

    for r in l_rows:
        net_merch_rev += Decimal(r["merchant_delta"])
        etype = str(r["entry_type"])
        if etype != "VALUE_ADDED_FEE":
            gross_cust += Decimal(r["customer_cash_delta"])
            order_tax_total += Decimal(r["tax_delta"])
            tb_delta = json.loads(r["tax_breakdown_delta_json"] or "{}")
            for cat, val_str in tb_delta.items():
                tax_by_cat_acc[cat] = tax_by_cat_acc.get(cat, Decimal("0")) + Decimal(val_str)

    vas_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
    vas_params: list[Any] = [merchant_id, period, currency]
    if as_of_ts is not None:
        vas_clauses.append("recorded_at_ts <= ?")
        vas_params.append(as_of_ts)

    vas_rows = conn.execute(
        f"SELECT amount_ex_tax, tax_amount FROM value_added_charges WHERE {' AND '.join(vas_clauses)}",
        tuple(vas_params),
    ).fetchall()
    vas_ex = sum((Decimal(r["amount_ex_tax"]) for r in vas_rows), Decimal("0"))
    vas_tax = sum((Decimal(r["tax_amount"]) for r in vas_rows), Decimal("0"))

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_money(gross_cust, decimals),
        "total_tax": fmt_money(order_tax_total, decimals),
        "tax_by_category": {cat: fmt_money(val, decimals) for cat, val in tax_by_cat_acc.items()},
        "value_added_fees_ex_tax": fmt_money(vas_ex, decimals),
        "value_added_tax": fmt_money(vas_tax, decimals),
        "net_merchant_revenue": fmt_money(net_merch_rev, decimals),
    }
