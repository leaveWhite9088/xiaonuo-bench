# -*- coding: utf-8 -*-
"""Monthly progressive bracket true-up, org ledger summary, rider statement, and merchant invoice preview."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from contracts import compute_progressive_commission, resolve_effective_contract
from ledger import append_ledger_entry, format_ledger_entry, get_account_balance
from money import ZERO, fmt_money, json_dumps, json_loads, normalize_iso, parse_decimal, quantize_money
from orgs import get_org_node, get_org_snapshot, is_authorized_for_entity, is_descendant_or_self
from rules import resolve_rule


def settle_brackets(conn, payload: dict) -> tuple[int, dict]:
    settlement_id = str(payload.get("settlement_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    settled_at = normalize_iso(payload.get("settled_at")) or f"{period}-28T23:59:00Z"
    recorded_at = normalize_iso(payload.get("recorded_at")) or settled_at
    if not settlement_id or not country or not period:
        return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLEMENT_PAYLOAD"}

    existing = conn.execute(
        "SELECT adjustments_json FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchone()
    if existing:
        adjs = json_loads(existing["adjustments_json"], []) or []
        return 200, {
            "ok": True,
            "settlement_id": settlement_id,
            "period": period,
            "adjusted_merchants_count": len(adjs),
            "adjustments": adjs,
            "duplicate": True,
        }

    rule = resolve_rule(conn, country, settled_at)
    if rule is None:
        return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
    decimals = rule["currency_decimals"]
    ccy = rule["settlement_currency"]

    merch_rows = conn.execute(
        """
        SELECT DISTINCT merchant_id, agent_id FROM orders
        WHERE country = ? AND period = ? AND status = 'COMPLETED' AND merchant_id IS NOT NULL
        """,
        (country, period),
    ).fetchall()

    adjustments: list[dict[str, Any]] = []
    z = quantize_money(ZERO, decimals)

    for mr in merch_rows:
        merchant_id = mr["merchant_id"]
        agent_id = mr["agent_id"]

        orders = conn.execute(
            """
            SELECT order_id, store_id, goods_gross, goods_net, effective_goods_net,
                   platform_comm_booked, agent_comm_booked, platform_net, agent_net,
                   cust_delivery_fee, rider_net, coupon_platform_share, coupon_agent_share
            FROM orders
            WHERE country = ? AND period = ? AND merchant_id = ? AND status = 'COMPLETED'
            """,
            (country, period, merchant_id),
        ).fetchall()

        total_net_gmv = ZERO
        booked_plat = ZERO
        booked_agent = ZERO
        sample_store = None

        for o in orders:
            sample_store = sample_store or o["store_id"]
            g_net = parse_decimal(o["effective_goods_net"] or o["goods_net"], ZERO) or ZERO
            g_gross = parse_decimal(o["goods_gross"], ZERO) or ZERO
            # Subtract non-GOODWILL refunds proportionally from GMV
            refs = conn.execute(
                "SELECT reason, refund_items_amount, platform_delta, agent_delta FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
                (o["order_id"],),
            ).fetchall()
            ref_items = sum(
                (parse_decimal(rf["refund_items_amount"], ZERO) or ZERO for rf in refs if rf["reason"] != "GOODWILL"),
                ZERO,
            )
            if g_gross > ZERO and ref_items > ZERO:
                ratio = min(Decimal("1"), ref_items / g_gross)
                g_net = max(ZERO, g_net * (Decimal("1") - ratio))
            total_net_gmv += g_net

            p_booked = parse_decimal(o["platform_comm_booked"], None)
            if p_booked is None or p_booked == ZERO:
                p_booked = (
                    (parse_decimal(o["platform_net"], ZERO) or ZERO)
                    - ((parse_decimal(o["cust_delivery_fee"], ZERO) or ZERO) - (parse_decimal(o["rider_net"], ZERO) or ZERO))
                    + (parse_decimal(o["coupon_platform_share"], ZERO) or ZERO)
                )
            a_booked = parse_decimal(o["agent_comm_booked"], None)
            if a_booked is None or a_booked == ZERO:
                a_booked = (
                    (parse_decimal(o["agent_net"], ZERO) or ZERO)
                    + (parse_decimal(o["coupon_agent_share"], ZERO) or ZERO)
                )

            ref_p_delta = sum((parse_decimal(rf["platform_delta"], ZERO) or ZERO for rf in refs if rf["reason"] != "GOODWILL"), ZERO)
            ref_a_delta = sum((parse_decimal(rf["agent_delta"], ZERO) or ZERO for rf in refs if rf["reason"] != "GOODWILL"), ZERO)
            booked_plat += p_booked + ref_p_delta
            booked_agent += a_booked + ref_a_delta

        # Include prior ADJUSTMENT entries for this merchant & period
        prior_adj = conn.execute(
            """
            SELECT platform_delta, agent_delta FROM ledger_entries
            WHERE merchant_id = ? AND period = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
            """,
            (merchant_id, period, ccy),
        ).fetchall()
        for pa in prior_adj:
            booked_plat += parse_decimal(pa["platform_delta"], ZERO) or ZERO
            booked_agent += parse_decimal(pa["agent_delta"], ZERO) or ZERO

        contract = resolve_effective_contract(conn, sample_store, merchant_id, settled_at)
        tiers = contract["commission_tiers"] if contract and contract.get("commission_tiers") else rule["commission_tiers"]
        expected_plat, expected_agent = compute_progressive_commission(tiers, ZERO, quantize_money(total_net_gmv, decimals), decimals)

        diff_plat = quantize_money(expected_plat - booked_plat, decimals)
        diff_agent = quantize_money(expected_agent - booked_agent, decimals)
        diff_merch = quantize_money(-(diff_plat + diff_agent), decimals)

        if diff_plat != ZERO or diff_agent != ZERO:
            append_ledger_entry(
                conn,
                order_id=None,
                entry_type="ADJUSTMENT",
                period=period,
                currency=ccy,
                currency_decimals=decimals,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=diff_merch,
                platform_delta=diff_plat,
                agent_delta=diff_agent,
                rider_delta=z,
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=settled_at,
                recorded_at=recorded_at,
                explanation=f"Bracket settlement true-up {settlement_id} ({period})",
            )
            adjustments.append({
                "merchant_id": merchant_id,
                "currency": ccy,
                "delta_merchant_net": fmt_money(diff_merch, decimals),
                "delta_platform_net": fmt_money(diff_plat, decimals),
                "delta_agent_net": fmt_money(diff_agent, decimals),
            })

    conn.execute(
        """
        INSERT INTO bracket_settlements(settlement_id, country, period, settled_at, recorded_at, adjustments_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (settlement_id, country, period, settled_at, recorded_at, json_dumps(adjustments)),
    )
    return 200, {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }


def get_org_ledger(conn, org_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    period = query.get("period")
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None
    mode = str(query.get("attribution_mode") or "OCCURRENCE").strip().upper()
    if mode not in ("OCCURRENCE", "CURRENT"):
        mode = "OCCURRENCE"

    snap = get_org_snapshot(conn, as_of=as_of)
    if org_id != "HQ" and org_id not in snap:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
    if not is_descendant_or_self(snap, actor_id, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    # Collect target org + all its descendants
    scope_ids: set[str] = {org_id}
    changed = True
    while changed:
        changed = False
        for nid, node in snap.items():
            if nid not in scope_ids and node.get("parent_id") in scope_ids:
                scope_ids.add(nid)
                changed = True

    clauses = []
    params: list[Any] = []
    if period:
        clauses.append("l.period = ?")
        params.append(period)
    if as_of:
        clauses.append("l.recorded_at <= ?")
        params.append(as_of)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    rows = conn.execute(
        f"""
        SELECT l.*, o.store_id
        FROM ledger_entries l
        LEFT JOIN orders o ON o.order_id = l.order_id
        {where}
        ORDER BY l.seq ASC
        """,
        params,
    ).fetchall()

    matched = []
    totals: dict[str, dict[str, Decimal]] = {}
    decimals_map: dict[str, int] = {}

    for r in rows:
        in_scope = False
        if org_id == "HQ":
            in_scope = True
        elif mode == "CURRENT" and r["store_id"]:
            store_node = snap.get(r["store_id"])
            if store_node:
                cur_m = store_node.get("parent_id")
                cur_a = snap.get(cur_m, {}).get("parent_id") if cur_m else None
                if r["store_id"] in scope_ids or cur_m in scope_ids or cur_a in scope_ids:
                    in_scope = True
        else:
            if r["merchant_id"] in scope_ids or r["agent_id"] in scope_ids:
                in_scope = True

        if not in_scope:
            continue
        matched.append(r)
        ccy = r["currency"]
        decimals_map[ccy] = int(r["currency_decimals"])
        t = totals.setdefault(ccy, {
            "merchant_delta": ZERO,
            "platform_delta": ZERO,
            "agent_delta": ZERO,
            "rider_delta": ZERO,
            "tax_delta": ZERO,
            "customer_cash_delta": ZERO,
        })
        for k in t:
            t[k] += parse_decimal(r[k], ZERO) or ZERO

    totals_fmt = {
        ccy: {k: fmt_money(v, decimals_map[ccy]) for k, v in vals.items()}
        for ccy, vals in totals.items()
    }
    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": mode,
        "entry_count": len(matched),
        "totals_by_currency": totals_fmt,
        "entries": [format_ledger_entry(r) for r in matched],
    }


def get_rider_statement(conn, rider_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    currency = str(query.get("currency") or "EUR").strip().upper()
    period = query.get("period")
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None

    if not is_authorized_for_entity(conn, actor_id, rider_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    _, bal = get_account_balance(conn, rider_id, {"currency": currency, **({"as_of": as_of} if as_of else {})}, "HQ")
    decimals = 0 if currency in ("JPY", "KRW", "VND") else 2

    clauses = ["rider_id = ?", "currency = ?"]
    params: list[Any] = [rider_id, currency]
    if period:
        clauses.append("period = ?")
        params.append(period)
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    where = " AND ".join(clauses)

    rows = conn.execute(f"SELECT entry_type, rider_delta, order_id FROM ledger_entries WHERE {where}", params).fetchall()
    total_earned = sum((parse_decimal(r["rider_delta"], ZERO) or ZERO for r in rows), ZERO)
    completed_orders = {r["order_id"] for r in rows if r["entry_type"] == "SETTLEMENT" and r["order_id"]}
    cancelled_comp = {
        r["order_id"] for r in rows
        if r["entry_type"] == "CANCEL_SETTLEMENT" and r["order_id"] and (parse_decimal(r["rider_delta"], ZERO) or ZERO) > ZERO
    }

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": bal["pending_balance"],
        "settled_balance": bal["settled_balance"],
        "total_earned": fmt_money(total_earned, decimals),
        "completed_orders_count": len(completed_orders),
        "cancelled_comp_count": len(cancelled_comp),
    }


def get_merchant_invoice_preview(conn, merchant_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    period = str(query.get("period") or "").strip()
    currency = str(query.get("currency") or "EUR").strip().upper()
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None
    if not is_authorized_for_entity(conn, actor_id, merchant_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = 0 if currency in ("JPY", "KRW", "VND") else 2
    clauses = ["merchant_id = ?", "currency = ?"]
    params: list[Any] = [merchant_id, currency]
    if period:
        clauses.append("period = ?")
        params.append(period)
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    where = " AND ".join(clauses)

    rows = conn.execute(f"SELECT * FROM ledger_entries WHERE {where}", params).fetchall()
    gross_cust = sum((parse_decimal(r["customer_cash_delta"], ZERO) or ZERO for r in rows), ZERO)
    total_tax = sum((parse_decimal(r["tax_delta"], ZERO) or ZERO for r in rows), ZERO)
    net_merch = sum((parse_decimal(r["merchant_delta"], ZERO) or ZERO for r in rows), ZERO)

    # Tax breakdown by category from orders
    ord_clauses = ["merchant_id = ?", "settlement_currency = ?"]
    ord_params: list[Any] = [merchant_id, currency]
    if period:
        ord_clauses.append("period = ?")
        ord_params.append(period)
    if as_of:
        ord_clauses.append("settled_recorded_at <= ?")
        ord_params.append(as_of)
    ord_rows = conn.execute(
        f"SELECT tax_breakdown_json FROM orders WHERE {' AND '.join(ord_clauses)} AND status IN ('COMPLETED', 'CANCELLED')",
        ord_params,
    ).fetchall()
    tax_by_cat: dict[str, Decimal] = {}
    for orow in ord_rows:
        bd = json_loads(orow["tax_breakdown_json"], {}) or {}
        for cat, amt in bd.items():
            tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + (parse_decimal(amt, ZERO) or ZERO)

    # Value-added fees & tax
    vas_clauses = ["merchant_id = ?", "currency = ?"]
    vas_params: list[Any] = [merchant_id, currency]
    if period:
        vas_clauses.append("occurred_at LIKE ?")
        vas_params.append(f"{period}%")
    if as_of:
        vas_clauses.append("recorded_at <= ?")
        vas_params.append(as_of)
    vas_rows = conn.execute(
        f"SELECT amount_ex_tax, tax_amount FROM value_added_charges WHERE {' AND '.join(vas_clauses)}",
        vas_params,
    ).fetchall()
    vas_ex = sum((parse_decimal(v["amount_ex_tax"], ZERO) or ZERO for v in vas_rows), ZERO)
    vas_tax = sum((parse_decimal(v["tax_amount"], ZERO) or ZERO for v in vas_rows), ZERO)

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_money(gross_cust, decimals),
        "total_tax": fmt_money(total_tax, decimals),
        "tax_by_category": {k: fmt_money(v, decimals) for k, v in tax_by_cat.items()},
        "value_added_fees_ex_tax": fmt_money(vas_ex, decimals),
        "value_added_tax": fmt_money(vas_tax, decimals),
        "net_merchant_revenue": fmt_money(net_merch, decimals),
    }
