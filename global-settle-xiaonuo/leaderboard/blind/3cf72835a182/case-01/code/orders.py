# -*- coding: utf-8 -*-
"""Order lifecycle, out-of-order staging, tax/coupon/progressive-commission/rider/cancel, and explain."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from campaigns import (
    apply_coupons_on_create,
    calc_progressive_commission,
    get_effective_contract,
    refund_coupons_on_cancel,
)
from db import check_stage_fault
from ledger import add_ledger_entry, get_currency_decimals
from money import D, fmt_amount, parse_iso, period_of, q_amount
from orgs import (
    can_access_entity,
    get_rider_profile,
    get_store_status,
    resolve_store_ancestry,
)
from refunds import process_pending_refunds
from rules import find_active_rule


def _calc_tax_and_goods(
    lines: list[dict[str, Any]],
    rule: dict[str, Any],
    tax_charged_raw: str | None,
    coupons_applied: list[dict[str, Any]] | None = None,
) -> tuple[Decimal, Decimal, Decimal, Decimal, dict[str, str]]:
    """Return (goods_gross_after_merch_disc, goods_net_after_merch_disc, gross_ex_tax, total_tax, tax_breakdown)."""
    decimals = int(rule["currency_decimals"])
    tax_mode = rule["tax_mode"]
    default_rate = D(rule["default_tax_rate"])
    cat_rates = {k: D(v) for k, v in (rule.get("category_tax_rates") or {}).items()}

    # Compute raw line gross amounts
    line_items = []
    for line in lines:
        cat = str(line.get("category") or "DEFAULT")
        unit_price = D(line.get("unit_price"))
        qty = D(line.get("qty", 1))
        lg = q_amount(unit_price * qty, decimals)
        line_items.append({"category": cat, "gross": lg, "merch_disc": Decimal("0")})

    # Allocate merchant-funded coupon discounts across eligible lines
    for cp in (coupons_applied or []):
        m_share = q_amount(D(cp.get("merchant_share", "0")), decimals)
        if m_share <= 0:
            continue
        allowed = cp.get("allowed_categories") or []
        eligible = [li for li in line_items if (not allowed or li["category"] in allowed) and li["gross"] > 0]
        if not eligible:
            eligible = [li for li in line_items if li["gross"] > 0]
        elig_total = sum((li["gross"] for li in eligible), Decimal("0"))
        if elig_total <= 0:
            continue
        acc = Decimal("0")
        for idx, li in enumerate(eligible):
            if idx == len(eligible) - 1:
                alloc = m_share - acc
            else:
                alloc = q_amount(m_share * li["gross"] / elig_total, decimals)
                acc += alloc
            li["merch_disc"] += alloc

    goods_gross_after = Decimal("0")
    goods_net_after = Decimal("0")
    gross_ex_tax = Decimal("0")
    total_tax = Decimal("0")
    cat_tax: dict[str, Decimal] = {}

    for li in line_items:
        cat = li["category"]
        rate = cat_rates.get(cat, default_rate)
        raw_g = li["gross"]
        adj_g = max(Decimal("0"), raw_g - li["merch_disc"])

        if tax_mode == "INCLUSIVE":
            if rate > 0:
                raw_net = q_amount(raw_g / (Decimal("1") + rate), decimals)
                line_net = q_amount(adj_g / (Decimal("1") + rate), decimals)
                line_tax = adj_g - line_net
            else:
                raw_net = raw_g
                line_net = adj_g
                line_tax = q_amount(Decimal("0"), decimals)
        else:  # EXCLUSIVE
            raw_net = raw_g
            line_net = adj_g
            line_tax = q_amount(adj_g * rate, decimals)

        goods_gross_after += adj_g
        goods_net_after += line_net
        gross_ex_tax += raw_net
        total_tax += line_tax
        cat_tax[cat] = cat_tax.get(cat, Decimal("0")) + line_tax

    if tax_mode == "EXCLUSIVE" and tax_charged_raw is not None:
        explicit_tax = q_amount(D(tax_charged_raw), decimals)
        if explicit_tax != total_tax and total_tax > 0:
            scale = explicit_tax / total_tax
            new_cat_tax: dict[str, Decimal] = {}
            cats = list(cat_tax.keys())
            acc = Decimal("0")
            for idx, c in enumerate(cats):
                if idx == len(cats) - 1:
                    new_cat_tax[c] = explicit_tax - acc
                else:
                    v = q_amount(cat_tax[c] * scale, decimals)
                    new_cat_tax[c] = v
                    acc += v
            cat_tax = new_cat_tax
        total_tax = explicit_tax

    breakdown = {k: fmt_amount(v, decimals) for k, v in cat_tax.items()}
    return goods_gross_after, goods_net_after, gross_ex_tax, total_tax, breakdown


def _get_merchant_monthly_gmv(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    period: str,
) -> Decimal:
    if not merchant_id:
        return Decimal("0")
    rows = conn.execute(
        """
        SELECT effective_gmv, goods_net, refunded_gmv FROM orders
        WHERE merchant_id = ? AND status = 'COMPLETED' AND substr(completed_at, 1, 7) = ?
        """,
        (merchant_id, period),
    ).fetchall()
    total = Decimal("0")
    for r in rows:
        egmv = D(r["effective_gmv"]) if D(r["effective_gmv"]) > 0 else D(r["goods_net"])
        rgmv = D(r["refunded_gmv"] or "0")
        total += max(Decimal("0"), egmv - rgmv)
    return total


def _calc_rider_pay(
    conn: sqlite3.Connection,
    rider_id: str | None,
    delivery_pricing: dict[str, Any],
    rule: dict[str, Any],
    at: str,
    as_of: str | None,
) -> Decimal:
    decimals = int(rule["currency_decimals"])
    base_fee = q_amount(D(delivery_pricing.get("rider_base_fee", "0")), decimals)
    dist = q_amount(D(delivery_pricing.get("distance_surcharge", "0")), decimals)
    weather = q_amount(D(delivery_pricing.get("weather_surcharge", "0")), decimals)
    night = q_amount(D(delivery_pricing.get("night_surcharge", "0")), decimals)

    bonus = q_amount(Decimal("0"), decimals)
    if rider_id:
        profile = get_rider_profile(conn, rider_id, at=at, as_of=as_of)
        if profile and profile.get("tier") == "GOLD":
            ext = rule.get("ext_config") or {}
            rate = D(ext.get("gold_rider_bonus_rate", "0.10"))
            bonus = q_amount(base_fee * rate, decimals)

    return base_fee + dist + weather + night + bonus


def create_order(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = payload.get("event_id")
    order_id = payload.get("order_id")
    country = payload.get("country")
    store_id = payload.get("store_id")
    rider_id = payload.get("rider_id")
    order_currency = payload.get("order_currency")
    lines = payload.get("lines")
    customer_paid_raw = payload.get("customer_paid")
    ordered_at = payload.get("ordered_at")
    recorded_at = payload.get("recorded_at") or ordered_at

    if not event_id or not order_id or not country or not store_id or not order_currency or not ordered_at:
        return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD"}
    if not isinstance(lines, list) or len(lines) == 0:
        return 400, {"ok": False, "error": "EMPTY_ORDER_LINES"}

    try:
        cust_paid = D(customer_paid_raw)
        if cust_paid < 0:
            return 400, {"ok": False, "error": "NEGATIVE_CUSTOMER_PAID"}
        for ln in lines:
            up = D(ln.get("unit_price"))
            qty = D(ln.get("qty", 1))
            if up < 0 or qty <= 0:
                return 400, {"ok": False, "error": "INVALID_LINE_AMOUNT"}
    except ValueError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}

    existing = conn.execute("SELECT order_id, status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": existing["status"],
        }

    st_status = get_store_status(conn, store_id, at=ordered_at, as_of=recorded_at)
    if st_status != "ACTIVE":
        return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "store_status": st_status}

    decimals = get_currency_decimals(conn, order_currency)
    coupons = payload.get("coupons") or []
    c_st, c_err, coupons_applied = apply_coupons_on_create(
        conn, order_id, coupons, ordered_at, recorded_at, decimals
    )
    if c_st != 200:
        return c_st, {"ok": False, "error": c_err}

    merchant_id, agent_id = resolve_store_ancestry(conn, store_id, at=ordered_at, as_of=recorded_at)
    fx_rate = str(payload.get("fx_rate") or "1.0000")
    tax_charged = payload.get("tax_charged")
    delivery_pricing = payload.get("delivery_pricing") or {}

    conn.execute(
        """
        INSERT INTO orders (
            order_id, create_event_id, channel, country, store_id, merchant_id, agent_id, rider_id,
            order_currency, fx_rate_used, lines_json, tax_charged, coupons_json, coupons_applied_json,
            delivery_pricing_json, customer_paid, ordered_at, recorded_at, status, funds_stage
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'PENDING')
        """,
        (
            order_id,
            event_id,
            payload.get("channel") or "APP",
            country,
            store_id,
            merchant_id,
            agent_id,
            rider_id,
            order_currency,
            fx_rate,
            json.dumps(lines),
            str(tax_charged) if tax_charged is not None else None,
            json.dumps(coupons),
            json.dumps(coupons_applied),
            json.dumps(delivery_pricing),
            str(customer_paid_raw),
            ordered_at,
            recorded_at,
        ),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO order_events_log (event_id, order_id, event_type, payload_json, recorded_at)
        VALUES (?, ?, 'CREATE', ?, ?)
        """,
        (event_id, order_id, json.dumps(payload), recorded_at),
    )

    final_status = "CREATED"
    pending = conn.execute(
        "SELECT event_type, payload_json FROM pending_order_events WHERE order_id = ? ORDER BY recorded_at ASC",
        (order_id,),
    ).fetchall()
    if pending:
        conn.execute("DELETE FROM pending_order_events WHERE order_id = ?", (order_id,))
        for p in pending:
            p_payload = json.loads(p["payload_json"])
            if p["event_type"] == "COMPLETE":
                st, res = complete_order(conn, order_id, p_payload)
                if st == 200:
                    final_status = res.get("status", final_status)
            elif p["event_type"] == "CANCEL":
                st, res = cancel_order(conn, order_id, p_payload)
                if st == 200:
                    final_status = res.get("status", final_status)

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": final_status,
    }


def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = payload.get("event_id")
    completed_at = payload.get("completed_at")
    recorded_at = payload.get("recorded_at") or completed_at
    rider_id_override = payload.get("rider_id")

    if not event_id or not completed_at:
        return 400, {"ok": False, "error": "INVALID_COMPLETE_PAYLOAD"}

    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        conn.execute(
            """
            INSERT OR IGNORE INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at)
            VALUES (?, 'COMPLETE', ?, ?, ?)
            """,
            (order_id, event_id, json.dumps(payload), recorded_at),
        )
        return 202, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_CREATE",
        }

    if order["status"] == "COMPLETED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": order["settlement_currency"],
            "splits": json.loads(order["splits_json"] or "{}"),
        }
    if order["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

    rule = find_active_rule(conn, order["country"], at=order["ordered_at"], as_of=recorded_at)
    if rule is None:
        return 404, {"ok": False, "error": "ACTIVE_RULE_NOT_FOUND"}

    decimals = int(rule["currency_decimals"])
    settlement_ccy = rule["settlement_currency"]
    lines = json.loads(order["lines_json"])
    delivery_pricing = json.loads(order["delivery_pricing_json"] or "{}")
    coupons_applied = json.loads(order["coupons_applied_json"] or "[]")
    rider_id = rider_id_override or order["rider_id"]

    goods_gross_after, goods_net_after, gross_ex_tax, tax_amount, tax_breakdown = _calc_tax_and_goods(
        lines, rule, order["tax_charged"], coupons_applied
    )

    ext = rule.get("ext_config") or {}
    if ext.get("commission_base_mode") == "GROSS_EX_TAX":
        effective_gmv = gross_ex_tax
    else:
        effective_gmv = goods_net_after

    period = period_of(completed_at)
    cum_gmv_before = _get_merchant_monthly_gmv(conn, order["merchant_id"], period)
    tiers, delay_days = get_effective_contract(
        conn, order["store_id"], order["merchant_id"], rule, at=order["ordered_at"], as_of=recorded_at
    )
    platform_comm, agent_comm = calc_progressive_commission(cum_gmv_before, effective_gmv, tiers, decimals)

    plat_coupon_share = sum((D(c.get("platform_share", "0")) for c in coupons_applied), Decimal("0"))
    agent_coupon_share = sum((D(c.get("agent_share", "0")) for c in coupons_applied), Decimal("0"))

    cust_delivery_fee = q_amount(D(delivery_pricing.get("customer_delivery_fee", "0")), decimals)
    rider_net = _calc_rider_pay(conn, rider_id, delivery_pricing, rule, at=completed_at, as_of=recorded_at)

    platform_net = platform_comm + cust_delivery_fee - rider_net - plat_coupon_share
    agent_net = agent_comm - agent_coupon_share

    customer_paid = q_amount(D(order["customer_paid"]), decimals)
    merchant_net = customer_paid - platform_net - agent_net - rider_net - tax_amount

    splits = {
        "customer_paid": fmt_amount(customer_paid, decimals),
        "merchant_net": fmt_amount(merchant_net, decimals),
        "platform_net": fmt_amount(platform_net, decimals),
        "agent_net": fmt_amount(agent_net, decimals),
        "rider_net": fmt_amount(rider_net, decimals),
        "tax_amount": fmt_amount(tax_amount, decimals),
    }

    conn.execute(
        """
        UPDATE orders
        SET status = 'COMPLETED',
            rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            rule_id_used = ?,
            completed_at = ?,
            goods_net = ?,
            effective_gmv = ?,
            platform_comm = ?,
            agent_comm = ?,
            settlement_delay_days_used = ?,
            tax_breakdown_json = ?,
            splits_json = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            settlement_ccy,
            decimals,
            rule["rule_id"],
            completed_at,
            fmt_amount(goods_net_after, decimals),
            fmt_amount(effective_gmv, decimals),
            fmt_amount(platform_comm, decimals),
            fmt_amount(agent_comm, decimals),
            delay_days,
            json.dumps(tax_breakdown),
            json.dumps(splits),
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    add_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        period=period,
        currency=settlement_ccy,
        decimals=decimals,
        merchant_id=order["merchant_id"],
        agent_id=order["agent_id"],
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid,
        funds_stage="PENDING",
        occurred_at=completed_at,
        recorded_at=recorded_at,
        explanation="Order completion settlement",
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO order_events_log (event_id, order_id, event_type, payload_json, recorded_at)
        VALUES (?, ?, 'COMPLETE', ?, ?)
        """,
        (event_id, order_id, json.dumps(payload), recorded_at),
    )

    # Process any out-of-order refunds that arrived before completion
    process_pending_refunds(conn, order_id)

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": settlement_ccy,
        "splits": splits,
    }


def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = payload.get("event_id")
    stage = payload.get("stage")
    fault_party = payload.get("fault_party")
    cancelled_at = payload.get("cancelled_at")
    recorded_at = payload.get("recorded_at") or cancelled_at

    if (
        not event_id
        or stage not in ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
        or fault_party not in ("CUSTOMER", "MERCHANT", "PLATFORM")
        or not cancelled_at
    ):
        return 400, {"ok": False, "error": "INVALID_CANCEL_PAYLOAD"}

    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        conn.execute(
            """
            INSERT OR IGNORE INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at)
            VALUES (?, 'CANCEL', ?, ?, ?)
            """,
            (order_id, event_id, json.dumps(payload), recorded_at),
        )
        return 202, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_CREATE",
        }

    if order["status"] == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED"}
    if order["status"] == "CANCELLED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "splits": json.loads(order["splits_json"] or "{}"),
        }

    rule = find_active_rule(conn, order["country"], at=order["ordered_at"], as_of=recorded_at)
    if rule is None:
        return 404, {"ok": False, "error": "ACTIVE_RULE_NOT_FOUND"}

    decimals = int(rule["currency_decimals"])
    settlement_ccy = rule["settlement_currency"]
    zero = q_amount(Decimal("0"), decimals)
    lines = json.loads(order["lines_json"])
    delivery_pricing = json.loads(order["delivery_pricing_json"] or "{}")
    coupons_applied = json.loads(order["coupons_applied_json"] or "[]")
    rider_id = order["rider_id"]
    period = period_of(cancelled_at)

    goods_gross, full_goods_net, _, full_tax, _ = _calc_tax_and_goods(
        lines, rule, order["tax_charged"], coupons_applied
    )
    cust_paid = zero
    merchant_net = zero
    platform_net = zero
    agent_net = zero
    rider_net = zero
    tax_amount = zero
    retained_goods_net = zero

    tiers, delay_days = get_effective_contract(
        conn, order["store_id"], order["merchant_id"], rule, at=order["ordered_at"], as_of=recorded_at
    )

    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        if stage == "BEFORE_ACCEPT":
            refund_coupons_on_cancel(conn, order_id, decimals)
    elif fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            rider_base = q_amount(D(delivery_pricing.get("rider_base_fee", "0")), decimals)
            rider_net = rider_base
            merchant_net = -rider_base
    elif fault_party == "CUSTOMER":
        cum_gmv_before = _get_merchant_monthly_gmv(conn, order["merchant_id"], period)
        if stage == "PREPARING":
            ratio = Decimal("0.30")
            if rule["tax_mode"] == "INCLUSIVE":
                retained_gross = q_amount(goods_gross * ratio, decimals)
                tax_amount = q_amount(full_tax * ratio, decimals)
                retained_goods_net = retained_gross - tax_amount
                cust_paid = retained_gross
            else:
                retained_goods_net = q_amount(goods_gross * ratio, decimals)
                tax_amount = q_amount(full_tax * ratio, decimals)
                cust_paid = retained_goods_net + tax_amount
            platform_net, agent_net = calc_progressive_commission(cum_gmv_before, retained_goods_net, tiers, decimals)
            rider_net = zero
            merchant_net = cust_paid - platform_net - agent_net - rider_net - tax_amount
        elif stage == "RIDER_PICKED_UP":
            ratio = Decimal("0.50")
            cust_delivery_fee = q_amount(D(delivery_pricing.get("customer_delivery_fee", "0")), decimals)
            if rule["tax_mode"] == "INCLUSIVE":
                retained_gross = q_amount(goods_gross * ratio, decimals)
                tax_amount = q_amount(full_tax * ratio, decimals)
                retained_goods_net = retained_gross - tax_amount
                cust_paid = retained_gross + cust_delivery_fee
            else:
                retained_goods_net = q_amount(goods_gross * ratio, decimals)
                tax_amount = q_amount(full_tax * ratio, decimals)
                cust_paid = retained_goods_net + tax_amount + cust_delivery_fee
            rider_net = _calc_rider_pay(conn, rider_id, delivery_pricing, rule, at=cancelled_at, as_of=recorded_at)
            platform_comm, agent_net = calc_progressive_commission(cum_gmv_before, retained_goods_net, tiers, decimals)
            platform_net = platform_comm + cust_delivery_fee - rider_net
            merchant_net = cust_paid - platform_net - agent_net - rider_net - tax_amount

    splits = {
        "customer_paid": fmt_amount(cust_paid, decimals),
        "merchant_net": fmt_amount(merchant_net, decimals),
        "platform_net": fmt_amount(platform_net, decimals),
        "agent_net": fmt_amount(agent_net, decimals),
        "rider_net": fmt_amount(rider_net, decimals),
        "tax_amount": fmt_amount(tax_amount, decimals),
    }

    conn.execute(
        """
        UPDATE orders
        SET status = 'CANCELLED',
            settlement_currency = ?,
            currency_decimals = ?,
            rule_id_used = ?,
            cancelled_at = ?,
            cancel_stage = ?,
            cancel_fault_party = ?,
            goods_net = ?,
            settlement_delay_days_used = ?,
            splits_json = ?
        WHERE order_id = ?
        """,
        (
            settlement_ccy,
            decimals,
            rule["rule_id"],
            cancelled_at,
            stage,
            fault_party,
            fmt_amount(retained_goods_net, decimals),
            delay_days,
            json.dumps(splits),
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    add_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="CANCEL_SETTLEMENT",
        period=period,
        currency=settlement_ccy,
        decimals=decimals,
        merchant_id=order["merchant_id"],
        agent_id=order["agent_id"],
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=cust_paid,
        funds_stage="PENDING",
        occurred_at=cancelled_at,
        recorded_at=recorded_at,
        explanation=f"Order cancel ({stage}, fault={fault_party})",
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO order_events_log (event_id, order_id, event_type, payload_json, recorded_at)
        VALUES (?, ?, 'CANCEL', ?, ?)
        """,
        (event_id, order_id, json.dumps(payload), recorded_at),
    )

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "splits": splits,
    }


def explain_order(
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
        or (order["rider_id"] and can_access_entity(conn, actor_id, order["rider_id"], as_of=as_of))
    )
    if not allowed:
        return 403, {"ok": False, "error": "FORBIDDEN"}

    cur_merchant, cur_agent = resolve_store_ancestry(conn, order["store_id"], at=None, as_of=as_of)
    as_of_dt = parse_iso(as_of) if as_of else None

    entries_rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY recorded_at ASC, entry_id ASC",
        (order_id,),
    ).fetchall()

    decimals = int(order["currency_decimals"] or 2)
    entries = []
    m_sum = p_sum = a_sum = r_sum = t_sum = c_sum = Decimal("0")
    for e in entries_rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(e["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        entries.append(
            {
                "entry_id": e["entry_id"],
                "order_id": e["order_id"],
                "entry_type": e["entry_type"],
                "period": e["period"],
                "currency": e["currency"],
                "merchant_id": e["merchant_id"],
                "agent_id": e["agent_id"],
                "rider_id": e["rider_id"],
                "merchant_delta": e["merchant_delta"],
                "platform_delta": e["platform_delta"],
                "agent_delta": e["agent_delta"],
                "rider_delta": e["rider_delta"],
                "tax_delta": e["tax_delta"],
                "customer_cash_delta": e["customer_cash_delta"],
                "occurred_at": e["occurred_at"],
                "recorded_at": e["recorded_at"],
                "explanation": e["explanation"],
            }
        )
        m_sum += D(e["merchant_delta"])
        p_sum += D(e["platform_delta"])
        a_sum += D(e["agent_delta"])
        r_sum += D(e["rider_delta"])
        t_sum += D(e["tax_delta"])
        c_sum += D(e["customer_cash_delta"])

    funds_stage = order["funds_stage"]
    if funds_stage == "RELEASED" and as_of_dt is not None and order["released_at"]:
        rel_dt = parse_iso(order["released_at"])
        if rel_dt is not None and rel_dt > as_of_dt:
            funds_stage = "PENDING"

    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": order["status"],
        "funds_stage": funds_stage,
        "as_of": as_of,
        "settlement_currency": order["settlement_currency"] or order["order_currency"],
        "fx_rate_used": order["fx_rate_used"],
        "rule_id_used": order["rule_id_used"],
        "attribution": {
            "store_id": order["store_id"],
            "merchant_id_at_occurrence": order["merchant_id"],
            "agent_id_at_occurrence": order["agent_id"],
            "current_merchant_id": cur_merchant or order["merchant_id"],
            "current_agent_id": cur_agent or order["agent_id"],
        },
        "tax_breakdown": json.loads(order["tax_breakdown_json"] or "{}"),
        "net_splits": {
            "customer_paid": fmt_amount(c_sum, decimals),
            "merchant_net": fmt_amount(m_sum, decimals),
            "platform_net": fmt_amount(p_sum, decimals),
            "agent_net": fmt_amount(a_sum, decimals),
            "rider_net": fmt_amount(r_sum, decimals),
            "tax_amount": fmt_amount(t_sum, decimals),
        },
        "ledger_entries": entries,
    }
