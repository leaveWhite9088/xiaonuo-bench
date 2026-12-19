# -*- coding: utf-8 -*-
"""Annual rebate recalculation (with open-period routing) and HQ full bitemporal audit snapshot."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from contracts import compute_progressive_commission, resolve_effective_contract
from ledger import append_ledger_entry, get_account_balance
from money import ZERO, fmt_money, json_dumps, json_loads, normalize_iso, parse_decimal, period_of, quantize_money
from orgs import get_org_node
from periods import resolve_open_period
from rules import resolve_rule


def recalculate_rebates(conn, payload: dict) -> tuple[int, dict]:
    recalc_id = str(payload.get("recalc_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    year = int(payload.get("year") or 2026)
    recalc_at = normalize_iso(payload.get("recalculated_at")) or f"{year + 1}-01-05T00:00:00Z"
    if not recalc_id or not country:
        return 400, {"ok": False, "error": "INVALID_RECALC_PAYLOAD"}

    existing = conn.execute(
        "SELECT resolved_period, adjustments_json FROM rebate_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": existing["resolved_period"],
            "adjustments": json_loads(existing["adjustments_json"], []) or [],
            "duplicate": True,
        }

    resolved_period = resolve_open_period(conn, country, f"{year:04d}-12", period_of(recalc_at))
    rule = resolve_rule(conn, country, f"{year:04d}-12-31T23:59:59Z", as_of=recalc_at)
    if rule is None:
        rule = resolve_rule(conn, country, recalc_at)
    if rule is None:
        return 404, {"ok": False, "error": "RULE_NOT_FOUND"}

    decimals = rule["currency_decimals"]
    ccy = rule["settlement_currency"]
    rebate_tiers = rule.get("annual_rebate_tiers") or []

    # Load all completed orders for the year in this country
    orders = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND period LIKE ? AND status = 'COMPLETED'
        """,
        (country, f"{year:04d}-%"),
    ).fetchall()

    # Determine store ownership under transfer modes
    transfers = conn.execute(
        "SELECT * FROM store_transfers ORDER BY effective_from DESC"
    ).fetchall()
    assume_map: dict[str, str] = {}
    for tr in transfers:
        if tr["transfer_mode"] == "ASSUME_LIABILITIES" and tr["store_id"] not in assume_map:
            assume_map[tr["store_id"]] = tr["new_merchant_id"]

    merchant_gmv: dict[str, Decimal] = {}
    merchant_agent: dict[str, str | None] = {}
    merchant_store: dict[str, str] = {}

    for o in orders:
        owner_m = assume_map.get(o["store_id"], o["merchant_id"])
        if not owner_m:
            continue
        g_net = parse_decimal(o["effective_goods_net"] or o["goods_net"], ZERO) or ZERO
        g_gross = parse_decimal(o["goods_gross"], ZERO) or ZERO
        refs = conn.execute(
            "SELECT reason, refund_items_amount FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
            (o["order_id"],),
        ).fetchall()
        ref_items = sum(
            (parse_decimal(rf["refund_items_amount"], ZERO) or ZERO for rf in refs if rf["reason"] != "GOODWILL"),
            ZERO,
        )
        if g_gross > ZERO and ref_items > ZERO:
            ratio = min(Decimal("1"), ref_items / g_gross)
            g_net = max(ZERO, g_net * (Decimal("1") - ratio))
        merchant_gmv[owner_m] = merchant_gmv.get(owner_m, ZERO) + g_net
        merchant_store.setdefault(owner_m, o["store_id"])
        if owner_m not in merchant_agent:
            mn = get_org_node(conn, owner_m, as_of=recalc_at)
            merchant_agent[owner_m] = mn["parent_id"] if mn else o["agent_id"]

    adjustments: list[dict[str, Any]] = []
    z = quantize_money(ZERO, decimals)

    for merch_id, annual_gmv in sorted(merchant_gmv.items()):
        # Match highest qualifying annual rebate tier
        best_rate = ZERO
        for t in rebate_tiers:
            min_gmv = parse_decimal(t.get("min_annual_gmv"), ZERO) or ZERO
            rate = parse_decimal(t.get("rebate_rate"), ZERO) or ZERO
            if annual_gmv >= min_gmv and rate >= best_rate:
                best_rate = rate
        expected_rebate = quantize_money(annual_gmv * best_rate, decimals)

        # Already booked annual rebate for this merchant & year
        prior_reb_rows = conn.execute(
            """
            SELECT merchant_delta FROM ledger_entries
            WHERE merchant_id = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
              AND explanation LIKE ?
            """,
            (merch_id, ccy, f"Annual rebate {year:04d}%"),
        ).fetchall()
        booked_rebate = sum((parse_decimal(r["merchant_delta"], ZERO) or ZERO for r in prior_reb_rows), ZERO)
        diff_rebate = quantize_money(expected_rebate - booked_rebate, decimals)

        if diff_rebate != ZERO:
            append_ledger_entry(
                conn,
                order_id=None,
                entry_type="ADJUSTMENT",
                period=resolved_period,
                currency=ccy,
                currency_decimals=decimals,
                merchant_id=merch_id,
                agent_id=merchant_agent.get(merch_id),
                rider_id=None,
                merchant_delta=diff_rebate,
                platform_delta=quantize_money(-diff_rebate, decimals),
                agent_delta=z,
                rider_delta=z,
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=recalc_at,
                recorded_at=recalc_at,
                explanation=f"Annual rebate {year:04d} ({recalc_id})",
                country=country,
            )
            adjustments.append({
                "merchant_id": merch_id,
                "currency": ccy,
                "delta_merchant_net": fmt_money(diff_rebate, decimals),
                "delta_platform_net": fmt_money(-diff_rebate, decimals),
                "delta_agent_net": fmt_money(z, decimals),
            })

    conn.execute(
        """
        INSERT INTO rebate_recalculations(recalc_id, country, year, resolved_period, recalculated_at, adjustments_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (recalc_id, country, year, resolved_period, recalc_at, json_dumps(adjustments)),
    )
    return 200, {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }


def get_audit_snapshot(conn, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    if (actor_id or "HQ").strip() != "HQ":
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None

    if as_of:
        ord_rows = conn.execute("SELECT * FROM orders WHERE recorded_at <= ? ORDER BY ordered_at ASC", (as_of,)).fetchall()
        led_rows = conn.execute(
            """
            SELECT l.*, COALESCE(l.country, o.country) AS resolved_country
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE l.recorded_at <= ?
            ORDER BY l.seq ASC
            """,
            (as_of,),
        ).fetchall()
        cp_rows = conn.execute("SELECT * FROM closed_periods WHERE closed_at <= ?", (as_of,)).fetchall()
        wd_rows = conn.execute("SELECT * FROM withdrawals WHERE recorded_at <= ? ORDER BY seq ASC", (as_of,)).fetchall()
        bs_rows = conn.execute("SELECT * FROM bank_statements WHERE recorded_at <= ? ORDER BY seq ASC", (as_of,)).fetchall()
        po_rows = conn.execute("SELECT order_id, event_id, event_type, recorded_at FROM pending_events WHERE recorded_at <= ? ORDER BY seq ASC", (as_of,)).fetchall()
        pr_rows = conn.execute("SELECT order_id, refund_id, event_id, recorded_at FROM pending_refunds WHERE recorded_at <= ? ORDER BY seq ASC", (as_of,)).fetchall()
    else:
        ord_rows = conn.execute("SELECT * FROM orders ORDER BY ordered_at ASC").fetchall()
        led_rows = conn.execute(
            """
            SELECT l.*, COALESCE(l.country, o.country) AS resolved_country
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            ORDER BY l.seq ASC
            """
        ).fetchall()
        cp_rows = conn.execute("SELECT * FROM closed_periods").fetchall()
        wd_rows = conn.execute("SELECT * FROM withdrawals ORDER BY seq ASC").fetchall()
        bs_rows = conn.execute("SELECT * FROM bank_statements ORDER BY seq ASC").fetchall()
        po_rows = conn.execute("SELECT order_id, event_id, event_type, recorded_at FROM pending_events ORDER BY seq ASC").fetchall()
        pr_rows = conn.execute("SELECT order_id, refund_id, event_id, recorded_at FROM pending_refunds ORDER BY seq ASC").fetchall()

    # Collect unique (entity_id, currency) pairs for accounts summary
    pairs: set[tuple[str, str]] = set()
    for l in led_rows:
        ccy = l["currency"]
        pairs.add(("PLATFORM", ccy))
        pairs.add(("TAX", ccy))
        if l["merchant_id"]:
            pairs.add((l["merchant_id"], ccy))
        if l["agent_id"]:
            pairs.add((l["agent_id"], ccy))
        if l["rider_id"]:
            pairs.add((l["rider_id"], ccy))

    accounts = []
    for ent, ccy in sorted(pairs):
        _, bal = get_account_balance(conn, ent, {"currency": ccy, **({"as_of": as_of} if as_of else {})}, "HQ")
        accounts.append({
            "entity_id": ent,
            "currency": ccy,
            "pending_balance": bal["pending_balance"],
            "settled_balance": bal["settled_balance"],
            "frozen_balance": bal["frozen_balance"],
            "debt_balance": bal["debt_balance"],
            "withdrawn_total": bal["withdrawn_total"],
            "pending_withdrawal": bal["pending_withdrawal"],
            "available_balance": bal["available_balance"],
        })

    camp_rows = conn.execute("SELECT * FROM campaigns ORDER BY seq ASC").fetchall()
    campaigns = []
    for c in camp_rows:
        ccy = c["currency"]
        dec = 0 if ccy in ("JPY", "KRW", "VND") else 2
        cap = parse_decimal(c["budget_cap"], ZERO) or ZERO
        used = parse_decimal(c["budget_used"], ZERO) or ZERO
        campaigns.append({
            "campaign_id": c["campaign_id"],
            "currency": ccy,
            "budget_cap": fmt_money(cap, dec),
            "budget_used": fmt_money(used, dec),
            "budget_remaining": fmt_money(cap - used, dec),
        })

    pending_ooo = [
        {"order_id": r["order_id"], "event_id": r["event_id"], "event_type": r["event_type"], "recorded_at": r["recorded_at"]}
        for r in po_rows
    ] + [
        {"order_id": r["order_id"], "event_id": r["event_id"], "event_type": "REFUND", "refund_id": r["refund_id"], "recorded_at": r["recorded_at"]}
        for r in pr_rows
    ]

    return 200, {
        "ok": True,
        "as_of": as_of,
        "orders": [
            {
                "order_id": o["order_id"],
                "country": o["country"],
                "store_id": o["store_id"],
                "status": o["status"],
                "funds_stage": o["funds_stage"],
                "settlement_currency": o["settlement_currency"] or o["order_currency"],
            }
            for o in ord_rows
        ],
        "ledger_entries": [
            {
                "entry_id": l["entry_id"],
                "order_id": l["order_id"],
                "entry_type": l["entry_type"],
                "country": l["resolved_country"],
                "period": l["period"],
                "currency": l["currency"],
                "merchant_id": l["merchant_id"],
                "agent_id": l["agent_id"],
                "rider_id": l["rider_id"],
                "merchant_delta": l["merchant_delta"],
                "platform_delta": l["platform_delta"],
                "agent_delta": l["agent_delta"],
                "rider_delta": l["rider_delta"],
                "tax_delta": l["tax_delta"],
                "customer_cash_delta": l["customer_cash_delta"],
                "occurred_at": l["occurred_at"],
                "recorded_at": l["recorded_at"],
            }
            for l in led_rows
        ],
        "accounts": accounts,
        "campaigns": campaigns,
        "closed_periods": [
            {"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]}
            for r in cp_rows
        ],
        "withdrawals": [
            {
                "withdrawal_id": w["withdrawal_id"],
                "entity_id": w["entity_id"],
                "amount": w["amount"],
                "currency": w["currency"],
                "payout_currency": w["payout_currency"],
                "payout_amount": w["payout_amount"],
                "status": w["status"],
            }
            for w in wd_rows
        ],
        "bank_statements": [
            {
                "bank_txn_id": b["bank_txn_id"],
                "entity_id": b["entity_id"],
                "currency": b["currency"],
                "paid_amount": b["paid_amount"],
                "bank_fee": b["bank_fee"],
                "status": b["status"],
            }
            for b in bs_rows
        ],
        "pending_out_of_order": pending_ooo,
    }
