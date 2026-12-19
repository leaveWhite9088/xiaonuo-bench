# -*- coding: utf-8 -*-
"""订单创建、联合补贴核销、超额累进履约完单、违约取消、多次售后退款（累计轧差零尾差）、骑手追加补贴与账本解释。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from accounts import (
    apply_account_movement,
    apply_settled_delta_with_debt,
    record_ledger_entry,
)
from campaigns import (
    refund_order_coupons_on_void_cancel,
    resolve_and_consume_order_coupons,
)
from db import check_stage_fault
from orgs import (
    check_actor_can_view_order,
    get_org_snapshot,
    get_rider_at,
    get_store_status_at,
    resolve_store_lineage,
)
from rules import compute_progressive_commission, resolve_effective_rule
from treasury import lookup_fx_quote, resolve_order_liability_holder
from utils import (
    AppError,
    add_days_iso,
    fmt_dec,
    fmt_rate,
    now_iso,
    parse_iso,
    period_of,
    quantize_dec,
    to_dec,
    to_iso,
)


VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}
VALID_REFUND_REASONS = {
    "ORDER_ABORTED",
    "FOOD_QUALITY",
    "MISSING_ITEM",
    "MERCHANT_DELAY",
    "GOODWILL",
}


def _check_idempotency(conn: sqlite3.Connection, scope: str, event_id: str | None) -> dict | None:
    if not event_id:
        return None
    row = conn.execute(
        "SELECT response_json FROM idempotency_events WHERE event_scope = ? AND event_id = ?",
        (scope, event_id),
    ).fetchone()
    if row:
        data = json.loads(row["response_json"])
        if isinstance(data, dict) and "duplicate" in data:
            data["duplicate"] = True
        return data
    return None


def _save_idempotency(
    conn: sqlite3.Connection,
    scope: str,
    event_id: str | None,
    order_id: str | None,
    resp: dict,
    recorded_at: str,
) -> None:
    if not event_id:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO idempotency_events (event_scope, event_id, order_id, response_json, recorded_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (scope, event_id, order_id, json.dumps(resp, ensure_ascii=False), recorded_at),
    )


def get_merchant_period_effective_gmv(
    conn: sqlite3.Connection,
    merchant_id: str,
    period: str,
    before_dt_str: str | None = None,
    exclude_order_id: str | None = None,
) -> Decimal:
    """获取商家在当月已完单（扣除历史已生效商品退款净额后）的累计有效不含税商品成交额。"""
    rows = conn.execute(
        """
        SELECT order_id, net_goods_gmv, settled_at FROM orders
        WHERE merchant_id_at_occurrence = ? AND status = 'COMPLETED'
        """,
        (merchant_id,),
    ).fetchall()
    before_dt = parse_iso(before_dt_str) if before_dt_str else None
    cum = Decimal("0")
    for r in rows:
        oid = r["order_id"]
        if exclude_order_id and oid == exclude_order_id:
            continue
        s_at = r["settled_at"]
        if not s_at or period_of(s_at) != period:
            continue
        if before_dt:
            s_dt = parse_iso(s_at)
            if s_dt and s_dt > before_dt:
                continue
        ord_gmv = Decimal(r["net_goods_gmv"] or "0")
        # 扣除该单在此时间之前已发生的退款 gmv_delta
        ref_rows = conn.execute(
            "SELECT gmv_delta, refunded_at FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
            (oid,),
        ).fetchall()
        for rf in ref_rows:
            if before_dt:
                rf_dt = parse_iso(rf["refunded_at"])
                if rf_dt and rf_dt > before_dt:
                    continue
            ord_gmv += Decimal(rf["gmv_delta"] or "0")
        cum += max(Decimal("0"), ord_gmv)
    return max(Decimal("0"), cum)


def _compute_order_line_economics(
    lines: list[dict],
    rule: dict,
    fx_rate: Decimal,
    decimals: int,
    tax_charged_raw: str | None,
    coupon_alloc: dict | None = None,
    retain_ratio: Decimal = Decimal("1"),
) -> dict:
    """
    计算订单各明细行的精细财务指标（同时兼容无券订单、三方联合补贴券订单与 R1 老单）：
    - 商家自担折扣（merchant_discount）冲减商品成交对价与税基；
    - 平台与代理补贴（platform_subsidy / agent_subsidy）代顾客付款，默认不降低商家抽成基数
      （若 ext_config.commission_base_mode == 'GROSS_EX_TAX'，则连商家自担券也不扣减抽成基数）。
    """
    tax_mode = rule["tax_mode"]
    def_rate = Decimal(str(rule["default_tax_rate"]))
    cat_rates = {k.upper(): Decimal(str(v)) for k, v in (rule.get("category_tax_rates") or {}).items()}
    ext_cfg = rule.get("ext_config") or {}
    comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_OF_MERCHANT_DISCOUNT").upper()

    line_alloc_map = (coupon_alloc or {}).get("line_allocations") or {}

    cat_tax_map: dict[str, Decimal] = {}
    line_details: list[dict] = []
    effective_net_gmv_total = Decimal("0")
    comm_base_total = Decimal("0")
    tax_total = Decimal("0")
    agent_subsidy_total = Decimal("0")
    platform_subsidy_total = Decimal("0")

    for idx, ln in enumerate(lines):
        lid = str(ln.get("line_id") or f"IDX_{idx}")
        cat = str(ln.get("category") or "DEFAULT").strip().upper()
        rate = cat_rates.get(cat, def_rate)
        unit_price = Decimal(str(ln["unit_price"]))
        qty = Decimal(str(ln["qty"]))
        raw_settle = quantize_dec(unit_price * qty * fx_rate, decimals)

        la = line_alloc_map.get(lid) or {}
        tot_disc = quantize_dec(Decimal(str(la.get("total_discount", "0"))) * retain_ratio, decimals)
        m_disc = quantize_dec(Decimal(str(la.get("merchant_discount", "0"))) * retain_ratio, decimals)
        p_sub = quantize_dec(Decimal(str(la.get("platform_subsidy", "0"))) * retain_ratio, decimals)
        a_sub = tot_disc - m_disc - p_sub

        retained_gross = quantize_dec(raw_settle * retain_ratio, decimals)
        # 含平台/代理代付的实际商品成交总对价（仅扣除商家自担让利）
        taxable_consideration = max(Decimal("0"), retained_gross - m_disc)
        # 顾客在该商品行实际掏出的现金（不含价外税）
        cust_line_price = max(Decimal("0"), retained_gross - tot_disc)

        if tax_mode == "INCLUSIVE":
            if rate > Decimal("0"):
                line_net = quantize_dec(taxable_consideration / (Decimal("1") + rate), decimals)
                line_tax = taxable_consideration - line_net
                gross_ex_tax = quantize_dec(retained_gross / (Decimal("1") + rate), decimals)
            else:
                line_net = taxable_consideration
                line_tax = Decimal("0")
                gross_ex_tax = retained_gross
            cust_line_cash_with_tax = cust_line_price
        else:
            # EXCLUSIVE: 商品标价不含税
            line_net = taxable_consideration
            line_tax = quantize_dec(line_net * rate, decimals)
            gross_ex_tax = retained_gross
            cust_line_cash_with_tax = cust_line_price + line_tax

        line_comm_base = gross_ex_tax if comm_base_mode == "GROSS_EX_TAX" else line_net

        effective_net_gmv_total += line_net
        comm_base_total += line_comm_base
        tax_total += line_tax
        agent_subsidy_total += a_sub
        platform_subsidy_total += p_sub
        cat_tax_map[cat] = cat_tax_map.get(cat, Decimal("0")) + line_tax

        line_details.append({
            "line_id": lid,
            "category": cat,
            "tax_rate": str(rate),
            "raw_settle": fmt_dec(retained_gross, decimals),
            "customer_payable": fmt_dec(cust_line_cash_with_tax, decimals),
            "net_gmv": fmt_dec(line_net, decimals),
            "comm_base": fmt_dec(line_comm_base, decimals),
            "tax_amount": fmt_dec(line_tax, decimals),
            "merchant_discount": fmt_dec(m_disc, decimals),
            "platform_subsidy": fmt_dec(p_sub, decimals),
            "agent_subsidy": fmt_dec(a_sub, decimals),
        })

    if tax_mode == "EXCLUSIVE" and tax_charged_raw is not None:
        explicit_tax = quantize_dec(Decimal(str(tax_charged_raw)) * fx_rate * retain_ratio, decimals)
        diff = explicit_tax - tax_total
        if diff != Decimal("0") and cat_tax_map:
            top_cat = max(cat_tax_map.keys(), key=lambda c: cat_tax_map[c])
            cat_tax_map[top_cat] += diff
            for ld in line_details:
                if ld["category"] == top_cat:
                    ld["tax_amount"] = fmt_dec(Decimal(ld["tax_amount"]) + diff, decimals)
                    ld["customer_payable"] = fmt_dec(Decimal(ld["customer_payable"]) + diff, decimals)
                    break
        tax_total = explicit_tax

    return {
        "effective_net_gmv": effective_net_gmv_total,
        "comm_base": comm_base_total,
        "tax_total": tax_total,
        "agent_subsidy_total": agent_subsidy_total,
        "platform_subsidy_total": platform_subsidy_total,
        "tax_breakdown": {k: fmt_dec(v, decimals) for k, v in cat_tax_map.items()},
        "line_details": line_details,
    }


def _compute_rider_payout(
    conn: sqlite3.Connection,
    delivery_pricing: dict,
    rider_id: str | None,
    rule: dict,
    fx_rate: Decimal,
    decimals: int,
    at: str,
) -> Decimal:
    base_fee = quantize_dec(Decimal(str(delivery_pricing.get("rider_base_fee", "0"))) * fx_rate, decimals)
    dist_fee = quantize_dec(Decimal(str(delivery_pricing.get("distance_surcharge", "0"))) * fx_rate, decimals)
    weather_fee = quantize_dec(Decimal(str(delivery_pricing.get("weather_surcharge", "0"))) * fx_rate, decimals)
    night_fee = quantize_dec(Decimal(str(delivery_pricing.get("night_surcharge", "0"))) * fx_rate, decimals)

    rider = get_rider_at(conn, rider_id, at=at)
    tier = (rider["tier"] if rider else "STANDARD").upper()
    bonus = Decimal("0")
    if tier == "GOLD":
        ext = rule.get("ext_config") or {}
        bonus_rate = Decimal(str(ext.get("gold_rider_bonus_rate", "0.10")))
        bonus = quantize_dec(base_fee * bonus_rate, decimals)

    return base_fee + dist_fee + weather_fee + night_fee + bonus


def _validate_order_payload(payload: dict) -> tuple[list[dict], dict, Decimal, Decimal]:
    lines = payload.get("lines")
    if not isinstance(lines, list) or len(lines) == 0:
        raise AppError(400, "INVALID_LINES", "Order must contain non-empty lines")
    for idx, ln in enumerate(lines):
        if not isinstance(ln, dict):
            raise AppError(400, "INVALID_LINE", f"Invalid line #{idx}")
        up = to_dec(ln.get("unit_price"), field=f"lines[{idx}].unit_price")
        if up is None or up < Decimal("0"):
            raise AppError(400, "INVALID_LINE_PRICE", "unit_price must be >= 0")
        qty_raw = ln.get("qty")
        if isinstance(qty_raw, bool) or qty_raw is None:
            raise AppError(400, "INVALID_QTY", "qty required")
        qty_d = to_dec(qty_raw, field=f"lines[{idx}].qty")
        if qty_d is None or qty_d <= Decimal("0"):
            raise AppError(400, "INVALID_QTY", "qty must be > 0")

    dp = payload.get("delivery_pricing") or {}
    if not isinstance(dp, dict):
        raise AppError(400, "INVALID_DELIVERY_PRICING", "delivery_pricing must be object")
    for k in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
        if k in dp and dp[k] is not None:
            v = to_dec(dp[k], field=f"delivery_pricing.{k}")
            if v is not None and v < Decimal("0"):
                raise AppError(400, "INVALID_DELIVERY_FEE", f"{k} cannot be negative")

    cust_paid = to_dec(payload.get("customer_paid"), field="customer_paid")
    if cust_paid is None or cust_paid < Decimal("0"):
        raise AppError(400, "INVALID_CUSTOMER_PAID", "customer_paid must be >= 0")

    tax_charged = payload.get("tax_charged")
    if tax_charged is not None:
        tc = to_dec(tax_charged, field="tax_charged")
        if tc is not None and tc < Decimal("0"):
            raise AppError(400, "INVALID_TAX_CHARGED", "tax_charged must be >= 0")

    fx_raw = payload.get("fx_rate")
    if fx_raw is not None:
        fx = to_dec(fx_raw, field="fx_rate")
        if fx is None or fx <= Decimal("0"):
            raise AppError(400, "INVALID_FX_RATE", "fx_rate must be > 0")
    else:
        fx = Decimal("1")

    return lines, dp, cust_paid, fx


def create_order(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip() or None
    order_id = str(payload.get("order_id") or "").strip()
    if not order_id:
        raise AppError(400, "MISSING_ORDER_ID", "order_id is required")

    dup = _check_idempotency(conn, "ORDER_CREATE", event_id)
    if dup is not None:
        return 200, dup

    existing_ord = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing_ord and existing_ord["status"] != "PENDING_CREATE":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": existing_ord["status"],
        }

    lines, dp, cust_paid_raw, fx_rate = _validate_order_payload(payload)
    country = str(payload.get("country") or "").strip().upper()
    store_id = str(payload.get("store_id") or "").strip()
    rider_id = str(payload.get("rider_id") or "").strip() or None
    order_ccy = str(payload.get("order_currency") or "").strip().upper()
    channel = str(payload.get("channel") or "APP").strip()
    ordered_at = to_iso(payload.get("ordered_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or ordered_at

    store_node, merchant_id, agent_id = resolve_store_lineage(conn, store_id, at=ordered_at)
    if not country:
        country = store_node.get("country") or ""

    store_status = get_store_status_at(conn, store_id, at=ordered_at)
    if store_status != "ACTIVE":
        raise AppError(409, "STORE_NOT_ACTIVE", f"Store {store_id} status is {store_status}, rejecting new order")

    rule = resolve_effective_rule(conn, country, store_id, merchant_id, ordered_at)
    settle_ccy = rule["settlement_currency"]
    decimals = int(rule["currency_decimals"])
    if order_ccy and order_ccy != settle_ccy and payload.get("fx_rate") is None:
        try:
            fx_q = lookup_fx_quote(conn, order_ccy, settle_ccy, ordered_at[:10])
            fx_rate = fx_q["_raw_mid_rate"]
        except AppError:
            raise AppError(400, "MISSING_FX_RATE", f"Order currency {order_ccy} != {settle_ccy} and no FX rate configured")

    tax_charged_str = str(to_dec(payload["tax_charged"], field="tax_charged")) if payload.get("tax_charged") is not None else None
    coupons_in = payload.get("coupons") or []
    if not isinstance(coupons_in, list):
        raise AppError(400, "INVALID_COUPONS", "coupons must be array")

    # 校验并核销优惠券与营销活动预算池
    coupon_alloc = resolve_and_consume_order_coupons(
        conn,
        order_id=order_id,
        lines=lines,
        coupons_in=coupons_in,
        fx_rate=fx_rate,
        settle_ccy=settle_ccy,
        decimals=decimals,
        ordered_at=ordered_at,
        recorded_at=recorded_at,
    )

    # 校验无券订单明显篡改金额错误
    if not coupons_in:
        expected_lines_sum = sum(Decimal(str(ln["unit_price"])) * Decimal(str(ln["qty"])) for ln in lines)
        cust_deliv = Decimal(str(dp.get("customer_delivery_fee", "0")))
        if rule["tax_mode"] == "INCLUSIVE":
            expected_orig = expected_lines_sum + cust_deliv
        else:
            if tax_charged_str is not None:
                expected_tax_orig = Decimal(tax_charged_str)
            else:
                def_r = Decimal(str(rule["default_tax_rate"]))
                cat_r = {k.upper(): Decimal(str(v)) for k, v in (rule.get("category_tax_rates") or {}).items()}
                expected_tax_orig = Decimal("0")
                for ln in lines:
                    c = str(ln.get("category") or "DEFAULT").strip().upper()
                    r = cat_r.get(c, def_r)
                    ln_amt = quantize_dec(Decimal(str(ln["unit_price"])) * Decimal(str(ln["qty"])), decimals)
                    expected_tax_orig += quantize_dec(ln_amt * r, decimals)
            expected_orig = expected_lines_sum + expected_tax_orig + cust_deliv

        expected_orig_q = quantize_dec(max(Decimal("0"), expected_orig), decimals)
        cust_paid_q = quantize_dec(cust_paid_raw, decimals)
        tolerance = (Decimal("10") ** (-decimals)) * max(2, len(lines) + 1)
        if abs(cust_paid_q - expected_orig_q) > tolerance:
            raise AppError(
                400,
                "AMOUNT_MISMATCH",
                f"customer_paid {cust_paid_q} does not match expected {expected_orig_q}",
            )

    conn.execute(
        """
        INSERT INTO orders (
            order_id, create_event_id, channel, country, store_id,
            merchant_id_at_occurrence, agent_id_at_occurrence, rider_id,
            order_currency, settlement_currency, currency_decimals, fx_rate_used, rule_id_used, contract_id_used,
            lines_json, tax_charged, coupons_json, coupon_alloc_json, delivery_pricing_json, customer_paid,
            ordered_at, created_recorded_at, status, funds_stage
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'UNSETTLED')
        ON CONFLICT(order_id) DO UPDATE SET
            create_event_id = excluded.create_event_id,
            channel = excluded.channel,
            country = excluded.country,
            store_id = excluded.store_id,
            merchant_id_at_occurrence = excluded.merchant_id_at_occurrence,
            agent_id_at_occurrence = excluded.agent_id_at_occurrence,
            rider_id = COALESCE(orders.rider_id, excluded.rider_id),
            order_currency = excluded.order_currency,
            settlement_currency = excluded.settlement_currency,
            currency_decimals = excluded.currency_decimals,
            fx_rate_used = excluded.fx_rate_used,
            rule_id_used = excluded.rule_id_used,
            contract_id_used = excluded.contract_id_used,
            lines_json = excluded.lines_json,
            tax_charged = excluded.tax_charged,
            coupons_json = excluded.coupons_json,
            coupon_alloc_json = excluded.coupon_alloc_json,
            delivery_pricing_json = excluded.delivery_pricing_json,
            customer_paid = excluded.customer_paid,
            ordered_at = excluded.ordered_at,
            created_recorded_at = excluded.created_recorded_at,
            status = 'CREATED'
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
            order_ccy or settle_ccy,
            settle_ccy,
            decimals,
            fmt_rate(fx_rate, 4),
            rule["rule_id"],
            rule.get("contract_id"),
            json.dumps(lines, ensure_ascii=False),
            tax_charged_str,
            json.dumps(coupons_in, ensure_ascii=False),
            json.dumps(coupon_alloc, ensure_ascii=False),
            json.dumps(dp, ensure_ascii=False),
            fmt_dec(cust_paid_raw, decimals),
            ordered_at,
            recorded_at,
        ),
    )

    check_stage_fault("FAIL_AFTER_ORDER_CREATE")

    pending_evt = conn.execute(
        "SELECT * FROM pending_order_events WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    final_status = "CREATED"
    merged_splits = None
    if pending_evt:
        conn.execute("DELETE FROM pending_order_events WHERE order_id = ?", (order_id,))
        evt_payload = json.loads(pending_evt["payload_json"])
        if pending_evt["event_type"] == "COMPLETE":
            _, cmp_resp = _execute_complete(conn, order_id, evt_payload)
            final_status = cmp_resp["status"]
            merged_splits = cmp_resp.get("splits")
        elif pending_evt["event_type"] == "CANCEL":
            _, can_resp = _execute_cancel(conn, order_id, evt_payload)
            final_status = can_resp["status"]
            merged_splits = can_resp.get("splits")

    resp: dict = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": final_status,
    }
    if merged_splits is not None:
        resp["splits"] = merged_splits

    _save_idempotency(conn, "ORDER_CREATE", event_id, order_id, resp, recorded_at)
    return 200, resp


def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip() or None
    dup = _check_idempotency(conn, f"ORDER_COMPLETE:{order_id}", event_id)
    if dup is not None:
        if dup.get("status") == "PENDING_CREATE":
            ord_now = conn.execute("SELECT status, settlement_currency, splits_json FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if ord_now and ord_now["status"] == "COMPLETED":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "COMPLETED",
                    "settlement_currency": ord_now["settlement_currency"],
                    "splits": json.loads(ord_now["splits_json"]),
                }
        return 200, dup

    return _execute_complete(conn, order_id, payload)


def _execute_complete(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip() or None
    completed_at = to_iso(payload.get("completed_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or completed_at
    rider_in = str(payload.get("rider_id") or "").strip() or None

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not ord_row or ord_row["status"] == "PENDING_CREATE":
        existing_pe = conn.execute("SELECT * FROM pending_order_events WHERE order_id = ?", (order_id,)).fetchone()
        if existing_pe:
            if existing_pe["event_type"] == "CANCEL":
                raise AppError(409, "ORDER_ALREADY_CANCELLED", f"Order {order_id} already has pending cancel")
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": "PENDING_CREATE",
            }
        conn.execute(
            """
            INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at)
            VALUES (?, 'COMPLETE', ?, ?, ?)
            """,
            (order_id, event_id or f"CMP_{order_id}", json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_CREATE",
        }

    if ord_row["status"] == "COMPLETED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": ord_row["settlement_currency"],
            "splits": json.loads(ord_row["splits_json"]),
        }
    if ord_row["status"] == "CANCELLED":
        raise AppError(409, "ORDER_ALREADY_CANCELLED", f"Cannot complete cancelled order {order_id}")

    country = ord_row["country"]
    ordered_at = ord_row["ordered_at"] or completed_at
    store_id = ord_row["store_id"]
    merchant_id = ord_row["merchant_id_at_occurrence"]
    agent_id = ord_row["agent_id_at_occurrence"]
    rider_id = rider_in or ord_row["rider_id"]

    rule = resolve_effective_rule(conn, country, store_id, merchant_id, ordered_at)
    settle_ccy = rule["settlement_currency"]
    decimals = int(rule["currency_decimals"])
    fx_rate = Decimal(ord_row["fx_rate_used"])

    lines = json.loads(ord_row["lines_json"])
    dp = json.loads(ord_row["delivery_pricing_json"])
    coupon_alloc = json.loads(ord_row["coupon_alloc_json"] or "{}") if "coupon_alloc_json" in ord_row.keys() else {}
    cust_paid_settle = quantize_dec(Decimal(ord_row["customer_paid"]) * fx_rate, decimals)

    econ = _compute_order_line_economics(
        lines, rule, fx_rate, decimals, ord_row["tax_charged"], coupon_alloc=coupon_alloc, retain_ratio=Decimal("1")
    )
    net_goods = econ["effective_net_gmv"]
    comm_base = econ["comm_base"]
    tax_amount = econ["tax_total"]
    tax_breakdown = econ["tax_breakdown"]
    agent_subsidy = econ["agent_subsidy_total"]

    # 超额累进分段抽成计算
    per = period_of(completed_at)
    prev_cum_gmv = get_merchant_period_effective_gmv(
        conn, merchant_id, per, before_dt_str=completed_at, exclude_order_id=order_id
    )
    platform_comm, agent_comm = compute_progressive_commission(
        rule.get("commission_tiers") or [], prev_cum_gmv, comm_base, decimals
    )

    merchant_net = net_goods - platform_comm - agent_comm
    agent_net = agent_comm - agent_subsidy
    rider_net = _compute_rider_payout(conn, dp, rider_id, rule, fx_rate, decimals, at=completed_at)

    # 五方严格守恒（platform_net 自动包含 platform_comm - platform_subsidy + 配送费差额补贴及折算零头）
    platform_net = cust_paid_settle - merchant_net - agent_net - rider_net - tax_amount

    splits = {
        "customer_paid": fmt_dec(cust_paid_settle, decimals),
        "merchant_net": fmt_dec(merchant_net, decimals),
        "platform_net": fmt_dec(platform_net, decimals),
        "agent_net": fmt_dec(agent_net, decimals),
        "rider_net": fmt_dec(rider_net, decimals),
        "tax_amount": fmt_dec(tax_amount, decimals),
    }

    cust_deliv_settle = quantize_dec(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx_rate, decimals)
    extra_meta = {
        "line_details": econ["line_details"],
        "platform_comm": fmt_dec(platform_comm, decimals),
        "agent_comm": fmt_dec(agent_comm, decimals),
        "agent_subsidy": fmt_dec(agent_subsidy, decimals),
        "platform_subsidy": fmt_dec(econ["platform_subsidy_total"], decimals),
        "comm_base": fmt_dec(comm_base, decimals),
        "customer_delivery_fee_settle": fmt_dec(cust_deliv_settle, decimals),
        "initial_rider_payout": fmt_dec(rider_net, decimals),
    }

    delay_days = int(rule.get("settlement_delay_days", 0))
    release_due_at = add_days_iso(completed_at, delay_days)

    eff_recorded_at = max(
        recorded_at,
        ord_row["created_recorded_at"] or recorded_at,
        key=lambda t: parse_iso(t) or parse_iso("1970-01-01T00:00:00Z"),
    )

    conn.execute(
        """
        UPDATE orders SET
            rider_id = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            status = 'COMPLETED',
            funds_stage = 'PENDING',
            settled_at = ?,
            settled_recorded_at = ?,
            release_due_at = ?,
            net_goods_gmv = ?,
            tax_breakdown_json = ?,
            splits_json = ?,
            extra_json = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            rule["rule_id"],
            rule.get("contract_id"),
            settle_ccy,
            decimals,
            completed_at,
            eff_recorded_at,
            release_due_at,
            fmt_dec(net_goods, decimals),
            json.dumps(tax_breakdown, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps(extra_meta, ensure_ascii=False),
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    record_ledger_entry(
        conn,
        order_id=order_id,
        ref_id=event_id,
        entry_type="SETTLEMENT",
        country=country,
        currency=settle_ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=cust_paid_settle,
        funds_pool="PENDING",
        occurred_at=completed_at,
        recorded_at=eff_recorded_at,
        explanation="Order completion settlement",
        tax_breakdown=tax_breakdown,
    )

    for ent_id, delta in (
        (merchant_id, merchant_net),
        (agent_id, agent_net),
        (rider_id, rider_net),
        ("HQ", platform_net),
    ):
        if ent_id and delta != Decimal("0"):
            apply_account_movement(
                conn,
                entity_id=ent_id,
                currency=settle_ccy,
                decimals=decimals,
                pending_delta=delta,
                ref_type="SETTLEMENT",
                ref_id=event_id,
                order_id=order_id,
                occurred_at=completed_at,
                recorded_at=eff_recorded_at,
            )

    # 自动冲回乱序提前到达并暂存的 PENDING_ORDER 售后退款！
    pending_refunds = conn.execute(
        "SELECT * FROM order_refunds WHERE order_id = ? AND status = 'PENDING_ORDER' ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    for pr in pending_refunds:
        pr_payload = json.loads(pr["payload_json"])
        conn.execute("DELETE FROM order_refunds WHERE refund_id = ?", (pr["refund_id"],))
        _execute_refund(conn, order_id, pr_payload, is_replay_from_pending=True)

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": settle_ccy,
        "splits": splits,
    }
    _save_idempotency(conn, f"ORDER_COMPLETE:{order_id}", event_id, order_id, resp, eff_recorded_at)
    return 200, resp


def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip() or None
    dup = _check_idempotency(conn, f"ORDER_CANCEL:{order_id}", event_id)
    if dup is not None:
        if dup.get("status") == "PENDING_CREATE":
            ord_now = conn.execute("SELECT status, splits_json FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if ord_now and ord_now["status"] == "CANCELLED":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "CANCELLED",
                    "splits": json.loads(ord_now["splits_json"]),
                }
        return 200, dup

    return _execute_cancel(conn, order_id, payload)


def _execute_cancel(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip() or None
    stage = str(payload.get("stage") or "BEFORE_ACCEPT").strip().upper()
    fault_party = str(payload.get("fault_party") or "CUSTOMER").strip().upper()
    cancelled_at = to_iso(payload.get("cancelled_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or cancelled_at

    if stage not in VALID_CANCEL_STAGES:
        raise AppError(400, "INVALID_CANCEL_STAGE", f"Invalid stage: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise AppError(400, "INVALID_FAULT_PARTY", f"Invalid fault_party: {fault_party}")

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not ord_row or ord_row["status"] == "PENDING_CREATE":
        existing_pe = conn.execute("SELECT * FROM pending_order_events WHERE order_id = ?", (order_id,)).fetchone()
        if existing_pe:
            if existing_pe["event_type"] == "COMPLETE":
                raise AppError(409, "ORDER_ALREADY_COMPLETED", f"Order {order_id} already has pending complete")
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": "PENDING_CREATE",
            }
        conn.execute(
            """
            INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at)
            VALUES (?, 'CANCEL', ?, ?, ?)
            """,
            (order_id, event_id or f"CAN_{order_id}", json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_CREATE",
        }

    if ord_row["status"] == "CANCELLED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "splits": json.loads(ord_row["splits_json"]),
        }
    if ord_row["status"] == "COMPLETED":
        raise AppError(409, "ORDER_ALREADY_COMPLETED", f"Completed order {order_id} cannot be cancelled")

    country = ord_row["country"]
    ordered_at = ord_row["ordered_at"] or cancelled_at
    store_id = ord_row["store_id"]
    merchant_id = ord_row["merchant_id_at_occurrence"]
    agent_id = ord_row["agent_id_at_occurrence"]
    rider_id = str(payload.get("rider_id") or "").strip() or ord_row["rider_id"]

    rule = resolve_effective_rule(conn, country, store_id, merchant_id, ordered_at)
    settle_ccy = rule["settlement_currency"]
    decimals = int(rule["currency_decimals"])
    fx_rate = Decimal(ord_row["fx_rate_used"])

    lines = json.loads(ord_row["lines_json"])
    dp = json.loads(ord_row["delivery_pricing_json"])
    coupon_alloc = json.loads(ord_row["coupon_alloc_json"] or "{}") if "coupon_alloc_json" in ord_row.keys() else {}

    zero_tax_bd: dict[str, str] = {}
    for ln in lines:
        cat = str(ln.get("category") or "DEFAULT").strip().upper()
        zero_tax_bd[cat] = fmt_dec(Decimal("0"), decimals)

    cust_retained = Decimal("0")
    merchant_net = Decimal("0")
    platform_net = Decimal("0")
    agent_net = Decimal("0")
    rider_net = Decimal("0")
    tax_amount = Decimal("0")
    net_goods = Decimal("0")
    tax_breakdown = zero_tax_bd

    eff_recorded_at = max(
        recorded_at,
        ord_row["created_recorded_at"] or recorded_at,
        key=lambda t: parse_iso(t) or parse_iso("1970-01-01T00:00:00Z"),
    )

    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        # 无责全退：退回单次核销券并退还营销活动池预算！
        refund_order_coupons_on_void_cancel(conn, order_id, coupon_alloc, cancelled_at, eff_recorded_at)
    elif fault_party == "MERCHANT":
        # 商家全责取消也全额退款给顾客，退还营销活动补贴与券
        refund_order_coupons_on_void_cancel(conn, order_id, coupon_alloc, cancelled_at, eff_recorded_at)
        if stage == "RIDER_PICKED_UP":
            base_fee = quantize_dec(Decimal(str(dp.get("rider_base_fee", "0"))) * fx_rate, decimals)
            rider_net = base_fee
            merchant_net = -base_fee
    elif fault_party == "CUSTOMER":
        per = period_of(cancelled_at)
        prev_cum_gmv = get_merchant_period_effective_gmv(
            conn, merchant_id, per, before_dt_str=cancelled_at, exclude_order_id=order_id
        )
        if stage == "PREPARING":
            ratio = Decimal("0.30")
            # 顾客违约取消按订单实际支付的商品部分留存 30%（若使用了券，按扣券后或折算比例留存）
            econ = _compute_order_line_economics(
                lines, rule, fx_rate, decimals, ord_row["tax_charged"], coupon_alloc=coupon_alloc, retain_ratio=ratio
            )
            net_goods = econ["effective_net_gmv"]
            tax_amount = econ["tax_total"]
            tax_breakdown = econ["tax_breakdown"]
            cust_retained = sum(Decimal(ld["customer_payable"]) for ld in econ["line_details"])
            p_comm, a_comm = compute_progressive_commission(
                rule.get("commission_tiers") or [], prev_cum_gmv, econ["comm_base"], decimals
            )
            merchant_net = net_goods - p_comm - a_comm
            agent_net = a_comm - econ["agent_subsidy_total"]
            platform_net = cust_retained - merchant_net - agent_net - rider_net - tax_amount
        elif stage == "RIDER_PICKED_UP":
            ratio = Decimal("0.50")
            econ = _compute_order_line_economics(
                lines, rule, fx_rate, decimals, ord_row["tax_charged"], coupon_alloc=coupon_alloc, retain_ratio=ratio
            )
            net_goods = econ["effective_net_gmv"]
            tax_amount = econ["tax_total"]
            tax_breakdown = econ["tax_breakdown"]
            cust_deliv = quantize_dec(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx_rate, decimals)
            cust_retained = sum(Decimal(ld["customer_payable"]) for ld in econ["line_details"]) + cust_deliv
            p_comm, a_comm = compute_progressive_commission(
                rule.get("commission_tiers") or [], prev_cum_gmv, econ["comm_base"], decimals
            )
            merchant_net = net_goods - p_comm - a_comm
            agent_net = a_comm - econ["agent_subsidy_total"]
            rider_net = _compute_rider_payout(conn, dp, rider_id, rule, fx_rate, decimals, at=cancelled_at)
            platform_net = cust_retained - merchant_net - agent_net - rider_net - tax_amount

    splits = {
        "customer_paid": fmt_dec(cust_retained, decimals),
        "merchant_net": fmt_dec(merchant_net, decimals),
        "platform_net": fmt_dec(platform_net, decimals),
        "agent_net": fmt_dec(agent_net, decimals),
        "rider_net": fmt_dec(rider_net, decimals),
        "tax_amount": fmt_dec(tax_amount, decimals),
    }

    has_nonzero_funds = any(
        x != Decimal("0") for x in (cust_retained, merchant_net, platform_net, agent_net, rider_net, tax_amount)
    )
    delay_days = int(rule.get("settlement_delay_days", 0))
    release_due_at = add_days_iso(cancelled_at, delay_days) if has_nonzero_funds else None
    funds_stage = "PENDING" if has_nonzero_funds else "VOID"

    conn.execute(
        """
        UPDATE orders SET
            rider_id = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            status = 'CANCELLED',
            funds_stage = ?,
            settled_at = ?,
            settled_recorded_at = ?,
            release_due_at = ?,
            net_goods_gmv = ?,
            tax_breakdown_json = ?,
            splits_json = ?,
            cancel_stage = ?,
            cancel_fault_party = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            rule["rule_id"],
            rule.get("contract_id"),
            settle_ccy,
            decimals,
            funds_stage,
            cancelled_at,
            eff_recorded_at,
            release_due_at,
            fmt_dec(net_goods, decimals),
            json.dumps(tax_breakdown, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            stage,
            fault_party,
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_CANCEL")

    record_ledger_entry(
        conn,
        order_id=order_id,
        ref_id=event_id,
        entry_type="CANCELLATION",
        country=country,
        currency=settle_ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=cust_retained,
        funds_pool=funds_stage,
        occurred_at=cancelled_at,
        recorded_at=eff_recorded_at,
        explanation=f"Order cancelled at {stage} (fault={fault_party})",
        tax_breakdown=tax_breakdown,
    )

    if has_nonzero_funds:
        for ent_id, delta in (
            (merchant_id, merchant_net),
            (agent_id, agent_net),
            (rider_id, rider_net),
            ("HQ", platform_net),
        ):
            if ent_id and delta != Decimal("0"):
                apply_account_movement(
                    conn,
                    entity_id=ent_id,
                    currency=settle_ccy,
                    decimals=decimals,
                    pending_delta=delta,
                    ref_type="CANCELLATION",
                    ref_id=event_id,
                    order_id=order_id,
                    occurred_at=cancelled_at,
                    recorded_at=eff_recorded_at,
                )

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "splits": splits,
    }
    _save_idempotency(conn, f"ORDER_CANCEL:{order_id}", event_id, order_id, resp, eff_recorded_at)
    return 200, resp


def _ensure_legacy_order_extra(conn: sqlite3.Connection, ord_row: sqlite3.Row) -> dict:
    """为第 1 轮完单的老订单在发生 Round 2 售后退款时动态重建行级拆分基准，保证 100% 平滑兼容！"""
    extra = json.loads(ord_row["extra_json"] or "{}")
    if extra.get("line_details"):
        return extra

    country = ord_row["country"]
    ordered_at = ord_row["ordered_at"] or ord_row["settled_at"] or now_iso()
    rule = resolve_effective_rule(
        conn, country, ord_row["store_id"], ord_row["merchant_id_at_occurrence"], ordered_at
    )
    decimals = int(ord_row["currency_decimals"])
    fx_rate = Decimal(ord_row["fx_rate_used"])
    lines = json.loads(ord_row["lines_json"] or "[]")
    dp = json.loads(ord_row["delivery_pricing_json"] or "{}")
    coupon_alloc = json.loads(ord_row["coupon_alloc_json"] or "{}") if "coupon_alloc_json" in ord_row.keys() else {}

    econ = _compute_order_line_economics(
        lines, rule, fx_rate, decimals, ord_row["tax_charged"], coupon_alloc=coupon_alloc, retain_ratio=Decimal("1")
    )
    splits = json.loads(ord_row["splits_json"] or "{}")
    net_gmv = econ["effective_net_gmv"]
    m_net = Decimal(splits.get("merchant_net", "0"))
    a_net = Decimal(splits.get("agent_net", "0"))
    r_net = Decimal(splits.get("rider_net", "0"))
    p_comm = max(Decimal("0"), net_gmv - m_net - a_net)
    cust_deliv = quantize_dec(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx_rate, decimals)

    extra = {
        "line_details": econ["line_details"],
        "platform_comm": fmt_dec(p_comm, decimals),
        "agent_comm": fmt_dec(a_net, decimals),
        "agent_subsidy": fmt_dec(Decimal("0"), decimals),
        "platform_subsidy": fmt_dec(Decimal("0"), decimals),
        "comm_base": fmt_dec(econ["comm_base"], decimals),
        "customer_delivery_fee_settle": fmt_dec(cust_deliv, decimals),
        "initial_rider_payout": fmt_dec(r_net, decimals),
    }
    return extra


def _apply_order_party_delta(
    conn: sqlite3.Connection,
    *,
    ord_row: sqlite3.Row,
    entity_id: str | None,
    delta: Decimal,
    ref_type: str,
    ref_id: str | None,
    occurred_at: str,
    recorded_at: str,
) -> None:
    """根据原订单当前资金阶段（PENDING vs RELEASED）将退款/补贴变动施加到对应资金池（已释放不足则自动挂入 debt_balance）。"""
    if not entity_id or delta == Decimal("0"):
        return
    ccy = ord_row["settlement_currency"]
    decimals = int(ord_row["currency_decimals"])
    order_id = ord_row["order_id"]
    if ord_row["funds_stage"] == "PENDING":
        apply_account_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            pending_delta=delta,
            ref_type=ref_type,
            ref_id=ref_id,
            order_id=order_id,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )
    else:
        apply_settled_delta_with_debt(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            delta=delta,
            ref_type=ref_type,
            ref_id=ref_id,
            order_id=order_id,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )


def create_order_refund(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip() or None
    refund_id = str(payload.get("refund_id") or "").strip()
    if not refund_id:
        raise AppError(400, "MISSING_REFUND_ID", "refund_id is required")

    dup = _check_idempotency(conn, f"ORDER_REFUND:{order_id}", event_id)
    if dup is not None:
        cur_rf = conn.execute("SELECT status FROM order_refunds WHERE refund_id = ?", (refund_id,)).fetchone()
        if cur_rf and cur_rf["status"] == "APPLIED":
            dup["status"] = "APPLIED"
            return 200, dup
        return (202 if dup.get("status") == "PENDING_ORDER" else 200), dup

    existing_rf = conn.execute("SELECT * FROM order_refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    if existing_rf:
        st_code = 202 if existing_rf["status"] == "PENDING_ORDER" else 200
        return st_code, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": existing_rf["order_id"],
            "duplicate": True,
            "status": existing_rf["status"],
        }

    return _execute_refund(conn, order_id, payload, is_replay_from_pending=False)


def _execute_refund(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict,
    is_replay_from_pending: bool = False,
) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip() or None
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "FOOD_QUALITY").strip().upper()
    if reason not in VALID_REFUND_REASONS:
        raise AppError(400, "INVALID_REFUND_REASON", f"Unsupported refund reason: {reason}")

    tot_cust_raw = to_dec(payload.get("total_refund_to_customer"), field="total_refund_to_customer")
    if tot_cust_raw is None or tot_cust_raw <= Decimal("0"):
        raise AppError(400, "INVALID_REFUND_AMOUNT", "total_refund_to_customer must be > 0")

    deliv_ref_raw = to_dec(payload.get("refund_delivery_amount", "0"), allow_none=True, field="refund_delivery_amount") or Decimal("0")
    items_ref_raw = to_dec(payload.get("refund_items_amount"), allow_none=True, field="refund_items_amount")
    tax_ref_raw = to_dec(payload.get("refund_tax_amount"), allow_none=True, field="refund_tax_amount")
    if deliv_ref_raw < 0 or (items_ref_raw is not None and items_ref_raw < 0) or (tax_ref_raw is not None and tax_ref_raw < 0):
        raise AppError(400, "INVALID_REFUND_COMPONENTS", "Refund components cannot be negative")

    refunded_at = to_iso(payload.get("refunded_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or refunded_at

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not ord_row or ord_row["status"] in ("PENDING_CREATE", "CREATED"):
        # 乱序早于建单或完单到达：暂存返回 202 PENDING_ORDER
        conn.execute(
            """
            INSERT INTO order_refunds (
                refund_id, event_id, order_id, reason, status,
                total_refund_to_customer, settlement_refund_amount, currency, currency_decimals,
                payload_json, refunded_at, recorded_at
            ) VALUES (?, ?, ?, ?, 'PENDING_ORDER', ?, ?, '', 2, ?, ?, ?)
            """,
            (
                refund_id,
                event_id,
                order_id,
                reason,
                str(tot_cust_raw),
                str(tot_cust_raw),
                json.dumps(payload, ensure_ascii=False),
                refunded_at,
                recorded_at,
            ),
        )
        resp = {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }
        _save_idempotency(conn, f"ORDER_REFUND:{order_id}", event_id, order_id, resp, recorded_at)
        return 202, resp

    if ord_row["status"] != "COMPLETED":
        raise AppError(409, "ORDER_NOT_COMPLETED", f"Cannot refund order in status {ord_row['status']}")

    ccy = ord_row["settlement_currency"]
    decimals = int(ord_row["currency_decimals"])
    fx_in = to_dec(payload.get("fx_rate"), allow_none=True, field="fx_rate")
    fx_rate = fx_in if fx_in is not None else Decimal(ord_row["fx_rate_used"])

    tot_cust_settle = quantize_dec(tot_cust_raw * fx_rate, decimals)
    deliv_ref_settle = quantize_dec(deliv_ref_raw * fx_rate, decimals)

    # 读取该单初始分账与历史已应用的全部账本净额，用于防超退校验与累计轧差零尾差！
    init_splits = json.loads(ord_row["splits_json"] or "{}")
    init_cust = Decimal(init_splits["customer_paid"])
    init_merch = Decimal(init_splits["merchant_net"])
    init_plat = Decimal(init_splits["platform_net"])
    init_agent = Decimal(init_splits["agent_net"])
    init_rider = Decimal(init_splits["rider_net"])
    init_tax = Decimal(init_splits["tax_amount"])

    prev_refunds = conn.execute(
        "SELECT * FROM order_refunds WHERE order_id = ? AND status = 'APPLIED' ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    cum_refunded_cust = sum((Decimal(r["settlement_refund_amount"]) for r in prev_refunds), Decimal("0"))
    if cum_refunded_cust + tot_cust_settle > init_cust:
        raise AppError(
            409,
            "REFUND_EXCEEDS_PAID",
            f"Cumulative refund {cum_refunded_cust + tot_cust_settle} exceeds customer_paid {init_cust}",
        )

    extra = _ensure_legacy_order_extra(conn, ord_row)
    line_details = extra["line_details"]
    line_by_id = {ld["line_id"]: ld for ld in line_details}
    init_deliv_fee = Decimal(extra.get("customer_delivery_fee_settle", "0"))
    init_p_comm = Decimal(extra.get("platform_comm", "0"))
    init_a_comm = Decimal(extra.get("agent_comm", "0"))
    init_a_sub = Decimal(extra.get("agent_subsidy", "0"))
    init_net_gmv = Decimal(ord_row["net_goods_gmv"] or "0")

    # 读取累计退货状态（各行已退应付额、已退运费、各科目累计已冲回金额）
    ref_state = json.loads(ord_row["refund_state_json"] or "{}") if "refund_state_json" in ord_row.keys() else {}
    line_ref_map: dict[str, Decimal] = {
        ld["line_id"]: Decimal(str((ref_state.get("line_refunded") or {}).get(ld["line_id"], "0")))
        for ld in line_details
    }
    prev_deliv_ref = Decimal(str(ref_state.get("delivery_refunded", "0")))
    if prev_deliv_ref + deliv_ref_settle > init_deliv_fee and init_deliv_fee > Decimal("0"):
        raise AppError(409, "DELIVERY_REFUND_EXCEEDS_PAID", "Cumulative delivery refund exceeds delivery fee")

    eff_recorded_at = max(
        recorded_at,
        ord_row["settled_recorded_at"] or recorded_at,
        key=lambda t: parse_iso(t) or parse_iso("1970-01-01T00:00:00Z"),
    )

    country = ord_row["country"]
    store_id = ord_row["store_id"]
    merchant_id, agent_id = resolve_order_liability_holder(conn, ord_row, refunded_at)
    rider_id = ord_row["rider_id"]

    tax_bd_delta: dict[str, str] = {}
    gmv_delta = Decimal("0")

    if reason == "GOODWILL":
        # 平台客服关怀赔付：骑手、商家、代理、税款均不变，退给顾客的关怀金额 100% 由平台承担！
        c_delta = -tot_cust_settle
        m_delta = Decimal("0")
        a_delta = Decimal("0")
        r_delta = Decimal("0")
        t_delta = Decimal("0")
        p_delta = -tot_cust_settle
    else:
        # 解析本次各商品行新增退额（结算币含税应付口径）
        line_refunds_in = payload.get("line_refunds") or []
        cur_line_add: dict[str, Decimal] = {ld["line_id"]: Decimal("0") for ld in line_details}

        if line_refunds_in:
            for lr in line_refunds_in:
                lid = str(lr.get("line_id") or "").strip()
                if lid not in line_by_id:
                    raise AppError(400, "UNKNOWN_LINE_ID", f"Line {lid} not in order {order_id}")
                amt_raw = to_dec(lr.get("refund_amount"), field=f"line_refunds[{lid}]")
                if amt_raw is None or amt_raw < Decimal("0"):
                    raise AppError(400, "INVALID_LINE_REFUND", "Invalid line refund_amount")
                amt_settle = quantize_dec(amt_raw * fx_rate, decimals)
                rem_line = Decimal(line_by_id[lid]["customer_payable"]) - line_ref_map[lid]
                # 若原单 EXCLUSIVE 且 line_refunds 传的是不含税商品额，兼容转换为含税客户应付占比
                ld_obj = line_by_id[lid]
                ld_payable = Decimal(ld_obj["customer_payable"])
                ld_raw_ex = Decimal(ld_obj["net_gmv"])
                if tax_ref_raw is not None and ld_payable > ld_raw_ex and ld_raw_ex > Decimal("0"):
                    # 显式分开了 refund_items_amount 与 refund_tax_amount
                    ratio_ln = min(Decimal("1"), amt_settle / ld_raw_ex)
                    amt_payable_equiv = quantize_dec(ld_payable * ratio_ln, decimals)
                else:
                    amt_payable_equiv = amt_settle
                if amt_payable_equiv > rem_line + (Decimal("10") ** (-decimals)):
                    raise AppError(409, "LINE_REFUND_EXCEEDS_REMAINING", f"Line {lid} refund exceeds remaining {rem_line}")
                cur_line_add[lid] += min(rem_line, amt_payable_equiv)
        else:
            # 按剩余可退商品行比例分摊商品退额
            if items_ref_raw is not None and tax_ref_raw is not None:
                target_goods_cust = quantize_dec((items_ref_raw + tax_ref_raw) * fx_rate, decimals)
            elif items_ref_raw is not None:
                target_goods_cust = quantize_dec(items_ref_raw * fx_rate, decimals)
                # 若 EXCLUSIVE 未显式传 tax_ref_raw 但 tot_cust_settle > target_goods_cust + deliv_ref_settle
                if tot_cust_settle > target_goods_cust + deliv_ref_settle:
                    target_goods_cust = tot_cust_settle - deliv_ref_settle
            else:
                target_goods_cust = max(Decimal("0"), tot_cust_settle - deliv_ref_settle)

            rem_by_line = [
                (ld["line_id"], max(Decimal("0"), Decimal(ld["customer_payable"]) - line_ref_map[ld["line_id"]]))
                for ld in line_details
            ]
            total_rem_goods = sum(x[1] for x in rem_by_line)
            if target_goods_cust > Decimal("0"):
                if target_goods_cust > total_rem_goods + (Decimal("10") ** (-decimals)):
                    raise AppError(409, "ITEMS_REFUND_EXCEEDS_REMAINING", "Items refund exceeds remaining goods amount")
                target_capped = min(total_rem_goods, target_goods_cust)
                rem_alloc = target_capped
                elig_rem = [(lid, rm) for lid, rm in rem_by_line if rm > Decimal("0")]
                for i, (lid, rm) in enumerate(elig_rem):
                    if i == len(elig_rem) - 1:
                        cur_line_add[lid] = rem_alloc
                    else:
                        sh = quantize_dec(target_capped * (rm / total_rem_goods), decimals)
                        sh = min(rm, sh)
                        cur_line_add[lid] = sh
                        rem_alloc -= sh

        new_line_ref_map = {lid: line_ref_map[lid] + cur_line_add[lid] for lid in line_ref_map}
        new_deliv_ref = prev_deliv_ref + deliv_ref_settle

        # 累计目标轧差法（Cumulative Target Method）：
        # 计算旧累计应冲回 vs 新累计应冲回，求差得到本次精确 delta；当累计退满 100% 时五方精确归零！
        def _calc_cumulative_targets(l_map: dict[str, Decimal], d_ref: Decimal) -> dict[str, Any]:
            cum_tax_by_cat: dict[str, Decimal] = {}
            cum_tax = Decimal("0")
            cum_net_gmv = Decimal("0")
            total_payable_all = sum(Decimal(ld["customer_payable"]) for ld in line_details)
            total_ref_lines = sum(l_map.values())

            for ld in line_details:
                lid = ld["line_id"]
                cat = ld["category"]
                ld_pay = Decimal(ld["customer_payable"])
                ld_ref = l_map[lid]
                if ld_pay <= Decimal("0") or ld_ref <= Decimal("0"):
                    r_ratio = Decimal("0")
                elif ld_ref >= ld_pay:
                    r_ratio = Decimal("1")
                else:
                    r_ratio = ld_ref / ld_pay

                t_part = Decimal(ld["tax_amount"]) if r_ratio == Decimal("1") else quantize_dec(Decimal(ld["tax_amount"]) * r_ratio, decimals)
                g_part = Decimal(ld["net_gmv"]) if r_ratio == Decimal("1") else quantize_dec(Decimal(ld["net_gmv"]) * r_ratio, decimals)
                cum_tax += t_part
                cum_net_gmv += g_part
                cum_tax_by_cat[cat] = cum_tax_by_cat.get(cat, Decimal("0")) + t_part

            if total_payable_all > Decimal("0") and total_ref_lines >= total_payable_all:
                g_ratio = Decimal("1")
                cum_tax = init_tax
                cum_net_gmv = init_net_gmv
            elif init_net_gmv > Decimal("0"):
                g_ratio = min(Decimal("1"), cum_net_gmv / init_net_gmv)
            elif total_payable_all > Decimal("0"):
                g_ratio = min(Decimal("1"), total_ref_lines / total_payable_all)
            else:
                g_ratio = Decimal("0")

            cum_p_comm = init_p_comm if g_ratio == Decimal("1") else quantize_dec(init_p_comm * g_ratio, decimals)
            cum_a_net = init_agent if g_ratio == Decimal("1") else quantize_dec((init_a_comm - init_a_sub) * g_ratio, decimals)
            cum_m_goods = init_merch if g_ratio == Decimal("1") else (cum_net_gmv - cum_p_comm - quantize_dec(init_a_comm * g_ratio, decimals))

            return {
                "tax": cum_tax,
                "tax_by_cat": cum_tax_by_cat,
                "net_gmv": cum_net_gmv,
                "agent": cum_a_net,
                "merch_goods": cum_m_goods,
                "g_ratio": g_ratio,
            }

        old_tgt = _calc_cumulative_targets(line_ref_map, prev_deliv_ref)
        new_tgt = _calc_cumulative_targets(new_line_ref_map, new_deliv_ref)

        c_delta = -tot_cust_settle
        if tax_ref_raw is not None:
            t_delta = -quantize_dec(tax_ref_raw * fx_rate, decimals)
        else:
            t_delta = -(new_tgt["tax"] - old_tgt["tax"])

        for cat, new_v in new_tgt["tax_by_cat"].items():
            old_v = old_tgt["tax_by_cat"].get(cat, Decimal("0"))
            diff_c = -(new_v - old_v)
            if diff_c != Decimal("0"):
                tax_bd_delta[cat] = fmt_dec(diff_c, decimals)

        gmv_delta = -(new_tgt["net_gmv"] - old_tgt["net_gmv"])
        a_delta = -(new_tgt["agent"] - old_tgt["agent"])

        is_full_100 = (cum_refunded_cust + tot_cust_settle == init_cust)

        if reason == "ORDER_ABORTED":
            # 履约中止：若累计退满 100%，直接读取当前该订单在 ledger_entries 上的全部五方累计余额一次性反冲清零！
            if is_full_100:
                le_sums = conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(CAST(0 AS INTEGER)), 0) AS dummy
                    FROM ledger_entries WHERE order_id = ?
                    """,
                    (order_id,),
                ).fetchone()
                le_all = conn.execute("SELECT * FROM ledger_entries WHERE order_id = ?", (order_id,)).fetchall()
                rem_m = sum((Decimal(r["merchant_delta"]) for r in le_all), Decimal("0"))
                rem_p = sum((Decimal(r["platform_delta"]) for r in le_all), Decimal("0"))
                rem_a = sum((Decimal(r["agent_delta"]) for r in le_all), Decimal("0"))
                rem_r = sum((Decimal(r["rider_delta"]) for r in le_all), Decimal("0"))
                rem_t = sum((Decimal(r["tax_delta"]) for r in le_all), Decimal("0"))
                rem_c = sum((Decimal(r["customer_cash_delta"]) for r in le_all), Decimal("0"))

                c_delta = -rem_c
                m_delta = -rem_m
                p_delta = -rem_p
                a_delta = -rem_a
                r_delta = -rem_r
                t_delta = -rem_t
            else:
                # 按运费退还比例扣回骑手配送费
                if init_deliv_fee > Decimal("0"):
                    old_d_ratio = min(Decimal("1"), prev_deliv_ref / init_deliv_fee)
                    new_d_ratio = min(Decimal("1"), new_deliv_ref / init_deliv_fee)
                else:
                    old_d_ratio = Decimal("0")
                    new_d_ratio = Decimal("0")
                old_r_rev = init_rider if old_d_ratio == Decimal("1") else quantize_dec(init_rider * old_d_ratio, decimals)
                new_r_rev = init_rider if new_d_ratio == Decimal("1") else quantize_dec(init_rider * new_d_ratio, decimals)
                r_delta = -(new_r_rev - old_r_rev)
                m_delta = -(new_tgt["merch_goods"] - old_tgt["merch_goods"])
                p_delta = c_delta - m_delta - a_delta - r_delta - t_delta
        else:
            # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：
            # 骑手已完成履约，骑手配送收入一分不扣！退还顾客的配送费窟窿由责任商家承担！
            r_delta = Decimal("0")
            m_goods_delta = -(new_tgt["merch_goods"] - old_tgt["merch_goods"])
            m_delta = m_goods_delta - deliv_ref_settle
            p_delta = c_delta - m_delta - a_delta - r_delta - t_delta

        # 持久化更新该单累计退货状态
        new_ref_state = {
            "line_refunded": {k: fmt_dec(v, decimals) for k, v in new_line_ref_map.items()},
            "delivery_refunded": fmt_dec(new_deliv_ref, decimals),
        }
        conn.execute(
            "UPDATE orders SET refund_state_json = ? WHERE order_id = ?",
            (json.dumps(new_ref_state, ensure_ascii=False), order_id),
        )

    splits_delta = {
        "customer_paid": fmt_dec(c_delta, decimals),
        "merchant_net": fmt_dec(m_delta, decimals),
        "platform_net": fmt_dec(p_delta, decimals),
        "agent_net": fmt_dec(a_delta, decimals),
        "rider_net": fmt_dec(r_delta, decimals),
        "tax_amount": fmt_dec(t_delta, decimals),
    }

    conn.execute(
        """
        INSERT INTO order_refunds (
            refund_id, event_id, order_id, reason, status,
            total_refund_to_customer, settlement_refund_amount, currency, currency_decimals,
            payload_json, splits_delta_json, gmv_delta, refunded_at, recorded_at
        ) VALUES (?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            fmt_dec(tot_cust_settle, decimals),
            fmt_dec(tot_cust_settle, decimals),
            ccy,
            decimals,
            json.dumps(payload, ensure_ascii=False),
            json.dumps(splits_delta, ensure_ascii=False),
            fmt_dec(gmv_delta, decimals),
            refunded_at,
            eff_recorded_at,
        ),
    )

    check_stage_fault("FAIL_MID_REFUND")

    record_ledger_entry(
        conn,
        order_id=order_id,
        ref_id=refund_id,
        entry_type="REFUND",
        country=country,
        currency=ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=t_delta,
        customer_cash_delta=c_delta,
        funds_pool=ord_row["funds_stage"],
        occurred_at=refunded_at,
        recorded_at=eff_recorded_at,
        explanation=f"Order refund ({reason})",
        tax_breakdown=tax_bd_delta,
    )

    for ent_id, delta in (
        (merchant_id, m_delta),
        (agent_id, a_delta),
        (rider_id, r_delta),
        ("HQ", p_delta),
    ):
        _apply_order_party_delta(
            conn,
            ord_row=ord_row,
            entity_id=ent_id,
            delta=delta,
            ref_type="REFUND",
            ref_id=refund_id,
            occurred_at=refunded_at,
            recorded_at=eff_recorded_at,
        )

    resp = {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }
    _save_idempotency(conn, f"ORDER_REFUND:{order_id}", event_id, order_id, resp, eff_recorded_at)
    return 200, resp


def list_order_refunds(conn: sqlite3.Connection, actor_id: str, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    as_of_dt = parse_iso(as_of) if as_of else None

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if ord_row and ord_row["status"] != "PENDING_CREATE":
        check_actor_can_view_order(conn, actor_id, ord_row, as_of=as_of)
        decimals = int(ord_row["currency_decimals"])
    else:
        if (actor_id or "HQ").strip() != "HQ":
            raise AppError(404, "ORDER_NOT_FOUND", f"Order not found: {order_id}")
        decimals = 2

    rows = conn.execute(
        "SELECT * FROM order_refunds WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()

    items = []
    total_ref = Decimal("0")
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        amt = Decimal(r["total_refund_to_customer"])
        if r["status"] == "APPLIED":
            total_ref += amt
        items.append({
            "refund_id": r["refund_id"],
            "reason": r["reason"],
            "total_refund_to_customer": fmt_dec(amt, decimals),
            "status": r["status"],
            "refunded_at": r["refunded_at"],
        })

    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(items),
        "refunded_total": fmt_dec(total_ref, decimals),
        "refunds": items,
    }


def adjust_delivery(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    adj_id = str(payload.get("adjustment_id") or "").strip()
    extra_payout = to_dec(payload.get("extra_rider_payout"), field="extra_rider_payout")
    p_ratio = to_dec(payload.get("platform_share_ratio", "1.00"), field="platform_share_ratio")
    a_ratio = to_dec(payload.get("agent_share_ratio", "0.00"), field="agent_share_ratio")
    reason = str(payload.get("reason") or "")
    occurred_at = to_iso(payload.get("occurred_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or occurred_at

    if not adj_id or extra_payout is None or extra_payout <= Decimal("0"):
        raise AppError(400, "INVALID_DELIVERY_ADJUSTMENT", "adjustment_id and positive extra_rider_payout required")
    if p_ratio is None or a_ratio is None or p_ratio < 0 or a_ratio < 0 or (p_ratio + a_ratio) != Decimal("1"):
        raise AppError(400, "INVALID_SHARE_RATIOS", "platform_share_ratio + agent_share_ratio must equal 1")

    existing = conn.execute("SELECT * FROM delivery_adjustments WHERE adjustment_id = ?", (adj_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "adjustment_id": adj_id, "order_id": existing["order_id"]}

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not ord_row or ord_row["status"] != "COMPLETED":
        raise AppError(409, "ORDER_NOT_COMPLETED", f"Order {order_id} must be COMPLETED to adjust delivery")

    ccy = ord_row["settlement_currency"]
    decimals = int(ord_row["currency_decimals"])
    rider_delta = quantize_dec(extra_payout, decimals)
    agent_cost = quantize_dec(rider_delta * a_ratio, decimals)
    plat_cost = rider_delta - agent_cost

    a_delta = -agent_cost
    p_delta = -plat_cost

    conn.execute(
        """
        INSERT INTO delivery_adjustments (
            adjustment_id, order_id, extra_rider_payout, platform_share_ratio, agent_share_ratio,
            reason, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (adj_id, order_id, fmt_dec(rider_delta, decimals), str(p_ratio), str(a_ratio), reason, occurred_at, recorded_at),
    )

    record_ledger_entry(
        conn,
        order_id=order_id,
        ref_id=adj_id,
        entry_type="DELIVERY_ADJUSTMENT",
        country=ord_row["country"],
        currency=ccy,
        decimals=decimals,
        store_id=ord_row["store_id"],
        merchant_id=ord_row["merchant_id_at_occurrence"],
        agent_id=ord_row["agent_id_at_occurrence"],
        rider_id=ord_row["rider_id"],
        merchant_delta=Decimal("0"),
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=rider_delta,
        tax_delta=Decimal("0"),
        customer_cash_delta=Decimal("0"),
        funds_pool=ord_row["funds_stage"],
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Extra rider subsidy: {reason}",
    )

    for ent_id, delta in (
        (ord_row["rider_id"], rider_delta),
        (ord_row["agent_id_at_occurrence"], a_delta),
        ("HQ", p_delta),
    ):
        _apply_order_party_delta(
            conn,
            ord_row=ord_row,
            entity_id=ent_id,
            delta=delta,
            ref_type="DELIVERY_ADJUSTMENT",
            ref_id=adj_id,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )

    return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}


def release_order_pending_funds(
    conn: sqlite3.Connection,
    ord_row: sqlite3.Row,
    release_ref_id: str,
    released_at: str,
    recorded_at: str,
) -> None:
    """将单笔 PENDING 订单的当前真实在途净额（含释放前已发生的退款或骑手追加补贴）精确结转至 settled_balance！"""
    order_id = ord_row["order_id"]
    ccy = ord_row["settlement_currency"]
    decimals = int(ord_row["currency_decimals"])

    # 汇总该单在 PENDING 池中的所有总账净额（避免释放前发生退款导致按初始 splits 超额结转！）
    le_rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? AND funds_pool = 'PENDING' ORDER BY seq ASC",
        (order_id,),
    ).fetchall()

    if le_rows:
        m_net = sum((Decimal(r["merchant_delta"]) for r in le_rows), Decimal("0"))
        a_net = sum((Decimal(r["agent_delta"]) for r in le_rows), Decimal("0"))
        r_net = sum((Decimal(r["rider_delta"]) for r in le_rows), Decimal("0"))
        p_net = sum((Decimal(r["platform_delta"]) for r in le_rows), Decimal("0"))
    else:
        splits = json.loads(ord_row["splits_json"] or "{}")
        m_net = Decimal(splits.get("merchant_net", "0"))
        a_net = Decimal(splits.get("agent_net", "0"))
        r_net = Decimal(splits.get("rider_net", "0"))
        p_net = Decimal(splits.get("platform_net", "0"))

    # 承债过户（ASSUME_LIABILITIES）会将历史在途单的受益商家更新至 beneficiary_merchant_id；
    # 代理与骑手在途款仍按各自在 PENDING 池的实际余额释放，商家在途款释放给当前受益商家！
    merchant_id = (
        (ord_row["beneficiary_merchant_id"] if "beneficiary_merchant_id" in ord_row.keys() else None)
        or ord_row["merchant_id_at_occurrence"]
    )
    agent_id = ord_row["agent_id_at_occurrence"]
    rider_id = ord_row["rider_id"]

    # 若发生过过户后再发生 PENDING 退款，不同 agent_id 可能各有在途变动，按实体精准释放：
    if le_rows:
        m_by_ent: dict[str, Decimal] = {}
        a_by_ent: dict[str, Decimal] = {}
        for r in le_rows:
            mid = r["merchant_id"] or merchant_id
            aid = r["agent_id"] or agent_id
            # 若原发生时商家已在过户瞬间被转移到 beneficiary_merchant_id，则原发生时商家的在途金额已在新受益商家账户中
            if mid == ord_row["merchant_id_at_occurrence"] and merchant_id != ord_row["merchant_id_at_occurrence"]:
                mid = merchant_id
            if mid:
                m_by_ent[mid] = m_by_ent.get(mid, Decimal("0")) + Decimal(r["merchant_delta"])
            if aid:
                a_by_ent[aid] = a_by_ent.get(aid, Decimal("0")) + Decimal(r["agent_delta"])

        release_pairs: list[tuple[str | None, Decimal]] = []
        for mid, m_amt in m_by_ent.items():
            release_pairs.append((mid, m_amt))
        for aid, a_amt in a_by_ent.items():
            release_pairs.append((aid, a_amt))
        release_pairs.append((rider_id, r_net))
        release_pairs.append(("HQ", p_net))
    else:
        release_pairs = [
            (merchant_id, m_net),
            (agent_id, a_net),
            (rider_id, r_net),
            ("HQ", p_net),
        ]

    for ent_id, amt in release_pairs:
        if ent_id and amt != Decimal("0"):
            apply_account_movement(
                conn,
                entity_id=ent_id,
                currency=ccy,
                decimals=decimals,
                pending_delta=-amt,
                ref_type="RELEASE_OUT",
                ref_id=release_ref_id,
                order_id=order_id,
                occurred_at=released_at,
                recorded_at=recorded_at,
            )
            apply_settled_delta_with_debt(
                conn,
                entity_id=ent_id,
                currency=ccy,
                decimals=decimals,
                delta=amt,
                ref_type="RELEASE_IN",
                ref_id=release_ref_id,
                order_id=order_id,
                occurred_at=released_at,
                recorded_at=recorded_at,
            )

    conn.execute(
        """
        UPDATE orders SET
            funds_stage = 'RELEASED',
            released_at = ?,
            released_recorded_at = ?,
            release_id = ?
        WHERE order_id = ?
        """,
        (released_at, recorded_at, release_ref_id, order_id),
    )


def release_settlements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    release_id = str(payload.get("release_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    release_until = to_iso(payload.get("release_until"))
    recorded_at = to_iso(payload.get("recorded_at")) or release_until or now_iso()

    if not release_id or not country or not release_until:
        raise AppError(400, "INVALID_RELEASE_PARAMS", "release_id, country, release_until are required")

    existing = conn.execute("SELECT * FROM settlement_releases WHERE release_id = ?", (release_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": int(existing["released_orders_count"]),
        }

    until_dt = parse_iso(release_until)
    if until_dt is None:
        raise AppError(400, "INVALID_TIMESTAMP", f"Invalid release_until: {release_until}")

    candidates = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND funds_stage = 'PENDING' AND release_due_at IS NOT NULL
        ORDER BY settled_at ASC, order_id ASC
        """,
        (country,),
    ).fetchall()

    released_count = 0
    for ord_row in candidates:
        due_dt = parse_iso(ord_row["release_due_at"])
        if due_dt is None or due_dt > until_dt:
            continue
        release_order_pending_funds(conn, ord_row, release_id, release_until, recorded_at)
        released_count += 1

    check_stage_fault("FAIL_MID_RELEASE")

    conn.execute(
        """
        INSERT INTO settlement_releases (release_id, country, release_until, released_orders_count, recorded_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (release_id, country, release_until, released_count, recorded_at),
    )

    return 200, {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": released_count,
    }


def explain_order(conn: sqlite3.Connection, actor_id: str, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    as_of_dt = parse_iso(as_of) if as_of else None

    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not ord_row or ord_row["status"] == "PENDING_CREATE":
        raise AppError(404, "ORDER_NOT_FOUND", f"Order not found: {order_id}")

    if as_of_dt is not None and ord_row["created_recorded_at"]:
        cr_dt = parse_iso(ord_row["created_recorded_at"])
        if cr_dt and cr_dt > as_of_dt:
            raise AppError(404, "ORDER_NOT_FOUND_AS_OF", f"Order {order_id} not yet recorded at {as_of}")

    check_actor_can_view_order(conn, actor_id, ord_row, as_of=as_of)

    decimals = int(ord_row["currency_decimals"])
    store_id = ord_row["store_id"]
    occ_merch = ord_row["merchant_id_at_occurrence"]
    occ_agent = ord_row["agent_id_at_occurrence"]

    nodes = get_org_snapshot(conn, as_of=as_of)
    st_node = nodes.get(store_id)
    cur_merch = (st_node.get("parent_id") or occ_merch) if st_node else occ_merch
    m_node = nodes.get(cur_merch)
    cur_agent = (m_node.get("parent_id") or occ_agent) if m_node else occ_agent

    le_rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    ledger_list: list[dict] = []
    sum_m = Decimal("0")
    sum_p = Decimal("0")
    sum_a = Decimal("0")
    sum_r = Decimal("0")
    sum_t = Decimal("0")
    sum_c = Decimal("0")
    cat_tax_acc: dict[str, Decimal] = {}
    has_tb_in_le = False

    for r in le_rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        sum_m += Decimal(r["merchant_delta"])
        sum_p += Decimal(r["platform_delta"])
        sum_a += Decimal(r["agent_delta"])
        sum_r += Decimal(r["rider_delta"])
        sum_t += Decimal(r["tax_delta"])
        sum_c += Decimal(r["customer_cash_delta"])

        if "tax_breakdown_json" in r.keys() and r["tax_breakdown_json"]:
            tb = json.loads(r["tax_breakdown_json"])
            if tb:
                has_tb_in_le = True
                for ck, cv in tb.items():
                    cat_tax_acc[ck] = cat_tax_acc.get(ck, Decimal("0")) + Decimal(str(cv))

        ledger_list.append({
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
            "occurred_at": r["occurred_at"],
            "recorded_at": r["recorded_at"],
            "explanation": r["explanation"],
        })

    status = ord_row["status"]
    funds_stage = ord_row["funds_stage"]

    if has_tb_in_le:
        tax_breakdown = {k: fmt_dec(v, decimals) for k, v in cat_tax_acc.items()}
    else:
        tax_breakdown = json.loads(ord_row["tax_breakdown_json"] or "{}")

    if as_of_dt is not None:
        settled_rec = parse_iso(ord_row["settled_recorded_at"]) if ord_row["settled_recorded_at"] else None
        released_rec = parse_iso(ord_row["released_recorded_at"]) if ord_row["released_recorded_at"] else None
        if settled_rec and settled_rec > as_of_dt:
            status = "CREATED"
            funds_stage = "UNSETTLED"
            tax_breakdown = {}
        elif released_rec and released_rec > as_of_dt:
            if funds_stage == "RELEASED":
                funds_stage = "PENDING"

    if ledger_list:
        net_splits = {
            "customer_paid": fmt_dec(sum_c, decimals),
            "merchant_net": fmt_dec(sum_m, decimals),
            "platform_net": fmt_dec(sum_p, decimals),
            "agent_net": fmt_dec(sum_a, decimals),
            "rider_net": fmt_dec(sum_r, decimals),
            "tax_amount": fmt_dec(sum_t, decimals),
        }
    else:
        zero = fmt_dec(Decimal("0"), decimals)
        net_splits = {
            "customer_paid": zero,
            "merchant_net": zero,
            "platform_net": zero,
            "agent_net": zero,
            "rider_net": zero,
            "tax_amount": zero,
        }

    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": status,
        "funds_stage": funds_stage,
        "as_of": as_of,
        "settlement_currency": ord_row["settlement_currency"],
        "fx_rate_used": ord_row["fx_rate_used"],
        "rule_id_used": ord_row["rule_id_used"],
        "attribution": {
            "store_id": store_id,
            "merchant_id_at_occurrence": occ_merch,
            "agent_id_at_occurrence": occ_agent,
            "current_merchant_id": cur_merch,
            "current_agent_id": cur_agent,
        },
        "tax_breakdown": tax_breakdown,
        "net_splits": net_splits,
        "ledger_entries": ledger_list,
    }
