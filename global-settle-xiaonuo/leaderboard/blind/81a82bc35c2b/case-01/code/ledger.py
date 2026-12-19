# -*- coding: utf-8 -*-
"""Append-only 5-party ledger with open-period routing and multi-pool balance queries."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from money import ZERO, fmt_money, normalize_iso, parse_decimal, period_of
from orgs import is_authorized_for_entity
from periods import resolve_open_period


def next_entry_id(conn) -> str:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM ledger_entries").fetchone()
    return f"LE_{int(row[0]):06d}"


def append_ledger_entry(
    conn,
    *,
    order_id: str | None,
    entry_type: str,
    period: str,
    currency: str,
    currency_decimals: int,
    merchant_id: str | None,
    agent_id: str | None,
    rider_id: str | None,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    occurred_at: str,
    recorded_at: str,
    explanation: str = "",
    entry_id: str | None = None,
    country: str | None = None,
) -> str:
    sum_5 = merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta
    if sum_5 != customer_cash_delta:
        raise ValueError(
            f"Ledger conservation violation: sum_5={sum_5} != customer_cash_delta={customer_cash_delta}"
        )
    resolved_country = country
    if not resolved_country and order_id:
        orow = conn.execute("SELECT country FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if orow:
            resolved_country = orow["country"]
    if resolved_country:
        period = resolve_open_period(conn, resolved_country, period, period_of(recorded_at))

    eid = entry_id or next_entry_id(conn)
    conn.execute(
        """
        INSERT INTO ledger_entries(
            entry_id, order_id, entry_type, period, currency, currency_decimals,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta,
            tax_delta, customer_cash_delta, occurred_at, recorded_at, explanation, country
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            eid, order_id, entry_type, period, currency, currency_decimals,
            merchant_id, agent_id, rider_id,
            fmt_money(merchant_delta, currency_decimals),
            fmt_money(platform_delta, currency_decimals),
            fmt_money(agent_delta, currency_decimals),
            fmt_money(rider_delta, currency_decimals),
            fmt_money(tax_delta, currency_decimals),
            fmt_money(customer_cash_delta, currency_decimals),
            occurred_at, recorded_at, explanation, resolved_country,
        ),
    )
    return eid


def _currency_decimals(conn, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
        (currency,),
    ).fetchone()
    if row is not None:
        return int(row[0])
    if currency.upper() in ("JPY", "KRW", "VND"):
        return 0
    return 2


def get_account_balance(conn, entity_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    currency = str(query.get("currency") or "EUR").strip().upper()
    as_of = query.get("as_of")
    norm_as_of = normalize_iso(as_of) if as_of else None

    if not is_authorized_for_entity(conn, actor_id, entity_id, as_of=norm_as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = _currency_decimals(conn, currency)

    pending = ZERO
    settled = ZERO

    as_of_clause = "AND l.recorded_at <= ?" if norm_as_of else ""
    params_base: list[Any] = [currency]
    if norm_as_of:
        params_base.append(norm_as_of)

    def is_released(row) -> bool:
        if row["order_id"] is None:
            return True
        if row["funds_stage"] != "RELEASED":
            return False
        if norm_as_of and row["released_recorded_at"]:
            return row["released_recorded_at"] <= norm_as_of
        return True

    if entity_id == "PLATFORM":
        rows = conn.execute(
            f"""
            SELECT l.order_id, l.platform_delta AS delta, o.funds_stage, o.released_recorded_at
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE l.currency = ? {as_of_clause}
            """,
            params_base,
        ).fetchall()
        for r in rows:
            d = parse_decimal(r["delta"], ZERO) or ZERO
            if is_released(r):
                settled += d
            else:
                pending += d
    elif entity_id == "TAX":
        rows = conn.execute(
            f"""
            SELECT l.order_id, l.tax_delta AS delta, o.funds_stage, o.released_recorded_at
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE l.currency = ? {as_of_clause}
            """,
            params_base,
        ).fetchall()
        for r in rows:
            d = parse_decimal(r["delta"], ZERO) or ZERO
            if is_released(r):
                settled += d
            else:
                pending += d
    else:
        for col, delta_col in (
            ("merchant_id", "merchant_delta"),
            ("agent_id", "agent_delta"),
            ("rider_id", "rider_delta"),
        ):
            rows = conn.execute(
                f"""
                SELECT l.order_id, l.{delta_col} AS delta, o.funds_stage, o.released_recorded_at
                FROM ledger_entries l
                LEFT JOIN orders o ON o.order_id = l.order_id
                WHERE l.{col} = ? AND l.currency = ? {as_of_clause}
                """,
                [entity_id, *params_base],
            ).fetchall()
            for r in rows:
                d = parse_decimal(r["delta"], ZERO) or ZERO
                if is_released(r):
                    settled += d
                else:
                    pending += d

    # Open dispute frozen balance (bitemporal)
    frozen = ZERO
    withdrawn = ZERO
    pending_withdrawal = ZERO
    if entity_id not in ("PLATFORM", "TAX"):
        if norm_as_of:
            disp_rows = conn.execute(
                """
                SELECT freeze_amount, status, resolved_recorded_at
                FROM disputes
                WHERE merchant_id = ? AND currency = ? AND recorded_at <= ?
                """,
                (entity_id, currency, norm_as_of),
            ).fetchall()
            for dr in disp_rows:
                if dr["status"] == "OPEN" or (dr["resolved_recorded_at"] and dr["resolved_recorded_at"] > norm_as_of):
                    frozen += parse_decimal(dr["freeze_amount"], ZERO) or ZERO
            wd_rows = conn.execute(
                """
                SELECT amount, status, reconciled_at, returned_at
                FROM withdrawals
                WHERE entity_id = ? AND currency = ? AND recorded_at <= ?
                """,
                (entity_id, currency, norm_as_of),
            ).fetchall()
            for wr in wd_rows:
                amt = parse_decimal(wr["amount"], ZERO) or ZERO
                if wr["status"] == "RETURNED" and (not wr["returned_at"] or wr["returned_at"] <= norm_as_of):
                    continue
                if wr["status"] == "RECONCILED" and (not wr["reconciled_at"] or wr["reconciled_at"] <= norm_as_of):
                    withdrawn += amt
                else:
                    pending_withdrawal += amt
        else:
            disp_rows = conn.execute(
                """
                SELECT frozen_remaining FROM disputes
                WHERE merchant_id = ? AND currency = ? AND status = 'OPEN'
                """,
                (entity_id, currency),
            ).fetchall()
            for dr in disp_rows:
                frozen += parse_decimal(dr["frozen_remaining"], ZERO) or ZERO
            wd_rows = conn.execute(
                """
                SELECT amount, status FROM withdrawals
                WHERE entity_id = ? AND currency = ? AND status IN ('PENDING', 'RECONCILED')
                """,
                (entity_id, currency),
            ).fetchall()
            for wr in wd_rows:
                amt = parse_decimal(wr["amount"], ZERO) or ZERO
                if wr["status"] == "RECONCILED":
                    withdrawn += amt
                else:
                    pending_withdrawal += amt

    effective_settled = settled - withdrawn - pending_withdrawal
    if effective_settled < ZERO:
        debt = -effective_settled
        available = ZERO
    else:
        debt = ZERO
        available = effective_settled - frozen

    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": norm_as_of,
        "pending_balance": fmt_money(pending, decimals),
        "settled_balance": fmt_money(settled, decimals),
        "frozen_balance": fmt_money(frozen, decimals),
        "debt_balance": fmt_money(debt, decimals),
        "withdrawn_total": fmt_money(withdrawn, decimals),
        "pending_withdrawal": fmt_money(pending_withdrawal, decimals),
        "available_balance": fmt_money(available, decimals),
    }


def format_ledger_entry(row) -> dict[str, Any]:
    return {
        "entry_id": row["entry_id"],
        "order_id": row["order_id"],
        "entry_type": row["entry_type"],
        "period": row["period"],
        "currency": row["currency"],
        "merchant_id": row["merchant_id"],
        "agent_id": row["agent_id"],
        "rider_id": row["rider_id"],
        "merchant_delta": row["merchant_delta"],
        "platform_delta": row["platform_delta"],
        "agent_delta": row["agent_delta"],
        "rider_delta": row["rider_delta"],
        "tax_delta": row["tax_delta"],
        "customer_cash_delta": row["customer_cash_delta"],
        "occurred_at": row["occurred_at"],
        "recorded_at": row["recorded_at"],
        "explanation": row["explanation"] or "",
    }
