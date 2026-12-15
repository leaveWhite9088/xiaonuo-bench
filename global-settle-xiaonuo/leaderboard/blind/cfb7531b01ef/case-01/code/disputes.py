# -*- coding: utf-8 -*-
"""投诉争议冻结与总账仲裁闭环、商家增值服务扣费与穿仓欠款主动追偿模块。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any

from db import check_stage_fault
from ledger import (
    ensure_balance_row,
    offset_settled_against_debt,
    post_frozen_delta,
    post_settled_delta,
    record_ledger_entry,
    release_order_pending,
)
from money import ONE, ZERO, fmt_money, month_period, norm_ts, quantize, to_decimal
from orgs import is_actor_allowed_for_entity, load_org_snapshot, resolve_liability_owner
from rules import get_currency_decimals

VALID_VERDICTS = frozenset({"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"})


def _resolve_merchant_agent(conn: sqlite3.Connection, merchant_id: str, order_id: str | None = None) -> str | None:
    if order_id:
        row = conn.execute("SELECT agent_id_at_occurrence FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is not None and row["agent_id_at_occurrence"]:
            return row["agent_id_at_occurrence"]
    snap = load_org_snapshot(conn)
    visited: set[str] = set()
    cur: str | None = merchant_id
    while cur and cur not in visited:
        visited.add(cur)
        node = snap.get(cur)
        if node is None:
            break
        if node["node_type"] == "AGENT":
            return cur
        cur = node["parent_id"]
    return None


def open_dispute(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    dispute_id = (payload.get("dispute_id") or "").strip()
    order_id = (payload.get("order_id") or "").strip()
    merchant_id = (payload.get("merchant_id") or "").strip()
    currency = (payload.get("currency") or "").strip().upper()
    if not dispute_id or not order_id or not merchant_id or not currency:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_PAYLOAD"}

    existing = conn.execute(
        "SELECT dispute_id, status, current_frozen, currency_decimals FROM disputes WHERE dispute_id = ?",
        (dispute_id,),
    ).fetchone()
    if existing is not None:
        dec = int(existing["currency_decimals"])
        return 200, {
            "ok": True,
            "dispute_id": existing["dispute_id"],
            "status": existing["status"],
            "frozen_amount": fmt_money(existing["current_frozen"], dec),
        }

    decimals = get_currency_decimals(conn, currency)
    try:
        freeze_amt = to_decimal(payload.get("freeze_amount"), field_name="freeze_amount")
        assert freeze_amt is not None and freeze_amt > ZERO
        freeze_amt = quantize(freeze_amt, decimals)
        opened_at = norm_ts(payload.get("opened_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("opened_at"))
        assert opened_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_VALUES", "detail": str(exc)}

    agent_id = _resolve_merchant_agent(conn, merchant_id, order_id)
    post_frozen_delta(
        conn, merchant_id, currency, freeze_amt, decimals,
        order_id=order_id, ref_id=dispute_id, recorded_at=recorded_at,
    )
    conn.execute(
        """
        INSERT INTO disputes(
            dispute_id, order_id, merchant_id, agent_id, currency, currency_decimals,
            status, verdict, freeze_amount, current_frozen, penalty_total,
            reason, opened_at, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'OPEN', NULL, ?, ?, ?, ?, ?, ?)
        """,
        (
            dispute_id,
            order_id,
            merchant_id,
            agent_id,
            currency,
            decimals,
            fmt_money(freeze_amt, decimals),
            fmt_money(freeze_amt, decimals),
            fmt_money(ZERO, decimals),
            str(payload.get("reason") or ""),
            opened_at,
            recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fmt_money(freeze_amt, decimals),
    }


def resolve_dispute(
    conn: sqlite3.Connection,
    dispute_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = (payload.get("event_id") or "").strip()
    verdict = (payload.get("verdict") or "").strip().upper()
    if not event_id or verdict not in VALID_VERDICTS:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_RESOLVE_PAYLOAD"}

    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

    if row["status"] == "RESOLVED":
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": row["verdict"],
        }

    decimals = int(row["currency_decimals"])
    ccy = row["currency"]
    z = quantize(ZERO, decimals)
    try:
        penalty_total = quantize(
            to_decimal(payload.get("penalty_total", "0"), field_name="penalty_total") or ZERO,
            decimals,
        )
        m_ratio = to_decimal(payload.get("merchant_penalty_ratio", "1"), field_name="merchant_penalty_ratio")
        assert m_ratio is not None
        if penalty_total < ZERO or m_ratio < ZERO or m_ratio > ONE:
            raise ValueError("invalid penalty_total or merchant_penalty_ratio")
        occurred_at = norm_ts(payload.get("occurred_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("occurred_at"))
        assert occurred_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_RESOLVE_VALUES", "detail": str(exc)}

    merchant_id = row["merchant_id"]
    agent_id = row["agent_id"] or _resolve_merchant_agent(conn, merchant_id, row["order_id"])
    cur_frozen = Decimal(row["current_frozen"])

    if verdict == "DISMISS":
        m_delta = z
        a_delta = z
        p_delta = z
        eff_penalty = z
        entry_type = "DISPUTE_DISMISS"
    elif verdict == "MERCHANT_PENALTY":
        eff_penalty = penalty_total
        m_delta = -eff_penalty
        a_delta = z
        p_delta = eff_penalty
        entry_type = "DISPUTE_PENALTY"
    else:  # SPLIT_LIABILITY
        eff_penalty = penalty_total
        m_pen = quantize(eff_penalty * m_ratio, decimals)
        a_pen = eff_penalty - m_pen
        m_delta = -m_pen
        a_delta = -a_pen
        p_delta = eff_penalty
        entry_type = "DISPUTE_PENALTY"

    # 仲裁结案一律写入总账，按门店过户模式（ASSUME_LIABILITIES）动态裁定罚没承担主体
    ord_row = conn.execute(
        "SELECT store_id, country, ordered_at, merchant_id_at_occurrence, agent_id_at_occurrence FROM orders WHERE order_id = ?",
        (row["order_id"],),
    ).fetchone()
    if ord_row is not None:
        liab_merchant, liab_agent = resolve_liability_owner(
            conn,
            store_id=ord_row["store_id"],
            order_occurred_at=ord_row["ordered_at"],
            merchant_at_occurrence=ord_row["merchant_id_at_occurrence"] or merchant_id,
            agent_at_occurrence=ord_row["agent_id_at_occurrence"] or agent_id,
            event_at=occurred_at,
        )
        liab_merchant = liab_merchant or merchant_id
        liab_agent = liab_agent or agent_id
        order_country = ord_row["country"]
        order_store_id = ord_row["store_id"]
    else:
        liab_merchant = merchant_id
        liab_agent = agent_id
        order_country = None
        order_store_id = None

    entry_id = record_ledger_entry(
        conn,
        order_id=row["order_id"],
        entry_type=entry_type,
        period=month_period(occurred_at),
        currency=ccy,
        decimals=decimals,
        merchant_id=liab_merchant,
        agent_id=liab_agent,
        rider_id=None,
        store_id=order_store_id,
        country=order_country,
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=z,
        tax_delta=z,
        customer_cash_delta=z,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Dispute {dispute_id} resolved ({verdict})",
    )

    check_stage_fault("FAIL_MID_DISPUTE")

    # 解除立案时的冻结（向原冻结主体解冻）
    if cur_frozen > ZERO:
        post_frozen_delta(
            conn, merchant_id, ccy, -cur_frozen, decimals,
            order_id=row["order_id"], ref_id=dispute_id, recorded_at=recorded_at,
        )

    # 扣罚入账（向实际责任主体扣款，余额不足自动转 debt_balance）
    if m_delta != ZERO:
        post_settled_delta(
            conn, liab_merchant, ccy, m_delta, decimals,
            order_id=row["order_id"], ref_id=entry_id, recorded_at=recorded_at,
        )
    if a_delta != ZERO:
        post_settled_delta(
            conn, liab_agent, ccy, a_delta, decimals,
            order_id=row["order_id"], ref_id=entry_id, recorded_at=recorded_at,
        )
    if p_delta != ZERO:
        post_settled_delta(
            conn, "PLATFORM", ccy, p_delta, decimals,
            order_id=row["order_id"], ref_id=entry_id, recorded_at=recorded_at,
        )

    conn.execute(
        """
        UPDATE disputes
        SET status = 'RESOLVED',
            verdict = ?,
            current_frozen = ?,
            penalty_total = ?,
            resolved_at = ?,
            resolved_recorded_at = ?
        WHERE dispute_id = ?
        """,
        (verdict, fmt_money(z, decimals), fmt_money(eff_penalty, decimals), occurred_at, recorded_at, dispute_id),
    )
    conn.execute(
        "INSERT OR IGNORE INTO processed_events(event_id, event_type, ref_id, recorded_at) VALUES (?, 'DISPUTE_RESOLVE', ?, ?)",
        (event_id, dispute_id, recorded_at),
    )
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "RESOLVED",
        "verdict": verdict,
    }


def get_dispute(
    conn: sqlite3.Connection,
    dispute_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None or (as_of is not None and row["recorded_at"] > as_of):
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

    if not is_actor_allowed_for_entity(conn, actor_id, row["merchant_id"], as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(row["currency_decimals"])
    if as_of is not None and (not row["resolved_recorded_at"] or row["resolved_recorded_at"] > as_of):
        status = "OPEN"
        verdict = None
        frozen = fmt_money(row["freeze_amount"], decimals)
        penalty = fmt_money(ZERO, decimals)
    else:
        status = row["status"]
        verdict = row["verdict"]
        frozen = fmt_money(row["current_frozen"], decimals)
        penalty = fmt_money(row["penalty_total"], decimals)

    return 200, {
        "ok": True,
        "dispute_id": row["dispute_id"],
        "order_id": row["order_id"],
        "merchant_id": row["merchant_id"],
        "currency": row["currency"],
        "status": status,
        "verdict": verdict,
        "frozen_amount": frozen,
        "penalty_total": penalty,
    }


def charge_value_added(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    charge_id = (payload.get("charge_id") or "").strip()
    merchant_id = (payload.get("merchant_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    currency = (payload.get("currency") or "").strip().upper()
    service_type = (payload.get("service_type") or "").strip().upper()
    if not charge_id or not merchant_id or not country or not currency or not service_type:
        return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}

    existing = conn.execute(
        "SELECT charge_id, total_charged, debt_incurred, currency_decimals FROM value_added_charges WHERE charge_id = ?",
        (charge_id,),
    ).fetchone()
    if existing is not None:
        dec = int(existing["currency_decimals"])
        return 200, {
            "ok": True,
            "charge_id": existing["charge_id"],
            "total_charged": fmt_money(existing["total_charged"], dec),
            "debt_incurred": fmt_money(existing["debt_incurred"], dec),
        }

    decimals = get_currency_decimals(conn, currency)
    z = quantize(ZERO, decimals)
    try:
        ex_tax = quantize(to_decimal(payload.get("amount_ex_tax"), field_name="amount_ex_tax") or ZERO, decimals)
        tax_rate = to_decimal(payload.get("tax_rate", "0"), field_name="tax_rate")
        assert tax_rate is not None
        if ex_tax <= ZERO or tax_rate < ZERO:
            raise ValueError("invalid amount_ex_tax or tax_rate")
        occurred_at = norm_ts(payload.get("occurred_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("occurred_at"))
        assert occurred_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_VAS_VALUES", "detail": str(exc)}

    tax_amt = quantize(ex_tax * tax_rate, decimals)
    total = ex_tax + tax_amt
    period = month_period(occurred_at)
    agent_id = _resolve_merchant_agent(conn, merchant_id)

    entry_id = record_ledger_entry(
        conn,
        order_id=None,
        entry_type="VALUE_ADDED_CHARGE",
        period=period,
        currency=currency,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=None,
        country=country,
        merchant_delta=-total,
        platform_delta=ex_tax,
        agent_delta=z,
        rider_delta=z,
        tax_delta=tax_amt,
        customer_cash_delta=z,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Value-added service {service_type} ({charge_id})",
    )

    debt_incurred = post_settled_delta(
        conn, merchant_id, currency, -total, decimals,
        order_id=None, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_settled_delta(
        conn, "PLATFORM", currency, ex_tax, decimals,
        order_id=None, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_settled_delta(
        conn, "TAX", currency, tax_amt, decimals,
        order_id=None, ref_id=entry_id, recorded_at=recorded_at,
    )

    conn.execute(
        """
        INSERT INTO value_added_charges(
            charge_id, merchant_id, country, currency, currency_decimals,
            service_type, amount_ex_tax, tax_rate, tax_amount, total_charged,
            debt_incurred, period, occurred_at, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            charge_id,
            merchant_id,
            country,
            currency,
            decimals,
            service_type,
            fmt_money(ex_tax, decimals),
            str(tax_rate),
            fmt_money(tax_amt, decimals),
            fmt_money(total, decimals),
            fmt_money(debt_incurred, decimals),
            period,
            occurred_at,
            recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt_money(total, decimals),
        "debt_incurred": fmt_money(debt_incurred, decimals),
    }


def clawback_debt(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    clawback_id = (payload.get("clawback_id") or "").strip()
    merchant_id = (payload.get("merchant_id") or "").strip()
    currency = (payload.get("currency") or "").strip().upper()
    if not clawback_id or not merchant_id or not currency:
        return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}

    decimals = get_currency_decimals(conn, currency)
    existing = conn.execute(
        "SELECT clawback_id, merchant_id, recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?",
        (clawback_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "clawback_id": existing["clawback_id"],
            "merchant_id": existing["merchant_id"],
            "recovered_amount": fmt_money(existing["recovered_amount"], decimals),
            "remaining_debt": fmt_money(existing["remaining_debt"], decimals),
        }

    try:
        recorded_at = norm_ts(payload.get("recorded_at"))
        assert recorded_at is not None
    except (ValueError, AssertionError) as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    bals_before = ensure_balance_row(conn, merchant_id, currency)
    debt_before = bals_before["DEBT"]

    # 1. 先用账上可用已结算资金冲抵欠款
    if debt_before > ZERO:
        offset_settled_against_debt(
            conn, merchant_id, currency, decimals, ref_id=clawback_id, recorded_at=recorded_at
        )

    # 2. 将该商家名下已满担保期（release_due_at <= recorded_at）的在途订单提前结转并自动优先填平欠款
    rows = conn.execute(
        """
        SELECT order_id, settlement_currency, currency_decimals,
               COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) AS eff_merchant_id,
               COALESCE(pending_owner_agent_id, agent_id_at_occurrence) AS eff_agent_id,
               rider_id,
               pending_merchant, pending_agent, pending_rider
        FROM orders
        WHERE COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) = ?
          AND settlement_currency = ?
          AND funds_stage = 'PENDING'
          AND release_due_at IS NOT NULL
          AND release_due_at <= ?
        ORDER BY release_due_at ASC, order_id ASC
        """,
        (merchant_id, currency, recorded_at),
    ).fetchall()

    for r in rows:
        release_order_pending(
            conn,
            order_id=r["order_id"],
            release_id=clawback_id,
            currency=r["settlement_currency"],
            decimals=int(r["currency_decimals"]),
            merchant_id=r["eff_merchant_id"],
            agent_id=r["eff_agent_id"],
            rider_id=r["rider_id"],
            pending_merchant=Decimal(r["pending_merchant"]),
            pending_agent=Decimal(r["pending_agent"]),
            pending_rider=Decimal(r["pending_rider"]),
            recorded_at=recorded_at,
        )
        conn.execute(
            "UPDATE orders SET funds_stage = 'RELEASED', release_id = ?, released_at = ? WHERE order_id = ?",
            (clawback_id, recorded_at, r["order_id"]),
        )

    bals_after = ensure_balance_row(conn, merchant_id, currency)
    debt_after = bals_after["DEBT"]
    recovered = max(ZERO, debt_before - debt_after)

    conn.execute(
        """
        INSERT INTO debt_clawbacks(clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            clawback_id,
            merchant_id,
            currency,
            fmt_money(recovered, decimals),
            fmt_money(debt_after, decimals),
            recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_money(recovered, decimals),
        "remaining_debt": fmt_money(debt_after, decimals),
    }
