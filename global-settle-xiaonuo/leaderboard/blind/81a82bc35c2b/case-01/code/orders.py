# -*- coding: utf-8 -*-
"""Order lifecycle, out-of-order staging, multi-category tax, coupons, progressive brackets, cancel, release, explain."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from aftersales import flush_pending_refunds
from campaigns import (
    allocate_merchant_discounts_to_lines,
    release_order_coupons,
    reserve_order_coupons,
)
from contracts import compute_progressive_commission, resolve_effective_contract
from db import check_stage_fault
from ledger import append_ledger_entry, format_ledger_entry
from money import (
    ONE,
    ZERO,
    add_days_iso,
    fmt_money,
    fmt_rate,
    json_dumps,
    json_loads,
    normalize_iso,
    parse_decimal,
    period_of,
    quantize_money,
)
from orgs import (
    get_rider_info,
    get_store_attribution,
    get_store_status,
    is_authorized_for_entity,
)
from rules import resolve_rule


def _category_tax_rate(rule: dict[str, Any], category: str) -> Decimal:
    cat = str(category or "").strip().upper()
    rates = rule.get("category_tax_rates") or {}
    if cat in rates:
        return rates[cat]
    return rule["default_tax_rate"]


def compute_tax_and_goods(
    lines: list[dict[str, Any]],
    rule: dict[str, Any],
    tax_charged_raw: Decimal | None = None,
    retain_ratio: Decimal = ONE,
    line_merchant_discounts: list[Decimal] | None = None,
) -> tuple[Decimal, Decimal, Decimal, dict[str, Decimal]]:
    """Return (goods_gross_after_merch_disc, goods_net, tax_amount, tax_breakdown_by_category)."""
    decimals = rule["currency_decimals"]
    tax_mode = rule["tax_mode"]
    breakdown: dict[str, Decimal] = {}
    disc_list = line_merchant_discounts or [ZERO] * len(lines)

    if tax_mode == "INCLUSIVE":
        total_gross = ZERO
        total_tax = ZERO
        for idx, ln in enumerate(lines):
            cat = str(ln["category"] or "").strip().upper()
            base_amt = parse_decimal(ln["line_amount"], ZERO) or ZERO
            m_disc = disc_list[idx] if idx < len(disc_list) else ZERO
            taxable_gross = max(ZERO, base_amt - m_disc)
            line_gross = quantize_money(taxable_gross * retain_ratio, decimals)
            rate = _category_tax_rate(rule, cat)
            if rate == ZERO:
                line_tax = quantize_money(ZERO, decimals)
            else:
                line_net = quantize_money(line_gross / (ONE + rate), decimals)
                line_tax = quantize_money(line_gross - line_net, decimals)
            total_gross += line_gross
            total_tax += line_tax
            breakdown[cat] = breakdown.get(cat, ZERO) + line_tax
        total_net = quantize_money(total_gross - total_tax, decimals)
        return total_gross, total_net, total_tax, breakdown

    # EXCLUSIVE mode
    scaled_lines: list[tuple[str, Decimal, Decimal]] = []
    total_net = ZERO
    for idx, ln in enumerate(lines):
        cat = str(ln["category"] or "").strip().upper()
        base_amt = parse_decimal(ln["line_amount"], ZERO) or ZERO
        m_disc = disc_list[idx] if idx < len(disc_list) else ZERO
        taxable_net = max(ZERO, base_amt - m_disc)
        line_net = quantize_money(taxable_net * retain_ratio, decimals)
        rate = _category_tax_rate(rule, cat)
        scaled_lines.append((cat, line_net, rate))
        total_net += line_net

    if tax_charged_raw is not None:
        total_tax = quantize_money(tax_charged_raw * retain_ratio, decimals)
        weights = [ln_net * r for _, ln_net, r in scaled_lines]
        w_sum = sum(weights, ZERO)
        if w_sum == ZERO:
            weights = [ln_net for _, ln_net, _ in scaled_lines]
            w_sum = sum(weights, ZERO)
        allocated = ZERO
        for idx, (cat, _, _) in enumerate(scaled_lines):
            if idx == len(scaled_lines) - 1:
                lt = quantize_money(total_tax - allocated, decimals)
            elif w_sum > ZERO:
                lt = quantize_money(total_tax * weights[idx] / w_sum, decimals)
            else:
                lt = quantize_money(ZERO, decimals)
            allocated += lt
            breakdown[cat] = breakdown.get(cat, ZERO) + lt
    else:
        total_tax = ZERO
        for cat, line_net, rate in scaled_lines:
            lt = quantize_money(line_net * rate, decimals)
            total_tax += lt
            breakdown[cat] = breakdown.get(cat, ZERO) + lt

    total_gross = quantize_money(total_net + total_tax, decimals)
    return total_gross, total_net, total_tax, breakdown


def _monthly_completed_gmv(conn, merchant_id: str | None, period: str, exclude_order_id: str) -> Decimal:
    if not merchant_id:
        return ZERO
    rows = conn.execute(
        """
        SELECT effective_goods_net, goods_net FROM orders
        WHERE merchant_id = ? AND period = ? AND status = 'COMPLETED' AND order_id != ?
        """,
        (merchant_id, period, exclude_order_id),
    ).fetchall()
    total = ZERO
    for r in rows:
        val = r["effective_goods_net"] if r["effective_goods_net"] is not None else r["goods_net"]
        if val is not None:
            total += parse_decimal(val, ZERO) or ZERO
    return total


def _compute_rider_payout(
    delivery: dict[str, Any],
    rider_tier: str,
    rule: dict[str, Any],
    include_extras: bool = True,
) -> tuple[Decimal, Decimal]:
    """Return (customer_delivery_fee, rider_net)."""
    decimals = rule["currency_decimals"]
    cust_fee = quantize_money(parse_decimal(delivery.get("customer_delivery_fee"), ZERO) or ZERO, decimals)
    base_fee = quantize_money(parse_decimal(delivery.get("rider_base_fee"), ZERO) or ZERO, decimals)
    if not include_extras:
        return cust_fee, base_fee
    dist = quantize_money(parse_decimal(delivery.get("distance_surcharge"), ZERO) or ZERO, decimals)
    weather = quantize_money(parse_decimal(delivery.get("weather_surcharge"), ZERO) or ZERO, decimals)
    night = quantize_money(parse_decimal(delivery.get("night_surcharge"), ZERO) or ZERO, decimals)
    ext = rule.get("ext_config") or {}
    gold_rate = parse_decimal(ext.get("gold_rider_bonus_rate"), Decimal("0.10")) or Decimal("0.10")
    gold_bonus = quantize_money(base_fee * gold_rate, decimals) if rider_tier == "GOLD" else quantize_money(ZERO, decimals)
    rider_net = quantize_money(base_fee + dist + weather + night + gold_bonus, decimals)
    return cust_fee, rider_net


def _make_splits_dict(
    customer_paid: Decimal,
    merchant_net: Decimal,
    platform_net: Decimal,
    agent_net: Decimal,
    rider_net: Decimal,
    tax_amount: Decimal,
    decimals: int,
) -> dict[str, str]:
    return {
        "customer_paid": fmt_money(customer_paid, decimals),
        "merchant_net": fmt_money(merchant_net, decimals),
        "platform_net": fmt_money(platform_net, decimals),
        "agent_net": fmt_money(agent_net, decimals),
        "rider_net": fmt_money(rider_net, decimals),
        "tax_amount": fmt_money(tax_amount, decimals),
    }


def _settle_completion(conn, order_row, payload: dict) -> tuple[int, dict]:
    order_id = order_row["order_id"]
    event_id = str(payload.get("event_id") or f"CMP_{order_id}").strip()
    rider_id = str(payload.get("rider_id") or order_row["rider_id"] or "").strip() or None
    completed_at = normalize_iso(payload.get("completed_at")) or order_row["ordered_at"]
    recorded_at = normalize_iso(payload.get("recorded_at")) or completed_at

    rule = resolve_rule(conn, order_row["country"], completed_at)
    if rule is None:
        rule = resolve_rule(conn, order_row["country"], order_row["ordered_at"])
    if rule is None:
        return 400, {"ok": False, "error": "ACTIVE_RULE_NOT_FOUND"}

    decimals = rule["currency_decimals"]
    ccy = rule["settlement_currency"]
    lines = [dict(r) for r in conn.execute(
        "SELECT line_id, sku, category, unit_price, qty, line_amount FROM order_lines WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()]
    coupons = json_loads(order_row["coupons_json"], []) or []
    line_m_disc, tot_disc, tot_p_sub, tot_a_sub, tot_m_disc = allocate_merchant_discounts_to_lines(
        lines, coupons, decimals
    )

    tax_charged_raw = parse_decimal(order_row["tax_charged_raw"], None)
    goods_gross_eff, goods_net_eff, tax_amount, tax_breakdown = compute_tax_and_goods(
        lines, rule, tax_charged_raw=tax_charged_raw, retain_ratio=ONE,
        line_merchant_discounts=line_m_disc,
    )

    # Commission base mode
    ext = rule.get("ext_config") or {}
    if str(ext.get("commission_base_mode") or "").upper() == "GROSS_EX_TAX":
        _, comm_base, _, _ = compute_tax_and_goods(lines, rule, tax_charged_raw=tax_charged_raw, retain_ratio=ONE)
    else:
        comm_base = goods_net_eff

    delivery = json_loads(order_row["delivery_pricing_json"], {}) or {}
    rider_info = get_rider_info(conn, rider_id, at=completed_at)
    rider_tier = rider_info["tier"] if rider_info else "STANDARD"
    cust_deliv_fee, rider_net = _compute_rider_payout(delivery, rider_tier, rule, include_extras=True)

    period = period_of(completed_at)
    merchant_id = order_row["merchant_id"]
    agent_id = order_row["agent_id"]

    contract = resolve_effective_contract(conn, order_row["store_id"], merchant_id, completed_at)
    tiers = contract["commission_tiers"] if contract and contract.get("commission_tiers") else rule["commission_tiers"]
    delay_days = int(contract["settlement_delay_days"]) if (contract and contract.get("settlement_delay_days") is not None) else int(rule["settlement_delay_days"])
    contract_id_used = contract["contract_id"] if contract else None

    cum_gmv = _monthly_completed_gmv(conn, merchant_id, period, exclude_order_id=order_id)
    platform_comm, agent_comm = compute_progressive_commission(tiers, cum_gmv, comm_base, decimals)

    merchant_net = quantize_money(goods_net_eff - platform_comm - agent_comm, decimals)
    agent_net = quantize_money(agent_comm - tot_a_sub, decimals)
    platform_net = quantize_money(platform_comm - tot_p_sub + (cust_deliv_fee - rider_net), decimals)

    customer_paid = quantize_money(
        parse_decimal(order_row["customer_paid_raw"], goods_gross_eff - tot_p_sub - tot_a_sub + cust_deliv_fee) or ZERO,
        decimals,
    )
    # Guarantee exact 5-party conservation
    diff = quantize_money(customer_paid - (merchant_net + platform_net + agent_net + rider_net + tax_amount), decimals)
    if diff != ZERO:
        platform_net = quantize_money(platform_net + diff, decimals)

    fx_rate_raw = parse_decimal(order_row["fx_rate_raw"], ONE) or ONE
    fx_rate_used = fmt_rate(fx_rate_raw, 4)

    conn.execute(
        """
        UPDATE orders SET
            rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate_used = ?,
            customer_paid_net = ?,
            goods_gross = ?,
            goods_net = ?,
            effective_goods_net = ?,
            tax_amount = ?,
            tax_breakdown_json = ?,
            merchant_net = ?,
            platform_net = ?,
            agent_net = ?,
            rider_net = ?,
            platform_comm_booked = ?,
            agent_comm_booked = ?,
            coupon_discount_total = ?,
            coupon_platform_share = ?,
            coupon_agent_share = ?,
            coupon_merchant_share = ?,
            contract_id_used = ?,
            cust_delivery_fee = ?,
            rider_payout_booked = ?,
            rule_id_used = ?,
            status = 'COMPLETED',
            funds_stage = 'PENDING',
            period = ?,
            completed_at = ?,
            settled_at = ?,
            settled_recorded_at = ?,
            settlement_delay_days = ?
        WHERE order_id = ?
        """,
        (
            rider_id, ccy, decimals, fx_rate_used,
            fmt_money(customer_paid, decimals),
            fmt_money(goods_gross_eff, decimals),
            fmt_money(goods_net_eff, decimals),
            fmt_money(comm_base, decimals),
            fmt_money(tax_amount, decimals),
            json_dumps({k: fmt_money(v, decimals) for k, v in tax_breakdown.items()}),
            fmt_money(merchant_net, decimals),
            fmt_money(platform_net, decimals),
            fmt_money(agent_net, decimals),
            fmt_money(rider_net, decimals),
            fmt_money(platform_comm, decimals),
            fmt_money(agent_comm, decimals),
            fmt_money(tot_disc, decimals),
            fmt_money(tot_p_sub, decimals),
            fmt_money(tot_a_sub, decimals),
            fmt_money(tot_m_disc, decimals),
            contract_id_used,
            fmt_money(cust_deliv_fee, decimals),
            fmt_money(rider_net, decimals),
            rule["rule_id"],
            period, completed_at, completed_at, recorded_at,
            delay_days,
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid,
        occurred_at=completed_at,
        recorded_at=recorded_at,
        explanation="Order completion settlement",
    )

    splits = _make_splits_dict(customer_paid, merchant_net, platform_net, agent_net, rider_net, tax_amount, decimals)
    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": ccy,
        "splits": splits,
    }
    conn.execute(
        "INSERT OR REPLACE INTO processed_events(event_id, event_type, entity_id, response_json, recorded_at) VALUES (?, 'COMPLETE', ?, ?, ?)",
        (event_id, order_id, json_dumps(resp), recorded_at),
    )

    # Flush any out-of-order staged refunds
    flush_pending_refunds(conn, order_id)
    return 200, resp


def _settle_cancel(conn, order_row, payload: dict) -> tuple[int, dict]:
    order_id = order_row["order_id"]
    event_id = str(payload.get("event_id") or f"CAN_{order_id}").strip()
    stage = str(payload.get("stage") or "BEFORE_ACCEPT").strip().upper()
    fault_party = str(payload.get("fault_party") or "PLATFORM").strip().upper()
    if stage not in ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"):
        return 400, {"ok": False, "error": "INVALID_CANCEL_STAGE"}
    if fault_party not in ("CUSTOMER", "MERCHANT", "PLATFORM"):
        return 400, {"ok": False, "error": "INVALID_FAULT_PARTY"}

    cancelled_at = normalize_iso(payload.get("cancelled_at")) or order_row["ordered_at"]
    recorded_at = normalize_iso(payload.get("recorded_at")) or cancelled_at

    rule = resolve_rule(conn, order_row["country"], cancelled_at)
    if rule is None:
        rule = resolve_rule(conn, order_row["country"], order_row["ordered_at"])
    if rule is None:
        return 400, {"ok": False, "error": "ACTIVE_RULE_NOT_FOUND"}

    decimals = rule["currency_decimals"]
    ccy = rule["settlement_currency"]
    period = period_of(cancelled_at)
    merchant_id = order_row["merchant_id"]
    agent_id = order_row["agent_id"]
    rider_id = order_row["rider_id"]

    contract = resolve_effective_contract(conn, order_row["store_id"], merchant_id, cancelled_at)
    tiers = contract["commission_tiers"] if contract and contract.get("commission_tiers") else rule["commission_tiers"]
    delay_days = int(contract["settlement_delay_days"]) if (contract and contract.get("settlement_delay_days") is not None) else int(rule["settlement_delay_days"])

    z = quantize_money(ZERO, decimals)
    goods_gross = z
    goods_net = z
    tax_amount = z
    tax_breakdown: dict[str, Decimal] = {}
    merchant_net = z
    platform_net = z
    agent_net = z
    rider_net = z
    customer_paid = z

    delivery = json_loads(order_row["delivery_pricing_json"], {}) or {}

    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        if stage == "BEFORE_ACCEPT":
            release_order_coupons(conn, order_id)
    elif fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            _, rider_base = _compute_rider_payout(delivery, "STANDARD", rule, include_extras=False)
            rider_net = rider_base
            merchant_net = quantize_money(-rider_base, decimals)
            customer_paid = z
    elif fault_party == "CUSTOMER":
        lines = [dict(r) for r in conn.execute(
            "SELECT line_id, sku, category, unit_price, qty, line_amount FROM order_lines WHERE order_id = ? ORDER BY seq ASC",
            (order_id,),
        ).fetchall()]
        tax_charged_raw = parse_decimal(order_row["tax_charged_raw"], None)
        if stage == "PREPARING":
            retain_ratio = Decimal("0.30")
            goods_gross, goods_net, tax_amount, tax_breakdown = compute_tax_and_goods(
                lines, rule, tax_charged_raw=tax_charged_raw, retain_ratio=retain_ratio
            )
            cum_gmv = _monthly_completed_gmv(conn, merchant_id, period, exclude_order_id=order_id)
            platform_comm, agent_net = compute_progressive_commission(tiers, cum_gmv, goods_net, decimals)
            merchant_net = quantize_money(goods_net - platform_comm - agent_net, decimals)
            platform_net = platform_comm
            rider_net = z
            customer_paid = quantize_money(goods_gross, decimals)
        elif stage == "RIDER_PICKED_UP":
            retain_ratio = Decimal("0.50")
            goods_gross, goods_net, tax_amount, tax_breakdown = compute_tax_and_goods(
                lines, rule, tax_charged_raw=tax_charged_raw, retain_ratio=retain_ratio
            )
            rider_info = get_rider_info(conn, rider_id, at=cancelled_at)
            rider_tier = rider_info["tier"] if rider_info else "STANDARD"
            cust_deliv_fee, rider_net = _compute_rider_payout(delivery, rider_tier, rule, include_extras=True)
            cum_gmv = _monthly_completed_gmv(conn, merchant_id, period, exclude_order_id=order_id)
            platform_comm, agent_net = compute_progressive_commission(tiers, cum_gmv, goods_net, decimals)
            merchant_net = quantize_money(goods_net - platform_comm - agent_net, decimals)
            platform_net = quantize_money(platform_comm + (cust_deliv_fee - rider_net), decimals)
            customer_paid = quantize_money(goods_gross + cust_deliv_fee, decimals)

    funds_stage = "RELEASED" if (
        merchant_net == ZERO and platform_net == ZERO and agent_net == ZERO
        and rider_net == ZERO and tax_amount == ZERO and customer_paid == ZERO
    ) else "PENDING"

    fx_rate_raw = parse_decimal(order_row["fx_rate_raw"], ONE) or ONE
    fx_rate_used = fmt_rate(fx_rate_raw, 4)

    conn.execute(
        """
        UPDATE orders SET
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate_used = ?,
            customer_paid_net = ?,
            goods_gross = ?,
            goods_net = ?,
            tax_amount = ?,
            tax_breakdown_json = ?,
            merchant_net = ?,
            platform_net = ?,
            agent_net = ?,
            rider_net = ?,
            rule_id_used = ?,
            status = 'CANCELLED',
            funds_stage = ?,
            period = ?,
            cancelled_at = ?,
            cancel_stage = ?,
            fault_party = ?,
            settled_at = ?,
            settled_recorded_at = ?,
            settlement_delay_days = ?
        WHERE order_id = ?
        """,
        (
            ccy, decimals, fx_rate_used,
            fmt_money(customer_paid, decimals),
            fmt_money(goods_gross, decimals),
            fmt_money(goods_net, decimals),
            fmt_money(tax_amount, decimals),
            json_dumps({k: fmt_money(v, decimals) for k, v in tax_breakdown.items()}),
            fmt_money(merchant_net, decimals),
            fmt_money(platform_net, decimals),
            fmt_money(agent_net, decimals),
            fmt_money(rider_net, decimals),
            rule["rule_id"],
            funds_stage,
            period, cancelled_at, stage, fault_party,
            cancelled_at, recorded_at,
            delay_days,
            order_id,
        ),
    )

    if funds_stage == "PENDING":
        append_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="CANCEL_SETTLEMENT",
            period=period,
            currency=ccy,
            currency_decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            merchant_delta=merchant_net,
            platform_delta=platform_net,
            agent_delta=agent_net,
            rider_delta=rider_net,
            tax_delta=tax_amount,
            customer_cash_delta=customer_paid,
            occurred_at=cancelled_at,
            recorded_at=recorded_at,
            explanation=f"Order cancel settlement ({stage}, fault={fault_party})",
        )

    splits = _make_splits_dict(customer_paid, merchant_net, platform_net, agent_net, rider_net, tax_amount, decimals)
    resp = {
        "ok": True,
        "order_id": order_id,
        "status": "CANCELLED",
        "splits": splits,
    }
    conn.execute(
        "INSERT OR REPLACE INTO processed_events(event_id, event_type, entity_id, response_json, recorded_at) VALUES (?, 'CANCEL', ?, ?, ?)",
        (event_id, order_id, json_dumps(resp), recorded_at),
    )
    return 200, resp


def create_order(conn, payload: dict) -> tuple[int, dict]:
    order_id = str(payload.get("order_id") or "").strip()
    event_id = str(payload.get("event_id") or f"ORD_{order_id}").strip()
    country = str(payload.get("country") or "").strip().upper()
    store_id = str(payload.get("store_id") or "").strip()
    rider_id = str(payload.get("rider_id") or "").strip() or None
    order_currency = str(payload.get("order_currency") or "EUR").strip().upper()
    ordered_at = normalize_iso(payload.get("ordered_at")) or "2026-01-01T00:00:00Z"
    recorded_at = normalize_iso(payload.get("recorded_at")) or ordered_at

    if not order_id or not country or not store_id:
        return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD"}

    existing = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": existing["status"]}
    ev = conn.execute("SELECT event_id FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if ev:
        return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "CREATED"}

    try:
        customer_paid = parse_decimal(payload.get("customer_paid"), None)
        if customer_paid is None or customer_paid < ZERO:
            return 400, {"ok": False, "error": "INVALID_CUSTOMER_PAID"}
        lines = payload.get("lines") or []
        parsed_lines = []
        goods_total = ZERO
        for idx, ln in enumerate(lines):
            up = parse_decimal(ln.get("unit_price"), None)
            qty = int(ln.get("qty", 1))
            if up is None or up < ZERO or qty <= 0:
                return 400, {"ok": False, "error": "INVALID_ORDER_LINE"}
            line_amt = up * Decimal(qty)
            goods_total += line_amt
            parsed_lines.append((
                str(ln.get("line_id") or f"L{idx+1}"),
                str(ln.get("sku") or ""),
                str(ln.get("category") or "DEFAULT").upper(),
                str(up),
                qty,
                str(line_amt),
            ))
        delivery = payload.get("delivery_pricing") or {}
        for k in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
            v = parse_decimal(delivery.get(k), ZERO)
            if v is None or v < ZERO:
                return 400, {"ok": False, "error": f"INVALID_{k.upper()}"}
    except (ValueError, TypeError):
        return 400, {"ok": False, "error": "INVALID_NUMERIC_VALUE"}

    st_status = get_store_status(conn, store_id, at=ordered_at)
    if st_status in ("PAUSED", "CLOSED"):
        return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "store_status": st_status}

    # Reserve bound coupons & campaign budgets atomically inside BEGIN IMMEDIATE
    decimals = 0 if order_currency in ("JPY", "KRW", "VND") else 2
    rule_hint = resolve_rule(conn, country, ordered_at)
    if rule_hint:
        decimals = rule_hint["currency_decimals"]
        settle_ccy = rule_hint["settlement_currency"]
    else:
        settle_ccy = order_currency
    fx_rate = payload.get("fx_rate")
    if fx_rate is None and order_currency != settle_ccy:
        from fx import lookup_fx_rate
        fx_info = lookup_fx_rate(conn, order_currency, settle_ccy, ordered_at[:10])
        if fx_info is None:
            return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
        fx_rate = str(fx_info["rate"])
    raw_coupons = payload.get("coupons") or []
    ok, c_status, c_err, resolved_coupons = reserve_order_coupons(
        conn, order_id, raw_coupons, goods_total, ordered_at, recorded_at, decimals
    )
    if not ok:
        return c_status, c_err or {"ok": False, "error": "COUPON_ERROR"}

    merchant_id, agent_id = get_store_attribution(conn, store_id, at=ordered_at)
    tax_charged = payload.get("tax_charged")

    conn.execute(
        """
        INSERT INTO orders(
            order_id, event_id, channel, country, store_id, merchant_id, agent_id, rider_id,
            order_currency, currency_decimals, fx_rate_raw, tax_charged_raw, coupons_json,
            delivery_pricing_json, customer_paid_raw, status, funds_stage,
            ordered_at, recorded_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'UNSETTLED', ?, ?, ?)
        """,
        (
            order_id, event_id, str(payload.get("channel") or "APP"), country, store_id,
            merchant_id, agent_id, rider_id, order_currency, decimals,
            str(fx_rate) if fx_rate is not None else None,
            str(tax_charged) if tax_charged is not None else None,
            json_dumps(resolved_coupons),
            json_dumps(delivery),
            str(customer_paid),
            ordered_at, recorded_at,
            json_dumps(payload),
        ),
    )

    for line_id, sku, cat, up_s, qty, amt_s in parsed_lines:
        conn.execute(
            """
            INSERT INTO order_lines(order_id, line_id, sku, category, unit_price, qty, line_amount)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, line_id, sku, cat, up_s, qty, amt_s),
        )

    conn.execute(
        "INSERT OR REPLACE INTO processed_events(event_id, event_type, entity_id, response_json, recorded_at) VALUES (?, 'CREATE', ?, ?, ?)",
        (event_id, order_id, json_dumps({"ok": True, "order_id": order_id, "status": "CREATED"}), recorded_at),
    )

    pending = conn.execute(
        "SELECT seq, event_id, event_type, payload_json FROM pending_events WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    final_status = "CREATED"
    for p in pending:
        p_payload = json_loads(p["payload_json"], {}) or {}
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if ord_row["status"] == "CREATED":
            if p["event_type"] == "COMPLETE":
                st, r = _settle_completion(conn, ord_row, p_payload)
                if st == 200:
                    final_status = r["status"]
            elif p["event_type"] == "CANCEL":
                st, r = _settle_cancel(conn, ord_row, p_payload)
                if st == 200:
                    final_status = r["status"]
        conn.execute("DELETE FROM pending_events WHERE seq = ?", (p["seq"],))

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": final_status,
    }


def complete_order(conn, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or f"CMP_{order_id}").strip()
    recorded_at = normalize_iso(payload.get("recorded_at")) or "2026-01-01T00:00:00Z"

    ev = conn.execute("SELECT response_json FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if ev and ev["response_json"]:
        resp = json_loads(ev["response_json"], {}) or {}
        resp["duplicate"] = True
        return 200, resp

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        conn.execute(
            "INSERT OR IGNORE INTO pending_events(order_id, event_id, event_type, payload_json, recorded_at) VALUES (?, ?, 'COMPLETE', ?, ?)",
            (order_id, event_id, json_dumps(payload), recorded_at),
        )
        return 202, {"ok": True, "order_id": order_id, "status": "PENDING_CREATE"}

    if order_row["status"] == "COMPLETED":
        decimals = int(order_row["currency_decimals"])
        splits = _make_splits_dict(
            parse_decimal(order_row["customer_paid_net"], ZERO) or ZERO,
            parse_decimal(order_row["merchant_net"], ZERO) or ZERO,
            parse_decimal(order_row["platform_net"], ZERO) or ZERO,
            parse_decimal(order_row["agent_net"], ZERO) or ZERO,
            parse_decimal(order_row["rider_net"], ZERO) or ZERO,
            parse_decimal(order_row["tax_amount"], ZERO) or ZERO,
            decimals,
        )
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": order_row["settlement_currency"],
            "splits": splits,
        }
    if order_row["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

    return _settle_completion(conn, order_row, payload)


def cancel_order(conn, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or f"CAN_{order_id}").strip()
    recorded_at = normalize_iso(payload.get("recorded_at")) or "2026-01-01T00:00:00Z"

    ev = conn.execute("SELECT response_json FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if ev and ev["response_json"]:
        resp = json_loads(ev["response_json"], {}) or {}
        resp["duplicate"] = True
        return 200, resp

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        conn.execute(
            "INSERT OR IGNORE INTO pending_events(order_id, event_id, event_type, payload_json, recorded_at) VALUES (?, ?, 'CANCEL', ?, ?)",
            (order_id, event_id, json_dumps(payload), recorded_at),
        )
        return 202, {"ok": True, "order_id": order_id, "status": "PENDING_CREATE"}

    if order_row["status"] == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED"}
    if order_row["status"] == "CANCELLED":
        decimals = int(order_row["currency_decimals"])
        splits = _make_splits_dict(
            parse_decimal(order_row["customer_paid_net"], ZERO) or ZERO,
            parse_decimal(order_row["merchant_net"], ZERO) or ZERO,
            parse_decimal(order_row["platform_net"], ZERO) or ZERO,
            parse_decimal(order_row["agent_net"], ZERO) or ZERO,
            parse_decimal(order_row["rider_net"], ZERO) or ZERO,
            parse_decimal(order_row["tax_amount"], ZERO) or ZERO,
            decimals,
        )
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "splits": splits,
        }

    return _settle_cancel(conn, order_row, payload)


def release_settlements(conn, payload: dict) -> tuple[int, dict]:
    release_id = str(payload.get("release_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    release_until = normalize_iso(payload.get("release_until"))
    recorded_at = normalize_iso(payload.get("recorded_at")) or release_until
    if not release_id or not release_until:
        return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}

    existing = conn.execute(
        "SELECT released_orders_count FROM settlement_releases WHERE release_id = ?",
        (release_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": int(existing["released_orders_count"]),
            "duplicate": True,
        }

    if country:
        rows = conn.execute(
            """
            SELECT order_id, settled_at, settlement_delay_days
            FROM orders
            WHERE country = ? AND funds_stage = 'PENDING' AND status IN ('COMPLETED', 'CANCELLED')
            """,
            (country,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT order_id, settled_at, settlement_delay_days
            FROM orders
            WHERE funds_stage = 'PENDING' AND status IN ('COMPLETED', 'CANCELLED')
            """
        ).fetchall()

    to_release: list[str] = []
    for r in rows:
        sat = r["settled_at"]
        if not sat:
            continue
        due = add_days_iso(sat, int(r["settlement_delay_days"]))
        if due <= release_until:
            to_release.append(r["order_id"])

    for oid in to_release:
        conn.execute(
            """
            UPDATE orders SET funds_stage = 'RELEASED', release_id = ?, released_at = ?, released_recorded_at = ?
            WHERE order_id = ?
            """,
            (release_id, release_until, recorded_at, oid),
        )

    conn.execute(
        """
        INSERT INTO settlement_releases(release_id, country, release_until, released_orders_count, recorded_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (release_id, country or "ALL", release_until, len(to_release), recorded_at),
    )
    return 200, {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": len(to_release),
    }


def explain_order(conn, order_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

    target_entity = order_row["merchant_id"] or order_row["store_id"]
    if actor_id != "HQ":
        allowed = (
            is_authorized_for_entity(conn, actor_id, target_entity, as_of=as_of)
            or (order_row["store_id"] and is_authorized_for_entity(conn, actor_id, order_row["store_id"], as_of=as_of))
            or (order_row["rider_id"] and actor_id == order_row["rider_id"])
        )
        if not allowed:
            return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(order_row["currency_decimals"])
    cur_merch, cur_agent = get_store_attribution(conn, order_row["store_id"], as_of=as_of)

    if as_of:
        entries = conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id = ? AND recorded_at <= ? ORDER BY seq ASC",
            (order_id, as_of),
        ).fetchall()
    else:
        entries = conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq ASC",
            (order_id,),
        ).fetchall()

    m_sum = p_sum = a_sum = r_sum = t_sum = c_sum = ZERO
    for e in entries:
        m_sum += parse_decimal(e["merchant_delta"], ZERO) or ZERO
        p_sum += parse_decimal(e["platform_delta"], ZERO) or ZERO
        a_sum += parse_decimal(e["agent_delta"], ZERO) or ZERO
        r_sum += parse_decimal(e["rider_delta"], ZERO) or ZERO
        t_sum += parse_decimal(e["tax_delta"], ZERO) or ZERO
        c_sum += parse_decimal(e["customer_cash_delta"], ZERO) or ZERO

    funds_stage = order_row["funds_stage"]
    if as_of and funds_stage == "RELEASED" and order_row["released_recorded_at"]:
        if order_row["released_recorded_at"] > as_of:
            funds_stage = "PENDING"

    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": order_row["status"],
        "funds_stage": funds_stage,
        "as_of": as_of,
        "settlement_currency": order_row["settlement_currency"] or order_row["order_currency"],
        "fx_rate_used": order_row["fx_rate_used"] or "1.0000",
        "rule_id_used": order_row["rule_id_used"],
        "attribution": {
            "store_id": order_row["store_id"],
            "merchant_id_at_occurrence": order_row["orig_merchant_id"] or order_row["merchant_id"],
            "agent_id_at_occurrence": order_row["orig_agent_id"] or order_row["agent_id"],
            "current_merchant_id": cur_merch,
            "current_agent_id": cur_agent,
        },
        "tax_breakdown": json_loads(order_row["tax_breakdown_json"], {}) or {},
        "net_splits": _make_splits_dict(c_sum, m_sum, p_sum, a_sum, r_sum, t_sum, decimals),
        "ledger_entries": [format_ledger_entry(e) for e in entries],
    }
