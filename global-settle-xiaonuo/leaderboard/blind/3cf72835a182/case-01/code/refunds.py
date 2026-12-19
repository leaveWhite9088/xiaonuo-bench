# -*- coding: utf-8 -*-
"""Post-completion partial/full refunds, out-of-order refund staging, and delivery adjustments."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from ledger import add_ledger_entry
from money import D, fmt_amount, parse_iso, period_of, q_amount
from orgs import can_access_entity


def _apply_refund_to_completed_order(
    conn: sqlite3.Connection,
    order: sqlite3.Row,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    order_id = order["order_id"]
    event_id = payload.get("event_id")
    refund_id = payload.get("refund_id")
    reason = payload.get("reason")
    line_refunds = payload.get("line_refunds") or []
    refund_items_raw = payload.get("refund_items_amount")
    refund_delivery_raw = payload.get("refund_delivery_amount") or "0"
    refund_tax_raw = payload.get("refund_tax_amount")
    total_refund_raw = payload.get("total_refund_to_customer")
    refunded_at = payload.get("refunded_at")
    recorded_at = payload.get("recorded_at") or refunded_at

    decimals = int(order["currency_decimals"] or 2)
    zero = q_amount(Decimal("0"), decimals)
    total_refund = q_amount(D(total_refund_raw), decimals)
    if total_refund <= 0:
        return 400, {"ok": False, "error": "INVALID_REFUND_AMOUNT"}

    orig_splits = json.loads(order["splits_json"] or "{}")
    orig_cust_paid = q_amount(D(orig_splits.get("customer_paid", order["customer_paid"])), decimals)
    already_refunded = q_amount(D(order["refunded_total"] or "0"), decimals)

    if already_refunded + total_refund > orig_cust_paid:
        return 409, {"ok": False, "error": "REFUND_EXCEEDS_ORDER_TOTAL"}

    # Sum remaining net splits on this order from SETTLEMENT & REFUND entries
    rem_rows = conn.execute(
        """
        SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
        FROM ledger_entries
        WHERE order_id = ? AND entry_type IN ('SETTLEMENT', 'REFUND')
        """,
        (order_id,),
    ).fetchall()
    rem_m = sum((D(r["merchant_delta"]) for r in rem_rows), Decimal("0"))
    rem_p = sum((D(r["platform_delta"]) for r in rem_rows), Decimal("0"))
    rem_a = sum((D(r["agent_delta"]) for r in rem_rows), Decimal("0"))
    rem_r = sum((D(r["rider_delta"]) for r in rem_rows), Decimal("0"))
    rem_t = sum((D(r["tax_delta"]) for r in rem_rows), Decimal("0"))

    is_full_refund = (already_refunded + total_refund == orig_cust_paid)
    refund_gmv = zero
    refund_plat_comm = zero
    refund_agent_comm = zero

    if reason == "GOODWILL":
        m_delta = zero
        p_delta = -total_refund
        a_delta = zero
        r_delta = zero
        t_delta = zero
    elif is_full_refund and reason == "ORDER_ABORTED":
        m_delta = -rem_m
        p_delta = -rem_p
        a_delta = -rem_a
        r_delta = -rem_r
        t_delta = -rem_t
        refund_gmv = max(zero, D(order["effective_gmv"] or order["goods_net"]) - D(order["refunded_gmv"] or "0"))
        refund_plat_comm = max(zero, D(order["platform_comm"] or "0") - D(order["refunded_platform_comm"] or "0"))
        refund_agent_comm = max(zero, D(order["agent_comm"] or "0") - D(order["refunded_agent_comm"] or "0"))
    else:
        refund_delivery = q_amount(D(refund_delivery_raw), decimals)
        if line_refunds:
            refund_items_gross = q_amount(sum((D(x.get("refund_amount", "0")) for x in line_refunds), Decimal("0")), decimals)
        elif refund_items_raw is not None:
            refund_items_gross = q_amount(D(refund_items_raw), decimals)
        else:
            refund_items_gross = max(zero, total_refund - refund_delivery)

        orig_tax = q_amount(D(orig_splits.get("tax_amount", "0")), decimals)
        orig_rider = q_amount(D(orig_splits.get("rider_net", "0")), decimals)
        delivery_pricing = json.loads(order["delivery_pricing_json"] or "{}")
        orig_cust_deliv = q_amount(D(delivery_pricing.get("customer_delivery_fee", "0")), decimals)
        orig_goods_gross = max(Decimal("0"), orig_cust_paid - orig_cust_deliv)

        if is_full_refund:
            t_delta = -rem_t
            refund_gmv = max(zero, D(order["effective_gmv"] or order["goods_net"]) - D(order["refunded_gmv"] or "0"))
            refund_plat_comm = max(zero, D(order["platform_comm"] or "0") - D(order["refunded_platform_comm"] or "0"))
            refund_agent_comm = max(zero, D(order["agent_comm"] or "0") - D(order["refunded_agent_comm"] or "0"))
        else:
            if refund_tax_raw is not None:
                t_delta = -q_amount(D(refund_tax_raw), decimals)
            elif orig_goods_gross > 0:
                t_delta = -q_amount(orig_tax * refund_items_gross / orig_goods_gross, decimals)
            else:
                t_delta = zero
            if -t_delta > rem_t:
                t_delta = -rem_t

            orig_gmv = D(order["effective_gmv"] or order["goods_net"] or "0")
            if orig_goods_gross > 0 and orig_gmv > 0:
                ratio = min(Decimal("1"), refund_items_gross / orig_goods_gross)
                refund_gmv = q_amount(orig_gmv * ratio, decimals)
                orig_pc = D(order["platform_comm"] or "0")
                orig_ac = D(order["agent_comm"] or "0")
                refund_plat_comm = q_amount(orig_pc * ratio, decimals)
                refund_agent_comm = q_amount(orig_ac * ratio, decimals)

        if reason == "ORDER_ABORTED" and orig_cust_deliv > 0 and refund_delivery > 0:
            deliv_ratio = min(Decimal("1"), refund_delivery / orig_cust_deliv)
            r_delta = -q_amount(orig_rider * deliv_ratio, decimals)
            if -r_delta > rem_r:
                r_delta = -rem_r
            p_delta = -refund_plat_comm - refund_delivery - r_delta
        else:
            r_delta = zero
            p_delta = -refund_plat_comm

        a_delta = -refund_agent_comm
        m_delta = -total_refund - p_delta - a_delta - r_delta - t_delta

    settlement_ccy = order["settlement_currency"] or order["order_currency"]
    period = period_of(refunded_at)
    funds_stage = order["funds_stage"]

    add_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=settlement_ccy,
        decimals=decimals,
        merchant_id=order["merchant_id"],
        agent_id=order["agent_id"],
        rider_id=order["rider_id"],
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=t_delta,
        customer_cash_delta=-total_refund,
        funds_stage=funds_stage,
        occurred_at=refunded_at,
        recorded_at=recorded_at,
        explanation=f"Order refund {refund_id} ({reason})",
    )

    deltas = {
        "merchant_delta": fmt_amount(m_delta, decimals),
        "platform_delta": fmt_amount(p_delta, decimals),
        "agent_delta": fmt_amount(a_delta, decimals),
        "rider_delta": fmt_amount(r_delta, decimals),
        "tax_delta": fmt_amount(t_delta, decimals),
        "customer_cash_delta": fmt_amount(-total_refund, decimals),
    }

    conn.execute(
        """
        INSERT INTO order_refunds (
            refund_id, event_id, order_id, reason, line_refunds_json,
            refund_items_amount, refund_delivery_amount, refund_tax_amount,
            total_refund_to_customer, fx_rate, status, refunded_at, recorded_at, deltas_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            json.dumps(line_refunds),
            str(refund_items_raw) if refund_items_raw is not None else None,
            str(refund_delivery_raw),
            str(refund_tax_raw) if refund_tax_raw is not None else None,
            fmt_amount(total_refund, decimals),
            str(payload.get("fx_rate")) if payload.get("fx_rate") is not None else None,
            refunded_at,
            recorded_at,
            json.dumps(deltas),
        ),
    )

    new_ref_total = fmt_amount(already_refunded + total_refund, decimals)
    new_ref_gmv = fmt_amount(D(order["refunded_gmv"] or "0") + refund_gmv, decimals)
    new_ref_pc = fmt_amount(D(order["refunded_platform_comm"] or "0") + refund_plat_comm, decimals)
    new_ref_ac = fmt_amount(D(order["refunded_agent_comm"] or "0") + refund_agent_comm, decimals)

    conn.execute(
        """
        UPDATE orders
        SET refunded_total = ?, refunded_gmv = ?, refunded_platform_comm = ?, refunded_agent_comm = ?
        WHERE order_id = ?
        """,
        (new_ref_total, new_ref_gmv, new_ref_pc, new_ref_ac, order_id),
    )

    return 200, {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }


def create_refund(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = payload.get("event_id")
    refund_id = payload.get("refund_id")
    reason = payload.get("reason")
    refunded_at = payload.get("refunded_at")
    recorded_at = payload.get("recorded_at") or refunded_at

    if (
        not event_id
        or not refund_id
        or reason not in ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")
        or not refunded_at
    ):
        return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}

    existing = conn.execute(
        "SELECT refund_id, status FROM order_refunds WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "refund_id": existing["refund_id"],
            "order_id": order_id,
            "duplicate": True,
            "status": existing["status"],
        }

    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None or order["status"] == "CREATED":
        conn.execute(
            """
            INSERT OR IGNORE INTO pending_refunds (refund_id, event_id, order_id, payload_json, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (refund_id, event_id, order_id, json.dumps(payload), recorded_at),
        )
        return 202, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }

    if order["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

    return _apply_refund_to_completed_order(conn, order, payload)


def process_pending_refunds(conn: sqlite3.Connection, order_id: str) -> None:
    pending = conn.execute(
        "SELECT refund_id, payload_json FROM pending_refunds WHERE order_id = ? ORDER BY recorded_at ASC, refund_id ASC",
        (order_id,),
    ).fetchall()
    if not pending:
        return
    conn.execute("DELETE FROM pending_refunds WHERE order_id = ?", (order_id,))
    for p in pending:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if order and order["status"] == "COMPLETED":
            _apply_refund_to_completed_order(conn, order, json.loads(p["payload_json"]))


def get_order_refunds(
    conn: sqlite3.Connection,
    order_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

    allowed = (
        can_access_entity(conn, actor_id, order["store_id"], as_of=as_of)
        or (order["merchant_id"] and can_access_entity(conn, actor_id, order["merchant_id"], as_of=as_of))
        or (order["agent_id"] and can_access_entity(conn, actor_id, order["agent_id"], as_of=as_of))
    )
    if not allowed:
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(order["currency_decimals"] or 2)
    as_of_dt = parse_iso(as_of) if as_of else None
    rows = conn.execute(
        "SELECT * FROM order_refunds WHERE order_id = ? ORDER BY refunded_at ASC, refund_id ASC",
        (order_id,),
    ).fetchall()

    refunds = []
    total = Decimal("0")
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        total += D(r["total_refund_to_customer"])
        refunds.append(
            {
                "refund_id": r["refund_id"],
                "reason": r["reason"],
                "total_refund_to_customer": r["total_refund_to_customer"],
                "status": r["status"],
                "refunded_at": r["refunded_at"],
            }
        )

    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(refunds),
        "refunded_total": fmt_amount(total, decimals),
        "refunds": refunds,
    }


def adjust_delivery(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    adjustment_id = payload.get("adjustment_id")
    extra_raw = payload.get("extra_rider_payout")
    p_ratio = D(payload.get("platform_share_ratio", "1"))
    a_ratio = D(payload.get("agent_share_ratio", "0"))
    reason = payload.get("reason") or ""
    occurred_at = payload.get("occurred_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    if not adjustment_id or extra_raw is None or not occurred_at:
        return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_PAYLOAD"}

    existing = conn.execute(
        "SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id = ?", (adjustment_id,)
    ).fetchone()
    if existing:
        return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}

    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
    if order["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

    decimals = int(order["currency_decimals"] or 2)
    extra = q_amount(D(extra_raw), decimals)
    p_share = q_amount(extra * p_ratio, decimals)
    a_share = extra - p_share

    add_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=period_of(occurred_at),
        currency=order["settlement_currency"] or order["order_currency"],
        decimals=decimals,
        merchant_id=order["merchant_id"],
        agent_id=order["agent_id"],
        rider_id=order["rider_id"],
        merchant_delta=Decimal("0"),
        platform_delta=-p_share,
        agent_delta=-a_share,
        rider_delta=extra,
        tax_delta=Decimal("0"),
        customer_cash_delta=Decimal("0"),
        funds_stage=order["funds_stage"],
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Delivery adjustment {adjustment_id}: {reason}",
    )

    conn.execute(
        """
        INSERT INTO delivery_adjustments (
            adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
            agent_share_ratio, reason, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (adjustment_id, order_id, fmt_amount(extra, decimals), str(p_ratio), str(a_ratio), reason, occurred_at, recorded_at),
    )

    return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
