# -*- coding: utf-8 -*-
"""两阶段订单生命周期（创建/完单/分阶段取消）、联合券核算、超额累进抽成与账本解释服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from campaign_service import release_order_coupons, resolve_and_reserve_coupons
from contract_service import compute_progressive_commission, resolve_effective_terms
from db import check_stage_fault
from fx_service import lookup_mid_rate
from ledger_service import record_ledger_entry
from money import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ONE,
    ValidationError,
    ZERO,
    add_days_sortable,
    extract_period,
    fmt_amount,
    fmt_rate,
    quantize_amount,
    to_decimal,
    to_optional_decimal,
    to_sortable_ts,
)
from org_service import (
    get_org_snapshot,
    get_rider_profile,
    get_store_status,
    is_ancestor_or_self,
    resolve_store_attribution,
)
from refund_service import drain_pending_refunds
from rule_service import (
    compute_tax_for_lines,
    get_active_rule,
    get_gold_rider_bonus_rate,
    get_rule_by_id,
)

VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}


def _get_merchant_monthly_gmv(
    conn: sqlite3.Connection,
    merchant_id: str,
    period: str,
    country: str,
) -> Decimal:
    """计算商家当月已完成且未退的有效不含税商品成交额（兼容第 1 轮历史老订单）。"""
    rows = conn.execute(
        """
        SELECT order_id, item_net_settled, commission_base_settled FROM orders
        WHERE merchant_id_at_occurrence = ?
          AND country = ?
          AND status = 'COMPLETED'
          AND settle_period = ?
        """,
        (merchant_id, country, period),
    ).fetchall()
    total = ZERO
    for r in rows:
        base = Decimal(
            r["commission_base_settled"]
            if r["commission_base_settled"] is not None
            else r["item_net_settled"]
        )
        ref_rows = conn.execute(
            "SELECT gmv_reversed FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
            (r["order_id"],),
        ).fetchall()
        rev = sum((Decimal(rr["gmv_reversed"]) for rr in ref_rows), ZERO)
        total += max(ZERO, base - rev)
    return total


def _compute_order_splits(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row,
    rule: dict,
    *,
    rider_id: str | None,
    occurred_at_raw: str,
    mode: str,
    cancel_stage: str | None = None,
    fault_party: str | None = None,
) -> tuple[dict[str, Decimal], dict[str, Decimal], dict[str, Decimal]]:
    """计算完单或取消场景下的五方分账、品类税明细及佣金/GMV/券拆分元数据。"""
    decimals = int(order_row["currency_decimals"])
    fx_rate = Decimal(order_row["fx_rate_used"])
    lines = json.loads(order_row["lines_json"] or "[]")
    delivery = json.loads(order_row["delivery_pricing_json"] or "{}")
    resolved_coupons = json.loads(order_row["resolved_coupons_json"] or "[]")
    explicit_tax = Decimal(order_row["tax_charged"]) if order_row["tax_charged"] is not None else None

    cust_delivery_fee = quantize_amount(
        to_optional_decimal(delivery.get("customer_delivery_fee"), "customer_delivery_fee") * fx_rate,
        decimals,
    )
    rider_base_fee = quantize_amount(
        to_optional_decimal(delivery.get("rider_base_fee"), "rider_base_fee") * fx_rate,
        decimals,
    )
    distance_surcharge = quantize_amount(
        to_optional_decimal(delivery.get("distance_surcharge"), "distance_surcharge") * fx_rate,
        decimals,
    )
    weather_surcharge = quantize_amount(
        to_optional_decimal(delivery.get("weather_surcharge"), "weather_surcharge") * fx_rate,
        decimals,
    )
    night_surcharge = quantize_amount(
        to_optional_decimal(delivery.get("night_surcharge"), "night_surcharge") * fx_rate,
        decimals,
    )

    rider_prof = get_rider_profile(conn, rider_id, at=occurred_at_raw)
    gold_bonus = ZERO
    if rider_prof.get("tier") == "GOLD":
        bonus_rate = get_gold_rider_bonus_rate(rule)
        gold_bonus = quantize_amount(rider_base_fee * bonus_rate, decimals)

    full_rider_income = rider_base_fee + distance_surcharge + weather_surcharge + night_surcharge + gold_bonus

    total_m_cpn = sum((Decimal(c.get("merchant_share") or "0") for c in resolved_coupons), ZERO)
    total_p_cpn = sum((Decimal(c.get("platform_share") or "0") for c in resolved_coupons), ZERO)
    total_a_cpn = sum((Decimal(c.get("agent_share") or "0") for c in resolved_coupons), ZERO)

    empty_meta = {
        "item_net": ZERO,
        "commission_base": ZERO,
        "platform_comm": ZERO,
        "agent_comm": ZERO,
        "merchant_coupon": ZERO,
        "platform_coupon": ZERO,
        "agent_coupon": ZERO,
        "cust_delivery": ZERO,
        "rider_net": ZERO,
        "tax_amount": ZERO,
        "customer_paid": ZERO,
    }

    if mode == "CANCEL":
        if (
            cancel_stage == "BEFORE_ACCEPT"
            or fault_party == "PLATFORM"
            or (fault_party == "MERCHANT" and cancel_stage != "RIDER_PICKED_UP")
        ):
            zero_splits = {
                "customer_paid": ZERO,
                "merchant_net": ZERO,
                "platform_net": ZERO,
                "agent_net": ZERO,
                "rider_net": ZERO,
                "tax_amount": ZERO,
            }
            return zero_splits, {}, empty_meta

        if fault_party == "MERCHANT" and cancel_stage == "RIDER_PICKED_UP":
            splits = {
                "customer_paid": ZERO,
                "merchant_net": -rider_base_fee,
                "platform_net": ZERO,
                "agent_net": ZERO,
                "rider_net": rider_base_fee,
                "tax_amount": ZERO,
            }
            meta = dict(empty_meta)
            meta["rider_net"] = rider_base_fee
            return splits, {}, meta

        if fault_party == "CUSTOMER" and cancel_stage == "PREPARING":
            item_ratio = Decimal("0.30")
            retained_delivery = ZERO
            rider_net = ZERO
        elif fault_party == "CUSTOMER" and cancel_stage == "RIDER_PICKED_UP":
            item_ratio = Decimal("0.50")
            retained_delivery = cust_delivery_fee
            rider_net = full_rider_income
        else:
            raise ValidationError(f"Unsupported cancel combination: stage={cancel_stage}, fault={fault_party}")
    else:
        item_ratio = ONE
        retained_delivery = cust_delivery_fee
        rider_net = full_rider_income

    item_net, tax_amount, tax_breakdown = compute_tax_for_lines(
        lines,
        rule,
        decimals,
        ratio=item_ratio,
        explicit_tax_charged=explicit_tax,
        fx_rate=fx_rate,
        resolved_coupons=resolved_coupons,
    )

    # 抽成基数模式：默认按扣除商家自担券后的不含税商品净额，支持 GROSS_EX_TAX 覆盖
    ext = rule.get("ext_config") or {}
    if ext.get("commission_base_mode") == "GROSS_EX_TAX" and resolved_coupons:
        gross_ex_tax, _, _ = compute_tax_for_lines(
            lines,
            rule,
            decimals,
            ratio=item_ratio,
            explicit_tax_charged=explicit_tax,
            fx_rate=fx_rate,
            resolved_coupons=[],
        )
        commission_base = gross_ex_tax
    else:
        commission_base = item_net

    period = extract_period(occurred_at_raw)
    cum_gmv = _get_merchant_monthly_gmv(
        conn,
        order_row["merchant_id_at_occurrence"],
        period,
        order_row["country"],
    )
    tiers, _ = resolve_effective_terms(
        conn,
        rule,
        order_row["merchant_id_at_occurrence"],
        order_row["store_id"],
        at=occurred_at_raw,
    )
    platform_commission, agent_commission = compute_progressive_commission(
        tiers, cum_gmv, commission_base, decimals
    )

    p_cpn_eff = quantize_amount(total_p_cpn * item_ratio, decimals)
    a_cpn_eff = quantize_amount(total_a_cpn * item_ratio, decimals)
    m_cpn_eff = quantize_amount(total_m_cpn * item_ratio, decimals)

    platform_net = platform_commission - p_cpn_eff + (retained_delivery - rider_net)
    agent_net = agent_commission - a_cpn_eff

    customer_paid_retained = item_net + tax_amount - p_cpn_eff - a_cpn_eff + retained_delivery
    # 由商家净得吸收极微小舍入残差，确保五方之和严格等于顾客实付现金变动
    merchant_net = customer_paid_retained - tax_amount - platform_net - agent_net - rider_net

    splits = {
        "customer_paid": customer_paid_retained,
        "merchant_net": merchant_net,
        "platform_net": platform_net,
        "agent_net": agent_net,
        "rider_net": rider_net,
        "tax_amount": tax_amount,
    }
    meta = {
        "item_net": item_net,
        "commission_base": commission_base,
        "platform_comm": platform_commission,
        "agent_comm": agent_commission,
        "merchant_coupon": m_cpn_eff,
        "platform_coupon": p_cpn_eff,
        "agent_coupon": a_cpn_eff,
        "cust_delivery": retained_delivery,
        "rider_net": rider_net,
        "tax_amount": tax_amount,
        "customer_paid": customer_paid_retained,
    }
    return splits, tax_breakdown, meta


def _format_splits(splits: dict[str, Decimal], decimals: int) -> dict[str, str]:
    return {k: fmt_amount(v, decimals) for k, v in splits.items()}


def _sum_order_ledger_splits(conn: sqlite3.Connection, order_id: str, decimals: int) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
        FROM ledger_entries WHERE order_id = ?
        """,
        (order_id,),
    ).fetchall()
    totals = {
        "customer_paid": ZERO,
        "merchant_net": ZERO,
        "platform_net": ZERO,
        "agent_net": ZERO,
        "rider_net": ZERO,
        "tax_amount": ZERO,
    }
    for r in rows:
        totals["customer_paid"] += Decimal(r["customer_cash_delta"])
        totals["merchant_net"] += Decimal(r["merchant_delta"])
        totals["platform_net"] += Decimal(r["platform_delta"])
        totals["agent_net"] += Decimal(r["agent_delta"])
        totals["rider_net"] += Decimal(r["rider_delta"])
        totals["tax_amount"] += Decimal(r["tax_delta"])
    return _format_splits(totals, decimals)


def _apply_complete(conn: sqlite3.Connection, order_row: sqlite3.Row, payload: dict) -> dict:
    order_id = order_row["order_id"]
    decimals = int(order_row["currency_decimals"])
    event_id = str(payload.get("event_id") or "").strip()
    rider_id = payload.get("rider_id") or order_row["rider_id"]
    completed_at_raw = str(payload.get("completed_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or completed_at_raw).strip()

    if not event_id or not completed_at_raw:
        raise ValidationError("Missing required complete fields")

    if order_row["status"] == "COMPLETED":
        return {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": order_row["settlement_currency"],
            "splits": _sum_order_ledger_splits(conn, order_id, decimals),
        }
    if order_row["status"] == "CANCELLED":
        raise ConflictError("ORDER_ALREADY_CANCELLED")

    rule = get_rule_by_id(conn, order_row["rule_id_used"])
    _, delay_days = resolve_effective_terms(
        conn,
        rule,
        order_row["merchant_id_at_occurrence"],
        order_row["store_id"],
        at=completed_at_raw,
    )
    splits, tax_breakdown, meta = _compute_order_splits(
        conn,
        order_row,
        rule,
        rider_id=rider_id,
        occurred_at_raw=completed_at_raw,
        mode="COMPLETE",
    )

    period = extract_period(completed_at_raw)
    settled_ts = to_sortable_ts(completed_at_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)
    release_eligible_at = add_days_sortable(completed_at_raw, delay_days)

    tax_bd_fmt = {cat: fmt_amount(val, decimals) for cat, val in tax_breakdown.items()}

    conn.execute(
        """
        UPDATE orders
        SET status = 'COMPLETED',
            rider_id = ?,
            funds_stage = 'PENDING',
            settled_at = ?,
            settled_at_raw = ?,
            settled_recorded_at = ?,
            settled_recorded_at_raw = ?,
            settle_event_id = ?,
            settle_period = ?,
            item_net_settled = ?,
            commission_base_settled = ?,
            platform_comm_settled = ?,
            agent_comm_settled = ?,
            merchant_coupon_share = ?,
            platform_coupon_share = ?,
            agent_coupon_share = ?,
            cust_delivery_settled = ?,
            rider_settled = ?,
            tax_settled_total = ?,
            customer_paid_settled = ?,
            tax_breakdown_json = ?,
            release_eligible_at = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            settled_ts,
            completed_at_raw,
            rec_ts,
            recorded_at_raw,
            event_id,
            period,
            fmt_amount(meta["item_net"], decimals),
            fmt_amount(meta["commission_base"], decimals),
            fmt_amount(meta["platform_comm"], decimals),
            fmt_amount(meta["agent_comm"], decimals),
            fmt_amount(meta["merchant_coupon"], decimals),
            fmt_amount(meta["platform_coupon"], decimals),
            fmt_amount(meta["agent_coupon"], decimals),
            fmt_amount(meta["cust_delivery"], decimals),
            fmt_amount(meta["rider_net"], decimals),
            fmt_amount(meta["tax_amount"], decimals),
            fmt_amount(meta["customer_paid"], decimals),
            json.dumps(tax_bd_fmt, ensure_ascii=False),
            release_eligible_at,
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    record_ledger_entry(
        conn,
        entry_id=f"LE_SET_{order_id}",
        order_id=order_id,
        entry_type="SETTLEMENT",
        period=period,
        currency=order_row["settlement_currency"],
        decimals=decimals,
        merchant_id=order_row["merchant_id_at_occurrence"],
        agent_id=order_row["agent_id_at_occurrence"],
        rider_id=rider_id,
        merchant_delta=splits["merchant_net"],
        platform_delta=splits["platform_net"],
        agent_delta=splits["agent_net"],
        rider_delta=splits["rider_net"],
        tax_delta=splits["tax_amount"],
        customer_cash_delta=splits["customer_paid"],
        occurred_at_raw=completed_at_raw,
        recorded_at_raw=recorded_at_raw,
        explanation="Order completion settlement",
        comm_platform_delta=meta["platform_comm"],
        comm_agent_delta=meta["agent_comm"],
        gmv_delta=meta["commission_base"],
        tax_breakdown=tax_breakdown,
        is_released_direct=0,
        country=order_row["country"],
    )

    # 完单落账后自动依序回冲早于完单到达的乱序售后退款
    drain_pending_refunds(conn, order_id)

    return {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": order_row["settlement_currency"],
        "splits": _format_splits(splits, decimals),
    }


def _apply_cancel(conn: sqlite3.Connection, order_row: sqlite3.Row, payload: dict) -> dict:
    order_id = order_row["order_id"]
    decimals = int(order_row["currency_decimals"])
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    cancelled_at_raw = str(payload.get("cancelled_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or cancelled_at_raw).strip()

    if not event_id or not cancelled_at_raw:
        raise ValidationError("Missing required cancel fields")
    if stage not in VALID_CANCEL_STAGES:
        raise ValidationError(f"Invalid cancel stage: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise ValidationError(f"Invalid fault_party: {fault_party}")

    if order_row["status"] == "CANCELLED":
        return {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "splits": _sum_order_ledger_splits(conn, order_id, decimals),
        }
    if order_row["status"] == "COMPLETED":
        raise ConflictError("ORDER_ALREADY_COMPLETED")

    rule = get_rule_by_id(conn, order_row["rule_id_used"])
    _, delay_days = resolve_effective_terms(
        conn,
        rule,
        order_row["merchant_id_at_occurrence"],
        order_row["store_id"],
        at=cancelled_at_raw,
    )
    rider_id = payload.get("rider_id") or order_row["rider_id"]
    splits, tax_breakdown, meta = _compute_order_splits(
        conn,
        order_row,
        rule,
        rider_id=rider_id,
        occurred_at_raw=cancelled_at_raw,
        mode="CANCEL",
        cancel_stage=stage,
        fault_party=fault_party,
    )

    # 若在 BEFORE_ACCEPT 全额无责取消，退回单次优惠券状态与活动预算池
    if stage == "BEFORE_ACCEPT":
        resolved_coupons = json.loads(order_row["resolved_coupons_json"] or "[]")
        release_order_coupons(conn, order_id, resolved_coupons, recorded_at_raw)

    has_nonzero = any(v != ZERO for v in splits.values())
    period = extract_period(cancelled_at_raw)
    settled_ts = to_sortable_ts(cancelled_at_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)
    funds_stage = "PENDING" if has_nonzero else "RELEASED"
    release_eligible_at = add_days_sortable(cancelled_at_raw, delay_days) if has_nonzero else None
    released_at = settled_ts if not has_nonzero else None
    released_rec_at = rec_ts if not has_nonzero else None

    tax_bd_fmt = {cat: fmt_amount(val, decimals) for cat, val in tax_breakdown.items()}

    conn.execute(
        """
        UPDATE orders
        SET status = 'CANCELLED',
            rider_id = ?,
            funds_stage = ?,
            settled_at = ?,
            settled_at_raw = ?,
            settled_recorded_at = ?,
            settled_recorded_at_raw = ?,
            settle_event_id = ?,
            settle_period = ?,
            item_net_settled = ?,
            commission_base_settled = ?,
            platform_comm_settled = ?,
            agent_comm_settled = ?,
            tax_breakdown_json = ?,
            release_eligible_at = ?,
            released_at = ?,
            released_recorded_at = ?,
            cancel_stage = ?,
            cancel_fault_party = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            funds_stage,
            settled_ts,
            cancelled_at_raw,
            rec_ts,
            recorded_at_raw,
            event_id,
            period,
            fmt_amount(meta["item_net"], decimals),
            fmt_amount(meta["commission_base"], decimals),
            fmt_amount(meta["platform_comm"], decimals),
            fmt_amount(meta["agent_comm"], decimals),
            json.dumps(tax_bd_fmt, ensure_ascii=False),
            release_eligible_at,
            released_at,
            released_rec_at,
            stage,
            fault_party,
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    if has_nonzero:
        record_ledger_entry(
            conn,
            entry_id=f"LE_CAN_{order_id}",
            order_id=order_id,
            entry_type="CANCEL_SETTLEMENT",
            period=period,
            currency=order_row["settlement_currency"],
            decimals=decimals,
            merchant_id=order_row["merchant_id_at_occurrence"],
            agent_id=order_row["agent_id_at_occurrence"],
            rider_id=rider_id,
            merchant_delta=splits["merchant_net"],
            platform_delta=splits["platform_net"],
            agent_delta=splits["agent_net"],
            rider_delta=splits["rider_net"],
            tax_delta=splits["tax_amount"],
            customer_cash_delta=splits["customer_paid"],
            occurred_at_raw=cancelled_at_raw,
            recorded_at_raw=recorded_at_raw,
            explanation=f"Order cancellation settlement ({stage}/{fault_party})",
            comm_platform_delta=meta["platform_comm"],
            comm_agent_delta=meta["agent_comm"],
            tax_breakdown=tax_breakdown,
            is_released_direct=0,
            country=order_row["country"],
        )

    return {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "splits": _format_splits(splits, decimals),
    }


def create_order(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip()
    channel = str(payload.get("channel") or "APP").strip()
    country = str(payload.get("country") or "").strip().upper()
    store_id = str(payload.get("store_id") or "").strip()
    rider_id = payload.get("rider_id")
    if rider_id is not None:
        rider_id = str(rider_id).strip() or None
    order_currency = str(payload.get("order_currency") or "").strip().upper()
    lines = payload.get("lines")
    delivery_pricing = payload.get("delivery_pricing") or {}
    ordered_at_raw = str(payload.get("ordered_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or ordered_at_raw).strip()

    if not event_id or not order_id or not country or not store_id or not ordered_at_raw:
        raise ValidationError("Missing required order fields")
    if not isinstance(lines, list) or not lines:
        raise ValidationError("Order lines must be a non-empty list")

    existing = conn.execute(
        "SELECT order_id, status FROM orders WHERE order_id = ? OR create_event_id = ?",
        (order_id, event_id),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "order_id": existing["order_id"],
            "duplicate": True,
            "status": existing["status"],
        }

    customer_paid = to_decimal(payload.get("customer_paid"), "customer_paid")
    if customer_paid < ZERO:
        raise ValidationError("customer_paid cannot be negative")
    for ln in lines:
        up = to_decimal(ln.get("unit_price"), "unit_price")
        qty = to_decimal(ln.get("qty"), "qty")
        if up < ZERO or qty <= ZERO:
            raise ValidationError("Invalid line unit_price or qty")

    for k in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
        if to_optional_decimal(delivery_pricing.get(k), k) < ZERO:
            raise ValidationError(f"Negative delivery pricing field: {k}")

    tax_charged_raw = payload.get("tax_charged")
    tax_charged_str: str | None = None
    if tax_charged_raw is not None:
        tc = to_decimal(tax_charged_raw, "tax_charged")
        if tc < ZERO:
            raise ValidationError("tax_charged cannot be negative")
        tax_charged_str = str(tc)

    store_status = get_store_status(conn, store_id, at=ordered_at_raw)
    if store_status != "ACTIVE":
        raise ConflictError(f"STORE_NOT_ACTIVE:{store_status}")

    rule = get_active_rule(conn, country, at=ordered_at_raw)
    merchant_id, agent_id = resolve_store_attribution(conn, store_id, at=ordered_at_raw)

    fx_raw = payload.get("fx_rate")
    eff_order_ccy = order_currency or rule["settlement_currency"]
    if fx_raw is not None and str(fx_raw).strip():
        fx_dec = to_decimal(fx_raw, "fx_rate")
        if fx_dec <= ZERO:
            raise ValidationError("fx_rate must be positive")
        fx_rate_str = fmt_rate(fx_dec, 4)
    elif eff_order_ccy != rule["settlement_currency"]:
        try:
            fx_dec = lookup_mid_rate(conn, eff_order_ccy, rule["settlement_currency"], ordered_at_raw[:10])
        except NotFoundError as exc:
            raise ValidationError(f"FX_RATE_NOT_FOUND:{eff_order_ccy}/{rule['settlement_currency']}") from exc
        fx_rate_str = fmt_rate(fx_dec, 4)
    else:
        fx_dec = ONE
        fx_rate_str = "1.0000"

    # 解析并原子扣减联合营销活动预算池及单次优惠券（防高并发超支）
    raw_coupons = payload.get("coupons") or []
    resolved_coupons = resolve_and_reserve_coupons(
        conn,
        order_id,
        raw_coupons,
        lines,
        fx_dec,
        rule["currency_decimals"],
        ordered_at_raw,
        recorded_at_raw,
    )

    ordered_ts = to_sortable_ts(ordered_at_raw)
    recorded_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        INSERT INTO orders (
            order_id, create_event_id, channel, country, store_id,
            merchant_id_at_occurrence, agent_id_at_occurrence, rider_id,
            order_currency, settlement_currency, currency_decimals,
            fx_rate_used, rule_id_used, lines_json, tax_charged,
            coupons_json, resolved_coupons_json, delivery_pricing_json, customer_paid_order,
            ordered_at, ordered_at_raw, created_recorded_at, created_recorded_at_raw,
            status, funds_stage
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'NONE')
        """,
        (
            order_id,
            event_id,
            channel,
            country,
            store_id,
            merchant_id,
            agent_id,
            rider_id,
            order_currency or rule["settlement_currency"],
            rule["settlement_currency"],
            rule["currency_decimals"],
            fx_rate_str,
            rule["rule_id"],
            json.dumps(lines, ensure_ascii=False),
            tax_charged_str,
            json.dumps(raw_coupons, ensure_ascii=False),
            json.dumps(resolved_coupons, ensure_ascii=False),
            json.dumps(delivery_pricing, ensure_ascii=False),
            str(customer_paid),
            ordered_ts,
            ordered_at_raw,
            recorded_ts,
            recorded_at_raw,
        ),
    )

    final_status = "CREATED"
    pending_rows = conn.execute(
        """
        SELECT seq, event_type, payload_json FROM pending_order_events
        WHERE order_id = ? AND applied = 0
        ORDER BY seq ASC
        """,
        (order_id,),
    ).fetchall()

    for prow in pending_rows:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        ev_payload = json.loads(prow["payload_json"])
        if prow["event_type"] == "COMPLETE":
            res = _apply_complete(conn, order_row, ev_payload)
            final_status = res["status"]
        elif prow["event_type"] == "CANCEL":
            res = _apply_cancel(conn, order_row, ev_payload)
            final_status = res["status"]
        conn.execute("UPDATE pending_order_events SET applied = 1 WHERE seq = ?", (prow["seq"],))
        break

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": final_status,
    }


def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    completed_at_raw = str(payload.get("completed_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or completed_at_raw).strip()
    if not event_id or not completed_at_raw:
        raise ValidationError("Missing required complete fields")

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        existing_ev = conn.execute(
            "SELECT seq FROM pending_order_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing_ev:
            return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}
        conn.execute(
            """
            INSERT INTO pending_order_events (event_id, order_id, event_type, payload_json, recorded_at)
            VALUES (?, ?, 'COMPLETE', ?, ?)
            """,
            (event_id, order_id, json.dumps(payload, ensure_ascii=False), to_sortable_ts(recorded_at_raw)),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    return 200, _apply_complete(conn, order_row, payload)


def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    cancelled_at_raw = str(payload.get("cancelled_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or cancelled_at_raw).strip()

    if not event_id or not cancelled_at_raw:
        raise ValidationError("Missing required cancel fields")
    if stage not in VALID_CANCEL_STAGES:
        raise ValidationError(f"Invalid cancel stage: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise ValidationError(f"Invalid fault_party: {fault_party}")

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        existing_ev = conn.execute(
            "SELECT seq FROM pending_order_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing_ev:
            return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}
        conn.execute(
            """
            INSERT INTO pending_order_events (event_id, order_id, event_type, payload_json, recorded_at)
            VALUES (?, ?, 'CANCEL', ?, ?)
            """,
            (event_id, order_id, json.dumps(payload, ensure_ascii=False), to_sortable_ts(recorded_at_raw)),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    return 200, _apply_cancel(conn, order_row, payload)


def explain_order(
    conn: sqlite3.Connection,
    actor_id: str,
    order_id: str,
    as_of: str | None = None,
) -> dict:
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        raise NotFoundError(f"Order not found: {order_id}")

    as_of_ts = to_sortable_ts(as_of) if as_of else None
    if as_of_ts and order_row["created_recorded_at"] > as_of_ts:
        raise NotFoundError(f"Order not known as of {as_of}")

    snap = get_org_snapshot(conn, as_of=as_of)
    cur_merchant, cur_agent = resolve_store_attribution(conn, order_row["store_id"], at=None, as_of=as_of)
    allowed = (
        actor_id == "HQ"
        or actor_id == order_row["rider_id"]
        or is_ancestor_or_self(snap, actor_id, order_row["store_id"])
        or is_ancestor_or_self(snap, actor_id, order_row["merchant_id_at_occurrence"])
        or is_ancestor_or_self(snap, actor_id, order_row["agent_id_at_occurrence"])
        or is_ancestor_or_self(snap, actor_id, cur_merchant)
        or is_ancestor_or_self(snap, actor_id, cur_agent)
    )
    if not allowed:
        raise ForbiddenError("FORBIDDEN")

    decimals = int(order_row["currency_decimals"])
    params: list[str] = [order_id]
    as_of_clause = ""
    if as_of_ts:
        as_of_clause = "AND recorded_at <= ?"
        params.append(as_of_ts)

    le_rows = conn.execute(
        f"""
        SELECT * FROM ledger_entries
        WHERE order_id = ? {as_of_clause}
        ORDER BY seq ASC
        """,
        params,
    ).fetchall()

    totals = {
        "customer_paid": ZERO,
        "merchant_net": ZERO,
        "platform_net": ZERO,
        "agent_net": ZERO,
        "rider_net": ZERO,
        "tax_amount": ZERO,
    }
    ledger_list = []
    for r in le_rows:
        totals["customer_paid"] += Decimal(r["customer_cash_delta"])
        totals["merchant_net"] += Decimal(r["merchant_delta"])
        totals["platform_net"] += Decimal(r["platform_delta"])
        totals["agent_net"] += Decimal(r["agent_delta"])
        totals["rider_net"] += Decimal(r["rider_delta"])
        totals["tax_amount"] += Decimal(r["tax_delta"])
        ledger_list.append(
            {
                "entry_id": r["entry_id"],
                "order_id": r["order_id"],
                "entry_type": r["entry_type"],
                "period": r["period"],
                "currency": r["currency"],
                "merchant_id": r["merchant_id"],
                "agent_id": r["agent_id"],
                "rider_id": r["rider_id"],
                "merchant_delta": r["merchant_delta"],
                "platform_delta": r["platform_delta"],
                "agent_delta": r["agent_delta"],
                "rider_delta": r["rider_delta"],
                "tax_delta": r["tax_delta"],
                "customer_cash_delta": r["customer_cash_delta"],
                "occurred_at": r["occurred_at_raw"],
                "recorded_at": r["recorded_at_raw"],
                "explanation": r["explanation"],
            }
        )

    if as_of_ts:
        if order_row["settled_recorded_at"] and order_row["settled_recorded_at"] <= as_of_ts:
            eff_status = order_row["status"]
            if order_row["funds_stage"] == "RELEASED" and (
                order_row["released_recorded_at"] and order_row["released_recorded_at"] <= as_of_ts
            ):
                eff_funds_stage = "RELEASED"
            else:
                eff_funds_stage = "PENDING"
        else:
            eff_status = "CREATED"
            eff_funds_stage = "NONE"
    else:
        eff_status = order_row["status"]
        eff_funds_stage = order_row["funds_stage"]

    tax_breakdown = json.loads(order_row["tax_breakdown_json"] or "{}") if eff_status != "CREATED" else {}

    return {
        "ok": True,
        "order_id": order_id,
        "status": eff_status,
        "funds_stage": eff_funds_stage,
        "as_of": as_of,
        "settlement_currency": order_row["settlement_currency"],
        "fx_rate_used": order_row["fx_rate_used"],
        "rule_id_used": order_row["rule_id_used"],
        "attribution": {
            "store_id": order_row["store_id"],
            "merchant_id_at_occurrence": order_row["merchant_id_at_occurrence"],
            "agent_id_at_occurrence": order_row["agent_id_at_occurrence"],
            "current_merchant_id": cur_merchant,
            "current_agent_id": cur_agent,
        },
        "tax_breakdown": tax_breakdown,
        "net_splits": _format_splits(totals, decimals),
        "ledger_entries": ledger_list,
    }
