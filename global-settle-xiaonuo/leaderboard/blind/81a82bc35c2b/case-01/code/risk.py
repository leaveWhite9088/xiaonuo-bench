# -*- coding: utf-8 -*-
"""Dispute arbitration, value-added service charges, and debt clawback."""
from __future__ import annotations

from ledger import append_ledger_entry, get_account_balance
from money import (
    ONE,
    ZERO,
    add_days_iso,
    fmt_money,
    normalize_iso,
    parse_decimal,
    period_of,
    quantize_money,
)
from orgs import get_org_node, is_authorized_for_entity


def _ccy_decimals(conn, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
        (currency,),
    ).fetchone()
    if row is not None:
        return int(row[0])
    return 0 if currency.upper() in ("JPY", "KRW", "VND") else 2


def open_dispute(conn, payload: dict) -> tuple[int, dict]:
    dispute_id = str(payload.get("dispute_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip() or None
    currency = str(payload.get("currency") or "EUR").strip().upper()
    if not dispute_id or not merchant_id:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_PAYLOAD"}

    decimals = _ccy_decimals(conn, currency)
    freeze_amt = quantize_money(parse_decimal(payload.get("freeze_amount"), ZERO) or ZERO, decimals)
    if freeze_amt < ZERO:
        return 400, {"ok": False, "error": "INVALID_FREEZE_AMOUNT"}

    existing = conn.execute("SELECT status, frozen_remaining FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": existing["status"],
            "frozen_amount": existing["frozen_remaining"],
            "duplicate": True,
        }

    opened_at = normalize_iso(payload.get("opened_at")) or "2026-01-01T00:00:00Z"
    recorded_at = normalize_iso(payload.get("recorded_at")) or opened_at
    reason = str(payload.get("reason") or "")
    merch_node = get_org_node(conn, merchant_id, at=opened_at)
    agent_id = merch_node["parent_id"] if merch_node else None

    conn.execute(
        """
        INSERT INTO disputes(
            dispute_id, order_id, merchant_id, agent_id, currency,
            freeze_amount, frozen_remaining, status, verdict, penalty_total,
            merchant_penalty_ratio, reason, opened_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', NULL, ?, '1', ?, ?, ?)
        """,
        (
            dispute_id, order_id, merchant_id, agent_id, currency,
            fmt_money(freeze_amt, decimals), fmt_money(freeze_amt, decimals),
            fmt_money(ZERO, decimals), reason, opened_at, recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fmt_money(freeze_amt, decimals),
    }


def resolve_dispute(conn, dispute_id: str, payload: dict) -> tuple[int, dict]:
    verdict = str(payload.get("verdict") or "").strip().upper()
    if verdict not in ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"):
        return 400, {"ok": False, "error": "INVALID_VERDICT"}

    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
    if row["status"] == "RESOLVED":
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": row["verdict"],
            "duplicate": True,
        }

    ccy = row["currency"]
    decimals = _ccy_decimals(conn, ccy)
    penalty = quantize_money(parse_decimal(payload.get("penalty_total"), ZERO) or ZERO, decimals)
    m_ratio = parse_decimal(payload.get("merchant_penalty_ratio"), ONE) or ONE
    occurred_at = normalize_iso(payload.get("occurred_at")) or row["opened_at"]
    recorded_at = normalize_iso(payload.get("recorded_at")) or occurred_at
    z = quantize_money(ZERO, decimals)

    conn.execute(
        """
        UPDATE disputes SET
            status = 'RESOLVED', verdict = ?, frozen_remaining = ?,
            penalty_total = ?, merchant_penalty_ratio = ?,
            resolved_at = ?, resolved_recorded_at = ?
        WHERE dispute_id = ?
        """,
        (
            verdict, fmt_money(z, decimals), fmt_money(penalty, decimals),
            str(m_ratio), occurred_at, recorded_at, dispute_id,
        ),
    )

    if verdict != "DISMISS" and penalty > ZERO:
        if verdict == "MERCHANT_PENALTY":
            m_pen = penalty
            a_pen = z
        else:
            m_pen = quantize_money(penalty * m_ratio, decimals)
            a_pen = quantize_money(penalty - m_pen, decimals)

        append_ledger_entry(
            conn,
            order_id=None,
            entry_type="DISPUTE_PENALTY",
            period=period_of(occurred_at),
            currency=ccy,
            currency_decimals=decimals,
            merchant_id=row["merchant_id"],
            agent_id=row["agent_id"],
            rider_id=None,
            merchant_delta=quantize_money(-m_pen, decimals),
            platform_delta=penalty,
            agent_delta=quantize_money(-a_pen, decimals),
            rider_delta=z,
            tax_delta=z,
            customer_cash_delta=z,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Dispute {dispute_id} resolved ({verdict})",
        )

    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "RESOLVED",
        "verdict": verdict,
    }


def get_dispute(conn, dispute_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
    if not is_authorized_for_entity(conn, actor_id, row["merchant_id"], as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = _ccy_decimals(conn, row["currency"])
    status = row["status"]
    frozen_amt = row["frozen_remaining"]
    verdict = row["verdict"]
    penalty_total = row["penalty_total"]
    if as_of and status == "RESOLVED" and row["resolved_recorded_at"] and row["resolved_recorded_at"] > as_of:
        status = "OPEN"
        frozen_amt = row["freeze_amount"]
        verdict = None
        penalty_total = fmt_money(ZERO, decimals)

    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": row["order_id"],
        "merchant_id": row["merchant_id"],
        "currency": row["currency"],
        "status": status,
        "verdict": verdict,
        "frozen_amount": frozen_amt,
        "penalty_total": penalty_total,
    }


def charge_value_added(conn, payload: dict) -> tuple[int, dict]:
    charge_id = str(payload.get("charge_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "EUR").strip().upper()
    if not charge_id or not merchant_id:
        return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}

    existing = conn.execute("SELECT total_charged, debt_incurred FROM value_added_charges WHERE charge_id = ?", (charge_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": existing["total_charged"],
            "debt_incurred": existing["debt_incurred"],
            "duplicate": True,
        }

    decimals = _ccy_decimals(conn, currency)
    amt_ex = quantize_money(parse_decimal(payload.get("amount_ex_tax"), ZERO) or ZERO, decimals)
    tax_rate = parse_decimal(payload.get("tax_rate"), ZERO) or ZERO
    if amt_ex < ZERO:
        return 400, {"ok": False, "error": "INVALID_VAS_AMOUNT"}

    tax_amt = quantize_money(amt_ex * tax_rate, decimals)
    total = quantize_money(amt_ex + tax_amt, decimals)
    occurred_at = normalize_iso(payload.get("occurred_at")) or "2026-01-01T00:00:00Z"
    recorded_at = normalize_iso(payload.get("recorded_at")) or occurred_at
    service_type = str(payload.get("service_type") or "VAS")
    country = payload.get("country")

    _, bal_before = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_before = parse_decimal(bal_before["debt_balance"], ZERO) or ZERO

    z = quantize_money(ZERO, decimals)
    append_ledger_entry(
        conn,
        order_id=None,
        entry_type="VALUE_ADDED_CHARGE",
        period=period_of(occurred_at),
        currency=currency,
        currency_decimals=decimals,
        merchant_id=merchant_id,
        agent_id=None,
        rider_id=None,
        merchant_delta=quantize_money(-total, decimals),
        platform_delta=amt_ex,
        agent_delta=z,
        rider_delta=z,
        tax_delta=tax_amt,
        customer_cash_delta=z,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"VAS charge {charge_id} ({service_type})",
    )

    _, bal_after = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_after = parse_decimal(bal_after["debt_balance"], ZERO) or ZERO
    debt_incurred = max(z, quantize_money(debt_after - debt_before, decimals))

    conn.execute(
        """
        INSERT INTO value_added_charges(
            charge_id, merchant_id, country, currency, service_type,
            amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
            occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            charge_id, merchant_id, country, currency, service_type,
            fmt_money(amt_ex, decimals), str(tax_rate), fmt_money(tax_amt, decimals),
            fmt_money(total, decimals), fmt_money(debt_incurred, decimals),
            occurred_at, recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt_money(total, decimals),
        "debt_incurred": fmt_money(debt_incurred, decimals),
    }


def clawback_debt(conn, payload: dict) -> tuple[int, dict]:
    clawback_id = str(payload.get("clawback_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "EUR").strip().upper()
    recorded_at = normalize_iso(payload.get("recorded_at")) or "2026-01-01T00:00:00Z"
    if not clawback_id or not merchant_id:
        return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}

    existing = conn.execute(
        "SELECT recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?",
        (clawback_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": existing["recovered_amount"],
            "remaining_debt": existing["remaining_debt"],
            "duplicate": True,
        }

    decimals = _ccy_decimals(conn, currency)
    _, bal_before = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_before = parse_decimal(bal_before["debt_balance"], ZERO) or ZERO

    if debt_before > ZERO:
        pending_orders = conn.execute(
            """
            SELECT order_id, settled_at, settlement_delay_days
            FROM orders
            WHERE merchant_id = ? AND settlement_currency = ?
              AND funds_stage = 'PENDING' AND status IN ('COMPLETED', 'CANCELLED')
            """,
            (merchant_id, currency),
        ).fetchall()
        for r in pending_orders:
            sat = r["settled_at"]
            if sat and add_days_iso(sat, int(r["settlement_delay_days"])) <= recorded_at:
                conn.execute(
                    "UPDATE orders SET funds_stage = 'RELEASED', release_id = ?, released_at = ?, released_recorded_at = ? WHERE order_id = ?",
                    (clawback_id, recorded_at, recorded_at, r["order_id"]),
                )

    _, bal_after = get_account_balance(conn, merchant_id, {"currency": currency}, "HQ")
    debt_after = parse_decimal(bal_after["debt_balance"], ZERO) or ZERO
    recovered = max(quantize_money(ZERO, decimals), quantize_money(debt_before - debt_after, decimals))

    conn.execute(
        """
        INSERT INTO debt_clawbacks(clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (clawback_id, merchant_id, currency, fmt_money(recovered, decimals), fmt_money(debt_after, decimals), recorded_at),
    )
    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_money(recovered, decimals),
        "remaining_debt": fmt_money(debt_after, decimals),
    }
