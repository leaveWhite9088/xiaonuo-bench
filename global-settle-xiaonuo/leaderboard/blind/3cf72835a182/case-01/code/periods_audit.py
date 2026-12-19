# -*- coding: utf-8 -*-
"""Accounting period close/status, annual rebate & commission recalculation, and HQ audit snapshot."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from campaigns import calc_progressive_commission, get_effective_contract
from ledger import add_ledger_entry, get_account_balance, get_currency_decimals, resolve_open_period
from money import D, fmt_amount, parse_iso, period_of, q_amount
from rules import find_active_rule


def close_period(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    country = payload.get("country")
    period = payload.get("period")
    closed_at = payload.get("closed_at")

    if not country or not period or not closed_at:
        return 400, {"ok": False, "error": "INVALID_CLOSE_PAYLOAD"}

    existing = conn.execute(
        "SELECT entry_count FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count"]),
        }

    # Verify 5-party conservation for all entries in this country & period
    rows = conn.execute(
        """
        SELECT le.entry_id, le.merchant_delta, le.platform_delta, le.agent_delta,
               le.rider_delta, le.tax_delta, le.customer_cash_delta
        FROM ledger_entries le
        LEFT JOIN orders o ON le.order_id = o.order_id
        WHERE le.period = ? AND COALESCE(le.country, o.country) = ?
        """,
        (period, country),
    ).fetchall()

    for r in rows:
        total5 = (
            D(r["merchant_delta"])
            + D(r["platform_delta"])
            + D(r["agent_delta"])
            + D(r["rider_delta"])
            + D(r["tax_delta"])
        )
        if total5 != D(r["customer_cash_delta"]):
            return 409, {"ok": False, "error": "LEDGER_CONSERVATION_VIOLATED", "entry_id": r["entry_id"]}

    conn.execute(
        "INSERT INTO closed_periods (country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
        (country, period, closed_at, len(rows)),
    )
    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": len(rows),
    }


def get_periods_status(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = query.get("country")
    as_of = query.get("as_of")
    if not country:
        return 400, {"ok": False, "error": "MISSING_COUNTRY"}

    as_of_dt = parse_iso(as_of) if as_of else None

    closed_map: dict[str, str] = {}
    for c in conn.execute("SELECT period, closed_at FROM closed_periods WHERE country = ?", (country,)).fetchall():
        if as_of_dt is not None:
            cd = parse_iso(c["closed_at"])
            if cd is not None and cd > as_of_dt:
                continue
        closed_map[c["period"]] = c["closed_at"]

    entry_counts: dict[str, int] = {}
    rows = conn.execute(
        """
        SELECT le.period, le.recorded_at
        FROM ledger_entries le
        LEFT JOIN orders o ON le.order_id = o.order_id
        WHERE COALESCE(le.country, o.country) = ?
        """,
        (country,),
    ).fetchall()
    for r in rows:
        if as_of_dt is not None:
            rd = parse_iso(r["recorded_at"])
            if rd is not None and rd > as_of_dt:
                continue
        entry_counts[r["period"]] = entry_counts.get(r["period"], 0) + 1

    all_periods = sorted(set(closed_map.keys()) | set(entry_counts.keys()))
    periods_list = [
        {
            "period": p,
            "closed": p in closed_map,
            "closed_at": closed_map.get(p),
            "entry_count": entry_counts.get(p, 0),
        }
        for p in all_periods
    ]
    return 200, {"ok": True, "country": country, "periods": periods_list}


def recalculate_rebates(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    recalc_id = payload.get("recalc_id")
    country = payload.get("country")
    year = payload.get("year")
    recalculated_at = payload.get("recalculated_at")

    if not recalc_id or not country or not year or not recalculated_at:
        return 400, {"ok": False, "error": "INVALID_RECALC_PAYLOAD"}

    existing = conn.execute(
        "SELECT result_json FROM rebate_recalcs WHERE recalc_id = ?", (recalc_id,)
    ).fetchone()
    if existing:
        return 200, json.loads(existing["result_json"])

    year_int = int(year)
    year_prefix = f"{year_int:04d}-"
    rule = find_active_rule(conn, country, at=f"{year_int:04d}-12-31T23:59:59Z", as_of=recalculated_at)
    if rule is None:
        rule = find_active_rule(conn, country, at=recalculated_at, as_of=recalculated_at)
    if rule is None:
        return 404, {"ok": False, "error": "ACTIVE_RULE_NOT_FOUND"}

    decimals = int(rule["currency_decimals"])
    currency = rule["settlement_currency"]
    resolved_period = resolve_open_period(conn, country, f"{year_int:04d}-12", recalculated_at)

    # Check ASSUME_LIABILITIES store transfers
    transfers = conn.execute(
        """
        SELECT store_id, new_merchant_id, new_agent_id, transfer_mode, effective_from
        FROM store_transfers
        ORDER BY effective_from ASC, recorded_at ASC
        """
    ).fetchall()
    assume_map: dict[str, tuple[str, str | None]] = {}
    for t in transfers:
        if t["transfer_mode"] == "ASSUME_LIABILITIES":
            assume_map[t["store_id"]] = (t["new_merchant_id"], t["new_agent_id"])

    orders = conn.execute(
        """
        SELECT order_id, store_id, merchant_id, agent_id, completed_at,
               effective_gmv, goods_net, platform_comm, agent_comm,
               refunded_gmv, refunded_platform_comm, refunded_agent_comm
        FROM orders
        WHERE country = ? AND status = 'COMPLETED' AND completed_at LIKE ?
        """,
        (country, f"{year_prefix}%"),
    ).fetchall()

    # Group by (merchant_id, month)
    by_merch_month: dict[str, dict[str, Decimal]] = {}
    merch_booked_p: dict[str, Decimal] = {}
    merch_booked_a: dict[str, Decimal] = {}
    merch_agent: dict[str, str | None] = {}

    for o in orders:
        m_id = o["merchant_id"]
        a_id = o["agent_id"]
        if o["store_id"] in assume_map:
            m_id, a_id = assume_map[o["store_id"]]
        if not m_id:
            continue
        merch_agent[m_id] = a_id
        mo = o["completed_at"][:7]
        egmv = D(o["effective_gmv"]) if D(o["effective_gmv"]) > 0 else D(o["goods_net"])
        rgmv = D(o["refunded_gmv"] or "0")
        net_gmv = max(Decimal("0"), egmv - rgmv)

        by_merch_month.setdefault(m_id, {})
        by_merch_month[m_id][mo] = by_merch_month[m_id].get(mo, Decimal("0")) + net_gmv
        merch_booked_p[m_id] = merch_booked_p.get(m_id, Decimal("0")) + D(o["platform_comm"] or "0") - D(o["refunded_platform_comm"] or "0")
        merch_booked_a[m_id] = merch_booked_a.get(m_id, Decimal("0")) + D(o["agent_comm"] or "0") - D(o["refunded_agent_comm"] or "0")

    # Include prior ADJUSTMENT entries for this year
    adj_rows = conn.execute(
        """
        SELECT merchant_id, platform_delta, agent_delta
        FROM ledger_entries
        WHERE entry_type = 'ADJUSTMENT' AND currency = ?
          AND (period LIKE ? OR explanation LIKE ?)
        """,
        (currency, f"{year_prefix}%", f"%{year_int}%"),
    ).fetchall()
    for ar in adj_rows:
        mid = ar["merchant_id"]
        if mid:
            merch_booked_p[mid] = merch_booked_p.get(mid, Decimal("0")) + D(ar["platform_delta"])
            merch_booked_a[mid] = merch_booked_a.get(mid, Decimal("0")) + D(ar["agent_delta"])

    rebate_tiers = sorted(
        rule.get("annual_rebate_tiers") or [],
        key=lambda t: D(t.get("min_annual_gmv", "0")),
    )

    adjustments = []
    for mid in sorted(by_merch_month.keys()):
        months = by_merch_month[mid]
        annual_gmv = sum(months.values(), Decimal("0"))

        tiers, _ = get_effective_contract(conn, None, mid, rule, at=recalculated_at, as_of=recalculated_at)
        expected_p = Decimal("0")
        expected_a = Decimal("0")
        for mo, mo_gmv in months.items():
            mp, ma = calc_progressive_commission(Decimal("0"), mo_gmv, tiers, decimals)
            expected_p += mp
            expected_a += ma

        # Annual rebate
        rebate_rate = Decimal("0")
        for rt in rebate_tiers:
            if annual_gmv >= D(rt.get("min_annual_gmv", "0")):
                rebate_rate = D(rt.get("rebate_rate", "0"))
        rebate_amt = q_amount(annual_gmv * rebate_rate, decimals)

        # Platform returns rebate_amt to merchant
        target_p = expected_p - rebate_amt
        target_a = expected_a

        delta_p = q_amount(target_p - merch_booked_p.get(mid, Decimal("0")), decimals)
        delta_a = q_amount(target_a - merch_booked_a.get(mid, Decimal("0")), decimals)
        delta_m = -(delta_p + delta_a)

        if delta_p == 0 and delta_a == 0:
            continue

        add_ledger_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=resolved_period,
            currency=currency,
            decimals=decimals,
            merchant_id=mid,
            agent_id=merch_agent.get(mid),
            rider_id=None,
            merchant_delta=delta_m,
            platform_delta=delta_p,
            agent_delta=delta_a,
            rider_delta=Decimal("0"),
            tax_delta=Decimal("0"),
            customer_cash_delta=Decimal("0"),
            funds_stage="RELEASED",
            occurred_at=recalculated_at,
            recorded_at=recalculated_at,
            explanation=f"Annual rebate/commission recalc {recalc_id} ({year_int})",
            country=country,
        )
        adjustments.append(
            {
                "merchant_id": mid,
                "currency": currency,
                "delta_merchant_net": fmt_amount(delta_m, decimals),
                "delta_platform_net": fmt_amount(delta_p, decimals),
                "delta_agent_net": fmt_amount(delta_a, decimals),
            }
        )

    result = {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }
    conn.execute(
        """
        INSERT INTO rebate_recalcs (recalc_id, country, year, resolved_period, recalculated_at, result_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (recalc_id, country, year_int, resolved_period, recalculated_at, json.dumps(result)),
    )
    return 200, result


def get_audit_snapshot(conn: sqlite3.Connection, query: dict[str, str], actor_id: str) -> tuple[int, dict[str, Any]]:
    if actor_id and actor_id != "HQ":
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of = query.get("as_of")
    as_of_dt = parse_iso(as_of) if as_of else None

    def _visible(ts: str | None) -> bool:
        if as_of_dt is None or not ts:
            return True
        dt = parse_iso(ts)
        return dt is None or dt <= as_of_dt

    orders = []
    for o in conn.execute("SELECT * FROM orders ORDER BY ordered_at ASC, order_id ASC").fetchall():
        if not _visible(o["recorded_at"]):
            continue
        orders.append(
            {
                "order_id": o["order_id"],
                "country": o["country"],
                "store_id": o["store_id"],
                "status": o["status"],
                "funds_stage": o["funds_stage"],
                "settlement_currency": o["settlement_currency"] or o["order_currency"],
            }
        )

    ledger_entries = []
    entity_currencies: set[tuple[str, str]] = set()
    for le in conn.execute(
        """
        SELECT le.*, o.country AS order_country
        FROM ledger_entries le
        LEFT JOIN orders o ON le.order_id = o.order_id
        ORDER BY le.recorded_at ASC, le.entry_id ASC
        """
    ).fetchall():
        if not _visible(le["recorded_at"]):
            continue
        ccy = le["currency"]
        if le["merchant_id"]:
            entity_currencies.add((le["merchant_id"], ccy))
        if le["agent_id"]:
            entity_currencies.add((le["agent_id"], ccy))
        if le["rider_id"]:
            entity_currencies.add((le["rider_id"], ccy))
        ledger_entries.append(
            {
                "entry_id": le["entry_id"],
                "order_id": le["order_id"],
                "entry_type": le["entry_type"],
                "country": le["country"] or le["order_country"],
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
            }
        )

    accounts = []
    for eid, ccy in sorted(entity_currencies):
        q = {"currency": ccy}
        if as_of:
            q["as_of"] = as_of
        _, bal = get_account_balance(conn, eid, q, "HQ")
        accounts.append(
            {
                "entity_id": eid,
                "currency": ccy,
                "pending_balance": bal["pending_balance"],
                "settled_balance": bal["settled_balance"],
                "frozen_balance": bal["frozen_balance"],
                "debt_balance": bal["debt_balance"],
                "withdrawn_total": bal["withdrawn_total"],
                "pending_withdrawal": bal["pending_withdrawal"],
                "available_balance": bal["available_balance"],
            }
        )

    campaigns = []
    for c in conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall():
        if not _visible(c["recorded_at"]):
            continue
        dec = get_currency_decimals(conn, c["currency"])
        rem = D(c["budget_cap"]) - D(c["budget_used"])
        campaigns.append(
            {
                "campaign_id": c["campaign_id"],
                "currency": c["currency"],
                "budget_cap": c["budget_cap"],
                "budget_used": c["budget_used"],
                "budget_remaining": fmt_amount(rem, dec),
            }
        )

    closed_periods = []
    for cp in conn.execute("SELECT * FROM closed_periods ORDER BY country ASC, period ASC").fetchall():
        if not _visible(cp["closed_at"]):
            continue
        closed_periods.append(
            {
                "country": cp["country"],
                "period": cp["period"],
                "closed_at": cp["closed_at"],
            }
        )

    withdrawals = []
    for w in conn.execute("SELECT * FROM withdrawals ORDER BY requested_at ASC, withdrawal_id ASC").fetchall():
        if not _visible(w["recorded_at"]):
            continue
        withdrawals.append(
            {
                "withdrawal_id": w["withdrawal_id"],
                "entity_id": w["entity_id"],
                "amount": w["amount"],
                "currency": w["currency"],
                "payout_currency": w["payout_currency"],
                "payout_amount": w["payout_amount"],
                "status": w["status"],
            }
        )

    bank_statements = []
    for bs in conn.execute("SELECT * FROM bank_statements ORDER BY paid_at ASC, bank_txn_id ASC").fetchall():
        if not _visible(bs["recorded_at"]):
            continue
        bank_statements.append(
            {
                "bank_txn_id": bs["bank_txn_id"],
                "entity_id": bs["entity_id"],
                "currency": bs["currency"],
                "paid_amount": bs["paid_amount"],
                "bank_fee": bs["bank_fee"],
                "status": bs["status"],
            }
        )

    pending_ooo = []
    for po in conn.execute("SELECT order_id, event_type, event_id, recorded_at FROM pending_order_events").fetchall():
        if _visible(po["recorded_at"]):
            pending_ooo.append(dict(po))
    for pr in conn.execute("SELECT order_id, refund_id, recorded_at FROM pending_refunds").fetchall():
        if _visible(pr["recorded_at"]):
            pending_ooo.append({"order_id": pr["order_id"], "event_type": "REFUND", "event_id": pr["refund_id"], "recorded_at": pr["recorded_at"]})

    return 200, {
        "ok": True,
        "as_of": as_of,
        "orders": orders,
        "ledger_entries": ledger_entries,
        "accounts": accounts,
        "campaigns": campaigns,
        "closed_periods": closed_periods,
        "withdrawals": withdrawals,
        "bank_statements": bank_statements,
        "pending_out_of_order": pending_ooo,
    }
