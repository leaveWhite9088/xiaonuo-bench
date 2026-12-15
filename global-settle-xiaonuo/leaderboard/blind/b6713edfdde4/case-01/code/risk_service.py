# -*- coding: utf-8 -*-
"""投诉争议冻结与仲裁闭环、增值服务扣费与穿仓欠款主动追偿服务（#20–#24）。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3

from db import check_stage_fault
from ledger_service import compute_entity_balance_raw, record_ledger_entry
from money import (
    NotFoundError,
    ONE,
    ValidationError,
    ZERO,
    extract_period,
    fmt_amount,
    quantize_amount,
    to_decimal,
    to_optional_decimal,
    to_sortable_ts,
)
from org_service import assert_can_access_entity, get_assumed_transfer_for_store, get_org_snapshot
from rule_service import get_currency_decimals

VALID_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


def open_dispute(conn: sqlite3.Connection, payload: dict) -> dict:
    dispute_id = str(payload.get("dispute_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip() or None
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    freeze_amount = to_decimal(payload.get("freeze_amount"), "freeze_amount")
    reason = str(payload.get("reason") or "")
    opened_at_raw = str(payload.get("opened_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or opened_at_raw).strip()

    if not dispute_id or not merchant_id or not currency or not opened_at_raw:
        raise ValidationError("Missing required dispute open fields")
    if freeze_amount < ZERO:
        raise ValidationError("freeze_amount cannot be negative")

    decimals = get_currency_decimals(conn, currency)
    existing = conn.execute(
        "SELECT dispute_id, status, freeze_amount FROM disputes WHERE dispute_id = ?",
        (dispute_id,),
    ).fetchone()
    if existing:
        frozen_show = existing["freeze_amount"] if existing["status"] == "OPEN" else fmt_amount(ZERO, decimals)
        return {
            "ok": True,
            "dispute_id": existing["dispute_id"],
            "status": existing["status"],
            "frozen_amount": frozen_show,
        }

    freeze_q = quantize_amount(freeze_amount, decimals)
    conn.execute(
        """
        INSERT INTO disputes (
            dispute_id, order_id, merchant_id, currency, freeze_amount, reason,
            status, verdict, penalty_total, merchant_penalty_ratio,
            opened_at, opened_at_raw, recorded_at, recorded_at_raw
        ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', NULL, ?, '1', ?, ?, ?, ?)
        """,
        (
            dispute_id,
            order_id,
            merchant_id,
            currency,
            fmt_amount(freeze_q, decimals),
            reason,
            fmt_amount(ZERO, decimals),
            to_sortable_ts(opened_at_raw),
            opened_at_raw,
            to_sortable_ts(recorded_at_raw),
            recorded_at_raw,
        ),
    )
    return {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fmt_amount(freeze_q, decimals),
    }


def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict) -> dict:
    event_id = str(payload.get("event_id") or "").strip()
    verdict = str(payload.get("verdict") or "").strip().upper()
    penalty_total = to_optional_decimal(payload.get("penalty_total"), "penalty_total", ZERO)
    m_ratio = to_optional_decimal(payload.get("merchant_penalty_ratio"), "merchant_penalty_ratio", ONE)
    occurred_at_raw = str(payload.get("occurred_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or occurred_at_raw).strip()

    if not event_id or not occurred_at_raw:
        raise ValidationError("Missing required dispute resolve fields")
    if verdict not in VALID_VERDICTS:
        raise ValidationError(f"Invalid verdict: {verdict}")
    if penalty_total < ZERO:
        raise ValidationError("penalty_total cannot be negative")
    if m_ratio < ZERO or m_ratio > ONE:
        raise ValidationError("merchant_penalty_ratio must be in [0, 1]")

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if not disp:
        raise NotFoundError(f"Dispute not found: {dispute_id}")

    if disp["status"] == "RESOLVED":
        return {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": disp["verdict"],
        }

    currency = disp["currency"]
    decimals = get_currency_decimals(conn, currency)
    penalty_q = quantize_amount(penalty_total, decimals) if verdict != "DISMISS" else ZERO

    conn.execute(
        """
        UPDATE disputes
        SET status = 'RESOLVED',
            verdict = ?,
            penalty_total = ?,
            merchant_penalty_ratio = ?,
            resolve_event_id = ?,
            resolved_at = ?,
            resolved_recorded_at = ?
        WHERE dispute_id = ?
        """,
        (
            verdict,
            fmt_amount(penalty_q, decimals),
            str(m_ratio),
            event_id,
            to_sortable_ts(occurred_at_raw),
            to_sortable_ts(recorded_at_raw),
            dispute_id,
        ),
    )

    check_stage_fault("FAIL_MID_DISPUTE")

    if verdict in ("MERCHANT_PENALTY", "SPLIT_LIABILITY") and penalty_q > ZERO:
        merchant_id = disp["merchant_id"]
        agent_id = ""
        country = None
        if disp["order_id"]:
            o_row = conn.execute(
                "SELECT store_id, merchant_id_at_occurrence, agent_id_at_occurrence, country FROM orders WHERE order_id = ?",
                (disp["order_id"],),
            ).fetchone()
            if o_row:
                country = o_row["country"]
                assumed = get_assumed_transfer_for_store(conn, o_row["store_id"], at=occurred_at_raw)
                if assumed:
                    merchant_id = assumed["new_merchant_id"]
                    agent_id = assumed["new_agent_id"]
                else:
                    merchant_id = o_row["merchant_id_at_occurrence"]
                    agent_id = o_row["agent_id_at_occurrence"]
        if not agent_id:
            snap = get_org_snapshot(conn)
            m_node = snap.get(merchant_id)
            agent_id = (m_node.get("parent_id") if m_node else None) or "HQ"
            if m_node and not country:
                country = m_node.get("country")

        if verdict == "MERCHANT_PENALTY":
            m_pen = penalty_q
            a_pen = ZERO
        else:
            m_pen = quantize_amount(penalty_q * m_ratio, decimals)
            a_pen = penalty_q - m_pen

        record_ledger_entry(
            conn,
            entry_id=f"LE_DISP_{dispute_id}",
            order_id=disp["order_id"] or f"DISP_{dispute_id}",
            entry_type="DISPUTE_PENALTY",
            period=extract_period(occurred_at_raw),
            currency=currency,
            decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=-m_pen,
            platform_delta=penalty_q,
            agent_delta=-a_pen,
            rider_delta=ZERO,
            tax_delta=ZERO,
            customer_cash_delta=ZERO,
            occurred_at_raw=occurred_at_raw,
            recorded_at_raw=recorded_at_raw,
            explanation=f"Dispute resolution penalty ({verdict})",
            is_released_direct=1,
            country=country,
        )

    return {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "RESOLVED",
        "verdict": verdict,
    }


def get_dispute(
    conn: sqlite3.Connection,
    actor_id: str,
    dispute_id: str,
    as_of: str | None = None,
) -> dict:
    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if not disp:
        raise NotFoundError(f"Dispute not found: {dispute_id}")
    as_of_ts = to_sortable_ts(as_of) if as_of else None
    if as_of_ts and disp["recorded_at"] > as_of_ts:
        raise NotFoundError(f"Dispute not known as of {as_of}")

    assert_can_access_entity(conn, actor_id, disp["merchant_id"], as_of=as_of)

    decimals = get_currency_decimals(conn, disp["currency"])
    is_resolved = disp["status"] == "RESOLVED" and (
        as_of_ts is None or (disp["resolved_recorded_at"] and disp["resolved_recorded_at"] <= as_of_ts)
    )
    return {
        "ok": True,
        "dispute_id": disp["dispute_id"],
        "order_id": disp["order_id"],
        "merchant_id": disp["merchant_id"],
        "currency": disp["currency"],
        "status": "RESOLVED" if is_resolved else "OPEN",
        "verdict": disp["verdict"] if is_resolved else None,
        "frozen_amount": fmt_amount(ZERO, decimals) if is_resolved else disp["freeze_amount"],
        "penalty_total": disp["penalty_total"] if is_resolved else fmt_amount(ZERO, decimals),
    }


def charge_value_added(conn: sqlite3.Connection, payload: dict) -> dict:
    charge_id = str(payload.get("charge_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    service_type = str(payload.get("service_type") or "").strip()
    amount_ex_tax = to_decimal(payload.get("amount_ex_tax"), "amount_ex_tax")
    tax_rate = to_optional_decimal(payload.get("tax_rate"), "tax_rate", ZERO)
    occurred_at_raw = str(payload.get("occurred_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or occurred_at_raw).strip()

    if not charge_id or not merchant_id or not country or not currency or not occurred_at_raw:
        raise ValidationError("Missing required value-added charge fields")
    if amount_ex_tax <= ZERO or tax_rate < ZERO:
        raise ValidationError("Invalid amount_ex_tax or tax_rate")

    existing = conn.execute(
        "SELECT charge_id, total_charged, debt_incurred FROM value_added_charges WHERE charge_id = ?",
        (charge_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "charge_id": existing["charge_id"],
            "total_charged": existing["total_charged"],
            "debt_incurred": existing["debt_incurred"],
        }

    decimals = get_currency_decimals(conn, currency)
    ex_tax_q = quantize_amount(amount_ex_tax, decimals)
    tax_q = quantize_amount(ex_tax_q * tax_rate, decimals)
    total_q = ex_tax_q + tax_q

    bal_before = compute_entity_balance_raw(conn, merchant_id, currency)
    debt_before = bal_before["debt_balance"]

    snap = get_org_snapshot(conn)
    m_node = snap.get(merchant_id)
    agent_id = (m_node.get("parent_id") if m_node else None) or "HQ"

    record_ledger_entry(
        conn,
        entry_id=f"LE_VAS_{charge_id}",
        order_id=f"VAS_{charge_id}",
        entry_type="VALUE_ADDED_FEE",
        period=extract_period(occurred_at_raw),
        currency=currency,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=None,
        merchant_delta=-total_q,
        platform_delta=ex_tax_q,
        agent_delta=ZERO,
        rider_delta=ZERO,
        tax_delta=tax_q,
        customer_cash_delta=ZERO,
        occurred_at_raw=occurred_at_raw,
        recorded_at_raw=recorded_at_raw,
        explanation=f"Value-added service charge ({service_type})",
        is_released_direct=1,
        vas_ex_tax=ex_tax_q,
        vas_tax=tax_q,
        country=country,
    )

    bal_after = compute_entity_balance_raw(conn, merchant_id, currency)
    debt_incurred = max(ZERO, bal_after["debt_balance"] - debt_before)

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
            service_type,
            fmt_amount(ex_tax_q, decimals),
            str(tax_rate),
            fmt_amount(tax_q, decimals),
            fmt_amount(total_q, decimals),
            fmt_amount(debt_incurred, decimals),
            to_sortable_ts(occurred_at_raw),
            to_sortable_ts(recorded_at_raw),
        ),
    )

    return {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt_amount(total_q, decimals),
        "debt_incurred": fmt_amount(debt_incurred, decimals),
    }


def clawback_debt(conn: sqlite3.Connection, payload: dict) -> dict:
    clawback_id = str(payload.get("clawback_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    recorded_at_raw = str(payload.get("recorded_at") or "").strip()

    if not clawback_id or not merchant_id or not currency or not recorded_at_raw:
        raise ValidationError("Missing required debt clawback fields")

    existing = conn.execute(
        "SELECT clawback_id, merchant_id, recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?",
        (clawback_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "clawback_id": existing["clawback_id"],
            "merchant_id": existing["merchant_id"],
            "recovered_amount": existing["recovered_amount"],
            "remaining_debt": existing["remaining_debt"],
        }

    decimals = get_currency_decimals(conn, currency)
    rec_ts = to_sortable_ts(recorded_at_raw)

    bal_before = compute_entity_balance_raw(conn, merchant_id, currency)
    debt_before = bal_before["debt_balance"]

    # 将该商家名下已满担保期（release_eligible_at <= recorded_at）的待结算订单提前结转以冲抵欠款
    eligible_orders = conn.execute(
        """
        SELECT order_id FROM orders
        WHERE COALESCE(settlement_merchant_id, merchant_id_at_occurrence) = ?
          AND settlement_currency = ?
          AND funds_stage = 'PENDING'
          AND release_eligible_at IS NOT NULL AND release_eligible_at <= ?
        ORDER BY order_id ASC
        """,
        (merchant_id, currency, rec_ts),
    ).fetchall()

    for r in eligible_orders:
        conn.execute(
            """
            UPDATE orders
            SET funds_stage = 'RELEASED', released_at = ?, released_recorded_at = ?
            WHERE order_id = ?
            """,
            (rec_ts, rec_ts, r["order_id"]),
        )

    bal_after = compute_entity_balance_raw(conn, merchant_id, currency)
    debt_after = bal_after["debt_balance"]
    recovered = max(ZERO, debt_before - debt_after)

    conn.execute(
        """
        INSERT INTO debt_clawbacks (
            clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            clawback_id,
            merchant_id,
            currency,
            fmt_amount(recovered, decimals),
            fmt_amount(debt_after, decimals),
            rec_ts,
        ),
    )

    return {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_amount(recovered, decimals),
        "remaining_debt": fmt_amount(debt_after, decimals),
    }
