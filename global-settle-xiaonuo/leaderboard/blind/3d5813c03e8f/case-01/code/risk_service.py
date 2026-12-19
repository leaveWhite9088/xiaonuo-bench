# -*- coding: utf-8 -*-
"""投诉争议冻结仲裁、增值服务扣费与穿仓欠款追偿服务。"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import sqlite3
import uuid

from db import get_actor_id
from money import fmt_amount, quantize_amount, to_decimal
from org_service import get_store_chain, is_ancestor_or_self, parse_iso


def _next_entry_id() -> str:
    return f"LE_{uuid.uuid4().hex[:12].upper()}"


def get_entity_settled_net(conn: sqlite3.Connection, entity_id: str, currency: str) -> Decimal:
    rows = conn.execute(
        "SELECT merchant_id, agent_id, rider_id, merchant_delta, agent_delta, rider_delta "
        "FROM ledger_entries WHERE currency = ? AND funds_stage = 'RELEASED'",
        (currency,),
    ).fetchall()
    total = Decimal("0")
    for r in rows:
        if r["merchant_id"] == entity_id:
            total += to_decimal(r["merchant_delta"])
        if r["agent_id"] == entity_id:
            total += to_decimal(r["agent_delta"])
        if r["rider_id"] == entity_id:
            total += to_decimal(r["rider_delta"])
    return total


def open_dispute(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    did = payload["dispute_id"]
    dup = conn.execute("SELECT dispute_id, status, frozen_amount FROM disputes WHERE dispute_id = ?", (did,)).fetchone()
    if dup:
        return 200, {"ok": True, "dispute_id": did, "status": dup["status"], "frozen_amount": dup["frozen_amount"]}

    freeze_amt = str(payload["freeze_amount"])
    conn.execute(
        """
        INSERT INTO disputes (
            dispute_id, order_id, merchant_id, freeze_amount, frozen_amount,
            currency, reason, opened_at, recorded_at, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
        """,
        (
            did,
            payload["order_id"],
            payload["merchant_id"],
            freeze_amt,
            freeze_amt,
            payload["currency"],
            payload.get("reason"),
            payload["opened_at"],
            payload.get("recorded_at") or payload["opened_at"],
        ),
    )
    return 200, {"ok": True, "dispute_id": did, "status": "OPEN", "frozen_amount": freeze_amt}


def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if not row:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
    if row["status"] == "RESOLVED":
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": row["verdict"]}

    verdict = payload["verdict"]
    currency = row["currency"]
    decimals = 0 if currency == "JPY" else 2
    occurred_at = payload["occurred_at"]
    recorded_at = payload.get("recorded_at") or occurred_at
    merchant_id = row["merchant_id"]

    # 获取所属代理
    order_row = conn.execute("SELECT agent_id_at_occurrence FROM orders WHERE order_id = ?", (row["order_id"],)).fetchone()
    agent_id = order_row["agent_id_at_occurrence"] if order_row else None

    penalty_total = quantize_amount(to_decimal(payload.get("penalty_total", "0")), decimals)
    m_delta = Decimal("0")
    a_delta = Decimal("0")
    p_delta = Decimal("0")

    if verdict == "DISMISS":
        penalty_total = Decimal("0")
    elif verdict == "MERCHANT_PENALTY":
        m_delta = -penalty_total
        p_delta = penalty_total
    elif verdict == "SPLIT_LIABILITY":
        m_ratio = to_decimal(payload.get("merchant_penalty_ratio", "1"))
        m_pen = quantize_amount(penalty_total * m_ratio, decimals)
        a_pen = penalty_total - m_pen
        m_delta = -m_pen
        a_delta = -a_pen
        p_delta = penalty_total

    if penalty_total > Decimal("0"):
        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, order_id, entry_type, period, currency,
                merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                occurred_at, recorded_at, explanation, funds_stage
            ) VALUES (?, ?, 'DISPUTE_PENALTY', ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RELEASED')
            """,
            (
                _next_entry_id(),
                row["order_id"],
                occurred_at[:7],
                currency,
                merchant_id,
                agent_id,
                fmt_amount(m_delta, decimals),
                fmt_amount(p_delta, decimals),
                fmt_amount(a_delta, decimals),
                fmt_amount(0, decimals),
                fmt_amount(0, decimals),
                fmt_amount(0, decimals),
                occurred_at,
                recorded_at,
                f"Dispute {dispute_id} resolved ({verdict})",
            ),
        )

    conn.execute(
        """
        UPDATE disputes SET
            status = 'RESOLVED', verdict = ?, frozen_amount = ?,
            penalty_total = ?, merchant_penalty_ratio = ?
        WHERE dispute_id = ?
        """,
        (
            verdict,
            fmt_amount(0, decimals),
            fmt_amount(penalty_total, decimals),
            str(payload.get("merchant_penalty_ratio")) if payload.get("merchant_penalty_ratio") is not None else None,
            dispute_id,
        ),
    )
    return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}


def get_dispute(conn: sqlite3.Connection, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if not row:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
    actor_id = get_actor_id()
    if not is_ancestor_or_self(conn, actor_id, row["merchant_id"], as_of=query.get("as_of")):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    return 200, {
        "ok": True,
        "dispute_id": row["dispute_id"],
        "order_id": row["order_id"],
        "merchant_id": row["merchant_id"],
        "currency": row["currency"],
        "status": row["status"],
        "verdict": row["verdict"],
        "frozen_amount": row["frozen_amount"],
        "penalty_total": row["penalty_total"],
    }


def charge_value_added(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    cid = payload["charge_id"]
    dup = conn.execute("SELECT total_charged, debt_incurred FROM vas_charges WHERE charge_id = ?", (cid,)).fetchone()
    if dup:
        return 200, {"ok": True, "charge_id": cid, "total_charged": dup["total_charged"], "debt_incurred": dup["debt_incurred"]}

    merchant_id = payload["merchant_id"]
    currency = payload["currency"]
    decimals = 0 if currency == "JPY" else 2
    amt_ex_tax = quantize_amount(to_decimal(payload["amount_ex_tax"]), decimals)
    tax_rate = to_decimal(payload.get("tax_rate", "0"))
    tax_amt = quantize_amount(amt_ex_tax * tax_rate, decimals)
    total_charged = amt_ex_tax + tax_amt
    occurred_at = payload["occurred_at"]
    recorded_at = payload.get("recorded_at") or occurred_at

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation, funds_stage
        ) VALUES (?, ?, 'VALUE_ADDED', ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RELEASED')
        """,
        (
            _next_entry_id(),
            cid,
            occurred_at[:7],
            currency,
            merchant_id,
            fmt_amount(-total_charged, decimals),
            fmt_amount(amt_ex_tax, decimals),
            fmt_amount(0, decimals),
            fmt_amount(0, decimals),
            fmt_amount(tax_amt, decimals),
            fmt_amount(0, decimals),
            occurred_at,
            recorded_at,
            f"Value-added service {payload.get('service_type')}",
        ),
    )

    settled_after = get_entity_settled_net(conn, merchant_id, currency)
    debt_incurred = max(Decimal("0"), -settled_after)
    total_fmt = fmt_amount(total_charged, decimals)
    debt_fmt = fmt_amount(debt_incurred, decimals)

    conn.execute(
        """
        INSERT INTO vas_charges (
            charge_id, merchant_id, country, currency, service_type,
            amount_ex_tax, tax_rate, total_charged, debt_incurred, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cid,
            merchant_id,
            payload["country"],
            currency,
            payload["service_type"],
            fmt_amount(amt_ex_tax, decimals),
            str(tax_rate),
            total_fmt,
            debt_fmt,
            occurred_at,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "charge_id": cid, "total_charged": total_fmt, "debt_incurred": debt_fmt}


def clawback_debt(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    clawback_id = payload["clawback_id"]
    merchant_id = payload["merchant_id"]
    currency = payload["currency"]
    decimals = 0 if currency == "JPY" else 2
    recorded_at = payload["recorded_at"]
    rec_dt = parse_iso(recorded_at)

    settled_before = get_entity_settled_net(conn, merchant_id, currency)
    debt_before = max(Decimal("0"), -settled_before)

    if debt_before > Decimal("0"):
        rows = conn.execute(
            "SELECT order_id, settled_at, rule_id_used FROM orders "
            "WHERE merchant_id_at_occurrence = ? AND settlement_currency = ? "
            "AND status IN ('COMPLETED', 'CANCELLED') AND funds_stage = 'PENDING'",
            (merchant_id, currency),
        ).fetchall()
        for r in rows:
            rule_row = conn.execute(
                "SELECT settlement_delay_days FROM rules WHERE rule_id = ?", (r["rule_id_used"],)
            ).fetchone()
            delay_days = int(rule_row["settlement_delay_days"]) if rule_row else 0
            settled_dt = parse_iso(r["settled_at"])
            if settled_dt and rec_dt and (settled_dt + timedelta(days=delay_days)) <= rec_dt:
                conn.execute(
                    "UPDATE orders SET funds_stage = 'RELEASED', released_at = ? WHERE order_id = ?",
                    (recorded_at, r["order_id"]),
                )
                conn.execute(
                    "UPDATE ledger_entries SET funds_stage = 'RELEASED' WHERE order_id = ?",
                    (r["order_id"],),
                )

    settled_after = get_entity_settled_net(conn, merchant_id, currency)
    debt_after = max(Decimal("0"), -settled_after)
    recovered = max(Decimal("0"), debt_before - debt_after)

    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_amount(recovered, decimals),
        "remaining_debt": fmt_amount(debt_after, decimals),
    }
