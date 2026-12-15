# -*- coding: utf-8 -*-
"""两阶段订单生命周期、乱序暂存汇合、三方优惠券多税率分摊、超额累进分段抽成、T+N 担保释放与账本解释引擎。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.accounts import (
    apply_order_settlement_delta,
    apply_settled_credit_repaying_debt,
)
from core.campaigns import (
    release_order_coupons_on_void_cancel,
    reserve_order_coupons,
)
from core.contracts_brackets import (
    compute_marginal_progressive_commission,
    extract_r1_compatible_order_commissions,
    resolve_effective_rule_with_contracts,
)
from core.fx_transfer import lookup_fx_quote, resolve_post_event_liability_owners
from core.org_rider import (
    can_actor_view_org,
    get_store_status_at,
    resolve_org_snapshot,
    resolve_rider_at,
    resolve_store_lineage,
)
from core.periods import log_ooo_arrival, mark_ooo_resolved, resolve_posting_period
from core.refunds import drain_pending_refunds_for_order
from core.rules import find_active_rule, get_currency_decimals
from core.utils import (
    BizError,
    add_days_ts,
    allocate_proportional,
    fmt_fx,
    fmt_money,
    max_iso,
    parse_iso_ts,
    quantize_money,
    to_dec,
    ts_to_period,
)
from db import TrackedConnection

VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}


def _parse_qty(raw: Any, idx: int) -> int:
    if isinstance(raw, bool) or raw is None:
        raise BizError(400, "INVALID_QTY", f"lines[{idx}].qty 非法")
    if isinstance(raw, int):
        q = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        q = int(raw.strip())
    else:
        raise BizError(400, "INVALID_QTY", f"lines[{idx}].qty 必须为正整数")
    if q <= 0:
        raise BizError(400, "INVALID_QTY", f"lines[{idx}].qty 必须大于 0")
    return q


def _append_ledger_entry(
    conn: TrackedConnection,
    *,
    order_id: str,
    entry_type: str,
    country: str,
    period: str,
    currency: str,
    decimals: int,
    store_id: str | None,
    merchant_id: str,
    agent_id: str,
    rider_id: str,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    tax_breakdown_delta: dict[str, str],
    occurred_at: str,
    occurred_at_ts: int,
    recorded_at: str,
    recorded_at_ts: int,
    explanation: str,
) -> str:
    m_q = quantize_money(merchant_delta, decimals)
    p_q = quantize_money(platform_delta, decimals)
    a_q = quantize_money(agent_delta, decimals)
    r_q = quantize_money(rider_delta, decimals)
    t_q = quantize_money(tax_delta, decimals)
    c_q = quantize_money(customer_cash_delta, decimals)
    if (m_q + p_q + a_q + r_q + t_q) != c_q:
        raise BizError(
            500,
            "LEDGER_IMBALANCE",
            f"五方分账不守恒: {m_q}+{p_q}+{a_q}+{r_q}+{t_q} != {c_q}",
        )

    posting_period = resolve_posting_period(conn, country, period, recorded_at)

    cur = conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
        ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            entry_type,
            country,
            posting_period,
            currency,
            decimals,
            store_id,
            merchant_id,
            agent_id,
            rider_id or "",
            fmt_money(m_q, decimals),
            fmt_money(p_q, decimals),
            fmt_money(a_q, decimals),
            fmt_money(r_q, decimals),
            fmt_money(t_q, decimals),
            fmt_money(c_q, decimals),
            json.dumps(tax_breakdown_delta, ensure_ascii=False),
            occurred_at,
            occurred_at_ts,
            recorded_at,
            recorded_at_ts,
            explanation,
        ),
    )
    seq = int(cur.lastrowid)
    entry_id = f"LE_{seq:04d}"
    conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (entry_id, seq))
    return entry_id


def _prior_merchant_period_gmv(conn: TrackedConnection, merchant_id: str, period: str) -> Decimal:
    """获取商家当月已完成订单的当前累计有效不含税抽成基数（已扣减售后退单回冲部分）。"""
    rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE merchant_id_occ = ? AND period = ? AND status = 'COMPLETED'
        """,
        (merchant_id, period),
    ).fetchall()
    total = Decimal("0")
    for r in rows:
        c_base, _, _ = extract_r1_compatible_order_commissions(r)
        total += c_base
    return total


def _compute_items_tax_and_coupons(
    lines: list[dict[str, Any]],
    coupon_usage: list[dict[str, Any]],
    tax_charged_raw: str | None,
    rule: dict[str, Any],
    fx: Decimal,
    retention_ratio: Decimal,
) -> dict[str, Any]:
    """计算指定留存比例下含三方联合补贴券分摊的多税率拆解与初始行基线。"""
    decimals = int(rule["currency_decimals"])
    tax_mode = str(rule["tax_mode"])
    default_rate = Decimal(rule["default_tax_rate"])
    cat_rates = {k: Decimal(v) for k, v in (rule.get("category_tax_rates") or {}).items()}
    ext_cfg = rule.get("ext_config") or {}
    comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_AFTER_MERCHANT_DISCOUNT").upper()

    categories_order: list[str] = []
    for ln in lines:
        cat = str(ln["category"]).upper()
        if cat not in categories_order:
            categories_order.append(cat)

    zero_q = quantize_money(Decimal("0"), decimals)
    if retention_ratio == Decimal("0"):
        return {
            "cust_items_with_tax_ccy": zero_q,
            "eff_items_ex_tax_ccy": zero_q,
            "comm_base_total_ccy": zero_q,
            "tax_amount_ccy": zero_q,
            "plat_sub_ccy": zero_q,
            "agent_sub_ccy": zero_q,
            "tax_breakdown": {cat: fmt_money(zero_q, decimals) for cat in categories_order},
            "lines_baseline": [],
        }

    # 汇总各商品行原价、分摊到的总优惠与商家自担优惠（订单币种 -> 结算币种）
    line_merch_disc_ord: dict[str, Decimal] = {}
    line_tot_disc_ord: dict[str, Decimal] = {}
    plat_sub_ord = Decimal("0")
    agent_sub_ord = Decimal("0")
    for cu in coupon_usage:
        plat_sub_ord += Decimal(cu.get("platform_disc", "0"))
        agent_sub_ord += Decimal(cu.get("agent_disc", "0"))
        for lid, m_str in (cu.get("line_merchant_discounts") or {}).items():
            line_merch_disc_ord[lid] = line_merch_disc_ord.get(lid, Decimal("0")) + Decimal(m_str)
        for lid, t_str in (cu.get("line_total_discounts") or {}).items():
            line_tot_disc_ord[lid] = line_tot_disc_ord.get(lid, Decimal("0")) + Decimal(t_str)

    raw_ccy_full = [
        quantize_money(Decimal(ln["unit_price"]) * Decimal(int(ln["qty"])) * fx, decimals)
        for ln in lines
    ]
    merch_disc_ccy_full = [
        quantize_money(line_merch_disc_ord.get(str(ln["line_id"]), Decimal("0")) * fx, decimals)
        for ln in lines
    ]
    tot_disc_ccy_full = [
        quantize_money(line_tot_disc_ord.get(str(ln["line_id"]), Decimal("0")) * fx, decimals)
        for ln in lines
    ]

    if retention_ratio == Decimal("1"):
        raw_ccy = raw_ccy_full
        merch_disc_ccy = merch_disc_ccy_full
        tot_disc_ccy = tot_disc_ccy_full
        plat_sub_ccy = quantize_money(plat_sub_ord * fx, decimals)
        agent_sub_ccy = quantize_money(agent_sub_ord * fx, decimals)
    else:
        raw_ccy = allocate_proportional(
            quantize_money(sum(raw_ccy_full, Decimal("0")) * retention_ratio, decimals),
            raw_ccy_full,
            decimals,
        )
        merch_disc_ccy = allocate_proportional(
            quantize_money(sum(merch_disc_ccy_full, Decimal("0")) * retention_ratio, decimals),
            merch_disc_ccy_full,
            decimals,
        )
        tot_disc_ccy = allocate_proportional(
            quantize_money(sum(tot_disc_ccy_full, Decimal("0")) * retention_ratio, decimals),
            tot_disc_ccy_full,
            decimals,
        )
        plat_sub_ccy = quantize_money(plat_sub_ord * fx * retention_ratio, decimals)
        agent_sub_ccy = quantize_money(agent_sub_ord * fx * retention_ratio, decimals)

    line_rates = [cat_rates.get(str(ln["category"]).upper(), default_rate) for ln in lines]
    cat_tax_accum: dict[str, Decimal] = {cat: zero_q for cat in categories_order}
    lines_baseline: list[dict[str, Any]] = []

    if tax_mode == "INCLUSIVE":
        eff_gross_list = [quantize_money(raw_ccy[i] - merch_disc_ccy[i], decimals) for i in range(len(lines))]
        if tax_charged_raw is not None:
            total_tax = quantize_money(Decimal(tax_charged_raw) * fx * retention_ratio, decimals)
            weights = [
                eff_gross_list[i] * line_rates[i] / (Decimal("1") + line_rates[i])
                for i in range(len(lines))
            ]
            line_taxes = allocate_proportional(total_tax, weights, decimals)
        else:
            line_taxes = [
                zero_q
                if line_rates[i] == Decimal("0")
                else quantize_money(eff_gross_list[i] - eff_gross_list[i] / (Decimal("1") + line_rates[i]), decimals)
                for i in range(len(lines))
            ]
            total_tax = sum(line_taxes, Decimal("0"))

        eff_ex_list = [quantize_money(eff_gross_list[i] - line_taxes[i], decimals) for i in range(len(lines))]
        gross_ex_list = [
            raw_ccy[i]
            if line_rates[i] == Decimal("0")
            else quantize_money(raw_ccy[i] - quantize_money(raw_ccy[i] - raw_ccy[i] / (Decimal("1") + line_rates[i]), decimals), decimals)
            for i in range(len(lines))
        ]
        cust_incl_list = [quantize_money(raw_ccy[i] - tot_disc_ccy[i], decimals) for i in range(len(lines))]

        for i, ln in enumerate(lines):
            cat = str(ln["category"]).upper()
            cat_tax_accum[cat] = quantize_money(cat_tax_accum[cat] + line_taxes[i], decimals)
            c_base_i = gross_ex_list[i] if comm_base_mode == "GROSS_EX_TAX" else eff_ex_list[i]
            lines_baseline.append({
                "line_id": str(ln["line_id"]),
                "category": cat,
                "cust_incl_tax_ccy": fmt_money(cust_incl_list[i], decimals),
                "cust_ex_tax_ccy": fmt_money(eff_ex_list[i], decimals),
                "comm_base_ccy": fmt_money(c_base_i, decimals),
                "tax_ccy": fmt_money(line_taxes[i], decimals),
            })

        return {
            "cust_items_with_tax_ccy": sum(cust_incl_list, Decimal("0")),
            "eff_items_ex_tax_ccy": sum(eff_ex_list, Decimal("0")),
            "comm_base_total_ccy": sum((Decimal(x["comm_base_ccy"]) for x in lines_baseline), Decimal("0")),
            "tax_amount_ccy": total_tax,
            "plat_sub_ccy": plat_sub_ccy,
            "agent_sub_ccy": agent_sub_ccy,
            "tax_breakdown": {cat: fmt_money(cat_tax_accum[cat], decimals) for cat in categories_order},
            "lines_baseline": lines_baseline,
        }

    # EXCLUSIVE 价外税模式
    eff_ex_list = [quantize_money(raw_ccy[i] - merch_disc_ccy[i], decimals) for i in range(len(lines))]
    gross_ex_list = list(raw_ccy)

    if tax_charged_raw is not None:
        total_tax = quantize_money(Decimal(tax_charged_raw) * fx * retention_ratio, decimals)
        weights = [eff_ex_list[i] * line_rates[i] for i in range(len(lines))]
        line_taxes = allocate_proportional(total_tax, weights, decimals)
    else:
        full_eff_ex = [quantize_money(raw_ccy_full[i] - merch_disc_ccy_full[i], decimals) for i in range(len(lines))]
        full_taxes = [quantize_money(full_eff_ex[i] * line_rates[i], decimals) for i in range(len(lines))]
        if retention_ratio == Decimal("1"):
            line_taxes = full_taxes
        else:
            target_tax = quantize_money(sum(full_taxes, Decimal("0")) * retention_ratio, decimals)
            line_taxes = allocate_proportional(target_tax, full_taxes, decimals)
        total_tax = sum(line_taxes, Decimal("0"))

    cust_ex_list = [quantize_money(raw_ccy[i] - tot_disc_ccy[i], decimals) for i in range(len(lines))]
    cust_incl_list = [quantize_money(cust_ex_list[i] + line_taxes[i], decimals) for i in range(len(lines))]

    for i, ln in enumerate(lines):
        cat = str(ln["category"]).upper()
        cat_tax_accum[cat] = quantize_money(cat_tax_accum[cat] + line_taxes[i], decimals)
        c_base_i = gross_ex_list[i] if comm_base_mode == "GROSS_EX_TAX" else eff_ex_list[i]
        lines_baseline.append({
            "line_id": str(ln["line_id"]),
            "category": cat,
            "cust_incl_tax_ccy": fmt_money(cust_incl_list[i], decimals),
            "cust_ex_tax_ccy": fmt_money(cust_ex_list[i], decimals),
            "comm_base_ccy": fmt_money(c_base_i, decimals),
            "tax_ccy": fmt_money(line_taxes[i], decimals),
        })

    return {
        "cust_items_with_tax_ccy": sum(cust_incl_list, Decimal("0")),
        "eff_items_ex_tax_ccy": sum(eff_ex_list, Decimal("0")),
        "comm_base_total_ccy": sum((Decimal(x["comm_base_ccy"]) for x in lines_baseline), Decimal("0")),
        "tax_amount_ccy": total_tax,
        "plat_sub_ccy": plat_sub_ccy,
        "agent_sub_ccy": agent_sub_ccy,
        "tax_breakdown": {cat: fmt_money(cat_tax_accum[cat], decimals) for cat in categories_order},
        "lines_baseline": lines_baseline,
    }


def _compute_full_rider_income(
    delivery_pricing: dict[str, Any],
    rider_tier: str,
    rule: dict[str, Any],
    fx: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    decimals = int(rule["currency_decimals"])
    cust_deliv = quantize_money(Decimal(str(delivery_pricing.get("customer_delivery_fee", "0"))) * fx, decimals)
    base_fee = quantize_money(Decimal(str(delivery_pricing.get("rider_base_fee", "0"))) * fx, decimals)
    dist_fee = quantize_money(Decimal(str(delivery_pricing.get("distance_surcharge", "0"))) * fx, decimals)
    weather_fee = quantize_money(Decimal(str(delivery_pricing.get("weather_surcharge", "0"))) * fx, decimals)
    night_fee = quantize_money(Decimal(str(delivery_pricing.get("night_surcharge", "0"))) * fx, decimals)

    gold_bonus = quantize_money(Decimal("0"), decimals)
    if rider_tier == "GOLD":
        ext_cfg = rule.get("ext_config") or {}
        bonus_rate = to_dec(ext_cfg.get("gold_rider_bonus_rate", "0.10"), "gold_rider_bonus_rate")
        gold_bonus = quantize_money(base_fee * bonus_rate, decimals)

    rider_total = quantize_money(base_fee + dist_fee + weather_fee + night_fee + gold_bonus, decimals)
    return cust_deliv, base_fee, rider_total


def create_order(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    channel = str(payload.get("channel") or "APP").strip()
    order_id = str(payload.get("order_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    store_id = str(payload.get("store_id") or "").strip()
    raw_rider = payload.get("rider_id")
    rider_id = str(raw_rider).strip() if raw_rider is not None and str(raw_rider).strip() else None
    order_currency = str(payload.get("order_currency") or "").strip().upper()
    ordered_at = str(payload.get("ordered_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or ordered_at).strip()

    if not event_id or not order_id or not country or not store_id or not order_currency:
        raise BizError(400, "INVALID_ORDER", "订单缺少必填标识字段")

    ordered_at_ts = parse_iso_ts(ordered_at, "ordered_at")
    recorded_at_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing is not None:
        req_paid = to_dec(payload.get("customer_paid"), "customer_paid", allow_neg=False, allow_zero=True)
        if existing["store_id"] != store_id or Decimal(existing["customer_paid_raw"]) != req_paid:
            raise BizError(409, "ORDER_CONFLICT", f"订单 {order_id} 已存在且核心字段不一致")
        dup_resp: dict[str, Any] = {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": existing["status"],
        }
        if existing["status"] in ("COMPLETED", "CANCELLED") and existing["net_splits_json"]:
            dup_resp["settlement_currency"] = existing["settlement_currency"]
            dup_resp["splits"] = json.loads(existing["net_splits_json"])
        return 200, dup_resp

    evt_owner = conn.execute(
        "SELECT order_id FROM orders WHERE create_event_id = ?",
        (event_id,),
    ).fetchone()
    if evt_owner is not None and evt_owner["order_id"] != order_id:
        raise BizError(409, "EVENT_ID_CONFLICT", f"event_id {event_id} 已被其他订单占用")

    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or len(raw_lines) == 0:
        raise BizError(400, "INVALID_LINES", "订单必须包含至少一行商品明细")
    seen_line_ids: set[str] = set()
    norm_lines: list[dict[str, Any]] = []
    for idx, ln in enumerate(raw_lines):
        if not isinstance(ln, dict):
            raise BizError(400, "INVALID_LINE", f"lines[{idx}] 必须为对象")
        lid = str(ln.get("line_id") or f"L{idx + 1}").strip()
        if lid in seen_line_ids:
            raise BizError(400, "DUPLICATE_LINE_ID", f"重复 line_id: {lid}")
        seen_line_ids.add(lid)
        sku = str(ln.get("sku") or "").strip()
        cat = str(ln.get("category") or "DEFAULT").strip().upper()
        u_price = to_dec(ln.get("unit_price"), f"lines[{idx}].unit_price", allow_neg=False, allow_zero=True)
        qty = _parse_qty(ln.get("qty"), idx)
        norm_lines.append({
            "line_id": lid,
            "sku": sku,
            "category": cat,
            "unit_price": str(u_price),
            "qty": qty,
        })

    dp = payload.get("delivery_pricing")
    if not isinstance(dp, dict):
        raise BizError(400, "INVALID_DELIVERY_PRICING", "delivery_pricing 必须为对象")
    norm_dp = {
        "customer_delivery_fee": str(to_dec(dp.get("customer_delivery_fee", "0"), "customer_delivery_fee")),
        "rider_base_fee": str(to_dec(dp.get("rider_base_fee", "0"), "rider_base_fee")),
        "distance_surcharge": str(to_dec(dp.get("distance_surcharge", "0"), "distance_surcharge")),
        "weather_surcharge": str(to_dec(dp.get("weather_surcharge", "0"), "weather_surcharge")),
        "night_surcharge": str(to_dec(dp.get("night_surcharge", "0"), "night_surcharge")),
    }

    customer_paid = to_dec(payload.get("customer_paid"), "customer_paid", allow_neg=False, allow_zero=True)
    raw_tax_charged = payload.get("tax_charged")
    tax_charged_str = (
        str(to_dec(raw_tax_charged, "tax_charged", allow_neg=False, allow_zero=True))
        if raw_tax_charged is not None
        else None
    )
    raw_fx = payload.get("fx_rate")
    fx_rate_dec = to_dec(raw_fx, "fx_rate", allow_neg=False, allow_zero=False) if raw_fx is not None else None
    fx_rate_str = str(fx_rate_dec) if fx_rate_dec is not None else None

    coupons = payload.get("coupons") if payload.get("coupons") is not None else []
    if not isinstance(coupons, list):
        raise BizError(400, "INVALID_COUPONS", "coupons 必须为数组")

    # 校验门店存在及营业状态
    orgs_at_order = resolve_org_snapshot(conn, valid_at_ts=ordered_at_ts)
    if store_id not in orgs_at_order:
        orgs_latest = resolve_org_snapshot(conn)
        if store_id not in orgs_latest:
            raise BizError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
        raise BizError(409, "STORE_NOT_EFFECTIVE", f"门店 {store_id} 在下单时刻尚未生效")
    resolve_store_lineage(orgs_at_order, store_id)

    store_status = get_store_status_at(conn, store_id, ordered_at_ts)
    if store_status != "ACTIVE":
        raise BizError(409, "STORE_NOT_ACTIVE", f"门店处于 {store_status} 状态，拒绝接新单")

    # 跨币种订单若未显式传入 fx_rate，自动查找不晚于下单日期的最新已记录中间牌价锁定
    rule_at_order = find_active_rule(conn, country, ordered_at_ts)
    if (
        rule_at_order is not None
        and order_currency != str(rule_at_order["settlement_currency"]).upper()
        and fx_rate_dec is None
    ):
        ord_date = ordered_at[:10]
        fx_info = lookup_fx_quote(
            conn, order_currency, str(rule_at_order["settlement_currency"]), ord_date, recorded_at_ts
        )
        if fx_info is None:
            fx_info = lookup_fx_quote(
                conn, order_currency, str(rule_at_order["settlement_currency"]), ord_date
            )
        if fx_info is None:
            raise BizError(
                409,
                "FX_RATE_NOT_FOUND",
                f"跨币种订单 {order_currency}->{rule_at_order['settlement_currency']} 在 {ord_date} 无可用汇率牌价",
            )
        fx_rate_dec = fx_info["rate"]
        fx_rate_str = str(fx_rate_dec)

    # 核销优惠券并原子扣减活动预算池（不足时立即抛 409 回滚）
    total_disc_ord, coupon_usage = reserve_order_coupons(
        conn,
        order_id=order_id,
        order_currency=order_currency,
        fx_to_camp_default=fx_rate_dec or Decimal("1"),
        lines=norm_lines,
        coupons=coupons,
        ordered_at_ts=ordered_at_ts,
        recorded_at=recorded_at,
        recorded_at_ts=recorded_at_ts,
    )

    # 校验顾客实付金额与（商品 - 券 + 税 + 配送费）是否一致
    items_raw_sum = sum(
        (Decimal(ln["unit_price"]) * Decimal(ln["qty"]) for ln in norm_lines),
        Decimal("0"),
    )
    cust_deliv_dec = Decimal(norm_dp["customer_delivery_fee"])
    ord_dec = get_currency_decimals(conn, order_currency)
    tol = (Decimal(10) ** (-ord_dec)) * Decimal("2") if ord_dec > 0 else Decimal("2")
    if rule_at_order is not None:
        if rule_at_order["tax_mode"] == "INCLUSIVE":
            expected_paid = items_raw_sum - total_disc_ord + cust_deliv_dec
        else:
            if tax_charged_str is not None:
                expected_paid = items_raw_sum - total_disc_ord + Decimal(tax_charged_str) + cust_deliv_dec
            else:
                default_r = Decimal(rule_at_order["default_tax_rate"])
                cat_r = {k: Decimal(v) for k, v in (rule_at_order.get("category_tax_rates") or {}).items()}
                line_merch_d: dict[str, Decimal] = {}
                for cu in coupon_usage:
                    for lid, ms in (cu.get("line_merchant_discounts") or {}).items():
                        line_merch_d[lid] = line_merch_d.get(lid, Decimal("0")) + Decimal(ms)
                est_tax = sum(
                    (
                        quantize_money(
                            (Decimal(ln["unit_price"]) * Decimal(ln["qty"]) - line_merch_d.get(ln["line_id"], Decimal("0")))
                            * cat_r.get(ln["category"], default_r),
                            ord_dec,
                        )
                        for ln in norm_lines
                    ),
                    Decimal("0"),
                )
                expected_paid = items_raw_sum - total_disc_ord + est_tax + cust_deliv_dec
        if abs(customer_paid - expected_paid) > tol:
            raise BizError(
                400,
                "INVALID_CUSTOMER_PAID",
                f"customer_paid={customer_paid} 与应收总额={expected_paid} 不一致",
            )

    conn.execute(
        """
        INSERT INTO orders (
            order_id, create_event_id, channel, country, store_id, rider_id,
            order_currency, fx_rate, status, funds_stage, tax_charged,
            customer_paid_raw, delivery_pricing_json, coupons_json, coupon_usage_json,
            create_payload_json, ordered_at, ordered_at_ts, created_recorded_at, created_recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'UNSETTLED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            event_id,
            channel,
            country,
            store_id,
            rider_id,
            order_currency,
            fx_rate_str,
            tax_charged_str,
            str(customer_paid),
            json.dumps(norm_dp, ensure_ascii=False),
            json.dumps(coupons, ensure_ascii=False),
            json.dumps(coupon_usage, ensure_ascii=False),
            json.dumps(payload, ensure_ascii=False),
            ordered_at,
            ordered_at_ts,
            recorded_at,
            recorded_at_ts,
        ),
    )

    for idx, ln in enumerate(norm_lines):
        conn.execute(
            """
            INSERT INTO order_lines (order_id, line_idx, line_id, sku, category, unit_price, qty)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, idx, ln["line_id"], ln["sku"], ln["category"], ln["unit_price"], ln["qty"]),
        )

    conn.execute(
        """
        INSERT INTO order_state_events (
            order_id, status, funds_stage, recorded_at, recorded_at_ts
        ) VALUES (?, 'CREATED', 'UNSETTLED', ?, ?)
        """,
        (order_id, recorded_at, recorded_at_ts),
    )

    staged = conn.execute(
        "SELECT event_type, payload_json FROM pending_order_events WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    if staged is not None:
        conn.execute("DELETE FROM pending_order_events WHERE order_id = ?", (order_id,))
        staged_payload = json.loads(staged["payload_json"])
        if staged["event_type"] == "COMPLETE":
            _, cmp_resp = _execute_completion(conn, order_id, staged_payload, from_pending_merge=True)
            ord_now = conn.execute("SELECT settled_recorded_at_ts FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            mark_ooo_resolved(conn, f"ORD:{order_id}", int(ord_now["settled_recorded_at_ts"] or recorded_at_ts))
            cmp_resp["duplicate"] = False
            return 200, cmp_resp
        if staged["event_type"] == "CANCEL":
            _, can_resp = _execute_cancellation(conn, order_id, staged_payload, from_pending_merge=True)
            ord_now = conn.execute("SELECT settled_recorded_at_ts FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            mark_ooo_resolved(conn, f"ORD:{order_id}", int(ord_now["settled_recorded_at_ts"] or recorded_at_ts))
            can_resp["duplicate"] = False
            return 200, can_resp

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CREATED",
    }


def _resolve_order_fx(conn: TrackedConnection, order_row: Any, rule: dict[str, Any]) -> tuple[Decimal, str]:
    ord_ccy = str(order_row["order_currency"]).upper()
    settle_ccy = str(rule["settlement_currency"]).upper()
    raw_fx = order_row["fx_rate"]
    if ord_ccy == settle_ccy:
        fx = Decimal(raw_fx) if raw_fx is not None else Decimal("1")
        return fx, fmt_fx(fx)
    if raw_fx is None:
        ord_date = str(order_row["ordered_at"])[:10]
        fx_info = lookup_fx_quote(conn, ord_ccy, settle_ccy, ord_date, int(order_row["created_recorded_at_ts"]))
        if fx_info is None:
            fx_info = lookup_fx_quote(conn, ord_ccy, settle_ccy, ord_date)
        if fx_info is None:
            raise BizError(409, "MISSING_FX_RATE", f"跨币种订单 ({ord_ccy}->{settle_ccy}) 缺少可用牌价")
        return fx_info["rate"], fmt_fx(fx_info["rate"])
    fx = to_dec(raw_fx, "fx_rate", allow_neg=False, allow_zero=False)
    return fx, fmt_fx(fx)


def _load_order_lines(conn: TrackedConnection, order_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT line_id, sku, category, unit_price, qty FROM order_lines WHERE order_id = ? ORDER BY line_idx ASC",
        (order_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _execute_completion(
    conn: TrackedConnection,
    order_id: str,
    payload: dict[str, Any],
    *,
    from_pending_merge: bool = False,
) -> tuple[int, dict[str, Any]]:
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    event_id = str(payload.get("event_id") or "").strip()
    completed_at = str(payload.get("completed_at") or "").strip()
    raw_rec_at = str(payload.get("recorded_at") or completed_at).strip()
    completed_at_ts = parse_iso_ts(completed_at, "completed_at")
    eff_recorded_at, eff_recorded_at_ts = (
        max_iso(str(order_row["created_recorded_at"]), raw_rec_at)
        if from_pending_merge
        else (raw_rec_at, parse_iso_ts(raw_rec_at, "recorded_at"))
    )

    rider_id = (
        str(payload.get("rider_id")).strip()
        if payload.get("rider_id") is not None and str(payload.get("rider_id")).strip()
        else order_row["rider_id"]
    )
    country = str(order_row["country"])
    store_id = str(order_row["store_id"])

    orgs = resolve_org_snapshot(conn, valid_at_ts=completed_at_ts, as_of_ts=eff_recorded_at_ts)
    if store_id not in orgs:
        orgs = resolve_org_snapshot(conn, valid_at_ts=completed_at_ts)
    merchant_id, agent_id, hq_id = resolve_store_lineage(orgs, store_id)

    rule = resolve_effective_rule_with_contracts(
        conn,
        country=country,
        store_id=store_id,
        merchant_id=merchant_id,
        at_ts=completed_at_ts,
        as_of_ts=eff_recorded_at_ts,
    )
    if rule is None:
        raise BizError(404, "RULE_NOT_FOUND", f"未找到国家 {country} 在 {completed_at} 的有效结算规则")

    rider_tier, _ = resolve_rider_at(
        conn,
        rider_id,
        fallback_agent_id=agent_id,
        valid_at_ts=completed_at_ts,
        as_of_ts=eff_recorded_at_ts,
    )

    decimals = int(rule["currency_decimals"])
    settle_ccy = str(rule["settlement_currency"])
    fx, fx_used_str = _resolve_order_fx(conn, order_row, rule)
    period = ts_to_period(completed_at)

    lines = _load_order_lines(conn, order_id)
    coupon_usage = json.loads(order_row["coupon_usage_json"] or "[]")
    dp = json.loads(order_row["delivery_pricing_json"] or "{}")

    calc = _compute_items_tax_and_coupons(
        lines,
        coupon_usage,
        order_row["tax_charged"],
        rule,
        fx,
        Decimal("1"),
    )
    eff_items_ex_tax = calc["eff_items_ex_tax_ccy"]
    comm_base = calc["comm_base_total_ccy"]
    tax_amount = calc["tax_amount_ccy"]
    plat_sub = calc["plat_sub_ccy"]
    agent_sub = calc["agent_sub_ccy"]
    tax_breakdown = calc["tax_breakdown"]

    cust_deliv_ccy, _, rider_net = _compute_full_rider_income(dp, rider_tier, rule, fx)
    customer_paid_ccy = quantize_money(Decimal(order_row["customer_paid_raw"]) * fx, decimals)

    prior_gmv = _prior_merchant_period_gmv(conn, merchant_id, period)
    platform_comm, agent_comm = compute_marginal_progressive_commission(
        prior_gmv, comm_base, rule["commission_tiers"], decimals
    )

    agent_net = quantize_money(agent_comm - agent_sub, decimals)
    merchant_net = quantize_money(eff_items_ex_tax - platform_comm - agent_comm, decimals)
    platform_net = quantize_money(
        customer_paid_ccy - merchant_net - agent_net - rider_net - tax_amount,
        decimals,
    )

    splits = {
        "customer_paid": fmt_money(customer_paid_ccy, decimals),
        "merchant_net": fmt_money(merchant_net, decimals),
        "platform_net": fmt_money(platform_net, decimals),
        "agent_net": fmt_money(agent_net, decimals),
        "rider_net": fmt_money(rider_net, decimals),
        "tax_amount": fmt_money(tax_amount, decimals),
    }

    baseline = {
        "tax_mode": rule["tax_mode"],
        "lines": calc["lines_baseline"],
        "cust_delivery_ccy": fmt_money(cust_deliv_ccy, decimals),
        "rider_net_ccy": fmt_money(rider_net, decimals),
        "platform_comm_ccy": fmt_money(platform_comm, decimals),
        "agent_comm_ccy": fmt_money(agent_comm, decimals),
        "platform_subsidy_ccy": fmt_money(plat_sub, decimals),
        "agent_subsidy_ccy": fmt_money(agent_sub, decimals),
        "customer_paid_ccy": fmt_money(customer_paid_ccy, decimals),
    }

    _append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        country=country,
        period=period,
        currency=settle_ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id or "",
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid_ccy,
        tax_breakdown_delta=tax_breakdown,
        occurred_at=completed_at,
        occurred_at_ts=completed_at_ts,
        recorded_at=eff_recorded_at,
        recorded_at_ts=eff_recorded_at_ts,
        explanation="Order completion settlement",
    )

    pending_entities: dict[str, Decimal] = {}
    for ent_id, delta in (
        (merchant_id, merchant_net),
        (hq_id, platform_net),
        (agent_id, agent_net),
        (rider_id or "", rider_net),
    ):
        if not ent_id or delta == Decimal("0"):
            continue
        apply_order_settlement_delta(
            conn,
            entity_id=ent_id,
            currency=settle_ccy,
            decimals=decimals,
            delta=delta,
            ref_id=order_id,
            recorded_at=eff_recorded_at,
            recorded_at_ts=eff_recorded_at_ts,
        )
        if delta > Decimal("0"):
            pending_entities[ent_id] = quantize_money(
                pending_entities.get(ent_id, Decimal("0")) + delta,
                decimals,
            )

    funds_stage = "PENDING" if pending_entities else "RELEASED"
    delay_days = int(rule["settlement_delay_days"])
    due_ts = add_days_ts(completed_at_ts, delay_days)

    conn.execute(
        """
        UPDATE orders SET
            rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate_used = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            settlement_delay_days = ?,
            status = 'COMPLETED',
            funds_stage = ?,
            occurred_at = ?,
            occurred_at_ts = ?,
            period = ?,
            settled_recorded_at = ?,
            settled_recorded_at_ts = ?,
            settle_event_id = ?,
            merchant_id_occ = ?,
            agent_id_occ = ?,
            hq_id_occ = ?,
            item_ex_tax_settled = ?,
            comm_base_net = ?,
            platform_comm_net = ?,
            agent_comm_net = ?,
            initial_settlement_json = ?,
            tax_breakdown_json = ?,
            net_splits_json = ?,
            pending_entity_amounts_json = ?,
            release_due_ts = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            settle_ccy,
            decimals,
            fx_used_str,
            rule["rule_id"],
            rule.get("contract_id_used"),
            delay_days,
            funds_stage,
            completed_at,
            completed_at_ts,
            period,
            eff_recorded_at,
            eff_recorded_at_ts,
            event_id,
            merchant_id,
            agent_id,
            hq_id,
            fmt_money(eff_items_ex_tax, decimals),
            fmt_money(comm_base, decimals),
            fmt_money(platform_comm, decimals),
            fmt_money(agent_comm, decimals),
            json.dumps(baseline, ensure_ascii=False),
            json.dumps(tax_breakdown, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps({k: fmt_money(v, decimals) for k, v in pending_entities.items()}, ensure_ascii=False),
            due_ts,
            order_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO order_state_events (
            order_id, status, funds_stage, settlement_currency, currency_decimals,
            fx_rate_used, rule_id_used, merchant_id_occ, agent_id_occ,
            tax_breakdown_json, recorded_at, recorded_at_ts
        ) VALUES (?, 'COMPLETED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            funds_stage,
            settle_ccy,
            decimals,
            fx_used_str,
            rule["rule_id"],
            merchant_id,
            agent_id,
            json.dumps(tax_breakdown, ensure_ascii=False),
            eff_recorded_at,
            eff_recorded_at_ts,
        ),
    )

    # 若有早于完单到达的暂存售后退款事件，立即按序回冲
    drain_pending_refunds_for_order(conn, order_id)

    final_row = conn.execute("SELECT net_splits_json FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": settle_ccy,
        "splits": json.loads(final_row["net_splits_json"]),
    }


def complete_order(
    conn: TrackedConnection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    completed_at = str(payload.get("completed_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or completed_at).strip()
    if not event_id or not order_id or not completed_at:
        raise BizError(400, "INVALID_COMPLETE_EVENT", "缺少 event_id, order_id 或 completed_at")

    parse_iso_ts(completed_at, "completed_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        staged = conn.execute(
            "SELECT event_type, event_id FROM pending_order_events WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if staged is not None:
            if staged["event_type"] == "COMPLETE":
                return 202, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_CREATE",
                }
            raise BizError(409, "ORDER_ALREADY_CANCELLED", "该订单已暂存取消事件，不可完单")

        evt_dup = conn.execute(
            "SELECT order_id FROM pending_order_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if evt_dup is not None and evt_dup["order_id"] != order_id:
            raise BizError(409, "EVENT_ID_CONFLICT", f"event_id {event_id} 已被其他订单使用")

        resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
        conn.execute(
            """
            INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at, recorded_at_ts)
            VALUES (?, 'COMPLETE', ?, ?, ?, ?)
            """,
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), recorded_at, rec_ts),
        )
        log_ooo_arrival(
            conn,
            ooo_key=f"ORD:{order_id}",
            event_type="ORDER_COMPLETE_PENDING",
            target_id=order_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
            VALUES ('ORDER_COMPLETE_PENDING', ?, ?, ?, ?)
            """,
            (event_id, order_id, json.dumps(resp, ensure_ascii=False), rec_ts),
        )
        return 202, resp

    if order_row["status"] == "COMPLETED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": order_row["settlement_currency"],
            "splits": json.loads(order_row["net_splits_json"]),
        }
    if order_row["status"] != "CREATED":
        raise BizError(409, "INVALID_ORDER_STATE", f"订单当前状态 {order_row['status']} 不可完单")

    return _execute_completion(conn, order_id, payload, from_pending_merge=False)


def _execute_cancellation(
    conn: TrackedConnection,
    order_id: str,
    payload: dict[str, Any],
    *,
    from_pending_merge: bool = False,
) -> tuple[int, dict[str, Any]]:
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    cancelled_at = str(payload.get("cancelled_at") or "").strip()
    raw_rec_at = str(payload.get("recorded_at") or cancelled_at).strip()
    cancelled_at_ts = parse_iso_ts(cancelled_at, "cancelled_at")
    eff_recorded_at, eff_recorded_at_ts = (
        max_iso(str(order_row["created_recorded_at"]), raw_rec_at)
        if from_pending_merge
        else (raw_rec_at, parse_iso_ts(raw_rec_at, "recorded_at"))
    )

    rider_id = (
        str(payload.get("rider_id")).strip()
        if payload.get("rider_id") is not None and str(payload.get("rider_id")).strip()
        else order_row["rider_id"]
    )
    country = str(order_row["country"])
    store_id = str(order_row["store_id"])

    orgs = resolve_org_snapshot(conn, valid_at_ts=cancelled_at_ts, as_of_ts=eff_recorded_at_ts)
    if store_id not in orgs:
        orgs = resolve_org_snapshot(conn, valid_at_ts=cancelled_at_ts)
    merchant_id, agent_id, hq_id = resolve_store_lineage(orgs, store_id)

    rule = resolve_effective_rule_with_contracts(
        conn,
        country=country,
        store_id=store_id,
        merchant_id=merchant_id,
        at_ts=cancelled_at_ts,
        as_of_ts=eff_recorded_at_ts,
    )
    if rule is None:
        raise BizError(404, "RULE_NOT_FOUND", f"未找到国家 {country} 在 {cancelled_at} 的有效结算规则")

    rider_tier, _ = resolve_rider_at(
        conn,
        rider_id,
        fallback_agent_id=agent_id,
        valid_at_ts=cancelled_at_ts,
        as_of_ts=eff_recorded_at_ts,
    )

    decimals = int(rule["currency_decimals"])
    settle_ccy = str(rule["settlement_currency"])
    fx, fx_used_str = _resolve_order_fx(conn, order_row, rule)
    period = ts_to_period(cancelled_at)

    lines = _load_order_lines(conn, order_id)
    coupon_usage = json.loads(order_row["coupon_usage_json"] or "[]")
    dp = json.loads(order_row["delivery_pricing_json"] or "{}")
    zero_q = quantize_money(Decimal("0"), decimals)

    if stage == "BEFORE_ACCEPT" or fault_party in ("PLATFORM", "MERCHANT"):
        # 顾客全额无责退款：退回单次核销券状态与营销活动预算池
        release_order_coupons_on_void_cancel(
            conn,
            order_id=order_id,
            coupon_usage_records=coupon_usage,
            recorded_at=eff_recorded_at,
            recorded_at_ts=eff_recorded_at_ts,
        )
        calc = _compute_items_tax_and_coupons(
            lines, coupon_usage, order_row["tax_charged"], rule, fx, Decimal("0")
        )
        tax_amount = calc["tax_amount_ccy"]
        tax_breakdown = calc["tax_breakdown"]
        customer_paid_ccy = zero_q
        platform_net = zero_q
        agent_net = zero_q
        if fault_party == "MERCHANT" and stage == "RIDER_PICKED_UP":
            _, rider_base_ccy, _ = _compute_full_rider_income(dp, rider_tier, rule, fx)
            rider_net = rider_base_ccy
            merchant_net = quantize_money(-rider_base_ccy, decimals)
        else:
            rider_net = zero_q
            merchant_net = zero_q
    else:
        ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
        calc = _compute_items_tax_and_coupons(
            lines, coupon_usage, order_row["tax_charged"], rule, fx, ratio
        )
        cust_items_with_tax = calc["cust_items_with_tax_ccy"]
        retained_eff_ex = calc["eff_items_ex_tax_ccy"]
        retained_comm_base = calc["comm_base_total_ccy"]
        tax_amount = calc["tax_amount_ccy"]
        plat_sub = calc["plat_sub_ccy"]
        agent_sub = calc["agent_sub_ccy"]
        tax_breakdown = calc["tax_breakdown"]

        cust_deliv_ccy, _, full_rider_net = _compute_full_rider_income(dp, rider_tier, rule, fx)
        if stage == "PREPARING":
            retained_deliv = zero_q
            rider_net = zero_q
        else:
            retained_deliv = cust_deliv_ccy
            rider_net = full_rider_net

        customer_paid_ccy = quantize_money(cust_items_with_tax + retained_deliv, decimals)
        prior_gmv = _prior_merchant_period_gmv(conn, merchant_id, period)
        platform_comm, agent_comm = compute_marginal_progressive_commission(
            prior_gmv, retained_comm_base, rule["commission_tiers"], decimals
        )
        agent_net = quantize_money(agent_comm - agent_sub, decimals)
        merchant_net = quantize_money(retained_eff_ex - platform_comm - agent_comm, decimals)
        platform_net = quantize_money(
            customer_paid_ccy - merchant_net - agent_net - rider_net - tax_amount,
            decimals,
        )

    splits = {
        "customer_paid": fmt_money(customer_paid_ccy, decimals),
        "merchant_net": fmt_money(merchant_net, decimals),
        "platform_net": fmt_money(platform_net, decimals),
        "agent_net": fmt_money(agent_net, decimals),
        "rider_net": fmt_money(rider_net, decimals),
        "tax_amount": fmt_money(tax_amount, decimals),
    }

    _append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        country=country,
        period=period,
        currency=settle_ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id or "",
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid_ccy,
        tax_breakdown_delta=tax_breakdown,
        occurred_at=cancelled_at,
        occurred_at_ts=cancelled_at_ts,
        recorded_at=eff_recorded_at,
        recorded_at_ts=eff_recorded_at_ts,
        explanation=f"Order cancellation settlement ({stage}, fault={fault_party})",
    )

    pending_entities: dict[str, Decimal] = {}
    for ent_id, delta in (
        (merchant_id, merchant_net),
        (hq_id, platform_net),
        (agent_id, agent_net),
        (rider_id or "", rider_net),
    ):
        if not ent_id or delta == Decimal("0"):
            continue
        apply_order_settlement_delta(
            conn,
            entity_id=ent_id,
            currency=settle_ccy,
            decimals=decimals,
            delta=delta,
            ref_id=order_id,
            recorded_at=eff_recorded_at,
            recorded_at_ts=eff_recorded_at_ts,
        )
        if delta > Decimal("0"):
            pending_entities[ent_id] = quantize_money(
                pending_entities.get(ent_id, Decimal("0")) + delta,
                decimals,
            )

    funds_stage = "PENDING" if pending_entities else "RELEASED"
    delay_days = int(rule["settlement_delay_days"])
    due_ts = add_days_ts(cancelled_at_ts, delay_days)

    conn.execute(
        """
        UPDATE orders SET
            rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate_used = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            settlement_delay_days = ?,
            status = 'CANCELLED',
            funds_stage = ?,
            occurred_at = ?,
            occurred_at_ts = ?,
            period = ?,
            settled_recorded_at = ?,
            settled_recorded_at_ts = ?,
            settle_event_id = ?,
            cancel_stage = ?,
            cancel_fault_party = ?,
            merchant_id_occ = ?,
            agent_id_occ = ?,
            hq_id_occ = ?,
            item_ex_tax_settled = '0',
            comm_base_net = '0',
            tax_breakdown_json = ?,
            net_splits_json = ?,
            pending_entity_amounts_json = ?,
            release_due_ts = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            settle_ccy,
            decimals,
            fx_used_str,
            rule["rule_id"],
            rule.get("contract_id_used"),
            delay_days,
            funds_stage,
            cancelled_at,
            cancelled_at_ts,
            period,
            eff_recorded_at,
            eff_recorded_at_ts,
            event_id,
            stage,
            fault_party,
            merchant_id,
            agent_id,
            hq_id,
            json.dumps(tax_breakdown, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps({k: fmt_money(v, decimals) for k, v in pending_entities.items()}, ensure_ascii=False),
            due_ts,
            order_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO order_state_events (
            order_id, status, funds_stage, settlement_currency, currency_decimals,
            fx_rate_used, rule_id_used, merchant_id_occ, agent_id_occ,
            tax_breakdown_json, recorded_at, recorded_at_ts
        ) VALUES (?, 'CANCELLED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            funds_stage,
            settle_ccy,
            decimals,
            fx_used_str,
            rule["rule_id"],
            merchant_id,
            agent_id,
            json.dumps(tax_breakdown, ensure_ascii=False),
            eff_recorded_at,
            eff_recorded_at_ts,
        ),
    )

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "settlement_currency": settle_ccy,
        "splits": splits,
    }


def cancel_order(
    conn: TrackedConnection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    cancelled_at = str(payload.get("cancelled_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or cancelled_at).strip()

    if not event_id or not order_id or not cancelled_at:
        raise BizError(400, "INVALID_CANCEL_EVENT", "缺少必填取消事件字段")
    if stage not in VALID_CANCEL_STAGES:
        raise BizError(400, "INVALID_CANCEL_STAGE", f"非法取消阶段: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise BizError(400, "INVALID_FAULT_PARTY", f"非法责任方: {fault_party}")

    parse_iso_ts(cancelled_at, "cancelled_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        staged = conn.execute(
            "SELECT event_type, event_id, payload_json FROM pending_order_events WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if staged is not None:
            if staged["event_type"] == "COMPLETE":
                raise BizError(409, "ORDER_ALREADY_COMPLETED", "该订单已暂存完单事件，不可再取消")
            prev = json.loads(staged["payload_json"])
            if (
                staged["event_id"] == event_id
                or (
                    str(prev.get("stage", "")).upper() == stage
                    and str(prev.get("fault_party", "")).upper() == fault_party
                )
            ):
                return 202, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_CREATE",
                }
            raise BizError(409, "CANCEL_CONFLICT", "订单已存在冲突的暂存取消事件")

        evt_dup = conn.execute(
            "SELECT order_id FROM pending_order_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if evt_dup is not None and evt_dup["order_id"] != order_id:
            raise BizError(409, "EVENT_ID_CONFLICT", f"event_id {event_id} 已被其他订单使用")

        resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
        conn.execute(
            """
            INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at, recorded_at_ts)
            VALUES (?, 'CANCEL', ?, ?, ?, ?)
            """,
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), recorded_at, rec_ts),
        )
        log_ooo_arrival(
            conn,
            ooo_key=f"ORD:{order_id}",
            event_type="ORDER_CANCEL_PENDING",
            target_id=order_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
            VALUES ('ORDER_CANCEL_PENDING', ?, ?, ?, ?)
            """,
            (event_id, order_id, json.dumps(resp, ensure_ascii=False), rec_ts),
        )
        return 202, resp

    if order_row["status"] == "COMPLETED":
        raise BizError(409, "ORDER_ALREADY_COMPLETED", "已完单订单不可取消")
    if order_row["status"] == "CANCELLED":
        if (
            order_row["settle_event_id"] == event_id
            or (order_row["cancel_stage"] == stage and order_row["cancel_fault_party"] == fault_party)
        ):
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": "CANCELLED",
                "settlement_currency": order_row["settlement_currency"],
                "splits": json.loads(order_row["net_splits_json"]),
            }
        raise BizError(409, "CANCEL_CONFLICT", "订单已按不同阶段或责任方完成取消")
    if order_row["status"] != "CREATED":
        raise BizError(409, "INVALID_ORDER_STATE", f"当前状态 {order_row['status']} 不允许取消")

    return _execute_cancellation(conn, order_id, payload, from_pending_merge=False)


def release_settlements(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    release_id = str(payload.get("release_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    release_until = str(payload.get("release_until") or "").strip()
    recorded_at = str(payload.get("recorded_at") or release_until).strip()

    if not release_id or not country or not release_until:
        raise BizError(400, "INVALID_RELEASE", "release_id, country, release_until 不能为空")

    until_ts = parse_iso_ts(release_until, "release_until")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT released_orders_count FROM settlement_releases WHERE release_id = ?",
        (release_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": int(existing["released_orders_count"]),
        }

    eligible_orders = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND funds_stage = 'PENDING' AND release_due_ts <= ?
        ORDER BY occurred_at_ts ASC, order_id ASC
        """,
        (country, until_ts),
    ).fetchall()

    released_count = 0
    for ord_row in eligible_orders:
        oid = str(ord_row["order_id"])
        ccy = str(ord_row["settlement_currency"])
        decimals = int(ord_row["currency_decimals"])
        pending_map: dict[str, str] = json.loads(ord_row["pending_entity_amounts_json"] or "{}")

        for ent_id, amt_str in pending_map.items():
            amt = Decimal(amt_str)
            if amt > Decimal("0"):
                apply_settled_credit_repaying_debt(
                    conn,
                    entity_id=ent_id,
                    currency=ccy,
                    decimals=decimals,
                    credit_amount=amt,
                    ref_type="SETTLEMENT_RELEASE",
                    ref_id=oid,
                    recorded_at=recorded_at,
                    recorded_at_ts=rec_ts,
                    from_pending=True,
                )

        conn.execute(
            """
            UPDATE orders SET
                funds_stage = 'RELEASED',
                pending_entity_amounts_json = '{}',
                released_at = ?,
                released_at_ts = ?,
                release_id = ?
            WHERE order_id = ?
            """,
            (recorded_at, rec_ts, release_id, oid),
        )
        conn.execute(
            """
            INSERT INTO order_state_events (
                order_id, status, funds_stage, settlement_currency, currency_decimals,
                fx_rate_used, rule_id_used, merchant_id_occ, agent_id_occ,
                tax_breakdown_json, recorded_at, recorded_at_ts
            ) VALUES (?, ?, 'RELEASED', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                oid,
                ord_row["status"],
                ccy,
                decimals,
                ord_row["fx_rate_used"],
                ord_row["rule_id_used"],
                ord_row["merchant_id_occ"],
                ord_row["agent_id_occ"],
                ord_row["tax_breakdown_json"],
                recorded_at,
                rec_ts,
            ),
        )
        released_count += 1

    resp = {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": released_count,
    }
    conn.execute(
        """
        INSERT INTO settlement_releases (
            release_id, country, release_until, release_until_ts,
            recorded_at, recorded_at_ts, released_orders_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (release_id, country, release_until, until_ts, recorded_at, rec_ts, released_count),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('SETTLEMENT_RELEASE', ?, ?, ?, ?)
        """,
        (release_id, country, json.dumps(resp, ensure_ascii=False), rec_ts),
    )
    return 200, resp


def explain_order(
    conn: TrackedConnection,
    actor_id: str,
    order_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        raise BizError(404, "ORDER_NOT_FOUND", f"未知订单: {order_id}")
    if as_of_ts is not None and int(order_row["created_recorded_at_ts"]) > as_of_ts:
        raise BizError(404, "ORDER_NOT_FOUND", f"在 as_of={as_of_raw} 时系统尚未知晓订单 {order_id}")

    store_id = str(order_row["store_id"])
    orgs_current = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
    if store_id not in orgs_current:
        orgs_current = resolve_org_snapshot(conn, as_of_ts=as_of_ts)

    curr_merch_id, curr_agent_id, _ = resolve_store_lineage(orgs_current, store_id)

    allowed = False
    if not actor_id or actor_id == "HQ":
        allowed = True
    else:
        actor_node = orgs_current.get(actor_id)
        if actor_node is not None and actor_node["node_type"] == "HQ":
            allowed = True
        elif can_actor_view_org(orgs_current, actor_id, store_id):
            allowed = True
        elif actor_id in (order_row["merchant_id_occ"], order_row["agent_id_occ"]):
            allowed = True
    if not allowed:
        raise BizError(403, "FORBIDDEN", "无权限查看该笔订单账本")

    if as_of_ts is not None:
        state_row = conn.execute(
            """
            SELECT * FROM order_state_events
            WHERE order_id = ? AND recorded_at_ts <= ?
            ORDER BY recorded_at_ts DESC, seq DESC
            LIMIT 1
            """,
            (order_id, as_of_ts),
        ).fetchone()
        ledger_rows = conn.execute(
            """
            SELECT * FROM ledger_entries
            WHERE order_id = ? AND recorded_at_ts <= ?
            ORDER BY seq ASC
            """,
            (order_id, as_of_ts),
        ).fetchall()
    else:
        state_row = conn.execute(
            """
            SELECT * FROM order_state_events
            WHERE order_id = ?
            ORDER BY recorded_at_ts DESC, seq DESC
            LIMIT 1
            """,
            (order_id,),
        ).fetchone()
        ledger_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq ASC",
            (order_id,),
        ).fetchall()

    status = str(state_row["status"]) if state_row else str(order_row["status"])
    funds_stage = str(state_row["funds_stage"]) if state_row else str(order_row["funds_stage"])

    if state_row is not None and state_row["settlement_currency"]:
        settle_ccy = str(state_row["settlement_currency"])
        decimals = int(state_row["currency_decimals"])
        fx_used = str(state_row["fx_rate_used"] or "1.0000")
        rule_used = state_row["rule_id_used"]
        merch_occ = str(state_row["merchant_id_occ"] or curr_merch_id)
        agent_occ = str(state_row["agent_id_occ"] or curr_agent_id)
        tax_breakdown = json.loads(state_row["tax_breakdown_json"] or "{}")
    else:
        fallback_rule = find_active_rule(conn, str(order_row["country"]), int(order_row["ordered_at_ts"]), as_of_ts)
        settle_ccy = fallback_rule["settlement_currency"] if fallback_rule else str(order_row["order_currency"])
        decimals = int(fallback_rule["currency_decimals"]) if fallback_rule else get_currency_decimals(conn, settle_ccy)
        fx_used = fmt_fx(Decimal(order_row["fx_rate"])) if order_row["fx_rate"] else "1.0000"
        rule_used = fallback_rule["rule_id"] if fallback_rule else None
        orgs_at_ord = resolve_org_snapshot(conn, valid_at_ts=int(order_row["ordered_at_ts"]), as_of_ts=as_of_ts)
        if store_id in orgs_at_ord:
            merch_occ, agent_occ, _ = resolve_store_lineage(orgs_at_ord, store_id)
        else:
            merch_occ, agent_occ = curr_merch_id, curr_agent_id
        tax_breakdown = {}

    sum_cust = sum((Decimal(r["customer_cash_delta"]) for r in ledger_rows), Decimal("0"))
    sum_merch = sum((Decimal(r["merchant_delta"]) for r in ledger_rows), Decimal("0"))
    sum_plat = sum((Decimal(r["platform_delta"]) for r in ledger_rows), Decimal("0"))
    sum_agent = sum((Decimal(r["agent_delta"]) for r in ledger_rows), Decimal("0"))
    sum_rider = sum((Decimal(r["rider_delta"]) for r in ledger_rows), Decimal("0"))
    sum_tax = sum((Decimal(r["tax_delta"]) for r in ledger_rows), Decimal("0"))

    entries_out = [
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
            "occurred_at": r["occurred_at"],
            "recorded_at": r["recorded_at"],
            "explanation": r["explanation"],
        }
        for r in ledger_rows
    ]

    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": status,
        "funds_stage": funds_stage,
        "as_of": as_of_raw if as_of_raw else None,
        "settlement_currency": settle_ccy,
        "fx_rate_used": fx_used,
        "rule_id_used": rule_used,
        "attribution": {
            "store_id": store_id,
            "merchant_id_at_occurrence": merch_occ,
            "agent_id_at_occurrence": agent_occ,
            "current_merchant_id": curr_merch_id,
            "current_agent_id": curr_agent_id,
        },
        "tax_breakdown": tax_breakdown,
        "net_splits": {
            "customer_paid": fmt_money(sum_cust, decimals),
            "merchant_net": fmt_money(sum_merch, decimals),
            "platform_net": fmt_money(sum_plat, decimals),
            "agent_net": fmt_money(sum_agent, decimals),
            "rider_net": fmt_money(sum_rider, decimals),
            "tax_amount": fmt_money(sum_tax, decimals),
        },
        "ledger_entries": entries_out,
    }
