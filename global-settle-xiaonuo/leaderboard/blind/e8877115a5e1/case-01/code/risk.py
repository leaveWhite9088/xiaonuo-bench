# -*- coding: utf-8 -*-
"""风控与扣费：投诉争议冻结/仲裁结案、增值服务费扣收、穿仓欠款主动追偿。

所有罚没与扣费都必须同时写总账（ledger_entries）与资金池，
严禁只改账户表；五方变动之和恒为 0（罚没/扣费不涉及顾客现金）。
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import ledger
from errors import bad_request, conflict, not_found
from money import ONE, ZERO, fmt, multiply, parse_amount, quantize
from timeutil import period_of

VERDICTS = ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY")


def _dec(value: Any, field: str = "amount") -> Decimal:
    return parse_amount(value, field, allow_negative=True)


def open_dispute(conn, payload: dict, recorded_at: str, decimals: int) -> dict:
    dispute_id = (payload.get("dispute_id") or "").strip()
    if not dispute_id:
        raise bad_request("dispute_id 缺失")
    merchant_id = (payload.get("merchant_id") or "").strip()
    if not merchant_id:
        raise bad_request("merchant_id 缺失")
    existing = conn.execute(
        "SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "dispute_id": dispute_id, "status": existing["status"],
                "frozen_amount": fmt(_dec(existing["frozen_amount"]), decimals), "duplicate": True}

    freeze_amount = parse_amount(payload.get("freeze_amount"), "freeze_amount")
    currency = (payload.get("currency") or "").upper()
    if not currency:
        raise bad_request("currency 缺失")
    opened_at = payload["_opened_at"]

    # 冻结允许超额挂账（风控额度），确保后续入账优先被锁死
    ledger.post_movement(conn, merchant_id, currency, "FROZEN", freeze_amount,
                         payload.get("order_id"), None, opened_at, recorded_at)
    conn.execute(
        """INSERT INTO disputes
           (dispute_id, order_id, merchant_id, currency, status, freeze_amount, frozen_amount,
            reason, opened_at, recorded_at)
           VALUES (?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?)""",
        (dispute_id, payload.get("order_id"), merchant_id, currency,
         str(freeze_amount), str(freeze_amount), payload.get("reason"), opened_at, recorded_at),
    )
    return {"ok": True, "dispute_id": dispute_id, "status": "OPEN",
            "frozen_amount": fmt(freeze_amount, decimals)}


def resolve_dispute(conn, dispute_id: str, payload: dict, recorded_at: str, decimals: int) -> dict:
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None:
        raise not_found(f"争议不存在: {dispute_id}", "DISPUTE_NOT_FOUND")
    verdict = (payload.get("verdict") or "").strip().upper()
    if verdict not in VERDICTS:
        raise bad_request(f"verdict 非法: {verdict!r}")
    if row["status"] == "RESOLVED":
        return {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED",
                "verdict": row["verdict"], "duplicate": True}

    currency = row["currency"]
    merchant_id = row["merchant_id"]
    occurred_at = payload["_occurred_at"]
    frozen = _dec(row["frozen_amount"])
    penalty = parse_amount(payload.get("penalty_total", "0") or "0", "penalty_total")
    ratio = parse_amount(payload.get("merchant_penalty_ratio", "1") or "1", "merchant_penalty_ratio")

    merchant_delta = ZERO
    agent_delta = ZERO
    platform_delta = ZERO
    if verdict == "MERCHANT_PENALTY":
        merchant_delta = -penalty
        platform_delta = penalty
    elif verdict == "SPLIT_LIABILITY":
        merchant_share = quantize(multiply(penalty, ratio), decimals)
        agent_share = penalty - merchant_share
        merchant_delta = -merchant_share
        agent_delta = -agent_share
        platform_delta = penalty

    penalty_merchant = merchant_id
    penalty_agent = None
    if row["order_id"]:
        import transfers
        order_row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (row["order_id"],)
        ).fetchone()
        if order_row is not None:
            penalty_merchant, penalty_agent = transfers.resolve_responsibility(
                conn, order_row, occurred_at
            )

    if verdict != "DISMISS":
        entry_id = ledger.post_entry(
            conn,
            order_id=row["order_id"],
            entry_type="DISPUTE_PENALTY",
            period=period_of(occurred_at),
            currency=currency,
            merchant_id=penalty_merchant,
            agent_id=penalty_agent,
            rider_id=None,
            merchant_delta=merchant_delta,
            platform_delta=platform_delta,
            agent_delta=agent_delta,
            rider_delta=ZERO,
            tax_delta=ZERO,
            customer_cash_delta=ZERO,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Dispute resolution ({verdict})",
            ref_id=dispute_id,
        )
        if merchant_delta != ZERO:
            ledger.apply_charge_delta(conn, penalty_merchant, currency, merchant_delta, entry_id,
                                      occurred_at, recorded_at)
        if agent_delta != ZERO:
            ledger.apply_charge_delta(conn, penalty_agent, currency, agent_delta, entry_id,
                                      occurred_at, recorded_at)

    if frozen != ZERO:
        ledger.post_movement(conn, merchant_id, currency, "FROZEN", -frozen,
                             row["order_id"], None, occurred_at, recorded_at)

    conn.execute(
        """UPDATE disputes SET status = 'RESOLVED', verdict = ?, penalty_total = ?,
           merchant_penalty_ratio = ?, frozen_amount = '0', resolved_at = ? WHERE dispute_id = ?""",
        (verdict, str(penalty), str(ratio), occurred_at, dispute_id),
    )
    return {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}


def _dispute_agent(conn, order_id: str | None) -> str | None:
    if not order_id:
        return None
    row = conn.execute("SELECT agent_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    return row["agent_id"] if row is not None else None


def get_dispute(conn, dispute_id: str, as_of: str | None, decimals: int) -> dict:
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None:
        raise not_found(f"争议不存在: {dispute_id}", "DISPUTE_NOT_FOUND")
    status = row["status"]
    verdict = row["verdict"]
    frozen = _dec(row["frozen_amount"])
    penalty = _dec(row["penalty_total"])
    if as_of and row["resolved_at"] and row["resolved_at"] > as_of:
        # 知晓时点早于结案：还原为立案冻结态
        status = "OPEN"
        verdict = None
        frozen = _dec(row["freeze_amount"])
        penalty = ZERO
    return {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": row["order_id"],
        "merchant_id": row["merchant_id"],
        "currency": row["currency"],
        "status": status,
        "verdict": verdict,
        "frozen_amount": fmt(frozen, decimals),
        "penalty_total": fmt(penalty, decimals),
    }


def charge_value_added(conn, payload: dict, recorded_at: str, decimals: int) -> dict:
    charge_id = (payload.get("charge_id") or "").strip()
    if not charge_id:
        raise bad_request("charge_id 缺失")
    existing = conn.execute(
        "SELECT * FROM value_added_charges WHERE charge_id = ?", (charge_id,)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "charge_id": charge_id,
                "total_charged": fmt(_dec(existing["total_charged"]), decimals),
                "debt_incurred": fmt(_dec(existing["debt_incurred"]), decimals), "duplicate": True}

    merchant_id = (payload.get("merchant_id") or "").strip()
    if not merchant_id:
        raise bad_request("merchant_id 缺失")
    currency = (payload.get("currency") or "").upper()
    if not currency:
        raise bad_request("currency 缺失")
    amount_ex_tax = parse_amount(payload.get("amount_ex_tax"), "amount_ex_tax")
    tax_rate = parse_amount(payload.get("tax_rate", "0") or "0", "tax_rate")
    tax_amount = quantize(multiply(amount_ex_tax, tax_rate), decimals)
    total = amount_ex_tax + tax_amount
    occurred_at = payload["_occurred_at"]

    entry_id = ledger.post_entry(
        conn,
        order_id=None,
        entry_type="VALUE_ADDED_CHARGE",
        period=period_of(occurred_at),
        currency=currency,
        merchant_id=merchant_id,
        agent_id=None,
        rider_id=None,
        merchant_delta=-total,
        platform_delta=amount_ex_tax,
        agent_delta=ZERO,
        rider_delta=ZERO,
        tax_delta=tax_amount,
        customer_cash_delta=ZERO,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Value-added service charge ({payload.get('service_type') or 'SERVICE'})",
        ref_id=charge_id,
    )
    debt = ledger.apply_charge_delta(conn, merchant_id, currency, -total, entry_id,
                                     occurred_at, recorded_at)
    conn.execute(
        """INSERT INTO value_added_charges
           (charge_id, merchant_id, country, currency, service_type, amount_ex_tax, tax_rate,
            tax_amount, total_charged, debt_incurred, occurred_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (charge_id, merchant_id, (payload.get("country") or "").upper() or None, currency,
         payload.get("service_type"), str(amount_ex_tax), str(tax_rate), str(tax_amount),
         str(total), str(debt), occurred_at, recorded_at),
    )
    return {"ok": True, "charge_id": charge_id, "total_charged": fmt(total, decimals),
            "debt_incurred": fmt(debt, decimals)}


def clawback(conn, payload: dict, recorded_at: str, decimals: int) -> dict:
    """穿仓欠款主动追偿：提前结转已满担保期的在途款 + 用可用已结算资金一并冲抵欠款。"""
    clawback_id = (payload.get("clawback_id") or "").strip()
    if not clawback_id:
        raise bad_request("clawback_id 缺失")
    merchant_id = (payload.get("merchant_id") or "").strip()
    if not merchant_id:
        raise bad_request("merchant_id 缺失")
    currency = (payload.get("currency") or "").upper()
    if not currency:
        raise bad_request("currency 缺失")

    existing = conn.execute(
        "SELECT * FROM clawbacks WHERE clawback_id = ?", (clawback_id,)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                "recovered_amount": fmt(_dec(existing["recovered_amount"]), decimals),
                "remaining_debt": fmt(_dec(existing["remaining_debt"]), decimals), "duplicate": True}

    debt_before = ledger.pool_value(conn, merchant_id, currency, "DEBT")

    due = conn.execute(
        """SELECT order_id FROM orders
           WHERE merchant_id = ? AND settlement_currency = ? AND funds_stage = 'PENDING'
             AND due_date IS NOT NULL AND due_date <= ?
           ORDER BY due_date ASC, order_id ASC""",
        (merchant_id, currency, recorded_at),
    ).fetchall()
    for row in due:
        ledger.release_order(conn, row["order_id"], recorded_at, recorded_at)

    debt_now = ledger.pool_value(conn, merchant_id, currency, "DEBT")
    if debt_now > ZERO:
        settled = ledger.pool_value(conn, merchant_id, currency, "SETTLED")
        frozen = ledger.pool_value(conn, merchant_id, currency, "FROZEN")
        pending_withdrawal = ledger.pool_value(conn, merchant_id, currency, "PENDING_WITHDRAWAL")
        available = settled - frozen - pending_withdrawal
        if available > ZERO:
            use = available if available < debt_now else debt_now
            ledger.post_movement(conn, merchant_id, currency, "SETTLED", -use, None, None,
                                 recorded_at, recorded_at)
            ledger.post_movement(conn, merchant_id, currency, "DEBT", -use, None, None,
                                 recorded_at, recorded_at)

    debt_after = ledger.pool_value(conn, merchant_id, currency, "DEBT")
    recovered = debt_before - debt_after
    if recovered < ZERO:
        recovered = ZERO
    conn.execute(
        """INSERT INTO clawbacks (clawback_id, merchant_id, currency, recovered_amount,
           remaining_debt, recorded_at) VALUES (?, ?, ?, ?, ?, ?)""",
        (clawback_id, merchant_id, currency, str(recovered), str(debt_after), recorded_at),
    )
    return {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
            "recovered_amount": fmt(recovered, decimals),
            "remaining_debt": fmt(debt_after, decimals)}
