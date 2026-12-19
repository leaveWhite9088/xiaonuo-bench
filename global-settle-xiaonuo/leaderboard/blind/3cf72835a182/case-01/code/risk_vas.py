# -*- coding: utf-8 -*-
"""Disputes, value-added service charges, debt clawback, and monthly progressive bracket settlement."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from campaigns import calc_progressive_commission, get_effective_contract
from ledger import add_ledger_entry, get_account_balance, get_currency_decimals
from money import D, add_days_iso, fmt_amount, iso_le, parse_iso, period_of, q_amount
from orgs import can_access_entity, get_org_snapshot
from rules import find_active_rule


def _get_merchant_agent(conn: sqlite3.Connection, merchant_id: str, as_of: str | None = None) -> str | None:
    nodes = get_org_snapshot(conn, as_of=as_of)
    m = nodes.get(merchant_id)
    if m and m.get("parent_id"):
        return m["parent_id"]
    return None


def open_dispute(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    dispute_id = payload.get("dispute_id")
    order_id = payload.get("order_id")
    merchant_id = payload.get("merchant_id")
    freeze_raw = payload.get("freeze_amount")
    currency = payload.get("currency")
    reason = payload.get("reason") or ""
    opened_at = payload.get("opened_at")
    recorded_at = payload.get("recorded_at") or opened_at

    if not dispute_id or not merchant_id or freeze_raw is None or not currency or not opened_at:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_PAYLOAD"}

    decimals = get_currency_decimals(conn, currency)
    freeze_amt = q_amount(D(freeze_raw), decimals)

    existing = conn.execute("SELECT status, freeze_amount FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": existing["status"],
            "frozen_amount": existing["freeze_amount"] if existing["status"] == "OPEN" else fmt_amount(Decimal("0"), decimals),
        }

    conn.execute(
        """
        INSERT INTO disputes (
            dispute_id, order_id, merchant_id, currency, freeze_amount,
            status, reason, opened_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
        """,
        (dispute_id, order_id, merchant_id, currency, fmt_amount(freeze_amt, decimals), reason, opened_at, recorded_at),
    )
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fmt_amount(freeze_amt, decimals),
    }


def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = payload.get("event_id")
    verdict = payload.get("verdict")
    penalty_raw = payload.get("penalty_total", "0")
    m_ratio_raw = payload.get("merchant_penalty_ratio", "1")
    occurred_at = payload.get("occurred_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    if not event_id or verdict not in ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY") or not occurred_at:
        return 400, {"ok": False, "error": "INVALID_RESOLVE_PAYLOAD"}

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
    if disp["status"] == "RESOLVED":
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": disp["verdict"]}

    currency = disp["currency"]
    decimals = get_currency_decimals(conn, currency)
    penalty = q_amount(D(penalty_raw), decimals)
    m_ratio = D(m_ratio_raw)
    agent_id = _get_merchant_agent(conn, disp["merchant_id"], as_of=recorded_at)

    if verdict == "DISMISS":
        penalty = q_amount(Decimal("0"), decimals)
    elif verdict == "MERCHANT_PENALTY":
        add_ledger_entry(
            conn,
            order_id=disp["order_id"],
            entry_type="DISPUTE_PENALTY",
            period=period_of(occurred_at),
            currency=currency,
            decimals=decimals,
            merchant_id=disp["merchant_id"],
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=-penalty,
            platform_delta=penalty,
            agent_delta=Decimal("0"),
            rider_delta=Decimal("0"),
            tax_delta=Decimal("0"),
            customer_cash_delta=Decimal("0"),
            funds_stage="RELEASED",
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Dispute {dispute_id} resolved: MERCHANT_PENALTY",
        )
    elif verdict == "SPLIT_LIABILITY":
        m_pen = q_amount(penalty * m_ratio, decimals)
        a_pen = penalty - m_pen
        add_ledger_entry(
            conn,
            order_id=disp["order_id"],
            entry_type="DISPUTE_PENALTY",
            period=period_of(occurred_at),
            currency=currency,
            decimals=decimals,
            merchant_id=disp["merchant_id"],
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=-m_pen,
            platform_delta=penalty,
            agent_delta=-a_pen,
            rider_delta=Decimal("0"),
            tax_delta=Decimal("0"),
            customer_cash_delta=Decimal("0"),
            funds_stage="RELEASED",
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Dispute {dispute_id} resolved: SPLIT_LIABILITY",
        )

    conn.execute(
        """
        UPDATE disputes
        SET status = 'RESOLVED', verdict = ?, penalty_total = ?,
            merchant_penalty_ratio = ?, resolved_at = ?
        WHERE dispute_id = ?
        """,
        (verdict, fmt_amount(penalty, decimals), str(m_ratio), recorded_at, dispute_id),
    )
    return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}


def get_dispute(
    conn: sqlite3.Connection,
    dispute_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

    if not can_access_entity(conn, actor_id, disp["merchant_id"], as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = get_currency_decimals(conn, disp["currency"])
    status = disp["status"]
    verdict = disp["verdict"]
    penalty_total = disp["penalty_total"]
    frozen_amount = fmt_amount(Decimal("0"), decimals) if status == "RESOLVED" else disp["freeze_amount"]

    if as_of and disp["resolved_at"]:
        as_of_dt = parse_iso(as_of)
        res_dt = parse_iso(disp["resolved_at"])
        if as_of_dt is not None and res_dt is not None and res_dt > as_of_dt:
            status = "OPEN"
            verdict = None
            penalty_total = fmt_amount(Decimal("0"), decimals)
            frozen_amount = disp["freeze_amount"]

    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": disp["order_id"],
        "merchant_id": disp["merchant_id"],
        "currency": disp["currency"],
        "status": status,
        "verdict": verdict,
        "frozen_amount": frozen_amount,
        "penalty_total": penalty_total,
    }


def charge_value_added(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    charge_id = payload.get("charge_id")
    merchant_id = payload.get("merchant_id")
    country = payload.get("country")
    currency = payload.get("currency")
    service_type = payload.get("service_type")
    amount_ex_tax_raw = payload.get("amount_ex_tax")
    tax_rate_raw = payload.get("tax_rate", "0")
    occurred_at = payload.get("occurred_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    if not charge_id or not merchant_id or not country or not currency or amount_ex_tax_raw is None or not occurred_at:
        return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}

    existing = conn.execute(
        "SELECT total_charged, debt_incurred FROM value_added_charges WHERE charge_id = ?", (charge_id,)
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": existing["total_charged"],
            "debt_incurred": existing["debt_incurred"],
        }

    decimals = get_currency_decimals(conn, currency)
    amt_ex = q_amount(D(amount_ex_tax_raw), decimals)
    tax_amt = q_amount(amt_ex * D(tax_rate_raw), decimals)
    total = amt_ex + tax_amt

    _, bal_before = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_before = D(bal_before["debt_balance"])

    add_ledger_entry(
        conn,
        order_id=None,
        entry_type="VALUE_ADDED_CHARGE",
        period=period_of(occurred_at),
        currency=currency,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=None,
        rider_id=None,
        merchant_delta=-total,
        platform_delta=amt_ex,
        agent_delta=Decimal("0"),
        rider_delta=Decimal("0"),
        tax_delta=tax_amt,
        customer_cash_delta=Decimal("0"),
        funds_stage="RELEASED",
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Value-added charge {charge_id} ({service_type})",
    )

    _, bal_after = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_after = D(bal_after["debt_balance"])
    debt_incurred = max(Decimal("0"), debt_after - debt_before)

    conn.execute(
        """
        INSERT INTO value_added_charges (
            charge_id, merchant_id, country, currency, service_type,
            amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
            occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            charge_id,
            merchant_id,
            country,
            currency,
            service_type or "VAS",
            fmt_amount(amt_ex, decimals),
            str(tax_rate_raw),
            fmt_amount(tax_amt, decimals),
            fmt_amount(total, decimals),
            fmt_amount(debt_incurred, decimals),
            occurred_at,
            recorded_at,
        ),
    )

    return 200, {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt_amount(total, decimals),
        "debt_incurred": fmt_amount(debt_incurred, decimals),
    }


def clawback_debt(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    clawback_id = payload.get("clawback_id")
    merchant_id = payload.get("merchant_id")
    currency = payload.get("currency")
    recorded_at = payload.get("recorded_at")

    if not clawback_id or not merchant_id or not currency or not recorded_at:
        return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}

    existing = conn.execute(
        "SELECT recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?", (clawback_id,)
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": existing["recovered_amount"],
            "remaining_debt": existing["remaining_debt"],
        }

    decimals = get_currency_decimals(conn, currency)
    _, bal_before = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_before = D(bal_before["debt_balance"])

    if debt_before > 0:
        # Release any matured pending orders for this merchant
        orders = conn.execute(
            """
            SELECT o.order_id, o.status, o.completed_at, o.cancelled_at,
                   COALESCE(o.settlement_delay_days_used, r.settlement_delay_days, 0) AS delay_days
            FROM orders o
            LEFT JOIN rules r ON o.rule_id_used = r.rule_id
            WHERE o.merchant_id = ? AND o.settlement_currency = ?
              AND o.status IN ('COMPLETED', 'CANCELLED') AND o.funds_stage = 'PENDING'
            """,
            (merchant_id, currency),
        ).fetchall()
        for o in orders:
            biz_time = o["completed_at"] if o["status"] == "COMPLETED" else o["cancelled_at"]
            if not biz_time:
                continue
            eligible_at = add_days_iso(biz_time, int(o["delay_days"]))
            if iso_le(eligible_at, recorded_at):
                conn.execute(
                    "UPDATE orders SET funds_stage = 'RELEASED', released_at = ?, release_id = ? WHERE order_id = ?",
                    (recorded_at, clawback_id, o["order_id"]),
                )
                conn.execute(
                    "UPDATE ledger_entries SET funds_stage = 'RELEASED' WHERE order_id = ? AND funds_stage = 'PENDING'",
                    (o["order_id"],),
                )

    _, bal_after = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_after = D(bal_after["debt_balance"])
    recovered = max(Decimal("0"), debt_before - debt_after)

    conn.execute(
        """
        INSERT INTO debt_clawbacks (clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (clawback_id, merchant_id, currency, fmt_amount(recovered, decimals), fmt_amount(debt_after, decimals), recorded_at),
    )

    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_amount(recovered, decimals),
        "remaining_debt": fmt_amount(debt_after, decimals),
    }


def settle_brackets(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    settlement_id = payload.get("settlement_id")
    country = payload.get("country")
    period = payload.get("period")
    settled_at = payload.get("settled_at")
    recorded_at = payload.get("recorded_at") or settled_at

    if not settlement_id or not country or not period or not settled_at:
        return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLE_PAYLOAD"}

    existing = conn.execute(
        "SELECT result_json FROM bracket_settlements WHERE settlement_id = ?", (settlement_id,)
    ).fetchone()
    if existing:
        return 200, json.loads(existing["result_json"])

    rule = find_active_rule(conn, country, at=settled_at, as_of=recorded_at)
    if rule is None:
        return 404, {"ok": False, "error": "ACTIVE_RULE_NOT_FOUND"}

    decimals = int(rule["currency_decimals"])
    currency = rule["settlement_currency"]

    # Group completed orders in this country & period by merchant_id
    orders = conn.execute(
        """
        SELECT merchant_id, agent_id, store_id, effective_gmv, goods_net,
               platform_comm, agent_comm, refunded_gmv, refunded_platform_comm, refunded_agent_comm
        FROM orders
        WHERE country = ? AND status = 'COMPLETED' AND substr(completed_at, 1, 7) = ?
        """,
        (country, period),
    ).fetchall()

    by_merchant: dict[str, list[sqlite3.Row]] = {}
    for o in orders:
        if o["merchant_id"]:
            by_merchant.setdefault(o["merchant_id"], []).append(o)

    adjustments = []
    for merch_id, m_orders in sorted(by_merchant.items()):
        net_gmv = Decimal("0")
        booked_p = Decimal("0")
        booked_a = Decimal("0")
        agent_id = m_orders[0]["agent_id"]

        for o in m_orders:
            egmv = D(o["effective_gmv"] or o["goods_net"] or "0")
            rgmv = D(o["refunded_gmv"] or "0")
            net_gmv += max(Decimal("0"), egmv - rgmv)
            booked_p += D(o["platform_comm"] or "0") - D(o["refunded_platform_comm"] or "0")
            booked_a += D(o["agent_comm"] or "0") - D(o["refunded_agent_comm"] or "0")

        tiers, _ = get_effective_contract(conn, None, merch_id, rule, at=settled_at, as_of=recorded_at)
        expected_p, expected_a = calc_progressive_commission(Decimal("0"), net_gmv, tiers, decimals)

        delta_p = q_amount(expected_p - booked_p, decimals)
        delta_a = q_amount(expected_a - booked_a, decimals)
        delta_m = -(delta_p + delta_a)

        if delta_p == 0 and delta_a == 0:
            continue

        add_ledger_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=period,
            currency=currency,
            decimals=decimals,
            merchant_id=merch_id,
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=delta_m,
            platform_delta=delta_p,
            agent_delta=delta_a,
            rider_delta=Decimal("0"),
            tax_delta=Decimal("0"),
            customer_cash_delta=Decimal("0"),
            funds_stage="RELEASED",
            occurred_at=settled_at,
            recorded_at=recorded_at,
            explanation=f"Monthly progressive bracket settlement {settlement_id} ({period})",
        )
        adjustments.append(
            {
                "merchant_id": merch_id,
                "currency": currency,
                "delta_merchant_net": fmt_amount(delta_m, decimals),
                "delta_platform_net": fmt_amount(delta_p, decimals),
                "delta_agent_net": fmt_amount(delta_a, decimals),
            }
        )

    result = {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }
    conn.execute(
        """
        INSERT INTO bracket_settlements (settlement_id, country, period, settled_at, recorded_at, result_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (settlement_id, country, period, settled_at, recorded_at, json.dumps(result)),
    )
    return 200, result
