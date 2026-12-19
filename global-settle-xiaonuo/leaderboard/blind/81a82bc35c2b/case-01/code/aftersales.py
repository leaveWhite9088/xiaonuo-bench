# -*- coding: utf-8 -*-
"""Post-completion partial/full refunds, out-of-order refund staging, and extra rider adjustments."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from ledger import append_ledger_entry
from money import (
    ONE,
    ZERO,
    fmt_money,
    json_dumps,
    json_loads,
    normalize_iso,
    parse_decimal,
    period_of,
    quantize_money,
)
from orgs import is_authorized_for_entity


_VALID_REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")


def _apply_refund_to_order(conn, order_row, payload: dict) -> tuple[int, dict]:
    order_id = order_row["order_id"]
    refund_id = str(payload.get("refund_id") or "").strip()
    event_id = str(payload.get("event_id") or f"EVT_{refund_id}").strip()
    reason = str(payload.get("reason") or "FOOD_QUALITY").strip().upper()
    if reason not in _VALID_REASONS:
        return 400, {"ok": False, "error": "INVALID_REFUND_REASON"}

    decimals = int(order_row["currency_decimals"])
    ccy = order_row["settlement_currency"] or order_row["order_currency"]
    refunded_at = normalize_iso(payload.get("refunded_at")) or order_row["completed_at"] or order_row["ordered_at"]
    recorded_at = normalize_iso(payload.get("recorded_at")) or refunded_at

    # Determine requested item/delivery/total refund amounts
    line_refunds = payload.get("line_refunds") or []
    if line_refunds:
        req_items = sum((parse_decimal(lr.get("refund_amount"), ZERO) or ZERO for lr in line_refunds), ZERO)
    else:
        req_items = parse_decimal(payload.get("refund_items_amount"), ZERO) or ZERO
    req_delivery = parse_decimal(payload.get("refund_delivery_amount"), ZERO) or ZERO
    req_tax_explicit = parse_decimal(payload.get("refund_tax_amount"), None)
    req_total_raw = parse_decimal(payload.get("total_refund_to_customer"), None)
    if req_total_raw is None:
        req_total = quantize_money(req_items + req_delivery + (req_tax_explicit or ZERO), decimals)
    else:
        req_total = quantize_money(req_total_raw, decimals)

    req_items = quantize_money(req_items, decimals)
    req_delivery = quantize_money(req_delivery, decimals)
    if req_total <= ZERO:
        return 400, {"ok": False, "error": "INVALID_REFUND_AMOUNT"}

    orig_cust_paid = parse_decimal(order_row["customer_paid_net"], ZERO) or ZERO
    orig_goods_gross = parse_decimal(order_row["goods_gross"], ZERO) or ZERO
    orig_tax = parse_decimal(order_row["tax_amount"], ZERO) or ZERO
    orig_rider = parse_decimal(order_row["rider_net"], ZERO) or ZERO
    orig_cust_deliv = parse_decimal(order_row["cust_delivery_fee"], ZERO) or ZERO
    orig_plat_net = parse_decimal(order_row["platform_net"], ZERO) or ZERO
    orig_agent_net = parse_decimal(order_row["agent_net"], ZERO) or ZERO
    orig_merch_net = parse_decimal(order_row["merchant_net"], ZERO) or ZERO

    # Fallback for Round 1 orders where extra columns default to 0
    if orig_cust_deliv == ZERO:
        deliv_json = json_loads(order_row["delivery_pricing_json"], {}) or {}
        orig_cust_deliv = quantize_money(parse_decimal(deliv_json.get("customer_delivery_fee"), ZERO) or ZERO, decimals)
    orig_plat_comm = parse_decimal(order_row["platform_comm_booked"], None)
    if orig_plat_comm is None or orig_plat_comm == ZERO:
        # Derive from platform_net - (cust_deliv - rider_net)
        orig_plat_comm = orig_plat_net - (orig_cust_deliv - orig_rider) + (parse_decimal(order_row["coupon_platform_share"], ZERO) or ZERO)
    orig_agent_comm = parse_decimal(order_row["agent_comm_booked"], None)
    if orig_agent_comm is None or orig_agent_comm == ZERO:
        orig_agent_comm = orig_agent_net + (parse_decimal(order_row["coupon_agent_share"], ZERO) or ZERO)

    prev_cust_ref = parse_decimal(order_row["refunded_customer_total"], ZERO) or ZERO
    prev_items_ref = parse_decimal(order_row["refunded_items_total"], ZERO) or ZERO
    prev_deliv_ref = parse_decimal(order_row["refunded_delivery_total"], ZERO) or ZERO
    prev_tax_ref = parse_decimal(order_row["refunded_tax_total"], ZERO) or ZERO

    # Check over-refund (for non-GOODWILL; GOODWILL also shouldn't exceed order paid)
    if prev_cust_ref + req_total > orig_cust_paid:
        return 409, {"ok": False, "error": "REFUND_EXCEEDS_ORDER_TOTAL"}

    # Check prior cumulative ledger sums for this order (for exact zero-residual full refund)
    prior_ledger = conn.execute(
        """
        SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
        FROM ledger_entries
        WHERE order_id = ? AND entry_type IN ('SETTLEMENT', 'CANCEL_SETTLEMENT', 'REFUND')
        """,
        (order_id,),
    ).fetchall()
    rem_m = sum((parse_decimal(r["merchant_delta"], ZERO) or ZERO for r in prior_ledger), ZERO)
    rem_p = sum((parse_decimal(r["platform_delta"], ZERO) or ZERO for r in prior_ledger), ZERO)
    rem_a = sum((parse_decimal(r["agent_delta"], ZERO) or ZERO for r in prior_ledger), ZERO)
    rem_r = sum((parse_decimal(r["rider_delta"], ZERO) or ZERO for r in prior_ledger), ZERO)
    rem_t = sum((parse_decimal(r["tax_delta"], ZERO) or ZERO for r in prior_ledger), ZERO)
    rem_c = sum((parse_decimal(r["customer_cash_delta"], ZERO) or ZERO for r in prior_ledger), ZERO)

    # Prior applied refund deltas for cumulative rounding
    prior_refs = conn.execute(
        "SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
        (order_id,),
    ).fetchall()
    prev_ref_p = sum((parse_decimal(r["platform_delta"], ZERO) or ZERO for r in prior_refs), ZERO)
    prev_ref_a = sum((parse_decimal(r["agent_delta"], ZERO) or ZERO for r in prior_refs), ZERO)
    prev_ref_r = sum((parse_decimal(r["rider_delta"], ZERO) or ZERO for r in prior_refs), ZERO)
    prev_ref_t = sum((parse_decimal(r["tax_delta"], ZERO) or ZERO for r in prior_refs), ZERO)

    z = quantize_money(ZERO, decimals)
    cust_delta = quantize_money(-req_total, decimals)
    is_full_refund = (prev_cust_ref + req_total == orig_cust_paid)

    if reason == "GOODWILL":
        m_delta = z
        a_delta = z
        r_delta = z
        t_delta = z
        p_delta = cust_delta
    elif is_full_refund and reason == "ORDER_ABORTED":
        # Exact zero remaining net on every single party!
        m_delta = quantize_money(-rem_m, decimals)
        p_delta = quantize_money(-rem_p, decimals)
        a_delta = quantize_money(-rem_a, decimals)
        r_delta = quantize_money(-rem_r, decimals)
        t_delta = quantize_money(-rem_t, decimals)
        cust_delta = quantize_money(-rem_c, decimals)
    else:
        # Cumulative ratio calculation
        new_items_ref = prev_items_ref + req_items
        new_deliv_ref = prev_deliv_ref + req_delivery
        if orig_goods_gross > ZERO and req_items > ZERO:
            items_ratio = min(ONE, new_items_ref / orig_goods_gross)
        elif orig_goods_gross > ZERO and req_delivery == ZERO:
            items_ratio = min(ONE, (prev_cust_ref + req_total) / orig_cust_paid) if orig_cust_paid > ZERO else ZERO
        else:
            items_ratio = min(ONE, prev_items_ref / orig_goods_gross) if orig_goods_gross > ZERO else ZERO

        if req_tax_explicit is not None:
            t_delta = quantize_money(-req_tax_explicit, decimals)
        elif is_full_refund:
            t_delta = quantize_money(-rem_t, decimals)
        else:
            target_cum_tax = quantize_money(orig_tax * items_ratio, decimals)
            t_delta = quantize_money(-(target_cum_tax + prev_ref_t), decimals)

        if is_full_refund:
            a_delta = quantize_money(-rem_a, decimals)
            p_comm_delta = quantize_money(-(orig_plat_comm + prev_ref_p), decimals)
        else:
            target_cum_a = quantize_money(orig_agent_net * items_ratio, decimals)
            a_delta = quantize_money(-(target_cum_a + prev_ref_a), decimals)
            target_cum_p = quantize_money(orig_plat_net * items_ratio, decimals)
            p_comm_delta = quantize_money(-(target_cum_p + prev_ref_p), decimals)

        if reason == "ORDER_ABORTED":
            deliv_ratio = min(ONE, new_deliv_ref / orig_cust_deliv) if orig_cust_deliv > ZERO else ZERO
            if is_full_refund:
                r_delta = quantize_money(-rem_r, decimals)
            else:
                target_cum_r = quantize_money(orig_rider * deliv_ratio, decimals)
                r_delta = quantize_money(-(target_cum_r + prev_ref_r), decimals)
            p_delta = quantize_money(p_comm_delta, decimals)
        else:
            # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY: rider keeps 100%!
            r_delta = z
            p_delta = quantize_money(p_comm_delta, decimals)

        # Merchant absorbs residual (including unrecovered delivery fee on merchant-fault refunds)
        m_delta = quantize_money(cust_delta - (p_delta + a_delta + r_delta + t_delta), decimals)

    period = period_of(refunded_at)
    conn.execute(
        """
        UPDATE orders SET
            refunded_items_total = ?,
            refunded_delivery_total = ?,
            refunded_tax_total = ?,
            refunded_customer_total = ?
        WHERE order_id = ?
        """,
        (
            fmt_money(prev_items_ref + req_items, decimals),
            fmt_money(prev_deliv_ref + req_delivery, decimals),
            fmt_money(prev_tax_ref - t_delta, decimals),
            fmt_money(prev_cust_ref + req_total, decimals),
            order_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO order_refunds(
            refund_id, event_id, order_id, reason, line_refunds_json,
            refund_items_amount, refund_delivery_amount, refund_tax_amount, total_refund_to_customer,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            status, refunded_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?)
        """,
        (
            refund_id, event_id, order_id, reason, json_dumps(line_refunds),
            fmt_money(req_items, decimals), fmt_money(req_delivery, decimals),
            fmt_money(-t_delta, decimals) if t_delta != z else fmt_money(z, decimals),
            fmt_money(req_total, decimals),
            fmt_money(m_delta, decimals), fmt_money(p_delta, decimals),
            fmt_money(a_delta, decimals), fmt_money(r_delta, decimals),
            fmt_money(t_delta, decimals), fmt_money(cust_delta, decimals),
            refunded_at, recorded_at,
        ),
    )

    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        merchant_id=order_row["merchant_id"],
        agent_id=order_row["agent_id"],
        rider_id=order_row["rider_id"],
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=t_delta,
        customer_cash_delta=cust_delta,
        occurred_at=refunded_at,
        recorded_at=recorded_at,
        explanation=f"Refund {refund_id} ({reason})",
    )

    resp = {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }
    conn.execute(
        "INSERT OR REPLACE INTO processed_events(event_id, event_type, entity_id, response_json, recorded_at) VALUES (?, 'REFUND', ?, ?, ?)",
        (event_id, refund_id, json_dumps(resp), recorded_at),
    )
    return 200, resp


def flush_pending_refunds(conn, order_id: str) -> None:
    pending = conn.execute(
        "SELECT seq, payload_json FROM pending_refunds WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    for p in pending:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if order_row is None or order_row["status"] != "COMPLETED":
            break
        p_payload = json_loads(p["payload_json"], {}) or {}
        _apply_refund_to_order(conn, order_row, p_payload)
        conn.execute("DELETE FROM pending_refunds WHERE seq = ?", (p["seq"],))


def create_refund(conn, order_id: str, payload: dict) -> tuple[int, dict]:
    refund_id = str(payload.get("refund_id") or "").strip()
    event_id = str(payload.get("event_id") or f"EVT_{refund_id}").strip()
    recorded_at = normalize_iso(payload.get("recorded_at")) or "2026-01-01T00:00:00Z"
    if not refund_id:
        return 400, {"ok": False, "error": "MISSING_REFUND_ID"}

    existing_ref = conn.execute("SELECT status FROM order_refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    if existing_ref:
        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": True,
            "status": existing_ref["status"],
        }
    ev = conn.execute("SELECT response_json FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if ev and ev["response_json"]:
        resp = json_loads(ev["response_json"], {}) or {}
        resp["duplicate"] = True
        return 200, resp

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None or order_row["status"] == "CREATED":
        conn.execute(
            "INSERT OR IGNORE INTO pending_refunds(order_id, refund_id, event_id, payload_json, recorded_at) VALUES (?, ?, ?, ?, ?)",
            (order_id, refund_id, event_id, json_dumps(payload), recorded_at),
        )
        return 202, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }

    if order_row["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED", "order_status": order_row["status"]}

    return _apply_refund_to_order(conn, order_row, payload)


def list_order_refunds(conn, order_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
    target = order_row["merchant_id"] or order_row["store_id"]
    if actor_id != "HQ" and not is_authorized_for_entity(conn, actor_id, target, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(order_row["currency_decimals"])
    if as_of:
        rows = conn.execute(
            "SELECT * FROM order_refunds WHERE order_id = ? AND recorded_at <= ? ORDER BY seq ASC",
            (order_id, as_of),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM order_refunds WHERE order_id = ? ORDER BY seq ASC",
            (order_id,),
        ).fetchall()

    total = sum((parse_decimal(r["total_refund_to_customer"], ZERO) or ZERO for r in rows), ZERO)
    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(rows),
        "refunded_total": fmt_money(total, decimals),
        "refunds": [
            {
                "refund_id": r["refund_id"],
                "reason": r["reason"],
                "total_refund_to_customer": r["total_refund_to_customer"],
                "status": r["status"],
                "refunded_at": r["refunded_at"],
            }
            for r in rows
        ],
    }


def adjust_delivery(conn, order_id: str, payload: dict) -> tuple[int, dict]:
    adj_id = str(payload.get("adjustment_id") or "").strip()
    if not adj_id:
        return 400, {"ok": False, "error": "MISSING_ADJUSTMENT_ID"}

    existing = conn.execute("SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id = ?", (adj_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id, "duplicate": True}

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
    if order_row["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

    decimals = int(order_row["currency_decimals"])
    ccy = order_row["settlement_currency"] or order_row["order_currency"]
    extra = quantize_money(parse_decimal(payload.get("extra_rider_payout"), ZERO) or ZERO, decimals)
    p_ratio = parse_decimal(payload.get("platform_share_ratio"), ONE) or ZERO
    a_ratio = parse_decimal(payload.get("agent_share_ratio"), ZERO) or ZERO
    if extra <= ZERO or (p_ratio + a_ratio) != ONE:
        return 400, {"ok": False, "error": "INVALID_DELIVERY_ADJUSTMENT"}

    occurred_at = normalize_iso(payload.get("occurred_at")) or order_row["completed_at"] or order_row["ordered_at"]
    recorded_at = normalize_iso(payload.get("recorded_at")) or occurred_at
    reason = str(payload.get("reason") or "")

    p_share = quantize_money(extra * p_ratio, decimals)
    a_share = quantize_money(extra - p_share, decimals)
    z = quantize_money(ZERO, decimals)

    conn.execute(
        """
        INSERT INTO delivery_adjustments(
            adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
            agent_share_ratio, reason, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (adj_id, order_id, fmt_money(extra, decimals), str(p_ratio), str(a_ratio), reason, occurred_at, recorded_at),
    )

    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=period_of(occurred_at),
        currency=ccy,
        currency_decimals=decimals,
        merchant_id=order_row["merchant_id"],
        agent_id=order_row["agent_id"],
        rider_id=order_row["rider_id"],
        merchant_delta=z,
        platform_delta=quantize_money(-p_share, decimals),
        agent_delta=quantize_money(-a_share, decimals),
        rider_delta=extra,
        tax_delta=z,
        customer_cash_delta=z,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Delivery adjustment {adj_id}: {reason}",
    )
    return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}
