# -*- coding: utf-8 -*-
"""Double-entry ledger, 5-party conservation invariant, settlement release, and balances."""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any
import uuid

from money import D, add_days_iso, fmt_amount, iso_le, parse_iso, period_of, q_amount
from orgs import can_access_entity


def _next_period(period: str) -> str:
    y, m = int(period[:4]), int(period[5:7])
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


def resolve_open_period(conn: sqlite3.Connection, country: str | None, natural_period: str, recorded_at: str) -> str:
    if not country:
        return natural_period
    closed_rows = conn.execute(
        "SELECT period FROM closed_periods WHERE country = ?", (country,)
    ).fetchall()
    closed_set = {r["period"] for r in closed_rows}
    if natural_period not in closed_set:
        return natural_period
    rec_period = period_of(recorded_at) if recorded_at else natural_period
    cand = max(natural_period, rec_period)
    while cand in closed_set:
        cand = _next_period(cand)
    return cand


def get_country_for_currency(conn: sqlite3.Connection, currency: str) -> str | None:
    row = conn.execute(
        "SELECT country FROM rules WHERE settlement_currency = ? ORDER BY published_at DESC LIMIT 1",
        (currency,),
    ).fetchone()
    return row["country"] if row else None


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY published_at DESC LIMIT 1",
        (currency,),
    ).fetchone()
    return int(row["currency_decimals"]) if row else 2


def add_ledger_entry(
    conn: sqlite3.Connection,
    *,
    order_id: str | None,
    entry_type: str,
    period: str,
    currency: str,
    decimals: int,
    merchant_id: str | None,
    agent_id: str | None,
    rider_id: str | None,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    funds_stage: str,
    occurred_at: str,
    recorded_at: str,
    explanation: str,
    entry_id: str | None = None,
    country: str | None = None,
) -> str:
    m = q_amount(merchant_delta, decimals)
    p = q_amount(platform_delta, decimals)
    a = q_amount(agent_delta, decimals)
    r = q_amount(rider_delta, decimals)
    t = q_amount(tax_delta, decimals)
    c = q_amount(customer_cash_delta, decimals)

    if m + p + a + r + t != c:
        raise ValueError(
            f"5-party conservation violated: m({m})+p({p})+a({a})+r({r})+t({t})={m+p+a+r+t} != c({c})"
        )

    eff_country = country or get_country_for_currency(conn, currency)
    eff_period = resolve_open_period(conn, eff_country, period, recorded_at)

    eid = entry_id or f"LE_{uuid.uuid4().hex[:12].upper()}"
    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency, country,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            funds_stage, occurred_at, recorded_at, explanation
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            eid,
            order_id,
            entry_type,
            eff_period,
            currency,
            eff_country,
            merchant_id,
            agent_id,
            rider_id,
            fmt_amount(m, decimals),
            fmt_amount(p, decimals),
            fmt_amount(a, decimals),
            fmt_amount(r, decimals),
            fmt_amount(t, decimals),
            fmt_amount(c, decimals),
            funds_stage,
            occurred_at,
            recorded_at,
            explanation,
        ),
    )
    return eid


def release_settlements(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    release_id = payload.get("release_id")
    country = payload.get("country")
    release_until = payload.get("release_until")
    recorded_at = payload.get("recorded_at") or release_until

    if not release_id or not country or not release_until:
        return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}

    existing = conn.execute(
        "SELECT release_id, released_orders_count FROM settlement_releases WHERE release_id = ?",
        (release_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "release_id": existing["release_id"],
            "released_orders_count": int(existing["released_orders_count"]),
        }

    # Fetch pending completed/cancelled orders in this country
    orders = conn.execute(
        """
        SELECT o.order_id, o.status, o.completed_at, o.cancelled_at, o.rule_id_used,
               COALESCE(o.settlement_delay_days_used, r.settlement_delay_days, 0) AS delay_days
        FROM orders o
        LEFT JOIN rules r ON o.rule_id_used = r.rule_id
        WHERE o.country = ? AND o.status IN ('COMPLETED', 'CANCELLED') AND o.funds_stage = 'PENDING'
        """,
        (country,),
    ).fetchall()

    released_count = 0
    for o in orders:
        biz_time = o["completed_at"] if o["status"] == "COMPLETED" else o["cancelled_at"]
        if not biz_time:
            continue
        eligible_at = add_days_iso(biz_time, int(o["delay_days"]))
        if iso_le(eligible_at, release_until):
            conn.execute(
                """
                UPDATE orders
                SET funds_stage = 'RELEASED', released_at = ?, release_id = ?
                WHERE order_id = ?
                """,
                (recorded_at, release_id, o["order_id"]),
            )
            conn.execute(
                """
                UPDATE ledger_entries
                SET funds_stage = 'RELEASED'
                WHERE order_id = ? AND funds_stage = 'PENDING'
                """,
                (o["order_id"],),
            )
            released_count += 1

    conn.execute(
        """
        INSERT INTO settlement_releases (release_id, country, release_until, recorded_at, released_orders_count)
        VALUES (?, ?, ?, ?, ?)
        """,
        (release_id, country, release_until, recorded_at, released_count),
    )
    return 200, {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": released_count,
    }


def get_account_balance(
    conn: sqlite3.Connection,
    entity_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    currency = query.get("currency")
    as_of = query.get("as_of")
    if not currency:
        return 400, {"ok": False, "error": "MISSING_CURRENCY"}

    if not can_access_entity(conn, actor_id, entity_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = get_currency_decimals(conn, currency)
    as_of_dt = parse_iso(as_of) if as_of else None

    rows = conn.execute(
        """
        SELECT le.merchant_id, le.agent_id, le.rider_id,
               le.merchant_delta, le.platform_delta, le.agent_delta, le.rider_delta, le.tax_delta,
               le.funds_stage, le.recorded_at, o.released_at
        FROM ledger_entries le
        LEFT JOIN orders o ON le.order_id = o.order_id
        WHERE le.currency = ?
          AND (le.merchant_id = ? OR le.agent_id = ? OR le.rider_id = ? OR ? IN ('PLATFORM', 'HQ', 'TAX'))
        """,
        (currency, entity_id, entity_id, entity_id, entity_id),
    ).fetchall()

    pending = Decimal("0")
    settled = Decimal("0")

    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue

        delta = Decimal("0")
        if r["merchant_id"] == entity_id:
            delta += D(r["merchant_delta"])
        if r["agent_id"] == entity_id:
            delta += D(r["agent_delta"])
        if r["rider_id"] == entity_id:
            delta += D(r["rider_delta"])
        if entity_id in ("PLATFORM", "HQ"):
            delta += D(r["platform_delta"])
        if entity_id == "TAX":
            delta += D(r["tax_delta"])

        if delta == 0:
            continue

        is_released = r["funds_stage"] == "RELEASED"
        if is_released and as_of_dt is not None and r["released_at"]:
            rel_dt = parse_iso(r["released_at"])
            if rel_dt is not None and rel_dt > as_of_dt:
                is_released = False

        if is_released:
            settled += delta
        else:
            pending += delta

    # Frozen balance from OPEN disputes (as of as_of)
    frozen = Decimal("0")
    disp_rows = conn.execute(
        "SELECT freeze_amount, status, recorded_at, resolved_at FROM disputes WHERE merchant_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchall()
    for d in disp_rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(d["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
            if d["status"] == "RESOLVED" and d["resolved_at"]:
                res_dt = parse_iso(d["resolved_at"])
                if res_dt is not None and res_dt <= as_of_dt:
                    continue
            frozen += D(d["freeze_amount"])
        else:
            if d["status"] == "OPEN":
                frozen += D(d["freeze_amount"])

    withdrawn = Decimal("0")
    pending_withdrawal = Decimal("0")
    wd_rows = conn.execute(
        """
        SELECT amount, status, recorded_at, reconciled_at, returned_at
        FROM withdrawals
        WHERE entity_id = ? AND currency = ?
        """,
        (entity_id, currency),
    ).fetchall()
    for w in wd_rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(w["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
            if w["status"] == "RETURNED" and w["returned_at"]:
                ret_dt = parse_iso(w["returned_at"])
                if ret_dt is not None and ret_dt <= as_of_dt:
                    continue
            if w["status"] == "RECONCILED" and w["reconciled_at"]:
                rc_dt = parse_iso(w["reconciled_at"])
                if rc_dt is not None and rc_dt <= as_of_dt:
                    withdrawn += D(w["amount"])
                else:
                    pending_withdrawal += D(w["amount"])
            else:
                pending_withdrawal += D(w["amount"])
        else:
            if w["status"] == "RECONCILED":
                withdrawn += D(w["amount"])
            elif w["status"] == "PENDING":
                pending_withdrawal += D(w["amount"])

    net_settled_after_wd = settled - withdrawn - pending_withdrawal
    if net_settled_after_wd < 0:
        debt = -net_settled_after_wd
        available = Decimal("0")
    else:
        debt = Decimal("0")
        available = max(Decimal("0"), net_settled_after_wd - frozen)

    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt_amount(pending, decimals),
        "settled_balance": fmt_amount(settled, decimals),
        "frozen_balance": fmt_amount(frozen, decimals),
        "debt_balance": fmt_amount(debt, decimals),
        "withdrawn_total": fmt_amount(withdrawn, decimals),
        "pending_withdrawal": fmt_amount(pending_withdrawal, decimals),
        "available_balance": fmt_amount(available, decimals),
    }
