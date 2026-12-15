# -*- coding: utf-8 -*-
"""多次部分售后退款（累计轧差零尾差 + 乱序暂存汇合 + 兼容第 1 轮老订单）与骑手追加补贴模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault
from ledger import post_pending_delta, post_settled_delta, record_ledger_entry
from money import ONE, ZERO, fmt_money, month_period, norm_ts, quantize, to_decimal
from orgs import is_actor_allowed_for_org, load_org_snapshot, resolve_liability_owner
from pricing import _prorate_amount, compute_completion_splits
from rules import get_rule_by_id

VALID_REFUND_REASONS = frozenset({
    "ORDER_ABORTED",
    "FOOD_QUALITY",
    "MISSING_ITEM",
    "MERCHANT_DELAY",
    "GOODWILL",
})
MERCHANT_FAULT_REASONS = frozenset({"FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY"})


def _get_settlement_ledger(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM ledger_entries
        WHERE order_id = ? AND entry_type = 'SETTLEMENT'
        ORDER BY id ASC LIMIT 1
        """,
        (order_id,),
    ).fetchone()


def _get_current_order_ledger_totals(conn: sqlite3.Connection, order_id: str) -> dict[str, Decimal]:
    rows = conn.execute(
        """
        SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
        FROM ledger_entries
        WHERE order_id = ? AND entry_type IN ('SETTLEMENT', 'REFUND')
        """,
        (order_id,),
    ).fetchall()
    res = {
        "merchant": ZERO,
        "platform": ZERO,
        "agent": ZERO,
        "rider": ZERO,
        "tax": ZERO,
        "customer": ZERO,
    }
    for r in rows:
        res["merchant"] += Decimal(r["merchant_delta"])
        res["platform"] += Decimal(r["platform_delta"])
        res["agent"] += Decimal(r["agent_delta"])
        res["rider"] += Decimal(r["rider_delta"])
        res["tax"] += Decimal(r["tax_delta"])
        res["customer"] += Decimal(r["customer_cash_delta"])
    return res


def extract_order_baseline(conn: sqlite3.Connection, order_row: sqlite3.Row) -> dict[str, Any]:
    """提取订单完单基准数据（无缝兼容第 1 轮已落库的老订单）。"""
    decimals = int(order_row["currency_decimals"])
    fx_used = Decimal(order_row["fx_rate_used"] or "1")
    dp = json.loads(order_row["delivery_pricing_json"] or "{}")
    settlement_row = _get_settlement_ledger(conn, order_row["order_id"])
    assert settlement_row is not None

    orig_cust = Decimal(settlement_row["customer_cash_delta"])
    orig_merch = Decimal(settlement_row["merchant_delta"])
    orig_plat = Decimal(settlement_row["platform_delta"])
    orig_agent = Decimal(settlement_row["agent_delta"])
    orig_rider = Decimal(settlement_row["rider_delta"])
    orig_tax = Decimal(settlement_row["tax_delta"])
    orig_goods_net = Decimal(order_row["goods_net_settled"] or "0")

    raw_line_settlements = json.loads(order_row["line_settlements_json"] or "[]")
    has_r2_comm_fields = (
        Decimal(order_row["comm_base_settled"] or "0") > ZERO
        or Decimal(order_row["platform_comm_settled"] or "0") != ZERO
        or Decimal(order_row["agent_comm_settled"] or "0") != ZERO
        or orig_goods_net == ZERO
    )
    if has_r2_comm_fields:
        orig_cust_delivery = Decimal(order_row["customer_delivery_fee_settled"] or "0")
        orig_p_comm = Decimal(order_row["platform_comm_settled"] or "0")
        orig_a_comm = Decimal(order_row["agent_comm_settled"] or "0")
        orig_comm_base = Decimal(order_row["comm_base_settled"] or order_row["goods_net_settled"] or "0")
        orig_cpn_plat = Decimal(order_row["coupon_platform_total"] or "0")
        orig_cpn_agent = Decimal(order_row["coupon_agent_total"] or "0")
    else:
        # 第 1 轮老订单平滑兼容（第 1 轮无优惠券，直接由总账与配送定价精确还原原始佣金与基数）
        orig_cust_delivery = quantize(
            (to_decimal(dp.get("customer_delivery_fee", "0")) or ZERO) * fx_used,
            decimals,
        )
        orig_cpn_plat = ZERO
        orig_cpn_agent = ZERO
        orig_a_comm = orig_agent
        orig_p_comm = orig_plat - (orig_cust_delivery - orig_rider)
        orig_comm_base = orig_goods_net

    if raw_line_settlements:
        line_settlements = raw_line_settlements
    else:
        rule = get_rule_by_id(conn, order_row["rule_id_used"]) if order_row["rule_id_used"] else None
        if rule is not None:
            lines = json.loads(order_row["lines_json"] or "[]")
            tax_charged = Decimal(order_row["tax_charged"]) if order_row["tax_charged"] is not None else None
            rebuilt = compute_completion_splits(
                lines=lines,
                delivery_pricing=dp,
                customer_paid_orig=Decimal(order_row["customer_paid"]),
                tax_charged_orig=tax_charged,
                rule=rule,
                rider_tier="STANDARD",
                prior_monthly_gmv=ZERO,
                fx_rate=fx_used,
                coupons=[],
            )
            line_settlements = rebuilt.line_settlements
        else:
            line_settlements = [{
                "line_id": "L1",
                "category": "DEFAULT",
                "tax_rate": "0",
                "gross": fmt_money(orig_cust - orig_cust_delivery, decimals),
                "merchant_discount": fmt_money(ZERO, decimals),
                "platform_subsidy": fmt_money(ZERO, decimals),
                "agent_subsidy": fmt_money(ZERO, decimals),
                "goods_net": fmt_money(orig_goods_net, decimals),
                "tax_amount": fmt_money(orig_tax, decimals),
                "cust_paid_share": fmt_money(orig_cust - orig_cust_delivery, decimals),
                "refunded_cust": fmt_money(ZERO, decimals),
            }]

    return {
        "decimals": decimals,
        "currency": order_row["settlement_currency"] or order_row["order_currency"],
        "fx_used": fx_used,
        "orig_cust": orig_cust,
        "orig_merch": orig_merch,
        "orig_plat": orig_plat,
        "orig_agent": orig_agent,
        "orig_rider": orig_rider,
        "orig_tax": orig_tax,
        "orig_goods_net": orig_goods_net,
        "orig_comm_base": orig_comm_base,
        "orig_cust_delivery": orig_cust_delivery,
        "orig_p_comm": orig_p_comm,
        "orig_a_comm": orig_a_comm,
        "orig_cpn_plat": orig_cpn_plat,
        "orig_cpn_agent": orig_cpn_agent,
        "line_settlements": line_settlements,
    }


def _update_monthly_gmv_delta(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    period: str | None,
    currency: str,
    delta: Decimal,
    decimals: int,
) -> None:
    if not merchant_id or not period or delta == ZERO:
        return
    row = conn.execute(
        """
        SELECT completed_gmv FROM merchant_monthly_gmv
        WHERE merchant_id = ? AND period = ? AND currency = ?
        """,
        (merchant_id, period, currency),
    ).fetchone()
    cur = Decimal(row["completed_gmv"]) if row is not None else ZERO
    nxt = max(ZERO, cur + delta)
    conn.execute(
        """
        INSERT INTO merchant_monthly_gmv(merchant_id, period, currency, completed_gmv)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(merchant_id, period, currency) DO UPDATE SET completed_gmv = excluded.completed_gmv
        """,
        (merchant_id, period, currency, fmt_money(nxt, decimals)),
    )


def apply_refund(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = (payload.get("event_id") or "").strip()
    refund_id = (payload.get("refund_id") or "").strip()
    reason = (payload.get("reason") or "").strip().upper()
    if not event_id or not refund_id or reason not in VALID_REFUND_REASONS:
        return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}

    try:
        total_ref_orig = to_decimal(payload.get("total_refund_to_customer"), field_name="total_refund_to_customer")
        ref_deliv_orig = to_decimal(payload.get("refund_delivery_amount", "0"), field_name="refund_delivery_amount") or ZERO
        ref_items_orig = to_decimal(payload.get("refund_items_amount"), field_name="refund_items_amount", allow_none=True)
        ref_tax_orig = to_decimal(payload.get("refund_tax_amount"), field_name="refund_tax_amount", allow_none=True)
        fx_input = to_decimal(payload.get("fx_rate"), field_name="fx_rate", allow_none=True)
        assert total_ref_orig is not None and total_ref_orig > ZERO
        if ref_deliv_orig < ZERO:
            raise ValueError("refund_delivery_amount cannot be negative")
        if fx_input is not None and fx_input <= ZERO:
            raise ValueError("fx_rate must be positive")
        refunded_at = norm_ts(payload.get("refunded_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("refunded_at"))
        assert refunded_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_REFUND_VALUES", "detail": str(exc)}

    # 幂等检查
    existing_ref = conn.execute(
        "SELECT refund_id, order_id, status FROM order_refunds WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if existing_ref is not None:
        return 200, {
            "ok": True,
            "refund_id": existing_ref["refund_id"],
            "order_id": existing_ref["order_id"],
            "duplicate": True,
            "status": existing_ref["status"],
        }

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None or order_row["status"] == "CREATED":
        # 乱序到达（早于建单或完单）：暂存至 pending_refund_events，等完单后自动依序回冲
        existing_pending = conn.execute(
            "SELECT id FROM pending_refund_events WHERE refund_id = ? OR event_id = ?",
            (refund_id, event_id),
        ).fetchone()
        if existing_pending is not None:
            return 202, {
                "ok": True,
                "refund_id": refund_id,
                "order_id": order_id,
                "duplicate": True,
                "status": "PENDING_ORDER",
            }
        conn.execute(
            """
            INSERT INTO pending_refund_events(event_id, refund_id, order_id, payload_json, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_id, refund_id, order_id, json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 202, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }

    if order_row["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_REFUNDABLE", "order_status": order_row["status"]}

    base = extract_order_baseline(conn, order_row)
    decimals = base["decimals"]
    ccy = base["currency"]
    z = quantize(ZERO, decimals)
    fx_ref = fx_input if fx_input is not None else base["fx_used"]

    refund_cust_settled = quantize(total_ref_orig * fx_ref, decimals)
    refund_deliv_settled = quantize(ref_deliv_orig * fx_ref, decimals)

    prev_cum_cust = Decimal(order_row["refunded_customer_total"] or "0")
    if prev_cum_cust + refund_cust_settled > base["orig_cust"]:
        return 409, {
            "ok": False,
            "error": "REFUND_EXCEEDS_ORDER_PAID",
            "already_refunded": fmt_money(prev_cum_cust, decimals),
            "order_paid": fmt_money(base["orig_cust"], decimals),
        }

    prev_cum_deliv = Decimal(order_row["refunded_delivery_total"] or "0")
    prev_cum_goods_net = Decimal(order_row["refunded_goods_net_total"] or "0")
    prev_cum_tax = Decimal(order_row["refunded_tax_total"] or "0")
    prev_cum_rider = Decimal(order_row["refunded_rider_total"] or "0")
    prev_cum_p_comm = Decimal(order_row["refunded_p_comm_total"] or "0")
    prev_cum_a_comm = Decimal(order_row["refunded_a_comm_total"] or "0")
    prev_cum_plat = Decimal(order_row["refunded_platform_total"] or "0")
    prev_cum_agent = Decimal(order_row["refunded_agent_total"] or "0")
    prev_cum_merch = Decimal(order_row["refunded_merchant_total"] or "0")
    prev_tax_bd = {k: Decimal(v) for k, v in json.loads(order_row["refunded_tax_breakdown_json"] or "{}").items()}

    line_settlements: list[dict[str, Any]] = [dict(ls) for ls in base["line_settlements"]]
    new_cum_cust = prev_cum_cust + refund_cust_settled
    is_full_refund = (new_cum_cust == base["orig_cust"])

    tax_bd_delta: dict[str, Decimal] = {}
    goods_net_rev = z
    p_comm_rev = z
    a_comm_rev = z

    if reason == "GOODWILL":
        # 平台关怀赔付：全额由平台承担，不动商家、骑手、代理、税款与 GMV
        merchant_delta = z
        platform_delta = -refund_cust_settled
        agent_delta = z
        rider_delta = z
        tax_delta = z
        new_cum_deliv = prev_cum_deliv
        new_cum_goods_net = prev_cum_goods_net
        new_cum_p_comm = prev_cum_p_comm
        new_cum_a_comm = prev_cum_a_comm
    else:
        # 计算本次商品行级退款分配（更新 line_settlements 的累计 refunded_cust）
        if is_full_refund and reason == "ORDER_ABORTED":
            actual_deliv_ref = max(z, base["orig_cust_delivery"] - prev_cum_deliv)
        else:
            actual_deliv_ref = min(refund_deliv_settled, max(z, base["orig_cust_delivery"] - prev_cum_deliv), refund_cust_settled)
        goods_cust_ref = refund_cust_settled - actual_deliv_ref
        new_cum_deliv = prev_cum_deliv + actual_deliv_ref

        raw_line_refs = payload.get("line_refunds") or []
        if is_full_refund:
            for ls in line_settlements:
                ls["refunded_cust"] = ls["cust_paid_share"]
        elif raw_line_refs:
            by_id = {ls["line_id"]: ls for ls in line_settlements}
            requested_map: dict[int, Decimal] = {}
            req_sum = ZERO
            for item in raw_line_refs:
                lid = str(item.get("line_id") or "")
                amt = quantize((to_decimal(item.get("refund_amount", "0")) or ZERO) * fx_ref, decimals)
                if lid in by_id and amt > ZERO:
                    idx = line_settlements.index(by_id[lid])
                    requested_map[idx] = requested_map.get(idx, z) + amt
                    req_sum += amt
            if req_sum > ZERO:
                # 若传入的 line_refunds 之和与 goods_cust_ref 有差异（如 EXCLUSIVE 税额另传），按比例对齐至 goods_cust_ref
                if req_sum != goods_cust_ref:
                    weights = [(i, v) for i, v in requested_map.items()]
                    alloc_map = _prorate_amount(goods_cust_ref, weights, decimals)
                else:
                    alloc_map = requested_map
                overflow = z
                for idx, add_amt in alloc_map.items():
                    ls = line_settlements[idx]
                    cap_rem = max(z, Decimal(ls["cust_paid_share"]) - Decimal(ls["refunded_cust"]))
                    take = min(cap_rem, add_amt)
                    ls["refunded_cust"] = fmt_money(Decimal(ls["refunded_cust"]) + take, decimals)
                    overflow += (add_amt - take)
                if overflow > z:
                    rem_weights = [
                        (i, max(z, Decimal(ls["cust_paid_share"]) - Decimal(ls["refunded_cust"])))
                        for i, ls in enumerate(line_settlements)
                    ]
                    rem_weights = [(i, w) for i, w in rem_weights if w > z]
                    if rem_weights:
                        extra = _prorate_amount(overflow, rem_weights, decimals)
                        for i, e_amt in extra.items():
                            line_settlements[i]["refunded_cust"] = fmt_money(
                                Decimal(line_settlements[i]["refunded_cust"]) + e_amt, decimals
                            )
        elif goods_cust_ref > z:
            rem_weights = [
                (i, max(z, Decimal(ls["cust_paid_share"]) - Decimal(ls["refunded_cust"])))
                for i, ls in enumerate(line_settlements)
            ]
            rem_weights = [(i, w) for i, w in rem_weights if w > z]
            if rem_weights:
                alloc_map = _prorate_amount(goods_cust_ref, rem_weights, decimals)
                for i, add_amt in alloc_map.items():
                    line_settlements[i]["refunded_cust"] = fmt_money(
                        Decimal(line_settlements[i]["refunded_cust"]) + add_amt, decimals
                    )

        # 按累计行退款比例计算目标累计税额、商品净额、平台/代理补贴回冲
        target_cum_tax_by_cat: dict[str, Decimal] = {}
        target_cum_goods_net = z
        target_cum_p_sub = z
        target_cum_a_sub = z
        for ls in line_settlements:
            share = Decimal(ls["cust_paid_share"])
            ref_c = Decimal(ls["refunded_cust"])
            ratio = (ref_c / share) if share > ZERO else ZERO
            if ratio > ONE:
                ratio = ONE
            cat = ls["category"]
            l_tax_cum = Decimal(ls["tax_amount"]) if ratio == ONE else quantize(Decimal(ls["tax_amount"]) * ratio, decimals)
            l_net_cum = Decimal(ls["goods_net"]) if ratio == ONE else quantize(Decimal(ls["goods_net"]) * ratio, decimals)
            l_psub_cum = Decimal(ls["platform_subsidy"]) if ratio == ONE else quantize(Decimal(ls["platform_subsidy"]) * ratio, decimals)
            l_asub_cum = Decimal(ls["agent_subsidy"]) if ratio == ONE else quantize(Decimal(ls["agent_subsidy"]) * ratio, decimals)

            target_cum_tax_by_cat[cat] = target_cum_tax_by_cat.get(cat, z) + l_tax_cum
            target_cum_goods_net += l_net_cum
            target_cum_p_sub += l_psub_cum
            target_cum_a_sub += l_asub_cum

        if ref_tax_orig is not None:
            tax_rev = quantize(ref_tax_orig * fx_ref, decimals)
            target_cum_tax = prev_cum_tax + tax_rev
            # 将显式税额按类别差额闭合
            raw_cat_deltas = {
                cat: max(z, val - prev_tax_bd.get(cat, z))
                for cat, val in target_cum_tax_by_cat.items()
            }
            cats = list(raw_cat_deltas.keys())
            if cats:
                w = [(i, raw_cat_deltas[cats[i]]) for i in range(len(cats))]
                alloc_t = _prorate_amount(tax_rev, w, decimals)
                for i, cat in enumerate(cats):
                    tax_bd_delta[cat] = -alloc_t[i]
                    prev_tax_bd[cat] = prev_tax_bd.get(cat, z) + alloc_t[i]
        else:
            target_cum_tax = sum(target_cum_tax_by_cat.values(), z)
            tax_rev = target_cum_tax - prev_cum_tax
            for cat, tgt_v in target_cum_tax_by_cat.items():
                d_cat = tgt_v - prev_tax_bd.get(cat, z)
                if d_cat != z:
                    tax_bd_delta[cat] = -d_cat
                prev_tax_bd[cat] = tgt_v

        tax_delta = -tax_rev
        goods_net_rev = target_cum_goods_net - prev_cum_goods_net
        new_cum_goods_net = target_cum_goods_net

        net_ratio = (target_cum_goods_net / base["orig_goods_net"]) if base["orig_goods_net"] > ZERO else ZERO
        if net_ratio > ONE:
            net_ratio = ONE
        target_cum_p_comm = base["orig_p_comm"] if net_ratio == ONE else quantize(base["orig_p_comm"] * net_ratio, decimals)
        target_cum_a_comm = base["orig_a_comm"] if net_ratio == ONE else quantize(base["orig_a_comm"] * net_ratio, decimals)
        p_comm_rev = target_cum_p_comm - prev_cum_p_comm
        a_comm_rev = target_cum_a_comm - prev_cum_a_comm
        new_cum_p_comm = target_cum_p_comm
        new_cum_a_comm = target_cum_a_comm

        if reason == "ORDER_ABORTED":
            if is_full_refund:
                # 100% 履约中止退满：以账本精确残值直接归零，杜绝 ±1 分舍入死账！
                rem = _get_current_order_ledger_totals(conn, order_id)
                merchant_delta = -rem["merchant"]
                platform_delta = -rem["platform"]
                agent_delta = -rem["agent"]
                rider_delta = -rem["rider"]
                tax_delta = -rem["tax"]
                # 修正分类税额差值使其总和严格等于 tax_delta
                sum_bd = sum(tax_bd_delta.values(), z)
                if sum_bd != tax_delta and tax_bd_delta:
                    top_cat = max(tax_bd_delta.keys(), key=lambda c: (abs(tax_bd_delta[c]), c))
                    tax_bd_delta[top_cat] = tax_bd_delta[top_cat] + (tax_delta - sum_bd)
                goods_net_rev = base["orig_goods_net"] - prev_cum_goods_net
                new_cum_goods_net = base["orig_goods_net"]
                p_comm_rev = base["orig_p_comm"] - prev_cum_p_comm
                a_comm_rev = base["orig_a_comm"] - prev_cum_a_comm
                new_cum_p_comm = base["orig_p_comm"]
                new_cum_a_comm = base["orig_a_comm"]
            else:
                deliv_ratio = (new_cum_deliv / base["orig_cust_delivery"]) if base["orig_cust_delivery"] > ZERO else ZERO
                if deliv_ratio > ONE:
                    deliv_ratio = ONE
                target_cum_rider = quantize(base["orig_rider"] * deliv_ratio, decimals)
                rider_delta = -(target_cum_rider - prev_cum_rider)
                target_cum_plat = target_cum_p_comm - target_cum_p_sub + (new_cum_deliv - target_cum_rider)
                target_cum_agent = target_cum_a_comm - target_cum_a_sub
                platform_delta = -(target_cum_plat - prev_cum_plat)
                agent_delta = -(target_cum_agent - prev_cum_agent)
                merchant_delta = -refund_cust_settled - platform_delta - agent_delta - rider_delta - tax_delta
        else:
            # 商家责任售后退款（FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY）：
            # 骑手已完成履约，一分不扣；顾客退还的配送费由责任商家承担
            rider_delta = z
            prev_p_sub_rev = prev_cum_p_comm - prev_cum_plat  # 若混有配送差则仅用累计法求差
            # 简洁稳健：平台回冲 = 佣金回冲 - 平台补贴回冲（不含配送差）
            p_sub_delta = target_cum_p_sub - (
                quantize(base["orig_cpn_plat"] * (prev_cum_goods_net / base["orig_goods_net"]), decimals)
                if base["orig_goods_net"] > ZERO else z
            )
            a_sub_delta = target_cum_a_sub - (
                quantize(base["orig_cpn_agent"] * (prev_cum_goods_net / base["orig_goods_net"]), decimals)
                if base["orig_goods_net"] > ZERO else z
            )
            platform_delta = -(p_comm_rev - p_sub_delta)
            agent_delta = -(a_comm_rev - a_sub_delta)
            merchant_delta = -refund_cust_settled - platform_delta - agent_delta - rider_delta - tax_delta

    period = month_period(refunded_at)
    # 按门店双模式过户规则裁定售后退款的商家与代理责任归属方
    merchant_id, agent_id = resolve_liability_owner(
        conn,
        store_id=order_row["store_id"],
        order_occurred_at=order_row["ordered_at"],
        merchant_at_occurrence=order_row["merchant_id_at_occurrence"],
        agent_at_occurrence=order_row["agent_id_at_occurrence"],
        event_at=refunded_at,
    )
    rider_id = order_row["rider_id"]

    entry_id = record_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        store_id=order_row["store_id"],
        country=order_row["country"],
        merchant_delta=merchant_delta,
        platform_delta=platform_delta,
        agent_delta=agent_delta,
        rider_delta=rider_delta,
        tax_delta=tax_delta,
        customer_cash_delta=-refund_cust_settled,
        comm_platform_delta=-p_comm_rev,
        comm_agent_delta=-a_comm_rev,
        occurred_at=refunded_at,
        recorded_at=recorded_at,
        explanation=f"Order refund {refund_id} ({reason})",
    )

    check_stage_fault("FAIL_MID_REFUND")

    # 资金池回冲：仍在 PENDING 则直接扣减在途池，已 RELEASED 则扣减已结算池（不足转 debt_balance）
    if order_row["funds_stage"] == "PENDING":
        post_pending_delta(
            conn, merchant_id, ccy, merchant_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_pending_delta(
            conn, agent_id, ccy, agent_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_pending_delta(
            conn, rider_id, ccy, rider_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, "PLATFORM", ccy, platform_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, "TAX", ccy, tax_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        new_pend_m = Decimal(order_row["pending_merchant"]) + merchant_delta
        new_pend_a = Decimal(order_row["pending_agent"]) + agent_delta
        new_pend_r = Decimal(order_row["pending_rider"]) + rider_delta
    else:
        post_settled_delta(
            conn, merchant_id, ccy, merchant_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, agent_id, ccy, agent_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, rider_id, ccy, rider_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, "PLATFORM", ccy, platform_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, "TAX", ccy, tax_delta, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        new_pend_m = Decimal(order_row["pending_merchant"])
        new_pend_a = Decimal(order_row["pending_agent"])
        new_pend_r = Decimal(order_row["pending_rider"])

    # 更新订单累计退款追踪字段
    conn.execute(
        """
        UPDATE orders
        SET line_settlements_json = ?,
            pending_merchant = ?,
            pending_agent = ?,
            pending_rider = ?,
            refunded_customer_total = ?,
            refunded_goods_net_total = ?,
            refunded_delivery_total = ?,
            refunded_tax_total = ?,
            refunded_merchant_total = ?,
            refunded_platform_total = ?,
            refunded_agent_total = ?,
            refunded_rider_total = ?,
            refunded_p_comm_total = ?,
            refunded_a_comm_total = ?,
            refunded_tax_breakdown_json = ?
        WHERE order_id = ?
        """,
        (
            json.dumps(line_settlements, ensure_ascii=False),
            fmt_money(new_pend_m, decimals),
            fmt_money(new_pend_a, decimals),
            fmt_money(new_pend_r, decimals),
            fmt_money(new_cum_cust, decimals),
            fmt_money(new_cum_goods_net, decimals),
            fmt_money(new_cum_deliv, decimals),
            fmt_money(prev_cum_tax - tax_delta, decimals),
            fmt_money(prev_cum_merch - merchant_delta, decimals),
            fmt_money(prev_cum_plat - platform_delta, decimals),
            fmt_money(prev_cum_agent - agent_delta, decimals),
            fmt_money(prev_cum_rider - rider_delta, decimals),
            fmt_money(new_cum_p_comm, decimals),
            fmt_money(new_cum_a_comm, decimals),
            json.dumps({k: fmt_money(v, decimals) for k, v in prev_tax_bd.items()}, ensure_ascii=False),
            order_id,
        ),
    )

    if goods_net_rev != ZERO:
        _update_monthly_gmv_delta(
            conn, merchant_id, order_row["settlement_period"], ccy, -goods_net_rev, decimals
        )

    conn.execute(
        """
        INSERT INTO order_refunds(
            refund_id, event_id, order_id, reason, currency,
            total_refund_to_customer, refund_delivery_amount,
            goods_net_reversed, platform_comm_reversed, agent_comm_reversed,
            tax_breakdown_delta_json, line_refunds_json, status, refunded_at, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            ccy,
            fmt_money(refund_cust_settled, decimals),
            fmt_money(new_cum_deliv - prev_cum_deliv, decimals),
            fmt_money(goods_net_rev, decimals),
            fmt_money(p_comm_rev, decimals),
            fmt_money(a_comm_rev, decimals),
            json.dumps({k: fmt_money(v, decimals) for k, v in tax_bd_delta.items()}, ensure_ascii=False),
            json.dumps(payload.get("line_refunds") or [], ensure_ascii=False),
            refunded_at,
            recorded_at,
        ),
    )
    conn.execute(
        "INSERT OR IGNORE INTO processed_events(event_id, event_type, ref_id, recorded_at) VALUES (?, 'ORDER_REFUND', ?, ?)",
        (event_id, refund_id, recorded_at),
    )

    return 200, {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }


def flush_pending_refunds_for_order(conn: sqlite3.Connection, order_id: str) -> None:
    """订单完成落账后，自动按顺序汇合执行所有乱序暂存的退款事件。"""
    rows = conn.execute(
        """
        SELECT id, payload_json
        FROM pending_refund_events
        WHERE order_id = ?
        ORDER BY recorded_at ASC, id ASC
        """,
        (order_id,),
    ).fetchall()
    for r in rows:
        p = json.loads(r["payload_json"])
        apply_refund(conn, order_id, p)
        conn.execute("DELETE FROM pending_refund_events WHERE id = ?", (r["id"],))


def list_order_refunds(
    conn: sqlite3.Connection,
    order_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None or (as_of is not None and order_row["recorded_at"] > as_of):
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

    snapshot = load_org_snapshot(conn, as_of=as_of)
    allowed = (
        is_actor_allowed_for_org(snapshot, actor_id, order_row["store_id"])
        or (order_row["rider_id"] is not None and actor_id == order_row["rider_id"])
        or (
            order_row["merchant_id_at_occurrence"] is not None
            and is_actor_allowed_for_org(snapshot, actor_id, order_row["merchant_id_at_occurrence"])
        )
    )
    if not allowed:
        return 403, {"ok": False, "error": "FORBIDDEN"}

    if as_of is not None:
        rows = conn.execute(
            """
            SELECT refund_id, reason, total_refund_to_customer, status, refunded_at
            FROM order_refunds
            WHERE order_id = ? AND recorded_at <= ?
            ORDER BY recorded_at ASC, id ASC
            """,
            (order_id, as_of),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT refund_id, reason, total_refund_to_customer, status, refunded_at
            FROM order_refunds
            WHERE order_id = ?
            ORDER BY recorded_at ASC, id ASC
            """,
            (order_id,),
        ).fetchall()

    decimals = int(order_row["currency_decimals"])
    total = sum((Decimal(r["total_refund_to_customer"]) for r in rows), ZERO)
    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(rows),
        "refunded_total": fmt_money(total, decimals),
        "refunds": [
            {
                "refund_id": r["refund_id"],
                "reason": r["reason"],
                "total_refund_to_customer": fmt_money(r["total_refund_to_customer"], decimals),
                "status": r["status"],
                "refunded_at": r["refunded_at"],
            }
            for r in rows
        ],
    }


def adjust_delivery(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    adjustment_id = (payload.get("adjustment_id") or "").strip()
    if not adjustment_id:
        return 400, {"ok": False, "error": "MISSING_ADJUSTMENT_ID"}

    existing = conn.execute(
        "SELECT adjustment_id, order_id FROM delivery_adjustments WHERE adjustment_id = ?",
        (adjustment_id,),
    ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "adjustment_id": existing["adjustment_id"], "order_id": existing["order_id"]}

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
    if order_row["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

    try:
        extra_orig = to_decimal(payload.get("extra_rider_payout"), field_name="extra_rider_payout")
        p_ratio = to_decimal(payload.get("platform_share_ratio", "1"), field_name="platform_share_ratio")
        a_ratio = to_decimal(payload.get("agent_share_ratio", "0"), field_name="agent_share_ratio")
        assert extra_orig is not None and p_ratio is not None and a_ratio is not None
        if extra_orig <= ZERO or p_ratio < ZERO or a_ratio < ZERO or (p_ratio + a_ratio) != ONE:
            raise ValueError("invalid payout or share ratios")
        occurred_at = norm_ts(payload.get("occurred_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("occurred_at"))
        assert occurred_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_DELIVERY_ADJUSTMENT", "detail": str(exc)}

    decimals = int(order_row["currency_decimals"])
    ccy = order_row["settlement_currency"] or order_row["order_currency"]
    z = quantize(ZERO, decimals)
    extra = quantize(extra_orig, decimals)
    agent_share = quantize(extra * a_ratio, decimals)
    platform_share = extra - agent_share

    merchant_id = order_row["merchant_id_at_occurrence"]
    agent_id = order_row["agent_id_at_occurrence"]
    rider_id = order_row["rider_id"]

    entry_id = record_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=month_period(occurred_at),
        currency=ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        store_id=order_row["store_id"],
        country=order_row["country"],
        merchant_delta=z,
        platform_delta=-platform_share,
        agent_delta=-agent_share,
        rider_delta=extra,
        tax_delta=z,
        customer_cash_delta=z,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Delivery adjustment {adjustment_id}: {payload.get('reason') or ''}",
    )

    if order_row["funds_stage"] == "PENDING":
        post_pending_delta(
            conn, rider_id, ccy, extra, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_pending_delta(
            conn, agent_id, ccy, -agent_share, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, "PLATFORM", ccy, -platform_share, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        conn.execute(
            "UPDATE orders SET pending_rider = ?, pending_agent = ? WHERE order_id = ?",
            (
                fmt_money(Decimal(order_row["pending_rider"]) + extra, decimals),
                fmt_money(Decimal(order_row["pending_agent"]) - agent_share, decimals),
                order_id,
            ),
        )
    else:
        post_settled_delta(
            conn, rider_id, ccy, extra, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, agent_id, ccy, -agent_share, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, "PLATFORM", ccy, -platform_share, decimals,
            order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
        )

    conn.execute(
        """
        INSERT INTO delivery_adjustments(
            adjustment_id, order_id, extra_rider_payout, platform_share, agent_share, reason, occurred_at, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            adjustment_id,
            order_id,
            fmt_money(extra, decimals),
            fmt_money(platform_share, decimals),
            fmt_money(agent_share, decimals),
            str(payload.get("reason") or ""),
            occurred_at,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
