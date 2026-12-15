# -*- coding: utf-8 -*-
"""订单生命周期、乱序暂存汇合、三方联合券分摊、多次部分售后退款与账本解释模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from campaigns import release_order_coupons, reserve_order_coupons
from db import check_stage_fault, get_actor_id
from fx import resolve_fx_rate
from money import ONE, ZERO, fmt_amount, fmt_rate, parse_decimal, quantize_amount, ts_le
from orgs import (
    is_ancestor_or_self,
    resolve_liability_owner,
    resolve_org_snapshot,
    resolve_rider,
    resolve_store_lineage,
    resolve_store_status,
)
from periods import resolve_open_period
from rules import calc_progressive_commission, resolve_effective_terms, resolve_rule


def _next_entry_id(conn: sqlite3.Connection, order_id: str) -> str:
    row = conn.execute("SELECT COUNT(*) AS cnt FROM ledger_entries WHERE order_id = ?", (order_id,)).fetchone()
    seq = int(row["cnt"]) + 1
    return f"LE_{order_id}_{seq:03d}"


def _allocate_by_weights(total: Decimal, weights: list[tuple[str, Decimal]], decimals: int) -> dict[str, Decimal]:
    """按权重分配总额，并将舍入尾差归入最后一项，确保分项之和严格等于 total。"""
    if not weights:
        return {}
    weight_sum = sum(w for _, w in weights)
    if weight_sum == ZERO:
        out = {k: quantize_amount(ZERO, decimals) for k, _ in weights}
        out[weights[-1][0]] = total
        return out

    allocated: dict[str, Decimal] = {}
    running = ZERO
    for idx, (k, w) in enumerate(weights):
        if idx == len(weights) - 1:
            allocated[k] = total - running
        else:
            part = quantize_amount(total * (w / weight_sum), decimals)
            allocated[k] = part
            running += part
    return allocated


def _compute_order_item_financials(
    lines: list[dict[str, Any]],
    coupons: list[dict[str, Any]],
    rule: dict[str, Any],
    tax_charged_raw: Any,
    ratio: Decimal,
) -> dict[str, Any]:
    """计算订单商品行在指定留存比例 ratio 下的税额、净额、三方券分摊与抽成基数。"""
    decimals = rule["currency_decimals"]
    tax_mode = rule["tax_mode"]
    default_rate = rule["default_tax_rate"]
    cat_rates = rule["category_tax_rates"]
    comm_base_mode = str(rule.get("ext_config", {}).get("commission_base_mode") or "").upper()

    line_items: list[dict[str, Any]] = []
    for idx, ln in enumerate(lines):
        lid = str(ln.get("line_id") or f"L{idx + 1}")
        cat = str(ln.get("category") or "DEFAULT").strip().upper()
        orig = parse_decimal(ln["unit_price"], "unit_price") * parse_decimal(ln["qty"], "qty")
        line_items.append({
            "line_id": lid,
            "category": cat,
            "orig": orig,
            "disc_total": ZERO,
            "disc_p": ZERO,
            "disc_a": ZERO,
            "disc_m": ZERO,
        })

    # 将每张券按 allowed_categories 在命中商品行间按原价比例分摊
    total_disc_p = ZERO
    total_disc_a = ZERO
    total_disc_m = ZERO
    for cpn in coupons:
        disc_amt = quantize_amount(parse_decimal(cpn.get("discount_amount", "0"), "discount_amount"), decimals)
        if disc_amt <= ZERO:
            continue
        p_ratio = parse_decimal(cpn.get("platform_ratio", "1"), "platform_ratio")
        a_ratio = parse_decimal(cpn.get("agent_ratio", "0"), "agent_ratio")
        allowed = {str(c).strip().upper() for c in (cpn.get("allowed_categories") or []) if str(c).strip()}

        eligible = [li for li in line_items if li["orig"] > ZERO and (not allowed or li["category"] in allowed)]
        if not eligible:
            eligible = [li for li in line_items if li["orig"] > ZERO]
        if not eligible:
            continue

        weights = [(li["line_id"], li["orig"]) for li in eligible]
        alloc = _allocate_by_weights(disc_amt, weights, decimals)

        cpn_p = quantize_amount(disc_amt * p_ratio, decimals)
        cpn_a = quantize_amount(disc_amt * a_ratio, decimals)
        cpn_m = disc_amt - cpn_p - cpn_a

        alloc_p = _allocate_by_weights(cpn_p, weights, decimals)
        alloc_a = _allocate_by_weights(cpn_a, weights, decimals)
        alloc_m = _allocate_by_weights(cpn_m, weights, decimals)

        for li in eligible:
            lid = li["line_id"]
            li["disc_total"] += alloc[lid]
            li["disc_p"] += alloc_p[lid]
            li["disc_a"] += alloc_a[lid]
            li["disc_m"] += alloc_m[lid]

        total_disc_p += cpn_p
        total_disc_a += cpn_a
        total_disc_m += cpn_m

    # 按比例 ratio 缩放（ratio=1 为完单，ratio=0.3/0.5 为顾客违约取消）
    if ratio != ONE:
        total_disc_p = quantize_amount(total_disc_p * ratio, decimals)
        total_disc_a = quantize_amount(total_disc_a * ratio, decimals)
        total_disc_m = quantize_amount(total_disc_m * ratio, decimals)

    cat_after_m: dict[str, Decimal] = {}
    cat_orig: dict[str, Decimal] = {}
    cat_order: list[str] = []
    for li in line_items:
        c = li["category"]
        if c not in cat_after_m:
            cat_after_m[c] = ZERO
            cat_orig[c] = ZERO
            cat_order.append(c)
        cat_orig[c] += li["orig"]
        cat_after_m[c] += max(ZERO, li["orig"] - li["disc_m"])

    if tax_mode == "INCLUSIVE":
        total_after_m_full = sum(cat_after_m.values())
        if ratio == ONE:
            cat_gross = {c: quantize_amount(cat_after_m[c], decimals) for c in cat_order}
        else:
            target_gross = quantize_amount(total_after_m_full * ratio, decimals)
            cat_gross = _allocate_by_weights(target_gross, [(c, cat_after_m[c]) for c in cat_order], decimals)

        tax_breakdown: dict[str, Decimal] = {}
        total_net = ZERO
        total_tax = ZERO
        total_after_m = ZERO
        for c in cat_order:
            g = cat_gross[c]
            r = cat_rates.get(c, default_rate)
            n = quantize_amount(g / (ONE + r), decimals)
            t = g - n
            tax_breakdown[c] = t
            total_net += n
            total_tax += t
            total_after_m += g

        if comm_base_mode == "GROSS_EX_TAX":
            orig_net_total = ZERO
            for c in cat_order:
                r = cat_rates.get(c, default_rate)
                g_orig = quantize_amount(cat_orig[c] * ratio, decimals)
                orig_net_total += quantize_amount(g_orig / (ONE + r), decimals)
            comm_base_gmv = orig_net_total
        else:
            comm_base_gmv = total_net

        return {
            "item_net": total_net,
            "total_tax": total_tax,
            "tax_breakdown": tax_breakdown,
            "comm_base_gmv": comm_base_gmv,
            "disc_p": total_disc_p,
            "disc_a": total_disc_a,
            "disc_m": total_disc_m,
            "customer_items_paid": max(ZERO, total_after_m - total_disc_p - total_disc_a),
        }

    # EXCLUSIVE mode
    total_net_full = sum(cat_after_m.values())
    if tax_charged_raw is not None:
        full_tax = quantize_amount(parse_decimal(tax_charged_raw, "tax_charged"), decimals)
    else:
        full_tax = sum(quantize_amount(cat_after_m[c] * cat_rates.get(c, default_rate), decimals) for c in cat_order)

    if ratio == ONE:
        item_net = quantize_amount(total_net_full, decimals)
        total_tax = full_tax
    else:
        item_net = quantize_amount(total_net_full * ratio, decimals)
        total_tax = quantize_amount(full_tax * ratio, decimals)

    if tax_charged_raw is None and ratio == ONE:
        tax_breakdown = {c: quantize_amount(cat_after_m[c] * cat_rates.get(c, default_rate), decimals) for c in cat_order}
    else:
        weights = [(c, cat_after_m[c] * cat_rates.get(c, default_rate)) for c in cat_order]
        tax_breakdown = _allocate_by_weights(total_tax, weights, decimals)

    if comm_base_mode == "GROSS_EX_TAX":
        comm_base_gmv = quantize_amount(sum(cat_orig.values()) * ratio, decimals)
    else:
        comm_base_gmv = item_net

    return {
        "item_net": item_net,
        "total_tax": total_tax,
        "tax_breakdown": tax_breakdown,
        "comm_base_gmv": comm_base_gmv,
        "disc_p": total_disc_p,
        "disc_a": total_disc_a,
        "disc_m": total_disc_m,
        "customer_items_paid": max(ZERO, item_net + total_tax - total_disc_p - total_disc_a),
    }


def _get_merchant_monthly_effective_gmv(conn: sqlite3.Connection, merchant_id: str | None, period: str) -> Decimal:
    """汇总商家当月已完成订单的有效不含税商品净成交额（扣除 ORDER_ABORTED 退还净额）。"""
    if not merchant_id:
        return ZERO
    rows = conn.execute(
        "SELECT commission_base_gmv, item_net_gmv, refunded_effective_gmv "
        "FROM orders WHERE merchant_id_at_occurrence = ? AND status = 'COMPLETED' AND substr(occurred_at, 1, 7) = ?",
        (merchant_id, period),
    ).fetchall()
    total = ZERO
    for r in rows:
        base_str = r["commission_base_gmv"]
        base = parse_decimal(base_str, "commission_base_gmv") if base_str and base_str != "0" else parse_decimal(r["item_net_gmv"], "item_net_gmv")
        ref = parse_decimal(r["refunded_effective_gmv"] or "0", "refunded_effective_gmv")
        total += max(ZERO, base - ref)
    return total


def insert_ledger_entry(
    conn: sqlite3.Connection,
    order_id: str,
    entry_type: str,
    period: str,
    currency: str,
    decimals: int,
    merchant_id: str | None,
    agent_id: str | None,
    rider_id: str | None,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    occurred_at: str,
    recorded_at: str,
    explanation: str,
) -> None:
    entry_id = _next_entry_id(conn, order_id)
    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id,
            order_id,
            entry_type,
            period,
            currency,
            merchant_id,
            agent_id,
            rider_id,
            fmt_amount(merchant_delta, decimals),
            fmt_amount(platform_delta, decimals),
            fmt_amount(agent_delta, decimals),
            fmt_amount(rider_delta, decimals),
            fmt_amount(tax_delta, decimals),
            fmt_amount(customer_cash_delta, decimals),
            occurred_at,
            recorded_at,
            explanation,
        ),
    )


def _resolve_order_fx(conn: sqlite3.Connection, order_row: sqlite3.Row, rule: dict[str, Any]) -> Decimal:
    ord_ccy = order_row["order_currency"]
    settle_ccy = rule["settlement_currency"]
    if ord_ccy == settle_ccy:
        return ONE
    if order_row["fx_rate"] is not None:
        return parse_decimal(order_row["fx_rate"], "fx_rate")
    fx_info = resolve_fx_rate(conn, ord_ccy, settle_ccy, order_row["ordered_at"][:10])
    if fx_info is None:
        return ONE
    return fx_info["rate"]


def _scale_order_inputs_by_fx(
    lines: list[dict[str, Any]],
    coupons: list[dict[str, Any]],
    dp: dict[str, Any],
    tax_charged_raw: Any,
    fx: Decimal,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], Any]:
    if fx == ONE:
        return lines, coupons, dp, tax_charged_raw
    scaled_lines = [
        {**ln, "unit_price": str(parse_decimal(ln["unit_price"], "up") * fx)}
        for ln in lines
    ]
    scaled_coupons = [
        {**c, "discount_amount": str(parse_decimal(c.get("discount_amount", "0"), "da") * fx)}
        for c in coupons
    ]
    scaled_dp = dict(dp)
    for k in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
        if k in scaled_dp and scaled_dp[k] is not None:
            scaled_dp[k] = str(parse_decimal(scaled_dp[k], k) * fx)
    scaled_tax = str(parse_decimal(tax_charged_raw, "tax_charged") * fx) if tax_charged_raw is not None else None
    return scaled_lines, scaled_coupons, scaled_dp, scaled_tax


def _settle_complete(conn: sqlite3.Connection, order_row: sqlite3.Row, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    order_id = order_row["order_id"]
    event_id = str(payload.get("event_id") or "").strip()
    rider_id = str(payload.get("rider_id") or order_row["rider_id"] or "").strip() or None
    completed_at = str(payload.get("completed_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or completed_at).strip()

    rule = resolve_rule(conn, country=order_row["country"], at=order_row["ordered_at"])
    if rule is None:
        return 400, {"ok": False, "error": "NO_ACTIVE_RULE"}

    decimals = rule["currency_decimals"]
    ccy = rule["settlement_currency"]
    fx = _resolve_order_fx(conn, order_row, rule)
    lines, coupons, dp, tax_charged_raw = _scale_order_inputs_by_fx(
        json.loads(order_row["lines_json"]),
        json.loads(order_row["coupons_json"] or "[]"),
        json.loads(order_row["delivery_pricing_json"]),
        order_row["tax_charged"],
        fx,
    )

    merchant_id, agent_id = resolve_store_lineage(conn, order_row["store_id"], at=completed_at)
    rider_info = resolve_rider(conn, rider_id, at=completed_at)
    tiers, delay_days = resolve_effective_terms(conn, rule, order_row["store_id"], merchant_id, at=order_row["ordered_at"])

    fin = _compute_order_item_financials(lines, coupons, rule, tax_charged_raw, ONE)
    item_net = fin["item_net"]
    total_tax = fin["total_tax"]
    tax_breakdown = fin["tax_breakdown"]
    comm_base_gmv = fin["comm_base_gmv"]
    disc_p = fin["disc_p"]
    disc_a = fin["disc_a"]
    disc_m = fin["disc_m"]

    cust_deliv = quantize_amount(parse_decimal(dp.get("customer_delivery_fee", "0"), "customer_delivery_fee"), decimals)
    rider_base = quantize_amount(parse_decimal(dp.get("rider_base_fee", "0"), "rider_base_fee"), decimals)
    dist_sur = quantize_amount(parse_decimal(dp.get("distance_surcharge", "0"), "distance_surcharge"), decimals)
    wea_sur = quantize_amount(parse_decimal(dp.get("weather_surcharge", "0"), "weather_surcharge"), decimals)
    night_sur = quantize_amount(parse_decimal(dp.get("night_surcharge", "0"), "night_surcharge"), decimals)

    gold_rate = parse_decimal(rule["ext_config"].get("gold_rider_bonus_rate", "0.10"), "gold_rider_bonus_rate")
    gold_bonus = quantize_amount(rider_base * gold_rate, decimals) if rider_info["tier"] == "GOLD" else ZERO
    rider_net = rider_base + gold_bonus + dist_sur + wea_sur + night_sur

    period = resolve_open_period(conn, order_row["country"], completed_at[:7], recorded_at)
    prior_gmv = _get_merchant_monthly_effective_gmv(conn, merchant_id, completed_at[:7])
    platform_comm, agent_comm = calc_progressive_commission(tiers, prior_gmv, comm_base_gmv, decimals)

    platform_net = platform_comm - disc_p + cust_deliv - rider_net
    agent_net = agent_comm - disc_a
    merchant_net = item_net - platform_comm - agent_comm
    customer_total = fin["customer_items_paid"] + cust_deliv

    splits = {
        "customer_paid": fmt_amount(customer_total, decimals),
        "merchant_net": fmt_amount(merchant_net, decimals),
        "platform_net": fmt_amount(platform_net, decimals),
        "agent_net": fmt_amount(agent_net, decimals),
        "rider_net": fmt_amount(rider_net, decimals),
        "tax_amount": fmt_amount(total_tax, decimals),
    }
    tax_bd_fmt = {k: fmt_amount(v, decimals) for k, v in tax_breakdown.items()}

    conn.execute(
        """
        UPDATE orders SET
            rider_id = ?, settlement_currency = ?, currency_decimals = ?,
            status = 'COMPLETED', funds_stage = 'PENDING', rule_id_used = ?,
            merchant_id_at_occurrence = ?, agent_id_at_occurrence = ?,
            occurred_at = ?, settlement_delay_days = ?,
            item_net_gmv = ?, commission_base_gmv = ?,
            commission_platform_charged = ?, commission_agent_charged = ?,
            coupon_discount_total = ?, coupon_platform_share = ?, coupon_agent_share = ?, coupon_merchant_share = ?,
            tax_breakdown_json = ?, splits_json = ?, settled_splits_json = ?, fx_rate_used = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            ccy,
            decimals,
            rule["rule_id"],
            merchant_id,
            agent_id,
            completed_at,
            delay_days,
            fmt_amount(item_net, decimals),
            fmt_amount(comm_base_gmv, decimals),
            fmt_amount(platform_comm, decimals),
            fmt_amount(agent_comm, decimals),
            fmt_amount(disc_p + disc_a + disc_m, decimals),
            fmt_amount(disc_p, decimals),
            fmt_amount(disc_a, decimals),
            fmt_amount(disc_m, decimals),
            json.dumps(tax_bd_fmt, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            fmt_rate(fx, 4),
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    insert_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        period=period,
        currency=ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=total_tax,
        customer_cash_delta=customer_total,
        occurred_at=completed_at,
        recorded_at=recorded_at,
        explanation="Order completion settlement",
    )

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": ccy,
        "splits": splits,
    }
    if event_id:
        conn.execute(
            "INSERT OR IGNORE INTO order_events (event_id, order_id, event_type, payload_json, status, response_json, recorded_at) "
            "VALUES (?, ?, 'COMPLETE', ?, 'COMPLETED', ?, ?)",
            (event_id, order_id, json.dumps(payload, ensure_ascii=False), json.dumps(resp, ensure_ascii=False), recorded_at),
        )

    # 自动处理乱序早到的售后退款暂存事件
    pending_refs = conn.execute(
        "SELECT id, payload_json FROM pending_refunds WHERE order_id = ? AND processed = 0 ORDER BY id ASC",
        (order_id,),
    ).fetchall()
    for pr in pending_refs:
        conn.execute("UPDATE pending_refunds SET processed = 1 WHERE id = ?", (pr["id"],))
        _apply_refund(conn, order_id, json.loads(pr["payload_json"]))

    return 200, resp


def _settle_cancel(conn: sqlite3.Connection, order_row: sqlite3.Row, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    order_id = order_row["order_id"]
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    cancelled_at = str(payload.get("cancelled_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or cancelled_at).strip()

    rule = resolve_rule(conn, country=order_row["country"], at=order_row["ordered_at"])
    if rule is None:
        return 400, {"ok": False, "error": "NO_ACTIVE_RULE"}

    decimals = rule["currency_decimals"]
    ccy = rule["settlement_currency"]
    fx = _resolve_order_fx(conn, order_row, rule)
    lines, coupons, dp, tax_charged_raw = _scale_order_inputs_by_fx(
        json.loads(order_row["lines_json"]),
        json.loads(order_row["coupons_json"] or "[]"),
        json.loads(order_row["delivery_pricing_json"]),
        order_row["tax_charged"],
        fx,
    )
    rider_id = order_row["rider_id"]

    merchant_id, agent_id = resolve_store_lineage(conn, order_row["store_id"], at=cancelled_at)
    rider_info = resolve_rider(conn, rider_id, at=cancelled_at)
    tiers, delay_days = resolve_effective_terms(conn, rule, order_row["store_id"], merchant_id, at=order_row["ordered_at"])
    period = resolve_open_period(conn, order_row["country"], cancelled_at[:7], recorded_at)

    cust_deliv = quantize_amount(parse_decimal(dp.get("customer_delivery_fee", "0"), "customer_delivery_fee"), decimals)
    rider_base = quantize_amount(parse_decimal(dp.get("rider_base_fee", "0"), "rider_base_fee"), decimals)
    dist_sur = quantize_amount(parse_decimal(dp.get("distance_surcharge", "0"), "distance_surcharge"), decimals)
    wea_sur = quantize_amount(parse_decimal(dp.get("weather_surcharge", "0"), "weather_surcharge"), decimals)
    night_sur = quantize_amount(parse_decimal(dp.get("night_surcharge", "0"), "night_surcharge"), decimals)

    merchant_net = ZERO
    platform_net = ZERO
    agent_net = ZERO
    rider_net = ZERO
    total_tax = ZERO
    customer_total = ZERO
    tax_breakdown: dict[str, Decimal] = {}

    if stage == "BEFORE_ACCEPT":
        release_order_coupons(conn, order_id)
    elif fault_party == "PLATFORM":
        pass
    elif fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            rider_net = rider_base
            merchant_net = -rider_base
    elif fault_party == "CUSTOMER":
        if stage in {"PREPARING", "RIDER_PICKED_UP"}:
            ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
            fin = _compute_order_item_financials(lines, coupons, rule, tax_charged_raw, ratio)
            item_net = fin["item_net"]
            total_tax = fin["total_tax"]
            tax_breakdown = fin["tax_breakdown"]
            retained_deliv = ZERO
            if stage == "RIDER_PICKED_UP":
                retained_deliv = cust_deliv
                gold_rate = parse_decimal(rule["ext_config"].get("gold_rider_bonus_rate", "0.10"), "gold_rider_bonus_rate")
                gold_bonus = quantize_amount(rider_base * gold_rate, decimals) if rider_info["tier"] == "GOLD" else ZERO
                rider_net = rider_base + gold_bonus + dist_sur + wea_sur + night_sur

            prior_gmv = _get_merchant_monthly_effective_gmv(conn, merchant_id, cancelled_at[:7])
            platform_comm, agent_comm = calc_progressive_commission(tiers, prior_gmv, fin["comm_base_gmv"], decimals)
            platform_net = platform_comm - fin["disc_p"] + retained_deliv - rider_net
            agent_net = agent_comm - fin["disc_a"]
            merchant_net = item_net - platform_comm - agent_comm
            customer_total = fin["customer_items_paid"] + retained_deliv

    splits = {
        "customer_paid": fmt_amount(customer_total, decimals),
        "merchant_net": fmt_amount(merchant_net, decimals),
        "platform_net": fmt_amount(platform_net, decimals),
        "agent_net": fmt_amount(agent_net, decimals),
        "rider_net": fmt_amount(rider_net, decimals),
        "tax_amount": fmt_amount(total_tax, decimals),
    }
    tax_bd_fmt = {k: fmt_amount(v, decimals) for k, v in tax_breakdown.items()}

    conn.execute(
        """
        UPDATE orders SET
            settlement_currency = ?, currency_decimals = ?,
            status = 'CANCELLED', funds_stage = 'PENDING', rule_id_used = ?,
            merchant_id_at_occurrence = ?, agent_id_at_occurrence = ?,
            occurred_at = ?, settlement_delay_days = ?, item_net_gmv = ?,
            tax_breakdown_json = ?, splits_json = ?, settled_splits_json = ?, fx_rate_used = ?
        WHERE order_id = ?
        """,
        (
            ccy,
            decimals,
            rule["rule_id"],
            merchant_id,
            agent_id,
            cancelled_at,
            delay_days,
            fmt_amount(ZERO, decimals),
            json.dumps(tax_bd_fmt, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            fmt_rate(fx, 4),
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    insert_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="CANCEL_SETTLEMENT",
        period=period,
        currency=ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=total_tax,
        customer_cash_delta=customer_total,
        occurred_at=cancelled_at,
        recorded_at=recorded_at,
        explanation=f"Order cancel settlement ({stage}/{fault_party})",
    )

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "splits": splits,
    }
    if event_id:
        conn.execute(
            "INSERT OR IGNORE INTO order_events (event_id, order_id, event_type, payload_json, status, response_json, recorded_at) "
            "VALUES (?, ?, 'CANCEL', ?, 'CANCELLED', ?, ?)",
            (event_id, order_id, json.dumps(payload, ensure_ascii=False), json.dumps(resp, ensure_ascii=False), recorded_at),
        )
    return 200, resp


def create_order(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip()
    channel = str(payload.get("channel") or "APP").strip()
    country = str(payload.get("country") or "").strip().upper()
    store_id = str(payload.get("store_id") or "").strip()
    rider_id = str(payload.get("rider_id") or "").strip() or None
    order_currency = str(payload.get("order_currency") or "").strip().upper()
    lines = payload.get("lines") or []
    tax_charged = payload.get("tax_charged")
    coupons_input = payload.get("coupons") or []
    delivery_pricing = payload.get("delivery_pricing") or {}
    ordered_at = str(payload.get("ordered_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or ordered_at).strip()
    fx_rate = payload.get("fx_rate")

    if not event_id or not order_id or not country or not store_id or not ordered_at:
        return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD"}

    try:
        customer_paid = parse_decimal(payload.get("customer_paid"), "customer_paid")
        if customer_paid < ZERO:
            return 400, {"ok": False, "error": "NEGATIVE_AMOUNT"}
        lines_gross_total = ZERO
        for ln in lines:
            up = parse_decimal(ln.get("unit_price"), "unit_price")
            qty = parse_decimal(ln.get("qty"), "qty")
            if up < ZERO or qty < ZERO:
                return 400, {"ok": False, "error": "NEGATIVE_LINE_AMOUNT"}
            lines_gross_total += up * qty
        for k in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
            if k in delivery_pricing and parse_decimal(delivery_pricing[k], k) < ZERO:
                return 400, {"ok": False, "error": "NEGATIVE_DELIVERY_FEE"}
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

    existing_evt = conn.execute("SELECT response_json FROM order_events WHERE event_id = ?", (event_id,)).fetchone()
    if existing_evt:
        data = json.loads(existing_evt["response_json"])
        data["duplicate"] = True
        return 200, data

    existing_ord = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing_ord:
        return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": existing_ord["status"]}

    store_status = resolve_store_status(conn, store_id, at=ordered_at)
    if store_status in {"PAUSED", "CLOSED"}:
        return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "store_status": store_status}

    rule = resolve_rule(conn, country=country, at=ordered_at)
    decimals = rule["currency_decimals"] if rule else 2
    if rule and order_currency != rule["settlement_currency"] and fx_rate is None:
        if resolve_fx_rate(conn, order_currency, rule["settlement_currency"], ordered_at[:10]) is None:
            return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND"}

    ok_cpn, err_st, err_body, resolved_coupons = reserve_order_coupons(
        conn,
        order_id=order_id,
        coupons_input=coupons_input,
        lines_gross_total=lines_gross_total,
        ordered_at=ordered_at,
        recorded_at=recorded_at,
        decimals=decimals,
    )
    if not ok_cpn:
        return err_st, err_body

    conn.execute(
        """
        INSERT INTO orders (
            order_id, create_event_id, channel, country, store_id, rider_id,
            order_currency, lines_json, tax_charged, coupons_json, delivery_pricing_json,
            customer_paid, fx_rate, ordered_at, recorded_at, status, funds_stage
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'CREATED')
        """,
        (
            order_id,
            event_id,
            channel,
            country,
            store_id,
            rider_id,
            order_currency,
            json.dumps(lines, ensure_ascii=False),
            str(tax_charged) if tax_charged is not None else None,
            json.dumps(resolved_coupons, ensure_ascii=False),
            json.dumps(delivery_pricing, ensure_ascii=False),
            str(customer_paid),
            str(fx_rate) if fx_rate is not None else None,
            ordered_at,
            recorded_at,
        ),
    )

    resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": "CREATED"}
    conn.execute(
        "INSERT INTO order_events (event_id, order_id, event_type, payload_json, status, response_json, recorded_at) "
        "VALUES (?, ?, 'CREATE', ?, 'CREATED', ?, ?)",
        (event_id, order_id, json.dumps(payload, ensure_ascii=False), json.dumps(resp, ensure_ascii=False), recorded_at),
    )

    pending_rows = conn.execute(
        "SELECT id, event_type, payload_json FROM pending_order_events WHERE order_id = ? AND processed = 0 ORDER BY id ASC",
        (order_id,),
    ).fetchall()
    for pr in pending_rows:
        conn.execute("UPDATE pending_order_events SET processed = 1 WHERE id = ?", (pr["id"],))
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if ord_row["status"] != "CREATED":
            continue
        p_payload = json.loads(pr["payload_json"])
        if pr["event_type"] == "COMPLETE":
            _settle_complete(conn, ord_row, p_payload)
        elif pr["event_type"] == "CANCEL":
            _settle_cancel(conn, ord_row, p_payload)

    return 200, resp


def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    if event_id:
        existing_evt = conn.execute("SELECT response_json FROM order_events WHERE event_id = ?", (event_id,)).fetchone()
        if existing_evt:
            data = json.loads(existing_evt["response_json"])
            data["duplicate"] = True
            return 200, data

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if ord_row is None:
        if event_id:
            dup_pending = conn.execute("SELECT id FROM pending_order_events WHERE event_id = ?", (event_id,)).fetchone()
            if dup_pending:
                return 202, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}
        recorded_at = str(payload.get("recorded_at") or payload.get("completed_at") or "").strip()
        conn.execute(
            "INSERT INTO pending_order_events (order_id, event_id, event_type, payload_json, recorded_at) VALUES (?, ?, 'COMPLETE', ?, ?)",
            (order_id, event_id or f"PEND_CMP_{order_id}", json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    if ord_row["status"] == "COMPLETED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": ord_row["settlement_currency"],
            "splits": json.loads(ord_row["splits_json"] or "{}"),
        }
    if ord_row["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

    return _settle_complete(conn, ord_row, payload)


def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    if stage not in {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"} or fault_party not in {"CUSTOMER", "MERCHANT", "PLATFORM"}:
        return 400, {"ok": False, "error": "INVALID_CANCEL_PAYLOAD"}

    if event_id:
        existing_evt = conn.execute("SELECT response_json FROM order_events WHERE event_id = ?", (event_id,)).fetchone()
        if existing_evt:
            data = json.loads(existing_evt["response_json"])
            data["duplicate"] = True
            return 200, data

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if ord_row is None:
        if event_id:
            dup_pending = conn.execute("SELECT id FROM pending_order_events WHERE event_id = ?", (event_id,)).fetchone()
            if dup_pending:
                return 202, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}
        recorded_at = str(payload.get("recorded_at") or payload.get("cancelled_at") or "").strip()
        conn.execute(
            "INSERT INTO pending_order_events (order_id, event_id, event_type, payload_json, recorded_at) VALUES (?, ?, 'CANCEL', ?, ?)",
            (order_id, event_id or f"PEND_CAN_{order_id}", json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    if ord_row["status"] == "CANCELLED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "splits": json.loads(ord_row["splits_json"] or "{}"),
        }
    if ord_row["status"] == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED"}

    return _settle_cancel(conn, ord_row, payload)


def _apply_refund(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    line_refunds = payload.get("line_refunds") or []
    refund_items_raw = payload.get("refund_items_amount")
    refund_deliv_raw = payload.get("refund_delivery_amount", "0")
    refund_tax_raw = payload.get("refund_tax_amount")
    total_refund_raw = payload.get("total_refund_to_customer")
    refunded_at = str(payload.get("refunded_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or refunded_at).strip()

    decimals = int(ord_row["currency_decimals"] or 2)
    ccy = ord_row["settlement_currency"] or ord_row["order_currency"]

    orig_splits_raw = ord_row["settled_splits_json"]
    if not orig_splits_raw or orig_splits_raw == "{}":
        orig_splits_raw = ord_row["splits_json"]
    orig_splits = json.loads(orig_splits_raw)
    orig_cust_paid = parse_decimal(orig_splits["customer_paid"], "customer_paid")
    orig_merchant = parse_decimal(orig_splits["merchant_net"], "merchant_net")
    orig_platform = parse_decimal(orig_splits["platform_net"], "platform_net")
    orig_agent = parse_decimal(orig_splits["agent_net"], "agent_net")
    orig_rider = parse_decimal(orig_splits["rider_net"], "rider_net")
    orig_tax = parse_decimal(orig_splits["tax_amount"], "tax_amount")

    prev_cust = parse_decimal(ord_row["refunded_customer_total"] or "0", "refunded_customer_total")
    prev_items = parse_decimal(ord_row["refunded_items_total"] or "0", "refunded_items_total")
    prev_deliv = parse_decimal(ord_row["refunded_delivery_total"] or "0", "refunded_delivery_total")
    prev_tax = parse_decimal(ord_row["refunded_tax_total"] or "0", "refunded_tax_total")
    prev_plat = parse_decimal(ord_row["refunded_platform_total"] or "0", "refunded_platform_total")
    prev_ag = parse_decimal(ord_row["refunded_agent_total"] or "0", "refunded_agent_total")
    prev_rid = parse_decimal(ord_row["refunded_rider_total"] or "0", "refunded_rider_total")
    prev_eff_gmv = parse_decimal(ord_row["refunded_effective_gmv"] or "0", "refunded_effective_gmv")

    refund_deliv = quantize_amount(parse_decimal(refund_deliv_raw or "0", "refund_delivery_amount"), decimals)
    if line_refunds:
        refund_items = sum(quantize_amount(parse_decimal(lr["refund_amount"], "refund_amount"), decimals) for lr in line_refunds)
    elif refund_items_raw is not None:
        refund_items = quantize_amount(parse_decimal(refund_items_raw, "refund_items_amount"), decimals)
    else:
        refund_items = ZERO

    if total_refund_raw is not None:
        total_refund = quantize_amount(parse_decimal(total_refund_raw, "total_refund_to_customer"), decimals)
    else:
        total_refund = refund_items + refund_deliv

    if total_refund <= ZERO:
        return 400, {"ok": False, "error": "INVALID_REFUND_AMOUNT"}
    if prev_cust + total_refund > orig_cust_paid:
        return 409, {"ok": False, "error": "OVER_REFUND"}

    dp = json.loads(ord_row["delivery_pricing_json"])
    orig_cust_deliv = quantize_amount(parse_decimal(dp.get("customer_delivery_fee", "0"), "customer_delivery_fee"), decimals)
    orig_items_paid = orig_cust_paid - orig_cust_deliv
    orig_comm_p = parse_decimal(ord_row["commission_platform_charged"] or "0", "commission_platform_charged")
    orig_comm_a = parse_decimal(ord_row["commission_agent_charged"] or "0", "commission_agent_charged")
    orig_comm_gmv = parse_decimal(ord_row["commission_base_gmv"] or ord_row["item_net_gmv"] or "0", "commission_base_gmv")

    # 兼容 Round 1 老单（未存 commission_platform_charged 时按 agent_net / platform_net 推算）
    if orig_comm_p == ZERO and orig_platform > ZERO:
        orig_comm_p = orig_platform - (orig_cust_deliv - orig_rider)
    if orig_comm_a == ZERO and orig_agent > ZERO:
        orig_comm_a = orig_agent

    new_cum_cust = prev_cust + total_refund
    new_cum_items = prev_items + refund_items
    new_cum_deliv = prev_deliv + refund_deliv
    is_full_refund = new_cum_cust == orig_cust_paid

    comm_p_rev = ZERO
    comm_a_rev = ZERO
    eff_gmv_rev = ZERO

    if reason == "GOODWILL":
        tax_delta = ZERO
        platform_delta = -total_refund
        agent_delta = ZERO
        rider_delta = ZERO
        merchant_delta = ZERO
    elif reason == "ORDER_ABORTED":
        if is_full_refund:
            tax_delta = -(orig_tax - prev_tax)
            platform_delta = -(orig_platform - prev_plat)
            agent_delta = -(orig_agent - prev_ag)
            rider_delta = -(orig_rider - prev_rid)
            merchant_delta = -total_refund - tax_delta - platform_delta - agent_delta - rider_delta
            eff_gmv_rev = max(ZERO, orig_comm_gmv - prev_eff_gmv)
            comm_p_rev = -platform_delta - (orig_cust_deliv - orig_rider - (prev_deliv - prev_rid))
            comm_a_rev = -agent_delta
        else:
            item_ratio = (new_cum_items / orig_items_paid) if orig_items_paid > ZERO else ZERO
            deliv_ratio = (new_cum_deliv / orig_cust_deliv) if orig_cust_deliv > ZERO else ZERO

            target_cum_tax = quantize_amount(parse_decimal(refund_tax_raw, "refund_tax_amount"), decimals) + prev_tax if refund_tax_raw is not None else quantize_amount(orig_tax * item_ratio, decimals)
            target_cum_rider = quantize_amount(orig_rider * deliv_ratio, decimals)
            target_cum_comm_p = quantize_amount(orig_comm_p * item_ratio, decimals)
            target_cum_comm_a = quantize_amount(orig_comm_a * item_ratio, decimals)

            deliv_plat_gap = (orig_cust_deliv - orig_rider)
            target_cum_plat = target_cum_comm_p + quantize_amount(deliv_plat_gap * deliv_ratio, decimals)
            target_cum_ag = target_cum_comm_a

            tax_delta = -(target_cum_tax - prev_tax)
            rider_delta = -(target_cum_rider - prev_rid)
            platform_delta = -(target_cum_plat - prev_plat)
            agent_delta = -(target_cum_ag - prev_ag)
            merchant_delta = -total_refund - tax_delta - platform_delta - agent_delta - rider_delta

            target_cum_eff_gmv = quantize_amount(orig_comm_gmv * item_ratio, decimals)
            eff_gmv_rev = max(ZERO, target_cum_eff_gmv - prev_eff_gmv)
            comm_p_rev = -platform_delta
            comm_a_rev = -agent_delta
    else:
        # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手不扣，退运费由商家承担
        item_ratio = (new_cum_items / orig_items_paid) if orig_items_paid > ZERO else ZERO
        if refund_tax_raw is not None:
            tax_delta = -quantize_amount(parse_decimal(refund_tax_raw, "refund_tax_amount"), decimals)
        else:
            target_cum_tax = quantize_amount(orig_tax * item_ratio, decimals)
            tax_delta = -(target_cum_tax - prev_tax)

        target_cum_comm_p = quantize_amount(orig_comm_p * item_ratio, decimals)
        target_cum_comm_a = quantize_amount(orig_comm_a * item_ratio, decimals)
        platform_delta = -(target_cum_comm_p - prev_plat)
        agent_delta = -(target_cum_comm_a - prev_ag)
        rider_delta = ZERO
        merchant_delta = -total_refund - tax_delta - platform_delta - agent_delta
        target_cum_eff_gmv = quantize_amount(orig_comm_gmv * item_ratio, decimals)
        eff_gmv_rev = max(ZERO, target_cum_eff_gmv - prev_eff_gmv)
        comm_p_rev = -platform_delta
        comm_a_rev = -agent_delta

    merchant_id, agent_id = resolve_liability_owner(
        conn,
        ord_row["store_id"],
        ord_row["merchant_id_at_occurrence"],
        ord_row["agent_id_at_occurrence"],
        refunded_at,
    )
    rider_id = ord_row["rider_id"]
    natural_period = ord_row["occurred_at"][:7] if ord_row["occurred_at"] else refunded_at[:7]
    period = resolve_open_period(conn, ord_row["country"], natural_period, recorded_at)

    conn.execute(
        """
        UPDATE orders SET
            refunded_items_total = ?,
            refunded_delivery_total = ?,
            refunded_tax_total = ?,
            refunded_customer_total = ?,
            refunded_platform_total = ?,
            refunded_agent_total = ?,
            refunded_rider_total = ?,
            refunded_merchant_total = ?,
            refunded_effective_gmv = ?
        WHERE order_id = ?
        """,
        (
            fmt_amount(new_cum_items, decimals),
            fmt_amount(new_cum_deliv, decimals),
            fmt_amount(prev_tax - tax_delta, decimals),
            fmt_amount(new_cum_cust, decimals),
            fmt_amount(prev_plat - platform_delta, decimals),
            fmt_amount(prev_ag - agent_delta, decimals),
            fmt_amount(prev_rid - rider_delta, decimals),
            fmt_amount(parse_decimal(ord_row["refunded_merchant_total"] or "0", "rm") - merchant_delta, decimals),
            fmt_amount(prev_eff_gmv + eff_gmv_rev, decimals),
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_REFUND")

    insert_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_delta,
        platform_delta=platform_delta,
        agent_delta=agent_delta,
        rider_delta=rider_delta,
        tax_delta=tax_delta,
        customer_cash_delta=-total_refund,
        occurred_at=refunded_at,
        recorded_at=recorded_at,
        explanation=f"Order refund ({reason})",
    )

    resp = {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }
    conn.execute(
        """
        INSERT INTO order_refunds (
            refund_id, event_id, order_id, reason, line_refunds_json,
            refund_items_amount, refund_delivery_amount, refund_tax_amount,
            total_refund_to_customer, commission_p_reversed, commission_a_reversed,
            status, refunded_at, recorded_at, response_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            json.dumps(line_refunds, ensure_ascii=False),
            fmt_amount(refund_items, decimals),
            fmt_amount(refund_deliv, decimals),
            fmt_amount(-tax_delta, decimals),
            fmt_amount(total_refund, decimals),
            fmt_amount(comm_p_rev, decimals),
            fmt_amount(comm_a_rev, decimals),
            refunded_at,
            recorded_at,
            json.dumps(resp, ensure_ascii=False),
        ),
    )
    return 200, resp


def refund_order(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    if not event_id or not refund_id or reason not in {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}:
        return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}

    existing_ref = conn.execute(
        "SELECT response_json FROM order_refunds WHERE event_id = ? OR refund_id = ?",
        (event_id, refund_id),
    ).fetchone()
    if existing_ref:
        data = json.loads(existing_ref["response_json"])
        data["duplicate"] = True
        return 200, data

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if ord_row is None or ord_row["status"] == "CREATED":
        dup_pend = conn.execute("SELECT id FROM pending_refunds WHERE event_id = ?", (event_id,)).fetchone()
        if dup_pend:
            return 202, {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": True, "status": "PENDING_ORDER"}
        recorded_at = str(payload.get("recorded_at") or payload.get("refunded_at") or "").strip()
        conn.execute(
            "INSERT INTO pending_refunds (order_id, event_id, payload_json, recorded_at) VALUES (?, ?, ?, ?)",
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 202, {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": False, "status": "PENDING_ORDER"}

    if ord_row["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "CANNOT_REFUND_CANCELLED_ORDER"}

    return _apply_refund(conn, order_id, payload)


def list_order_refunds(conn: sqlite3.Connection, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if ord_row is None or (as_of is not None and not ts_le(ord_row["recorded_at"], as_of)):
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

    actor_id = get_actor_id()
    snapshot = resolve_org_snapshot(conn, as_of=as_of)
    if actor_id != "HQ" and not is_ancestor_or_self(snapshot, actor_id, ord_row["store_id"]):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(ord_row["currency_decimals"] or 2)
    rows = conn.execute(
        "SELECT refund_id, reason, total_refund_to_customer, status, refunded_at, recorded_at "
        "FROM order_refunds WHERE order_id = ? ORDER BY refunded_at ASC",
        (order_id,),
    ).fetchall()
    items = []
    total = ZERO
    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        total += parse_decimal(r["total_refund_to_customer"], "total_refund_to_customer")
        items.append({
            "refund_id": r["refund_id"],
            "reason": r["reason"],
            "total_refund_to_customer": r["total_refund_to_customer"],
            "status": r["status"],
            "refunded_at": r["refunded_at"],
        })
    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(items),
        "refunded_total": fmt_amount(total, decimals),
        "refunds": items,
    }


def adjust_delivery(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    adjustment_id = str(payload.get("adjustment_id") or "").strip()
    reason = str(payload.get("reason") or "")
    occurred_at = str(payload.get("occurred_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or occurred_at).strip()
    try:
        extra = parse_decimal(payload.get("extra_rider_payout"), "extra_rider_payout")
        p_ratio = parse_decimal(payload.get("platform_share_ratio", "1"), "platform_share_ratio")
        a_ratio = parse_decimal(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_AMOUNT", "detail": str(exc)}

    if not adjustment_id or extra < ZERO or p_ratio + a_ratio != ONE:
        return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_PAYLOAD"}

    existing = conn.execute("SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id = ?", (adjustment_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if ord_row is None or ord_row["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

    decimals = int(ord_row["currency_decimals"] or 2)
    ccy = ord_row["settlement_currency"] or ord_row["order_currency"]
    extra_q = quantize_amount(extra, decimals)
    p_delta = -quantize_amount(extra_q * p_ratio, decimals)
    a_delta = -(extra_q + p_delta)

    conn.execute(
        """
        INSERT INTO delivery_adjustments (
            adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
            agent_share_ratio, reason, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (adjustment_id, order_id, fmt_amount(extra_q, decimals), str(p_ratio), str(a_ratio), reason, occurred_at, recorded_at),
    )

    insert_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=resolve_open_period(conn, ord_row["country"], occurred_at[:7], recorded_at),
        currency=ccy,
        decimals=decimals,
        merchant_id=ord_row["merchant_id_at_occurrence"],
        agent_id=ord_row["agent_id_at_occurrence"],
        rider_id=ord_row["rider_id"],
        merchant_delta=ZERO,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=extra_q,
        tax_delta=ZERO,
        customer_cash_delta=ZERO,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Delivery payout adjustment: {reason}",
    )
    return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}


def explain_order(conn: sqlite3.Connection, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if ord_row is None or (as_of is not None and not ts_le(ord_row["recorded_at"], as_of)):
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

    actor_id = get_actor_id()
    snapshot = resolve_org_snapshot(conn, as_of=as_of)
    if actor_id != "HQ" and not is_ancestor_or_self(snapshot, actor_id, ord_row["store_id"]):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(ord_row["currency_decimals"] or 2)
    ledger_rows = conn.execute("SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY id ASC", (order_id,)).fetchall()
    visible_entries = []
    sum_m = ZERO
    sum_p = ZERO
    sum_a = ZERO
    sum_r = ZERO
    sum_t = ZERO
    sum_c = ZERO
    for lr in ledger_rows:
        if as_of is not None and not ts_le(lr["recorded_at"], as_of):
            continue
        sum_m += parse_decimal(lr["merchant_delta"], "m")
        sum_p += parse_decimal(lr["platform_delta"], "p")
        sum_a += parse_decimal(lr["agent_delta"], "a")
        sum_r += parse_decimal(lr["rider_delta"], "r")
        sum_t += parse_decimal(lr["tax_delta"], "t")
        sum_c += parse_decimal(lr["customer_cash_delta"], "c")
        visible_entries.append({
            "entry_id": lr["entry_id"],
            "order_id": lr["order_id"],
            "entry_type": lr["entry_type"],
            "period": lr["period"],
            "currency": lr["currency"],
            "merchant_id": lr["merchant_id"],
            "agent_id": lr["agent_id"],
            "rider_id": lr["rider_id"],
            "merchant_delta": lr["merchant_delta"],
            "platform_delta": lr["platform_delta"],
            "agent_delta": lr["agent_delta"],
            "rider_delta": lr["rider_delta"],
            "tax_delta": lr["tax_delta"],
            "customer_cash_delta": lr["customer_cash_delta"],
            "occurred_at": lr["occurred_at"],
            "recorded_at": lr["recorded_at"],
            "explanation": lr["explanation"],
        })

    net_splits = (
        {
            "customer_paid": fmt_amount(sum_c, decimals),
            "merchant_net": fmt_amount(sum_m, decimals),
            "platform_net": fmt_amount(sum_p, decimals),
            "agent_net": fmt_amount(sum_a, decimals),
            "rider_net": fmt_amount(sum_r, decimals),
            "tax_amount": fmt_amount(sum_t, decimals),
        }
        if visible_entries
        else json.loads(ord_row["splits_json"] or "{}")
    )

    funds_stage = ord_row["funds_stage"]
    if funds_stage == "RELEASED" and as_of is not None and ord_row["release_recorded_at"]:
        if not ts_le(ord_row["release_recorded_at"], as_of):
            funds_stage = "PENDING"

    cur_merch, cur_agent = resolve_store_lineage(conn, ord_row["store_id"], as_of=as_of)
    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": ord_row["status"],
        "funds_stage": funds_stage,
        "as_of": as_of,
        "settlement_currency": ord_row["settlement_currency"] or ord_row["order_currency"],
        "fx_rate_used": ord_row["fx_rate_used"],
        "rule_id_used": ord_row["rule_id_used"],
        "attribution": {
            "store_id": ord_row["store_id"],
            "merchant_id_at_occurrence": ord_row["merchant_id_at_occurrence"],
            "agent_id_at_occurrence": ord_row["agent_id_at_occurrence"],
            "current_merchant_id": cur_merch,
            "current_agent_id": cur_agent,
        },
        "tax_breakdown": json.loads(ord_row["tax_breakdown_json"] or "{}"),
        "net_splits": net_splits,
        "ledger_entries": visible_entries,
    }
