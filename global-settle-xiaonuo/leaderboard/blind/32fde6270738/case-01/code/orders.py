# -*- coding: utf-8 -*-
"""订单全生命周期清结算引擎（Round 1 + Round 2）：
多税率商品与三方券分摊、超额累进阶梯抽成、分阶段取消、售后退款汇合、骑手追补与月度阶梯回补。
"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from accounts import (
    append_ledger_entry,
    apply_order_followup_delta_to_pools,
    apply_order_settlement_to_pools,
    apply_settled_delta,
    log_ooo_resolved,
    log_ooo_staged,
    release_escrow_to_settled,
)
from auth_org import (
    assert_order_access,
    get_store_status_at,
    resolve_rider_at,
    resolve_store_attribution,
)
from campaigns import (
    redeem_and_allocate_coupons,
    restore_coupons_on_before_accept_cancel,
)
from db import check_any_stage_fault
from errors import ApiError
from refunds import VALID_REFUND_REASONS, apply_refund_on_completed_order
from rules import (
    compute_progressive_commission,
    find_active_rule,
    get_currency_decimals,
    get_rule_by_id,
    resolve_effective_terms,
)
from transfers import resolve_order_liability_owner
from treasury import lookup_fx_quote
from utils import (
    ISO_DEFAULT_DECIMALS,
    add_days_iso,
    allocate_proportional,
    fmt_amount,
    fmt_rate,
    iso_epoch_ms,
    normalize_iso,
    parse_non_neg_decimal,
    parse_pos_decimal,
    period_from_iso,
    quantize_amount,
)

VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}


def _cat_tax_rate(rule: dict[str, Any], category: str | None) -> Decimal:
    cat = (category or "").strip().upper()
    cat_map = rule.get("category_tax_rates") or {}
    if cat in cat_map:
        return Decimal(str(cat_map[cat]))
    return Decimal(str(rule.get("default_tax_rate", "0")))


def _compute_lines_with_coupons_and_tax(
    lines: list[dict[str, Any]],
    coupon_records: list[dict[str, Any]],
    tax_charged_raw: str | None,
    rule: dict[str, Any],
    fx: Decimal,
    decimals: int,
) -> dict[str, Any]:
    """统一计算含券/无券订单在结算币种下的逐行原价、三方折扣、税基、税额与抽成基数。"""
    n = len(lines)
    zero = quantize_amount(Decimal("0"), decimals)
    line_orig_settle = [
        quantize_amount(Decimal(str(ln["unit_price"])) * Decimal(int(ln["qty"])) * fx, decimals)
        for ln in lines
    ]

    line_disc = [{"total": zero, "merchant": zero, "platform": zero, "agent": zero} for _ in range(n)]
    for crec in coupon_records:
        disc_s = quantize_amount(Decimal(str(crec["discount_settle"])), decimals)
        m_d = quantize_amount(Decimal(str(crec["merchant_disc_settle"])), decimals)
        a_d = quantize_amount(Decimal(str(crec["agent_disc_settle"])), decimals)
        allowed = crec.get("allowed_categories") or []

        elig_idx = [
            i
            for i, ln in enumerate(lines)
            if (line_orig_settle[i] - line_disc[i]["total"] > Decimal("0"))
            and (not allowed or str(ln.get("category") or "DEFAULT").strip().upper() in allowed)
        ]
        if not elig_idx:
            elig_idx = list(range(n))
        weights = [line_orig_settle[i] for i in elig_idx]
        alloc_t = allocate_proportional(disc_s, weights, decimals)
        alloc_m = allocate_proportional(m_d, alloc_t, decimals)
        alloc_a = allocate_proportional(a_d, alloc_t, decimals)
        for pos, l_i in enumerate(elig_idx):
            lt = alloc_t[pos]
            lm = alloc_m[pos]
            la = alloc_a[pos]
            lp = lt - lm - la
            line_disc[l_i]["total"] += lt
            line_disc[l_i]["merchant"] += lm
            line_disc[l_i]["agent"] += la
            line_disc[l_i]["platform"] += lp

    tax_mode = rule["tax_mode"]
    ext_cfg = rule.get("ext_config") or {}
    comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_AFTER_MERCHANT_DISCOUNT").upper()

    tax_by_cat: dict[str, Decimal] = {}
    enriched_lines: list[dict[str, Any]] = []
    total_tax = Decimal("0")
    total_effective_net = Decimal("0")
    total_comm_base = Decimal("0")

    if tax_mode == "INCLUSIVE":
        raw_line_taxes: list[Decimal] = []
        eff_grosses: list[Decimal] = []
        orig_nets: list[Decimal] = []
        for i, ln in enumerate(lines):
            cat = str(ln.get("category") or "DEFAULT").strip().upper()
            rate = _cat_tax_rate(rule, cat)
            orig_g = line_orig_settle[i]
            orig_t = quantize_amount(orig_g * rate / (Decimal("1") + rate), decimals)
            orig_nets.append(orig_g - orig_t)

            eff_g = orig_g - line_disc[i]["merchant"]
            eff_grosses.append(eff_g)
            raw_line_taxes.append(quantize_amount(eff_g * rate / (Decimal("1") + rate), decimals))

        if tax_charged_raw is not None:
            exp_tax = quantize_amount(Decimal(str(tax_charged_raw)) * fx, decimals)
            weights = [t if sum(raw_line_taxes, Decimal("0")) > Decimal("0") else g for t, g in zip(raw_line_taxes, eff_grosses)]
            final_taxes = allocate_proportional(exp_tax, weights, decimals)
        else:
            final_taxes = raw_line_taxes

        for i, ln in enumerate(lines):
            cat = str(ln.get("category") or "DEFAULT").strip().upper()
            lid = str(ln.get("line_id") or f"L{i + 1}")
            ltax = final_taxes[i]
            eff_net = eff_grosses[i] - ltax
            c_base = orig_nets[i] if comm_base_mode == "GROSS_EX_TAX" else eff_net
            cust_ref_base = line_orig_settle[i] - line_disc[i]["total"]

            tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + ltax
            total_tax += ltax
            total_effective_net += eff_net
            total_comm_base += c_base
            enriched_lines.append(
                {
                    "line_id": lid,
                    "category": cat,
                    "rate": str(_cat_tax_rate(rule, cat)),
                    "orig_amount": str(line_orig_settle[i]),
                    "cust_refundable_base": str(cust_ref_base),
                    "effective_net": str(eff_net),
                    "comm_base": str(c_base),
                    "tax": str(ltax),
                    "m_disc": str(line_disc[i]["merchant"]),
                    "p_disc": str(line_disc[i]["platform"]),
                    "a_disc": str(line_disc[i]["agent"]),
                }
            )
    else:
        # EXCLUSIVE 价外税：商家自担折扣降低税基
        eff_nets: list[Decimal] = []
        raw_line_taxes = []
        for i, ln in enumerate(lines):
            cat = str(ln.get("category") or "DEFAULT").strip().upper()
            rate = _cat_tax_rate(rule, cat)
            orig_n = line_orig_settle[i]
            eff_n = orig_n - line_disc[i]["merchant"]
            eff_nets.append(eff_n)
            raw_line_taxes.append(quantize_amount(max(Decimal("0"), eff_n) * rate, decimals))

        if tax_charged_raw is not None:
            exp_tax = quantize_amount(Decimal(str(tax_charged_raw)) * fx, decimals)
            weights = [t if sum(raw_line_taxes, Decimal("0")) > Decimal("0") else max(Decimal("0"), n_v) for t, n_v in zip(raw_line_taxes, eff_nets)]
            final_taxes = allocate_proportional(exp_tax, weights, decimals)
        else:
            final_taxes = raw_line_taxes

        for i, ln in enumerate(lines):
            cat = str(ln.get("category") or "DEFAULT").strip().upper()
            lid = str(ln.get("line_id") or f"L{i + 1}")
            ltax = final_taxes[i]
            eff_net = eff_nets[i]
            c_base = line_orig_settle[i] if comm_base_mode == "GROSS_EX_TAX" else eff_net
            cust_ref_base = max(Decimal("0"), line_orig_settle[i] - line_disc[i]["total"])

            tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + ltax
            total_tax += ltax
            total_effective_net += eff_net
            total_comm_base += c_base
            enriched_lines.append(
                {
                    "line_id": lid,
                    "category": cat,
                    "rate": str(_cat_tax_rate(rule, cat)),
                    "orig_amount": str(line_orig_settle[i]),
                    "cust_refundable_base": str(cust_ref_base),
                    "effective_net": str(eff_net),
                    "comm_base": str(c_base),
                    "tax": str(ltax),
                    "m_disc": str(line_disc[i]["merchant"]),
                    "p_disc": str(line_disc[i]["platform"]),
                    "a_disc": str(line_disc[i]["agent"]),
                }
            )

    tot_p_disc = sum((d["platform"] for d in line_disc), Decimal("0"))
    tot_a_disc = sum((d["agent"] for d in line_disc), Decimal("0"))
    tot_m_disc = sum((d["merchant"] for d in line_disc), Decimal("0"))

    return {
        "tax_mode": tax_mode,
        "lines": enriched_lines,
        "tax_by_cat": tax_by_cat,
        "total_tax": total_tax,
        "total_effective_net": total_effective_net,
        "total_comm_base": total_comm_base,
        "p_disc": tot_p_disc,
        "a_disc": tot_a_disc,
        "m_disc": tot_m_disc,
    }


def _get_or_reconstruct_snapshot(conn: sqlite3.Connection, order: dict[str, Any]) -> dict[str, Any]:
    """获取订单完单快照；若为 Round 1 历史老订单，则从原始行与完单分录无损重建快照。"""
    raw_snap = order.get("settlement_snapshot_json") or "{}"
    snap = json.loads(raw_snap)
    if snap and "lines" in snap:
        return snap

    rule = get_rule_by_id(conn, order["rule_id_used"])
    if rule is None:
        raise ApiError(500, "RULE_MISSING", f"规则不存在: {order['rule_id_used']}")
    decimals = int(order["currency_decimals"])
    fx = Decimal(order["fx_rate_used"])
    lines = json.loads(order["lines_json"])
    dp = json.loads(order["delivery_pricing_json"])
    coupon_records = json.loads(order.get("coupon_details_json") or "[]")

    calc = _compute_lines_with_coupons_and_tax(lines, coupon_records, order["tax_charged"], rule, fx, decimals)
    cust_deliv = quantize_amount(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx, decimals)

    # 从首条 SETTLEMENT 总账分录（或 net_splits_json）恢复初始完单五方金额
    first_le = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? AND entry_type = 'SETTLEMENT' ORDER BY seq ASC LIMIT 1",
        (order["order_id"],),
    ).fetchone()
    if first_le is not None:
        init_p_net = Decimal(first_le["platform_delta"])
        init_a_net = Decimal(first_le["agent_delta"])
        init_r_net = Decimal(first_le["rider_delta"])
    else:
        sp = json.loads(order["net_splits_json"] or "{}")
        init_p_net = Decimal(sp.get("platform_net", "0"))
        init_a_net = Decimal(sp.get("agent_net", "0"))
        init_r_net = Decimal(sp.get("rider_net", "0"))

    p_disc = calc["p_disc"]
    a_disc = calc["a_disc"]
    init_p_comm = init_p_net - cust_deliv + init_r_net + p_disc
    init_a_comm = init_a_net + a_disc

    return {
        "tax_mode": calc["tax_mode"],
        "lines": calc["lines"],
        "cust_deliv": str(cust_deliv),
        "initial_rider_net": str(init_r_net),
        "initial_p_comm": str(init_p_comm),
        "initial_a_comm": str(init_a_comm),
        "p_disc": str(p_disc),
        "a_disc": str(a_disc),
        "comm_base": str(calc["total_comm_base"]),
    }


def _query_merchant_monthly_effective_gmv(
    conn: sqlite3.Connection,
    merchant_id: str,
    period: str,
    settlement_currency: str,
) -> Decimal:
    rows = conn.execute(
        """
        SELECT item_net_settle, effective_comm_base_settle, refunded_comm_base_settle
        FROM orders
        WHERE merchant_id_occ = ?
          AND status = 'COMPLETED'
          AND settled_period = ?
          AND settlement_currency = ?
        """,
        (merchant_id, period, settlement_currency),
    ).fetchall()
    tot = Decimal("0")
    for r in rows:
        base_str = r["effective_comm_base_settle"]
        init_b = Decimal(base_str) if base_str is not None else Decimal(r["item_net_settle"] or "0")
        ref_b = Decimal(r["refunded_comm_base_settle"] or "0")
        tot += max(Decimal("0"), init_b - ref_b)
    return tot


def _compute_rider_full_earning(
    dp: dict[str, Any],
    fx: Decimal,
    decimals: int,
    rider_tier: str,
    rule: dict[str, Any],
) -> tuple[Decimal, Decimal]:
    base = quantize_amount(Decimal(str(dp.get("rider_base_fee", "0"))) * fx, decimals)
    dist = quantize_amount(Decimal(str(dp.get("distance_surcharge", "0"))) * fx, decimals)
    weather = quantize_amount(Decimal(str(dp.get("weather_surcharge", "0"))) * fx, decimals)
    night = quantize_amount(Decimal(str(dp.get("night_surcharge", "0"))) * fx, decimals)

    bonus = Decimal("0")
    if rider_tier == "GOLD":
        ext = rule.get("ext_config") or {}
        bonus_rate_raw = ext.get("gold_rider_bonus_rate", "0.10")
        bonus_rate = Decimal(str(bonus_rate_raw if bonus_rate_raw is not None else "0.10"))
        bonus = quantize_amount(base * bonus_rate, decimals)

    return base + dist + weather + night + bonus, base


def _format_splits(
    *,
    customer_paid: Decimal,
    merchant_net: Decimal,
    platform_net: Decimal,
    agent_net: Decimal,
    rider_net: Decimal,
    tax_amount: Decimal,
    decimals: int,
) -> dict[str, str]:
    return {
        "customer_paid": fmt_amount(customer_paid, decimals),
        "merchant_net": fmt_amount(merchant_net, decimals),
        "platform_net": fmt_amount(platform_net, decimals),
        "agent_net": fmt_amount(agent_net, decimals),
        "rider_net": fmt_amount(rider_net, decimals),
        "tax_amount": fmt_amount(tax_amount, decimals),
    }


def _replay_staged_refunds(conn: sqlite3.Connection, order_id: str, resolved_at: str, resolved_ms: int) -> None:
    staged_rows = conn.execute(
        "SELECT * FROM pending_refund_events WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    if not staged_rows:
        return
    for srow in staged_rows:
        conn.execute("DELETE FROM pending_refund_events WHERE seq = ?", (srow["seq"],))
        log_ooo_resolved(
            conn,
            item_key=f"REF_EVT:{srow['refund_id']}",
            resolved_at=resolved_at,
            resolved_ms=resolved_ms,
        )
        cur_order = dict(conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone())
        snap = _get_or_reconstruct_snapshot(conn, cur_order)
        r_payload = json.loads(srow["payload_json"])
        apply_refund_on_completed_order(conn, cur_order, r_payload, snap)


def _settle_completion(
    conn: sqlite3.Connection,
    order: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 不能为空")

    comp_raw = payload.get("completed_at")
    rec_raw = payload.get("recorded_at") or comp_raw
    comp_iso = normalize_iso(comp_raw, "completed_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    comp_ms = iso_epoch_ms(comp_iso, "completed_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    period = period_from_iso(comp_iso)

    rider_id = str(payload.get("rider_id") or order.get("rider_id") or "").strip() or None
    rule = get_rule_by_id(conn, order["rule_id_used"])
    if rule is None:
        raise ApiError(500, "RULE_MISSING", f"规则丢失: {order['rule_id_used']}")

    decimals = int(order["currency_decimals"])
    ccy = order["settlement_currency"]
    fx = Decimal(order["fx_rate_used"])
    lines = json.loads(order["lines_json"])
    dp = json.loads(order["delivery_pricing_json"])
    coupon_records = json.loads(order.get("coupon_details_json") or "[]")

    merch_id, agent_id = resolve_order_liability_owner(conn, order, at_ms=comp_ms)
    rider_info = resolve_rider_at(conn, rider_id, at_ms=comp_ms)
    rider_tier = rider_info["tier"]

    tiers, delay_days, contract_id = resolve_effective_terms(
        conn,
        rule=rule,
        store_id=order["store_id"],
        merchant_id=merch_id,
        at_ms=comp_ms,
    )

    calc = _compute_lines_with_coupons_and_tax(lines, coupon_records, order["tax_charged"], rule, fx, decimals)
    tax_amount = calc["total_tax"]
    tax_by_cat = calc["tax_by_cat"]
    comm_base = calc["total_comm_base"]
    p_disc = calc["p_disc"]
    a_disc = calc["a_disc"]

    cust_deliv = quantize_amount(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx, decimals)
    customer_paid = quantize_amount(Decimal(order["customer_paid_settle"]), decimals)

    prior_gmv = _query_merchant_monthly_effective_gmv(conn, merch_id, period, ccy)
    p_comm, a_comm = compute_progressive_commission(tiers, prior_gmv, comm_base, decimals)
    rider_net, _ = _compute_rider_full_earning(dp, fx, decimals, rider_tier, rule)

    platform_net = p_comm + cust_deliv - rider_net - p_disc
    agent_net = a_comm - a_disc
    merchant_net = customer_paid - platform_net - agent_net - rider_net - tax_amount

    splits = _format_splits(
        customer_paid=customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=tax_amount,
        decimals=decimals,
    )
    tax_bd_str = {k: fmt_amount(v, decimals) for k, v in tax_by_cat.items()}

    esc_m = apply_order_settlement_to_pools(
        conn,
        entity_id=merch_id,
        currency=ccy,
        delta=merchant_net,
        occurred_at=comp_iso,
        recorded_at=rec_iso,
        order_id=order["order_id"],
    )
    esc_a = apply_order_settlement_to_pools(
        conn,
        entity_id=agent_id,
        currency=ccy,
        delta=agent_net,
        occurred_at=comp_iso,
        recorded_at=rec_iso,
        order_id=order["order_id"],
    )
    esc_r = apply_order_settlement_to_pools(
        conn,
        entity_id=rider_id,
        currency=ccy,
        delta=rider_net,
        occurred_at=comp_iso,
        recorded_at=rec_iso,
        order_id=order["order_id"],
    )
    apply_settled_delta(
        conn,
        entity_id="PLATFORM",
        currency=ccy,
        delta=platform_net,
        occurred_at=comp_iso,
        recorded_at=rec_iso,
        reason="ORDER_COMPLETION_PLATFORM",
        ref_id=order["order_id"],
    )

    maturity_iso = add_days_iso(comp_iso, delay_days)
    maturity_ms = iso_epoch_ms(maturity_iso, "maturity_at")

    le_out = append_ledger_entry(
        conn,
        order_id=order["order_id"],
        entry_type="SETTLEMENT",
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        country=order["country"],
        store_id=order["store_id"],
        merchant_id=merch_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid,
        occurred_at=comp_raw if isinstance(comp_raw, str) else comp_iso,
        recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
        explanation="Order completion settlement",
        ref_id=event_id,
    )

    snapshot = {
        "tax_mode": calc["tax_mode"],
        "lines": calc["lines"],
        "cust_deliv": str(cust_deliv),
        "initial_rider_net": str(rider_net),
        "initial_p_comm": str(p_comm),
        "initial_a_comm": str(a_comm),
        "p_disc": str(p_disc),
        "a_disc": str(a_disc),
        "comm_base": str(comm_base),
    }

    conn.execute(
        """
        UPDATE orders
        SET rider_id = ?,
            status = 'COMPLETED',
            funds_stage = 'PENDING',
            escrow_holder_merchant_id = ?,
            contract_id_used = ?,
            item_net_settle = ?,
            effective_comm_base_settle = ?,
            initial_p_comm_settle = ?,
            initial_a_comm_settle = ?,
            settled_event_id = ?,
            settled_at = ?,
            settled_ms = ?,
            settled_period = ?,
            posting_period = ?,
            settled_recorded_at = ?,
            settled_recorded_ms = ?,
            tax_breakdown_json = ?,
            net_splits_json = ?,
            settlement_snapshot_json = ?,
            escrow_merchant = ?,
            escrow_agent = ?,
            escrow_rider = ?,
            maturity_at = ?,
            maturity_ms = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            merch_id,
            contract_id,
            str(calc["total_effective_net"]),
            str(comm_base),
            str(p_comm),
            str(a_comm),
            event_id,
            comp_iso,
            comp_ms,
            period,
            le_out["period"],
            rec_iso,
            rec_ms,
            json.dumps(tax_bd_str, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps(snapshot, ensure_ascii=False),
            str(esc_m),
            str(esc_a),
            str(esc_r),
            maturity_iso,
            maturity_ms,
            order["order_id"],
        ),
    )

    # 若有早于完单乱序到达的售后退款请求，自动依序回冲结算
    _replay_staged_refunds(conn, order["order_id"], rec_iso, rec_ms)

    return {
        "ok": True,
        "order_id": order["order_id"],
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": ccy,
        "splits": splits,
    }


def _settle_cancellation(
    conn: sqlite3.Connection,
    order: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()

    if not event_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 不能为空")
    if stage not in VALID_CANCEL_STAGES:
        raise ApiError(400, "INVALID_STAGE", f"非法取消阶段: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise ApiError(400, "INVALID_FAULT_PARTY", f"非法责任方: {fault_party}")

    can_raw = payload.get("cancelled_at")
    rec_raw = payload.get("recorded_at") or can_raw
    can_iso = normalize_iso(can_raw, "cancelled_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    can_ms = iso_epoch_ms(can_iso, "cancelled_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    period = period_from_iso(can_iso)

    rule = get_rule_by_id(conn, order["rule_id_used"])
    if rule is None:
        raise ApiError(500, "RULE_MISSING", f"规则丢失: {order['rule_id_used']}")

    decimals = int(order["currency_decimals"])
    ccy = order["settlement_currency"]
    fx = Decimal(order["fx_rate_used"])
    lines = json.loads(order["lines_json"])
    dp = json.loads(order["delivery_pricing_json"])
    coupon_records = json.loads(order.get("coupon_details_json") or "[]")
    rider_id = order.get("rider_id")

    merch_id, agent_id = resolve_order_liability_owner(conn, order, at_ms=can_ms)
    rider_info = resolve_rider_at(conn, rider_id, at_ms=can_ms)
    rider_tier = rider_info["tier"]
    tiers, delay_days, contract_id = resolve_effective_terms(
        conn,
        rule=rule,
        store_id=order["store_id"],
        merchant_id=merch_id,
        at_ms=can_ms,
    )

    zero = quantize_amount(Decimal("0"), decimals)
    tax_by_cat: dict[str, Decimal] = {}

    if stage == "BEFORE_ACCEPT":
        # BEFORE_ACCEPT 全额无责取消：退回已核销单次优惠券并归还活动预算
        restore_coupons_on_before_accept_cancel(
            conn,
            coupon_records=coupon_records,
            order_id=order["order_id"],
            can_iso=can_iso,
            rec_iso=rec_iso,
            rec_ms=rec_ms,
        )

    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        customer_paid = merchant_net = platform_net = agent_net = rider_net = tax_amount = zero
        for ln in lines:
            cat = str(ln.get("category") or "DEFAULT").strip().upper()
            tax_by_cat[cat] = zero
    elif fault_party == "MERCHANT":
        for ln in lines:
            cat = str(ln.get("category") or "DEFAULT").strip().upper()
            tax_by_cat[cat] = zero
        if stage == "RIDER_PICKED_UP":
            _, base_fee = _compute_rider_full_earning(dp, fx, decimals, rider_tier, rule)
            customer_paid = zero
            rider_net = base_fee
            merchant_net = -base_fee
            platform_net = zero
            agent_net = zero
            tax_amount = zero
        else:
            customer_paid = merchant_net = platform_net = agent_net = rider_net = tax_amount = zero
    else:
        ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
        calc = _compute_lines_with_coupons_and_tax(lines, coupon_records, order["tax_charged"], rule, fx, decimals)
        enriched = calc["lines"]
        p_disc_ret = quantize_amount(calc["p_disc"] * ratio, decimals)
        a_disc_ret = quantize_amount(calc["a_disc"] * ratio, decimals)

        if rule["tax_mode"] == "INCLUSIVE":
            full_cust_items = sum((Decimal(e["cust_refundable_base"]) for e in enriched), Decimal("0"))
            ret_cust_items = quantize_amount(full_cust_items * ratio, decimals)
            full_eff_gross_list = [Decimal(e["effective_net"]) + Decimal(e["tax"]) for e in enriched]
            ret_eff_gross = quantize_amount(sum(full_eff_gross_list, Decimal("0")) * ratio, decimals)
            alloc_eff_g = allocate_proportional(ret_eff_gross, full_eff_gross_list, decimals)
            tax_amount = Decimal("0")
            for idx, e in enumerate(enriched):
                lg = alloc_eff_g[idx]
                r = Decimal(e["rate"])
                lt = quantize_amount(lg * r / (Decimal("1") + r), decimals)
                tax_amount += lt
                cat = e["category"]
                tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + lt
            ret_comm_base = quantize_amount(calc["total_comm_base"] * ratio, decimals)
            retained_cust_items_plus_tax = ret_cust_items
        else:
            full_cust_items = sum((Decimal(e["cust_refundable_base"]) for e in enriched), Decimal("0"))
            ret_cust_items = quantize_amount(full_cust_items * ratio, decimals)
            tax_amount = quantize_amount(calc["total_tax"] * ratio, decimals)
            t_weights = [
                Decimal(e["tax"]) if calc["total_tax"] > Decimal("0") else Decimal(e["effective_net"])
                for e in enriched
            ]
            alloc_lt = allocate_proportional(tax_amount, t_weights, decimals)
            for idx, e in enumerate(enriched):
                cat = e["category"]
                tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + alloc_lt[idx]
            ret_comm_base = quantize_amount(calc["total_comm_base"] * ratio, decimals)
            retained_cust_items_plus_tax = ret_cust_items + tax_amount

        prior_gmv = _query_merchant_monthly_effective_gmv(conn, merch_id, period, ccy)
        p_comm, a_comm = compute_progressive_commission(tiers, prior_gmv, ret_comm_base, decimals)

        if stage == "PREPARING":
            retained_deliv = zero
            rider_net = zero
        else:
            retained_deliv = quantize_amount(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx, decimals)
            rider_net, _ = _compute_rider_full_earning(dp, fx, decimals, rider_tier, rule)

        customer_paid = retained_cust_items_plus_tax + retained_deliv
        platform_net = p_comm + retained_deliv - rider_net - p_disc_ret
        agent_net = a_comm - a_disc_ret
        merchant_net = customer_paid - platform_net - agent_net - rider_net - tax_amount

    splits = _format_splits(
        customer_paid=customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=tax_amount,
        decimals=decimals,
    )
    tax_bd_str = {k: fmt_amount(v, decimals) for k, v in tax_by_cat.items()}

    esc_m = apply_order_settlement_to_pools(
        conn,
        entity_id=merch_id,
        currency=ccy,
        delta=merchant_net,
        occurred_at=can_iso,
        recorded_at=rec_iso,
        order_id=order["order_id"],
    )
    esc_a = apply_order_settlement_to_pools(
        conn,
        entity_id=agent_id,
        currency=ccy,
        delta=agent_net,
        occurred_at=can_iso,
        recorded_at=rec_iso,
        order_id=order["order_id"],
    )
    esc_r = apply_order_settlement_to_pools(
        conn,
        entity_id=rider_id,
        currency=ccy,
        delta=rider_net,
        occurred_at=can_iso,
        recorded_at=rec_iso,
        order_id=order["order_id"],
    )
    if platform_net != Decimal("0"):
        apply_settled_delta(
            conn,
            entity_id="PLATFORM",
            currency=ccy,
            delta=platform_net,
            occurred_at=can_iso,
            recorded_at=rec_iso,
            reason="ORDER_CANCELLATION_PLATFORM",
            ref_id=order["order_id"],
        )

    has_escrow = (esc_m + esc_a + esc_r) > Decimal("0")
    funds_stage = "PENDING" if has_escrow else "NONE"
    maturity_iso = add_days_iso(can_iso, delay_days) if has_escrow else None
    maturity_ms = iso_epoch_ms(maturity_iso, "maturity_at") if maturity_iso else None

    le_out = append_ledger_entry(
        conn,
        order_id=order["order_id"],
        entry_type="CANCELLATION",
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        country=order["country"],
        store_id=order["store_id"],
        merchant_id=merch_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid,
        occurred_at=can_raw if isinstance(can_raw, str) else can_iso,
        recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
        explanation=f"Order cancelled ({stage}, fault={fault_party})",
        ref_id=event_id,
    )

    conn.execute(
        """
        UPDATE orders
        SET status = 'CANCELLED',
            funds_stage = ?,
            escrow_holder_merchant_id = ?,
            contract_id_used = ?,
            settled_event_id = ?,
            settled_at = ?,
            settled_ms = ?,
            settled_period = ?,
            posting_period = ?,
            settled_recorded_at = ?,
            settled_recorded_ms = ?,
            cancel_stage = ?,
            cancel_fault_party = ?,
            tax_breakdown_json = ?,
            net_splits_json = ?,
            escrow_merchant = ?,
            escrow_agent = ?,
            escrow_rider = ?,
            maturity_at = ?,
            maturity_ms = ?
        WHERE order_id = ?
        """,
        (
            funds_stage,
            merch_id,
            contract_id,
            event_id,
            can_iso,
            can_ms,
            period,
            le_out["period"],
            rec_iso,
            rec_ms,
            stage,
            fault_party,
            json.dumps(tax_bd_str, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            str(esc_m),
            str(esc_a),
            str(esc_r),
            maturity_iso,
            maturity_ms,
            order["order_id"],
        ),
    )

    return {
        "ok": True,
        "order_id": order["order_id"],
        "duplicate": False,
        "status": "CANCELLED",
        "settlement_currency": ccy,
        "splits": splits,
    }


def create_order_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    event_id = str(payload.get("event_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip()
    channel = str(payload.get("channel") or "APP").strip()
    country = str(payload.get("country") or "").strip().upper()
    store_id = str(payload.get("store_id") or "").strip()
    rider_id = str(payload.get("rider_id") or "").strip() or None
    order_currency = str(payload.get("order_currency") or "").strip().upper()

    if not event_id or not order_id or not country or not store_id or not order_currency:
        raise ApiError(400, "INVALID_PAYLOAD", "订单必填标识字段缺失")

    existing = conn.execute(
        "SELECT * FROM orders WHERE order_id = ? OR create_event_id = ?",
        (order_id, event_id),
    ).fetchone()
    if existing is not None:
        resp: dict[str, Any] = {
            "ok": True,
            "order_id": existing["order_id"],
            "duplicate": True,
            "status": existing["status"],
        }
        if existing["status"] in ("COMPLETED", "CANCELLED") and existing["net_splits_json"]:
            resp["splits"] = json.loads(existing["net_splits_json"])
        return resp

    lines = payload.get("lines")
    if not isinstance(lines, list) or len(lines) == 0:
        raise ApiError(400, "INVALID_LINES", "订单商品行 lines 必须为非空数组")

    clean_lines: list[dict[str, Any]] = []
    raw_lines_sum = Decimal("0")
    for idx, ln in enumerate(lines):
        if not isinstance(ln, dict):
            raise ApiError(400, "INVALID_LINE", f"商品行 #{idx} 格式非法")
        qty = ln.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ApiError(400, "INVALID_QTY", f"商品行 #{idx} qty 必须为正整数")
        up = parse_non_neg_decimal(ln.get("unit_price"), f"lines[{idx}].unit_price")
        raw_lines_sum += up * Decimal(qty)
        clean_lines.append(
            {
                "line_id": str(ln.get("line_id") or f"L{idx + 1}"),
                "sku": str(ln.get("sku") or ""),
                "category": str(ln.get("category") or "DEFAULT").strip().upper(),
                "unit_price": str(up),
                "qty": qty,
            }
        )

    dp_in = payload.get("delivery_pricing") or {}
    if not isinstance(dp_in, dict):
        raise ApiError(400, "INVALID_DELIVERY_PRICING", "delivery_pricing 必须为对象")
    cust_deliv = parse_non_neg_decimal(dp_in.get("customer_delivery_fee", "0"), "customer_delivery_fee")
    rider_base = parse_non_neg_decimal(dp_in.get("rider_base_fee", "0"), "rider_base_fee")
    dist_sur = parse_non_neg_decimal(dp_in.get("distance_surcharge", "0"), "distance_surcharge")
    weath_sur = parse_non_neg_decimal(dp_in.get("weather_surcharge", "0"), "weather_surcharge")
    night_sur = parse_non_neg_decimal(dp_in.get("night_surcharge", "0"), "night_surcharge")
    clean_dp = {
        "customer_delivery_fee": str(cust_deliv),
        "rider_base_fee": str(rider_base),
        "distance_surcharge": str(dist_sur),
        "weather_surcharge": str(weath_sur),
        "night_surcharge": str(night_sur),
    }

    customer_paid = parse_non_neg_decimal(payload.get("customer_paid"), "customer_paid")
    tax_charged_raw = payload.get("tax_charged")
    tax_charged_dec = (
        parse_non_neg_decimal(tax_charged_raw, "tax_charged")
        if tax_charged_raw is not None
        else None
    )
    coupons_in = payload.get("coupons") or []
    if not isinstance(coupons_in, list):
        raise ApiError(400, "INVALID_COUPONS", "coupons 必须为数组")

    ordered_raw = payload.get("ordered_at")
    rec_raw = payload.get("recorded_at") or ordered_raw
    ordered_iso = normalize_iso(ordered_raw, "ordered_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    ordered_ms = iso_epoch_ms(ordered_iso, "ordered_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    store_country, merch_id, agent_id = resolve_store_attribution(conn, store_id, at_ms=ordered_ms)
    if store_country != country:
        raise ApiError(400, "COUNTRY_MISMATCH", f"门店国家 {store_country} 与订单国家 {country} 不一致")

    store_status = get_store_status_at(conn, store_id, at_ms=ordered_ms)
    if store_status != "ACTIVE":
        raise ApiError(409, "STORE_NOT_ACTIVE", f"门店处于 {store_status} 状态，拒绝接新单")

    rule = find_active_rule(conn, country, at_ms=ordered_ms)
    if rule is None:
        raise ApiError(400, "RULE_NOT_FOUND", f"未找到国家有效清结算规则: {country}")

    settle_ccy = rule["settlement_currency"]
    settle_dec = int(rule["currency_decimals"])
    fx_raw = payload.get("fx_rate")
    if order_currency == settle_ccy:
        if fx_raw is not None and parse_pos_decimal(fx_raw, "fx_rate") != Decimal("1"):
            raise ApiError(400, "INVALID_FX_RATE", "同币种订单 fx_rate 必须为 1 或 null")
        fx = Decimal("1")
    else:
        if fx_raw is None:
            q_fx = lookup_fx_quote(conn, order_currency, settle_ccy, ordered_iso[:10])
            if q_fx is None:
                raise ApiError(409, "MISSING_FX_RATE", f"跨币种订单未传 fx_rate 且未配置有效汇率牌价: {order_currency}->{settle_ccy}")
            fx = q_fx["rate"]
        else:
            fx = parse_pos_decimal(fx_raw, "fx_rate")

    ord_dec = settle_dec if order_currency == settle_ccy else get_currency_decimals(conn, order_currency)

    # 核销优惠券并扣减联合营销活动预算池
    tot_disc_ord, coupon_records, line_disc_settle = redeem_and_allocate_coupons(
        conn,
        coupons_in=coupons_in,
        clean_lines=clean_lines,
        fx=fx,
        order_currency=order_currency,
        settle_ccy=settle_ccy,
        ord_dec=ord_dec,
        settle_dec=settle_dec,
        ordered_iso=ordered_iso,
        ordered_ms=ordered_ms,
        rec_iso=rec_iso,
        rec_ms=rec_ms,
        order_id=order_id,
    )

    # 校验顾客实付总额合法性
    if rule["tax_mode"] == "INCLUSIVE":
        expected_paid = quantize_amount(raw_lines_sum + cust_deliv - tot_disc_ord, ord_dec)
        if quantize_amount(customer_paid, ord_dec) != expected_paid:
            raise ApiError(
                400,
                "CUSTOMER_PAID_MISMATCH",
                f"实付金额对账不符: expected={expected_paid}, actual={customer_paid}",
            )
    else:
        if tax_charged_dec is not None:
            ord_tax = quantize_amount(tax_charged_dec, ord_dec)
            expected_paid = quantize_amount(raw_lines_sum + ord_tax + cust_deliv - tot_disc_ord, ord_dec)
            if quantize_amount(customer_paid, ord_dec) != expected_paid:
                raise ApiError(400, "CUSTOMER_PAID_MISMATCH", f"实付金额对账不符: expected={expected_paid}, actual={customer_paid}")
        else:
            # EXCLUSIVE 未显式传 tax_charged：兼容扣除商家自担券后计税
            ord_tax_after_m = sum(
                (
                    quantize_amount(
                        max(
                            Decimal("0"),
                            Decimal(ln["unit_price"]) * Decimal(ln["qty"]) - (line_disc_settle[i]["merchant"] / fx),
                        )
                        * _cat_tax_rate(rule, ln["category"]),
                        ord_dec,
                    )
                    for i, ln in enumerate(clean_lines)
                ),
                Decimal("0"),
            )
            expected_paid = quantize_amount(raw_lines_sum + ord_tax_after_m + cust_deliv - tot_disc_ord, ord_dec)
            if len(coupon_records) == 0 and quantize_amount(customer_paid, ord_dec) != expected_paid:
                raise ApiError(400, "CUSTOMER_PAID_MISMATCH", f"实付金额对账不符: expected={expected_paid}, actual={customer_paid}")
            if len(coupon_records) > 0:
                ord_tax_pre = sum(
                    (
                        quantize_amount(
                            Decimal(ln["unit_price"]) * Decimal(ln["qty"]) * _cat_tax_rate(rule, ln["category"]),
                            ord_dec,
                        )
                        for ln in clean_lines
                    ),
                    Decimal("0"),
                )
                exp_pre = quantize_amount(raw_lines_sum + ord_tax_pre + cust_deliv - tot_disc_ord, ord_dec)
                if quantize_amount(customer_paid, ord_dec) not in (expected_paid, exp_pre):
                    raise ApiError(400, "CUSTOMER_PAID_MISMATCH", f"实付金额对账不符: actual={customer_paid}")

    customer_paid_settle = quantize_amount(customer_paid * fx, settle_dec)
    fx_used_str = fmt_rate(fx, 4)

    conn.execute(
        """
        INSERT INTO orders (
            order_id, create_event_id, channel, country, store_id, rider_id,
            order_currency, settlement_currency, currency_decimals, fx_rate_used, rule_id_used,
            lines_json, tax_charged, coupons_json, coupon_details_json, delivery_pricing_json,
            customer_paid, customer_paid_settle, ordered_at, ordered_ms,
            create_recorded_at, create_recorded_ms, status, funds_stage,
            merchant_id_occ, agent_id_occ, escrow_holder_merchant_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'UNSETTLED', ?, ?, ?)
        """,
        (
            order_id,
            event_id,
            channel,
            country,
            store_id,
            rider_id,
            order_currency,
            settle_ccy,
            settle_dec,
            fx_used_str,
            rule["rule_id"],
            json.dumps(clean_lines, ensure_ascii=False),
            str(tax_charged_dec) if tax_charged_dec is not None else None,
            json.dumps(coupons_in, ensure_ascii=False),
            json.dumps(coupon_records, ensure_ascii=False),
            json.dumps(clean_dp, ensure_ascii=False),
            str(customer_paid),
            str(customer_paid_settle),
            ordered_iso,
            ordered_ms,
            rec_iso,
            rec_ms,
            merch_id,
            agent_id,
            merch_id,
        ),
    )

    staged = conn.execute(
        "SELECT * FROM pending_order_events WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    if staged is not None:
        conn.execute("DELETE FROM pending_order_events WHERE order_id = ?", (order_id,))
        log_ooo_resolved(conn, item_key=f"ORD_EVT:{order_id}", resolved_at=rec_iso, resolved_ms=rec_ms)
        order_row = dict(conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone())
        staged_payload = json.loads(staged["payload_json"])
        if staged["event_type"] == "COMPLETE":
            settled_res = _settle_completion(conn, order_row, staged_payload)
        else:
            settled_res = _settle_cancellation(conn, order_row, staged_payload)
        check_any_stage_fault("ORDER_CREATE_CONVERGE")
        return {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": settled_res["status"],
            "settlement_currency": settled_res["settlement_currency"],
            "splits": settled_res["splits"],
        }

    check_any_stage_fault("ORDER_CREATE")
    return {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CREATED",
    }


def complete_order_api(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 不能为空")
    comp_raw = payload.get("completed_at")
    normalize_iso(comp_raw, "completed_at")
    rec_raw = payload.get("recorded_at") or comp_raw
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        staged = conn.execute(
            "SELECT * FROM pending_order_events WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if staged is not None:
            if staged["event_type"] == "COMPLETE":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_CREATE",
                }
            raise ApiError(409, "ORDER_CONFLICT", "该订单已暂存取消事件，无法再完单")

        conn.execute(
            """
            INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at, recorded_ms)
            VALUES (?, 'COMPLETE', ?, ?, ?, ?)
            """,
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), rec_iso, rec_ms),
        )
        log_ooo_staged(
            conn,
            item_key=f"ORD_EVT:{order_id}",
            kind="ORDER_COMPLETE",
            ref_id=event_id,
            target_id=order_id,
            recorded_at=rec_iso,
            recorded_ms=rec_ms,
        )
        check_any_stage_fault("ORDER_STAGE_COMPLETE")
        return 202, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_CREATE",
        }

    order = dict(order_row)
    if order["status"] == "COMPLETED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": order["settlement_currency"],
            "splits": json.loads(order["net_splits_json"]),
        }
    if order["status"] == "CANCELLED":
        raise ApiError(409, "ORDER_ALREADY_CANCELLED", "已取消订单不可再完单")

    res = _settle_completion(conn, order, payload)
    check_any_stage_fault("FAIL_MID_SETTLEMENT")
    return 200, res


def cancel_order_api(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()

    if not event_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 不能为空")
    if stage not in VALID_CANCEL_STAGES:
        raise ApiError(400, "INVALID_STAGE", f"非法取消阶段: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise ApiError(400, "INVALID_FAULT_PARTY", f"非法责任方: {fault_party}")

    can_raw = payload.get("cancelled_at")
    normalize_iso(can_raw, "cancelled_at")
    rec_raw = payload.get("recorded_at") or can_raw
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        staged = conn.execute(
            "SELECT * FROM pending_order_events WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if staged is not None:
            if staged["event_type"] == "CANCEL":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_CREATE",
                }
            raise ApiError(409, "ORDER_CONFLICT", "该订单已暂存完单事件，无法再取消")

        conn.execute(
            """
            INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at, recorded_ms)
            VALUES (?, 'CANCEL', ?, ?, ?, ?)
            """,
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), rec_iso, rec_ms),
        )
        log_ooo_staged(
            conn,
            item_key=f"ORD_EVT:{order_id}",
            kind="ORDER_CANCEL",
            ref_id=event_id,
            target_id=order_id,
            recorded_at=rec_iso,
            recorded_ms=rec_ms,
        )
        check_any_stage_fault("ORDER_STAGE_CANCEL")
        return 202, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_CREATE",
        }

    order = dict(order_row)
    if order["status"] == "COMPLETED":
        raise ApiError(409, "ORDER_ALREADY_COMPLETED", "已完单订单不可取消")
    if order["status"] == "CANCELLED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "splits": json.loads(order["net_splits_json"]),
        }

    res = _settle_cancellation(conn, order, payload)
    check_any_stage_fault("FAIL_MID_CANCEL")
    return 200, res


def create_refund_api(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    if not event_id or not refund_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 与 refund_id 不能为空")
    if reason not in VALID_REFUND_REASONS:
        raise ApiError(400, "INVALID_REASON", f"非法退款原因: {reason}")

    ref_raw = payload.get("refunded_at")
    normalize_iso(ref_raw, "refunded_at")
    rec_raw = payload.get("recorded_at") or ref_raw
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    dup_applied = conn.execute(
        "SELECT refund_id, order_id FROM order_refunds WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if dup_applied is not None:
        return 200, {
            "ok": True,
            "refund_id": dup_applied["refund_id"],
            "order_id": dup_applied["order_id"],
            "duplicate": True,
            "status": "APPLIED",
        }

    dup_pending = conn.execute(
        "SELECT refund_id, order_id FROM pending_refund_events WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if dup_pending is not None:
        return 202, {
            "ok": True,
            "refund_id": dup_pending["refund_id"],
            "order_id": dup_pending["order_id"],
            "duplicate": True,
            "status": "PENDING_ORDER",
        }

    orow = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if orow is None or orow["status"] == "CREATED":
        conn.execute(
            """
            INSERT INTO pending_refund_events (refund_id, event_id, order_id, payload_json, recorded_at, recorded_ms)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (refund_id, event_id, order_id, json.dumps(payload, ensure_ascii=False), rec_iso, rec_ms),
        )
        log_ooo_staged(
            conn,
            item_key=f"REF_EVT:{refund_id}",
            kind="ORDER_REFUND",
            ref_id=refund_id,
            target_id=order_id,
            recorded_at=rec_iso,
            recorded_ms=rec_ms,
        )
        check_any_stage_fault("ORDER_STAGE_REFUND")
        return 202, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }

    if orow["status"] == "CANCELLED":
        raise ApiError(409, "ORDER_CANCELLED", "已取消订单不支持售后退款")

    order = dict(orow)
    snap = _get_or_reconstruct_snapshot(conn, order)
    res = apply_refund_on_completed_order(conn, order, payload, snap)
    check_any_stage_fault("ORDER_REFUND")
    return 200, res


def adjust_delivery_api(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    adj_id = str(payload.get("adjustment_id") or "").strip()
    reason = str(payload.get("reason") or "")
    if not adj_id:
        raise ApiError(400, "INVALID_PAYLOAD", "adjustment_id 不能为空")

    dup = conn.execute(
        "SELECT order_id FROM delivery_adjustments WHERE adjustment_id = ?",
        (adj_id,),
    ).fetchone()
    if dup is not None:
        return {"ok": True, "adjustment_id": adj_id, "order_id": dup["order_id"], "duplicate": True}

    orow = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if orow is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
    if orow["status"] != "COMPLETED":
        raise ApiError(409, "ORDER_NOT_COMPLETED", "仅已完单订单可追加骑手补贴")
    if not orow["rider_id"]:
        raise ApiError(400, "NO_RIDER_ON_ORDER", "订单缺少骑手信息")

    decimals = int(orow["currency_decimals"])
    ccy = orow["settlement_currency"]
    extra = quantize_amount(parse_pos_decimal(payload.get("extra_rider_payout"), "extra_rider_payout"), decimals)
    p_ratio = parse_non_neg_decimal(payload.get("platform_share_ratio", "1.00"), "platform_share_ratio")
    a_ratio = parse_non_neg_decimal(payload.get("agent_share_ratio", "0.00"), "agent_share_ratio")
    if p_ratio + a_ratio != Decimal("1"):
        raise ApiError(400, "INVALID_SHARE_RATIOS", "platform_share_ratio + agent_share_ratio 必须等于 1")

    occ_raw = payload.get("occurred_at")
    rec_raw = payload.get("recorded_at") or occ_raw
    occ_iso = normalize_iso(occ_raw, "occurred_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    period = period_from_iso(occ_iso)

    p_share = quantize_amount(extra * p_ratio, decimals)
    a_share = extra - p_share
    zero = quantize_amount(Decimal("0"), decimals)

    p_delta = -p_share
    a_delta = -a_share
    r_delta = extra

    new_esc_a = apply_order_followup_delta_to_pools(
        conn,
        entity_id=orow["agent_id_occ"],
        currency=ccy,
        delta=a_delta,
        funds_stage=orow["funds_stage"],
        current_escrow=Decimal(orow["escrow_agent"]),
        occurred_at=occ_iso,
        recorded_at=rec_iso,
        reason="DELIVERY_ADJUSTMENT",
        ref_id=adj_id,
    )
    new_esc_r = apply_order_followup_delta_to_pools(
        conn,
        entity_id=orow["rider_id"],
        currency=ccy,
        delta=r_delta,
        funds_stage=orow["funds_stage"],
        current_escrow=Decimal(orow["escrow_rider"]),
        occurred_at=occ_iso,
        recorded_at=rec_iso,
        reason="DELIVERY_ADJUSTMENT",
        ref_id=adj_id,
    )
    if p_delta != Decimal("0"):
        apply_settled_delta(
            conn,
            entity_id="PLATFORM",
            currency=ccy,
            delta=p_delta,
            occurred_at=occ_iso,
            recorded_at=rec_iso,
            reason="DELIVERY_ADJUSTMENT",
            ref_id=adj_id,
        )

    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        country=orow["country"],
        store_id=orow["store_id"],
        merchant_id=orow["merchant_id_occ"],
        agent_id=orow["agent_id_occ"],
        rider_id=orow["rider_id"],
        merchant_delta=zero,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=zero,
        customer_cash_delta=zero,
        occurred_at=occ_raw if isinstance(occ_raw, str) else occ_iso,
        recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
        explanation=reason or "Extra rider delivery adjustment",
        ref_id=adj_id,
    )

    cur_splits = json.loads(orow["net_splits_json"] or "{}")
    cur_splits["platform_net"] = fmt_amount(Decimal(cur_splits.get("platform_net", "0")) + p_delta, decimals)
    cur_splits["agent_net"] = fmt_amount(Decimal(cur_splits.get("agent_net", "0")) + a_delta, decimals)
    cur_splits["rider_net"] = fmt_amount(Decimal(cur_splits.get("rider_net", "0")) + r_delta, decimals)

    conn.execute(
        """
        UPDATE orders
        SET net_splits_json = ?,
            escrow_agent = ?,
            escrow_rider = ?
        WHERE order_id = ?
        """,
        (json.dumps(cur_splits, ensure_ascii=False), str(new_esc_a), str(new_esc_r), order_id),
    )

    conn.execute(
        """
        INSERT INTO delivery_adjustments (
            adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
            agent_share_ratio, reason, occurred_at, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (adj_id, order_id, str(extra), str(p_ratio), str(a_ratio), reason, occ_iso, rec_iso, rec_ms),
    )
    check_any_stage_fault("DELIVERY_ADJUSTMENT")
    return {"ok": True, "adjustment_id": adj_id, "order_id": order_id}


def settle_brackets_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    settlement_id = str(payload.get("settlement_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    set_raw = payload.get("settled_at")
    rec_raw = payload.get("recorded_at") or set_raw

    if not settlement_id or not country or not period or not set_raw:
        raise ApiError(400, "INVALID_PAYLOAD", "settlement_id、country、period、settled_at 不能为空")

    dup = conn.execute(
        "SELECT response_json FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchone()
    if dup is not None:
        cached = json.loads(dup["response_json"])
        cached["duplicate"] = True
        return cached

    set_iso = normalize_iso(set_raw, "settled_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")

    ord_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ?
          AND status = 'COMPLETED'
          AND settled_period = ?
        ORDER BY settled_ms ASC, order_id ASC
        """,
        (country, period),
    ).fetchall()

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in ord_rows:
        key = (r["merchant_id_occ"], r["settlement_currency"])
        grouped.setdefault(key, []).append(dict(r))

    adjustments_out: list[dict[str, Any]] = []

    for (merch_id, ccy), m_orders in sorted(grouped.items()):
        decimals = int(m_orders[0]["currency_decimals"])
        agent_id = m_orders[-1]["agent_id_occ"]
        zero = quantize_amount(Decimal("0"), decimals)

        running_gmv = Decimal("0")
        target_p_comm = Decimal("0")
        target_a_comm = Decimal("0")
        booked_p_comm = Decimal("0")
        booked_a_comm = Decimal("0")

        tier_keys: list[str] = []
        last_tiers: list[dict[str, Any]] = []

        for ord_d in m_orders:
            snap = _get_or_reconstruct_snapshot(conn, ord_d)
            init_b = Decimal(str(snap["comm_base"]))
            ref_b = Decimal(ord_d.get("refunded_comm_base_settle") or "0")
            net_b = max(Decimal("0"), init_b - ref_b)

            init_p = Decimal(str(snap["initial_p_comm"]))
            init_a = Decimal(str(snap["initial_a_comm"]))
            ref_p = Decimal(ord_d.get("refunded_p_comm_settle") or "0")
            ref_a = Decimal(ord_d.get("refunded_a_comm_settle") or "0")
            booked_p_comm += init_p - ref_p
            booked_a_comm += init_a - ref_a

            rule = get_rule_by_id(conn, ord_d["rule_id_used"])
            tiers, _, _ = resolve_effective_terms(
                conn,
                rule=rule,
                store_id=ord_d["store_id"],
                merchant_id=merch_id,
                at_ms=int(ord_d["settled_ms"]),
            )
            last_tiers = tiers
            tier_keys.append(json.dumps(tiers, sort_keys=True))

            op, oa = compute_progressive_commission(tiers, running_gmv, net_b, decimals)
            target_p_comm += op
            target_a_comm += oa
            running_gmv += net_b

        if len(set(tier_keys)) == 1 and last_tiers:
            target_p_comm, target_a_comm = compute_progressive_commission(
                last_tiers, Decimal("0"), running_gmv, decimals
            )

        adj_row = conn.execute(
            "SELECT cum_p_comm_adj, cum_a_comm_adj FROM merchant_period_bracket_adj WHERE merchant_id = ? AND period = ? AND currency = ?",
            (merch_id, period, ccy),
        ).fetchone()
        prev_p_adj = Decimal(adj_row["cum_p_comm_adj"]) if adj_row is not None else Decimal("0")
        prev_a_adj = Decimal(adj_row["cum_a_comm_adj"]) if adj_row is not None else Decimal("0")

        delta_p = quantize_amount(target_p_comm - (booked_p_comm + prev_p_adj), decimals)
        delta_a = quantize_amount(target_a_comm - (booked_a_comm + prev_a_adj), decimals)
        delta_m = -(delta_p + delta_a)

        if delta_p == zero and delta_a == zero:
            continue

        apply_settled_delta(
            conn,
            entity_id=merch_id,
            currency=ccy,
            delta=delta_m,
            occurred_at=set_iso,
            recorded_at=rec_iso,
            reason="BRACKET_ADJUSTMENT",
            ref_id=settlement_id,
        )
        if delta_a != zero and agent_id:
            apply_settled_delta(
                conn,
                entity_id=agent_id,
                currency=ccy,
                delta=delta_a,
                occurred_at=set_iso,
                recorded_at=rec_iso,
                reason="BRACKET_ADJUSTMENT",
                ref_id=settlement_id,
            )
        if delta_p != zero:
            apply_settled_delta(
                conn,
                entity_id="PLATFORM",
                currency=ccy,
                delta=delta_p,
                occurred_at=set_iso,
                recorded_at=rec_iso,
                reason="BRACKET_ADJUSTMENT",
                ref_id=settlement_id,
            )

        append_ledger_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=period,
            currency=ccy,
            currency_decimals=decimals,
            country=country,
            store_id=None,
            merchant_id=merch_id,
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=delta_m,
            platform_delta=delta_p,
            agent_delta=delta_a,
            rider_delta=zero,
            tax_delta=zero,
            customer_cash_delta=zero,
            occurred_at=set_raw if isinstance(set_raw, str) else set_iso,
            recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
            explanation=f"Monthly progressive bracket settlement ({period})",
            ref_id=settlement_id,
        )

        conn.execute(
            """
            INSERT INTO merchant_period_bracket_adj (merchant_id, period, currency, cum_p_comm_adj, cum_a_comm_adj)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(merchant_id, period, currency) DO UPDATE SET
                cum_p_comm_adj = ?,
                cum_a_comm_adj = ?
            """,
            (
                merch_id,
                period,
                ccy,
                str(prev_p_adj + delta_p),
                str(prev_a_adj + delta_a),
                str(prev_p_adj + delta_p),
                str(prev_a_adj + delta_a),
            ),
        )

        adjustments_out.append(
            {
                "merchant_id": merch_id,
                "currency": ccy,
                "delta_merchant_net": fmt_amount(delta_m, decimals),
                "delta_platform_net": fmt_amount(delta_p, decimals),
                "delta_agent_net": fmt_amount(delta_a, decimals),
            }
        )

    resp = {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments_out),
        "adjustments": adjustments_out,
    }
    conn.execute(
        """
        INSERT INTO bracket_settlements (settlement_id, country, period, settled_at, recorded_at, response_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (settlement_id, country, period, set_iso, rec_iso, json.dumps(resp, ensure_ascii=False)),
    )
    check_any_stage_fault("SETTLE_BRACKETS")
    return resp


def release_settlements_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    release_id = str(payload.get("release_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    until_raw = payload.get("release_until")
    rec_raw = payload.get("recorded_at") or until_raw

    if not release_id or not country or not until_raw:
        raise ApiError(400, "INVALID_PAYLOAD", "release_id、country、release_until 不能为空")

    until_iso = normalize_iso(until_raw, "release_until")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    until_ms = iso_epoch_ms(until_iso, "release_until")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    dup = conn.execute(
        "SELECT released_orders_count FROM settlement_releases WHERE release_id = ?",
        (release_id,),
    ).fetchone()
    if dup is not None:
        return {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": int(dup["released_orders_count"]),
            "duplicate": True,
        }

    due_rows = conn.execute(
        """
        SELECT order_id, settlement_currency, merchant_id_occ, escrow_holder_merchant_id, agent_id_occ, rider_id,
               escrow_merchant, escrow_agent, escrow_rider
        FROM orders
        WHERE country = ?
          AND funds_stage = 'PENDING'
          AND maturity_ms IS NOT NULL
          AND maturity_ms <= ?
        ORDER BY maturity_ms ASC, order_id ASC
        """,
        (country, until_ms),
    ).fetchall()

    count = 0
    for r in due_rows:
        oid = r["order_id"]
        ccy = r["settlement_currency"]
        m_holder = r["escrow_holder_merchant_id"] or r["merchant_id_occ"]
        release_escrow_to_settled(
            conn,
            entity_id=m_holder,
            currency=ccy,
            escrow_amount=Decimal(r["escrow_merchant"]),
            occurred_at=until_iso,
            recorded_at=rec_iso,
            ref_id=release_id,
        )
        release_escrow_to_settled(
            conn,
            entity_id=r["agent_id_occ"],
            currency=ccy,
            escrow_amount=Decimal(r["escrow_agent"]),
            occurred_at=until_iso,
            recorded_at=rec_iso,
            ref_id=release_id,
        )
        release_escrow_to_settled(
            conn,
            entity_id=r["rider_id"],
            currency=ccy,
            escrow_amount=Decimal(r["escrow_rider"]),
            occurred_at=until_iso,
            recorded_at=rec_iso,
            ref_id=release_id,
        )
        conn.execute(
            """
            UPDATE orders
            SET funds_stage = 'RELEASED',
                escrow_merchant = '0',
                escrow_agent = '0',
                escrow_rider = '0',
                release_id = ?,
                released_at = ?,
                release_recorded_at = ?,
                release_recorded_ms = ?
            WHERE order_id = ?
            """,
            (release_id, until_iso, rec_iso, rec_ms, oid),
        )
        count += 1

    conn.execute(
        """
        INSERT INTO settlement_releases (release_id, country, release_until, recorded_at, released_orders_count)
        VALUES (?, ?, ?, ?, ?)
        """,
        (release_id, country, until_iso, rec_iso, count),
    )
    check_any_stage_fault("SETTLEMENT_RELEASE")
    return {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": count,
    }


def explain_order_api(
    conn: sqlite3.Connection,
    order_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
    order = dict(row)

    if as_of_ms is not None and int(order["create_recorded_ms"]) > as_of_ms:
        raise ApiError(404, "ORDER_NOT_FOUND_AS_OF", f"在 as_of={as_of_raw} 时刻订单尚未记录")

    curr_merch, curr_agent = assert_order_access(
        conn,
        actor_id=actor_id,
        store_id=order["store_id"],
        merchant_id_occ=order["merchant_id_occ"],
        agent_id_occ=order["agent_id_occ"],
        as_of_ms=as_of_ms,
    )

    decimals = int(order["currency_decimals"])

    if as_of_ms is None:
        le_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq ASC",
            (order_id,),
        ).fetchall()
        ref_rows = conn.execute(
            "SELECT tax_breakdown_delta_json FROM order_refunds WHERE order_id = ? ORDER BY seq ASC",
            (order_id,),
        ).fetchall()
    else:
        le_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id = ? AND recorded_ms <= ? ORDER BY seq ASC",
            (order_id, as_of_ms),
        ).fetchall()
        ref_rows = conn.execute(
            "SELECT tax_breakdown_delta_json FROM order_refunds WHERE order_id = ? AND recorded_ms <= ? ORDER BY seq ASC",
            (order_id, as_of_ms),
        ).fetchall()

    entries_out: list[dict[str, Any]] = []
    sum_m = sum_p = sum_a = sum_r = sum_t = sum_c = Decimal("0")
    for le in le_rows:
        sum_m += Decimal(le["merchant_delta"])
        sum_p += Decimal(le["platform_delta"])
        sum_a += Decimal(le["agent_delta"])
        sum_r += Decimal(le["rider_delta"])
        sum_t += Decimal(le["tax_delta"])
        sum_c += Decimal(le["customer_cash_delta"])
        entries_out.append(
            {
                "entry_id": le["entry_id"],
                "order_id": le["order_id"],
                "entry_type": le["entry_type"],
                "period": le["period"],
                "currency": le["currency"],
                "merchant_id": le["merchant_id"],
                "agent_id": le["agent_id"],
                "rider_id": le["rider_id"],
                "merchant_delta": le["merchant_delta"],
                "platform_delta": le["platform_delta"],
                "agent_delta": le["agent_delta"],
                "rider_delta": le["rider_delta"],
                "tax_delta": le["tax_delta"],
                "customer_cash_delta": le["customer_cash_delta"],
                "occurred_at": le["occurred_at"],
                "recorded_at": le["recorded_at"],
                "explanation": le["explanation"],
            }
        )

    settled_rec_ms = order.get("settled_recorded_ms")
    is_settled_in_view = settled_rec_ms is not None and (as_of_ms is None or int(settled_rec_ms) <= as_of_ms)

    if not is_settled_in_view:
        status_view = "CREATED"
        funds_stage_view = "UNSETTLED"
        tax_bd_view: dict[str, str] = {}
    else:
        status_view = order["status"]
        rel_rec_ms = order.get("release_recorded_ms")
        if as_of_ms is None:
            funds_stage_view = order["funds_stage"]
        else:
            if rel_rec_ms is not None and int(rel_rec_ms) <= as_of_ms:
                funds_stage_view = "RELEASED"
            elif order["funds_stage"] == "NONE":
                funds_stage_view = "NONE"
            else:
                funds_stage_view = "PENDING"

        init_tbd = json.loads(order["tax_breakdown_json"] or "{}")
        tbd_dec: dict[str, Decimal] = {k: Decimal(str(v)) for k, v in init_tbd.items()}
        for rr in ref_rows:
            rd = json.loads(rr["tax_breakdown_delta_json"] or "{}")
            for k, v in rd.items():
                tbd_dec[k] = tbd_dec.get(k, Decimal("0")) + Decimal(str(v))
        tax_bd_view = {k: fmt_amount(v, decimals) for k, v in tbd_dec.items()}

    net_splits = _format_splits(
        customer_paid=sum_c,
        merchant_net=sum_m,
        platform_net=sum_p,
        agent_net=sum_a,
        rider_net=sum_r,
        tax_amount=sum_t,
        decimals=decimals,
    )

    return {
        "ok": True,
        "order_id": order_id,
        "status": status_view,
        "funds_stage": funds_stage_view,
        "as_of": as_of_raw if as_of_raw else None,
        "settlement_currency": order["settlement_currency"],
        "fx_rate_used": order["fx_rate_used"],
        "rule_id_used": order["rule_id_used"],
        "attribution": {
            "store_id": order["store_id"],
            "merchant_id_at_occurrence": order["merchant_id_occ"],
            "agent_id_at_occurrence": order["agent_id_occ"],
            "current_merchant_id": curr_merch,
            "current_agent_id": curr_agent,
        },
        "tax_breakdown": tax_bd_view,
        "net_splits": net_splits,
        "ledger_entries": entries_out,
    }
