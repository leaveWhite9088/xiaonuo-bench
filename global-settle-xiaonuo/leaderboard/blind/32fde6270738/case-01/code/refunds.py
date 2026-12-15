# -*- coding: utf-8 -*-
"""售后部分/全额退款引擎（#17–#18）：支持多税率明细行累计轧差归零、乱序暂存回放与分责任归属。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from accounts import (
    append_ledger_entry,
    apply_order_followup_delta_to_pools,
    apply_settled_delta,
)
from auth_org import assert_order_access
from db import check_any_stage_fault
from errors import ApiError
from rules import get_currency_decimals
from transfers import resolve_order_liability_owner
from utils import (
    allocate_proportional,
    fmt_amount,
    iso_epoch_ms,
    normalize_iso,
    parse_non_neg_decimal,
    parse_pos_decimal,
    period_from_iso,
    quantize_amount,
)

VALID_REFUND_REASONS = {
    "ORDER_ABORTED",
    "FOOD_QUALITY",
    "MISSING_ITEM",
    "MERCHANT_DELAY",
    "GOODWILL",
}


def apply_refund_on_completed_order(
    conn: sqlite3.Connection,
    order: dict[str, Any],
    payload: dict[str, Any],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    if not event_id or not refund_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 与 refund_id 不能为空")
    if reason not in VALID_REFUND_REASONS:
        raise ApiError(400, "INVALID_REASON", f"非法退款原因: {reason}")

    ref_raw = payload.get("refunded_at")
    rec_raw = payload.get("recorded_at") or ref_raw
    ref_iso = normalize_iso(ref_raw, "refunded_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    ref_ms = iso_epoch_ms(ref_iso, "refunded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    period = period_from_iso(ref_iso)

    order_id = order["order_id"]
    ccy = order["settlement_currency"]
    decimals = int(order["currency_decimals"])
    ord_decimals = get_currency_decimals(conn, order["order_currency"])
    zero = quantize_amount(Decimal("0"), decimals)

    fx_in = payload.get("fx_rate")
    fx = parse_pos_decimal(fx_in, "fx_rate") if fx_in is not None else Decimal(order["fx_rate_used"])

    # 读取该订单历史已生效退款以实施累计轧差法
    prev_rows = conn.execute(
        "SELECT * FROM order_refunds WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()

    prev_total_cust_settle = sum((Decimal(r["total_refund_settle"]) for r in prev_rows), Decimal("0"))
    initial_cust_paid_settle = Decimal(order["customer_paid_settle"])

    if reason == "GOODWILL":
        tot_raw = payload.get("total_refund_to_customer")
        if tot_raw is None:
            tot_raw = payload.get("refund_items_amount") or "0"
        tot_ord = parse_pos_decimal(tot_raw, "total_refund_to_customer")
        tot_settle = quantize_amount(tot_ord * fx, decimals)
        if prev_total_cust_settle + tot_settle > initial_cust_paid_settle:
            raise ApiError(409, "OVER_REFUND", "累计退款金额超过顾客实付总额")

        m_delta = a_delta = r_delta = t_delta = zero
        p_delta = -tot_settle
        c_delta = -tot_settle
        tax_bd_delta: dict[str, str] = {}
        line_ref_map: dict[str, str] = {}
        deliv_ref_settle = zero
        new_ref_comm_base = Decimal(order.get("refunded_comm_base_settle") or "0")
        new_ref_p_comm = Decimal(order.get("refunded_p_comm_settle") or "0")
        new_ref_a_comm = Decimal(order.get("refunded_a_comm_settle") or "0")
    else:
        non_goodwill_rows = [r for r in prev_rows if r["reason"] != "GOODWILL"]
        prev_deliv_ref = sum((Decimal(r["refund_delivery_settle"]) for r in non_goodwill_rows), Decimal("0"))
        prev_line_refs: dict[str, Decimal] = {}
        prev_cat_tax_rev: dict[str, Decimal] = {}
        prev_p_item_rev = Decimal("0")
        prev_a_item_rev = Decimal("0")
        prev_p_deliv_rev = Decimal("0")
        prev_rider_rev = Decimal("0")

        for r in non_goodwill_rows:
            lmap = json.loads(r["line_refunds_settle_json"] or "{}")
            for lid, val in lmap.items():
                prev_line_refs[lid] = prev_line_refs.get(lid, Decimal("0")) + Decimal(str(val))
            tmap = json.loads(r["tax_breakdown_delta_json"] or "{}")
            for cat, val in tmap.items():
                # tax_breakdown_delta_json 存负数冲减额，取反得累计已冲税额
                prev_cat_tax_rev[cat] = prev_cat_tax_rev.get(cat, Decimal("0")) - Decimal(str(val))
            smap = json.loads(r["splits_delta_json"] or "{}")
            prev_p_item_rev += Decimal(str(smap.get("p_item_rev", "0")))
            prev_a_item_rev += Decimal(str(smap.get("a_item_rev", "0")))
            prev_p_deliv_rev += Decimal(str(smap.get("p_deliv_rev", "0")))
            prev_rider_rev += Decimal(str(smap.get("rider_rev", "0")))

        snap_lines: list[dict[str, Any]] = snapshot["lines"]
        tax_mode = snapshot["tax_mode"]
        cust_deliv_max = Decimal(str(snapshot["cust_deliv"]))
        init_rider_net = Decimal(str(snapshot["initial_rider_net"]))
        init_p_comm = Decimal(str(snapshot["initial_p_comm"]))
        init_a_comm = Decimal(str(snapshot["initial_a_comm"]))
        p_disc_tot = Decimal(str(snapshot["p_disc"]))
        a_disc_tot = Decimal(str(snapshot["a_disc"]))
        init_comm_base_tot = Decimal(str(snapshot["comm_base"]))

        deliv_in = payload.get("refund_delivery_amount")
        deliv_ref_settle = (
            quantize_amount(parse_non_neg_decimal(deliv_in, "refund_delivery_amount") * fx, decimals)
            if deliv_in is not None
            else zero
        )
        if prev_deliv_ref + deliv_ref_settle > cust_deliv_max:
            raise ApiError(409, "OVER_REFUND_DELIVERY", "累计退还配送费超过顾客实付配送费")

        line_by_id = {str(ln["line_id"]): ln for ln in snap_lines}
        line_Order = [str(ln["line_id"]) for ln in snap_lines]
        rem_by_id = {
            lid: Decimal(str(line_by_id[lid]["cust_refundable_base"])) - prev_line_refs.get(lid, Decimal("0"))
            for lid in line_Order
        }
        total_rem_base = sum(rem_by_id.values(), Decimal("0"))

        line_refunds_in = payload.get("line_refunds")
        cur_line_refs: dict[str, Decimal] = {lid: zero for lid in line_Order}

        if isinstance(line_refunds_in, list) and len(line_refunds_in) > 0:
            for item in line_refunds_in:
                lid = str(item.get("line_id") or "").strip()
                if lid not in line_by_id:
                    raise ApiError(400, "UNKNOWN_LINE_ID", f"退款商品行不存在: {lid}")
                amt_s = quantize_amount(
                    parse_non_neg_decimal(item.get("refund_amount"), f"line_refunds[{lid}]") * fx,
                    decimals,
                )
                cur_line_refs[lid] = cur_line_refs[lid] + amt_s
            for lid, amt_s in cur_line_refs.items():
                if amt_s > rem_by_id[lid]:
                    raise ApiError(409, "OVER_REFUND_LINE", f"商品行 {lid} 累计退额超出可退上限")
        else:
            items_amt_in = payload.get("refund_items_amount")
            tot_cust_in = payload.get("total_refund_to_customer")
            if items_amt_in is not None:
                target_items_base = quantize_amount(
                    parse_non_neg_decimal(items_amt_in, "refund_items_amount") * fx, decimals
                )
            elif tot_cust_in is not None:
                tot_s = quantize_amount(
                    parse_non_neg_decimal(tot_cust_in, "total_refund_to_customer") * fx, decimals
                )
                if tax_mode == "INCLUSIVE":
                    target_items_base = tot_s - deliv_ref_settle
                else:
                    tax_in_raw = payload.get("refund_tax_amount")
                    if tax_in_raw is not None:
                        t_s = quantize_amount(parse_non_neg_decimal(tax_in_raw, "refund_tax_amount") * fx, decimals)
                        target_items_base = tot_s - deliv_ref_settle - t_s
                    else:
                        # EXCLUSIVE 未传 refund_items_amount 时，按剩余含税总额比例反推商品净基数
                        rem_gross_all = total_rem_base + sum(
                            (
                                Decimal(str(ln["tax"]))
                                - quantize_amount(
                                    Decimal(str(ln["tax"]))
                                    * (
                                        prev_line_refs.get(str(ln["line_id"]), Decimal("0"))
                                        / Decimal(str(ln["cust_refundable_base"]))
                                        if Decimal(str(ln["cust_refundable_base"])) > Decimal("0")
                                        else Decimal("0")
                                    ),
                                    decimals,
                                )
                                for ln in snap_lines
                            ),
                            Decimal("0"),
                        )
                        gross_items_part = tot_s - deliv_ref_settle
                        if gross_items_part >= rem_gross_all and rem_gross_all > Decimal("0"):
                            target_items_base = total_rem_base
                        elif rem_gross_all > Decimal("0"):
                            target_items_base = quantize_amount(
                                total_rem_base * gross_items_part / rem_gross_all, decimals
                            )
                        else:
                            target_items_base = zero
            else:
                target_items_base = zero

            if target_items_base < Decimal("0") or target_items_base > total_rem_base:
                raise ApiError(409, "OVER_REFUND_ITEMS", "退还商品金额超过剩余可退上限")

            weights = [rem_by_id[lid] for lid in line_Order]
            alloc_l = allocate_proportional(target_items_base, weights, decimals)
            for idx, lid in enumerate(line_Order):
                cur_line_refs[lid] = alloc_l[idx]

        # 计算更新后的累计各行退额及累计目标税额、累计目标抽成基数
        cum_line_refs = {lid: prev_line_refs.get(lid, Decimal("0")) + cur_line_refs[lid] for lid in line_Order}
        target_cat_tax_rev: dict[str, Decimal] = {}
        cum_comm_base_rev = Decimal("0")

        for lid in line_Order:
            ln = line_by_id[lid]
            base_max = Decimal(str(ln["cust_refundable_base"]))
            init_ltax = Decimal(str(ln["tax"]))
            init_lcb = Decimal(str(ln["comm_base"]))
            cat = ln["category"]
            if base_max > Decimal("0"):
                cum_l = cum_line_refs[lid]
                if cum_l == base_max:
                    lt_rev = init_ltax
                    lcb_rev = init_lcb
                else:
                    lt_rev = quantize_amount(init_ltax * cum_l / base_max, decimals)
                    lcb_rev = quantize_amount(init_lcb * cum_l / base_max, decimals)
            else:
                lt_rev = zero
                lcb_rev = zero
            target_cat_tax_rev[cat] = target_cat_tax_rev.get(cat, Decimal("0")) + lt_rev
            cum_comm_base_rev += lcb_rev

        explicit_tax_raw = payload.get("refund_tax_amount")
        tax_bd_delta_dec: dict[str, Decimal] = {}
        if explicit_tax_raw is not None:
            exp_tax_rev = quantize_amount(parse_non_neg_decimal(explicit_tax_raw, "refund_tax_amount") * fx, decimals)
            raw_cat_deltas = [
                max(Decimal("0"), target_cat_tax_rev.get(cat, Decimal("0")) - prev_cat_tax_rev.get(cat, Decimal("0")))
                for cat in target_cat_tax_rev
            ]
            cats_list = list(target_cat_tax_rev.keys())
            alloc_cat = allocate_proportional(exp_tax_rev, raw_cat_deltas or [Decimal("1")], decimals)
            for i, cat in enumerate(cats_list):
                tax_bd_delta_dec[cat] = -alloc_cat[i]
            t_delta = -exp_tax_rev
        else:
            for cat, tgt_v in target_cat_tax_rev.items():
                d_rev = tgt_v - prev_cat_tax_rev.get(cat, Decimal("0"))
                tax_bd_delta_dec[cat] = -d_rev
            t_delta = sum(tax_bd_delta_dec.values(), Decimal("0"))

        # 计算本次退还给顾客的总现金
        items_ref_sum = sum(cur_line_refs.values(), Decimal("0"))
        tot_cust_in = payload.get("total_refund_to_customer")
        if tot_cust_in is not None:
            tot_ord = parse_non_neg_decimal(tot_cust_in, "total_refund_to_customer")
            tot_settle = quantize_amount(tot_ord * fx, decimals)
        else:
            if tax_mode == "INCLUSIVE":
                tot_settle = items_ref_sum + deliv_ref_settle
            else:
                tot_settle = items_ref_sum + (-t_delta) + deliv_ref_settle
            tot_ord = quantize_amount(tot_settle / fx, ord_decimals)

        if tot_settle <= Decimal("0"):
            raise ApiError(400, "ZERO_REFUND", "退款总金额必须大于 0")
        if prev_total_cust_settle + tot_settle > initial_cust_paid_settle:
            raise ApiError(409, "OVER_REFUND", "累计退款总额超过顾客实付金额")

        # 累计抽成回冲比例 F_comm（100% 退完时精确为 1）
        all_items_100 = all(cum_line_refs[lid] == Decimal(str(line_by_id[lid]["cust_refundable_base"])) for lid in line_Order)
        if all_items_100:
            tgt_p_item_rev = init_p_comm - p_disc_tot
            tgt_a_item_rev = init_a_comm - a_disc_tot
            new_ref_p_comm = init_p_comm
            new_ref_a_comm = init_a_comm
            new_ref_comm_base = init_comm_base_tot
        elif init_comm_base_tot > Decimal("0"):
            tgt_p_item_rev = quantize_amount((init_p_comm - p_disc_tot) * cum_comm_base_rev / init_comm_base_tot, decimals)
            tgt_a_item_rev = quantize_amount((init_a_comm - a_disc_tot) * cum_comm_base_rev / init_comm_base_tot, decimals)
            new_ref_p_comm = quantize_amount(init_p_comm * cum_comm_base_rev / init_comm_base_tot, decimals)
            new_ref_a_comm = quantize_amount(init_a_comm * cum_comm_base_rev / init_comm_base_tot, decimals)
            new_ref_comm_base = cum_comm_base_rev
        else:
            tgt_p_item_rev = tgt_a_item_rev = new_ref_p_comm = new_ref_a_comm = new_ref_comm_base = zero

        cur_p_item_rev = tgt_p_item_rev - prev_p_item_rev
        cur_a_item_rev = tgt_a_item_rev - prev_a_item_rev

        cum_deliv_ref = prev_deliv_ref + deliv_ref_settle
        if reason == "ORDER_ABORTED":
            if cust_deliv_max > Decimal("0"):
                if cum_deliv_ref == cust_deliv_max:
                    tgt_rider_rev = init_rider_net
                    tgt_p_deliv_rev = cust_deliv_max - init_rider_net
                else:
                    tgt_rider_rev = quantize_amount(init_rider_net * cum_deliv_ref / cust_deliv_max, decimals)
                    tgt_p_deliv_rev = quantize_amount((cust_deliv_max - init_rider_net) * cum_deliv_ref / cust_deliv_max, decimals)
            else:
                # 免运费订单中止退单：按商品累计退还比例同步扣回骑手与运费补贴
                if all_items_100:
                    tgt_rider_rev = init_rider_net
                    tgt_p_deliv_rev = -init_rider_net
                elif init_comm_base_tot > Decimal("0"):
                    tgt_rider_rev = quantize_amount(init_rider_net * cum_comm_base_rev / init_comm_base_tot, decimals)
                    tgt_p_deliv_rev = -tgt_rider_rev
                else:
                    tgt_rider_rev = tgt_p_deliv_rev = zero
            cur_rider_rev = tgt_rider_rev - prev_rider_rev
            cur_p_deliv_rev = tgt_p_deliv_rev - prev_p_deliv_rev
        else:
            # 商家责任售后：骑手配送收入一分不扣，退还顾客运费全部由商家承担
            cur_rider_rev = zero
            cur_p_deliv_rev = zero

        c_delta = -tot_settle
        p_delta = -(cur_p_item_rev + cur_p_deliv_rev)
        a_delta = -cur_a_item_rev
        r_delta = -cur_rider_rev
        m_delta = c_delta - p_delta - a_delta - r_delta - t_delta

        tax_bd_delta = {k: fmt_amount(v, decimals) for k, v in tax_bd_delta_dec.items() if v != Decimal("0")}
        line_ref_map = {lid: fmt_amount(v, decimals) for lid, v in cur_line_refs.items() if v != Decimal("0")}

    # 写入资金池与全科目总账（按过户模式 CLEAN_CUTOFF vs ASSUME_LIABILITIES 路由责任主体）
    merch_id, agent_id = resolve_order_liability_owner(conn, order, at_ms=ref_ms)
    holder_merch_id = order.get("escrow_holder_merchant_id") or order["merchant_id_occ"]
    holder_agent_id = order["agent_id_occ"]
    rider_id = order["rider_id"]
    funds_stage = order["funds_stage"]

    if merch_id == holder_merch_id:
        new_esc_m = apply_order_followup_delta_to_pools(
            conn,
            entity_id=merch_id,
            currency=ccy,
            delta=m_delta,
            funds_stage=funds_stage,
            current_escrow=Decimal(order["escrow_merchant"]),
            occurred_at=ref_iso,
            recorded_at=rec_iso,
            reason=f"REFUND_{reason}",
            ref_id=refund_id,
        )
    else:
        new_esc_m = Decimal(order["escrow_merchant"])
        if m_delta != Decimal("0"):
            apply_settled_delta(
                conn,
                entity_id=merch_id,
                currency=ccy,
                delta=m_delta,
                occurred_at=ref_iso,
                recorded_at=rec_iso,
                reason=f"REFUND_{reason}",
                ref_id=refund_id,
            )

    if agent_id == holder_agent_id:
        new_esc_a = apply_order_followup_delta_to_pools(
            conn,
            entity_id=agent_id,
            currency=ccy,
            delta=a_delta,
            funds_stage=funds_stage,
            current_escrow=Decimal(order["escrow_agent"]),
            occurred_at=ref_iso,
            recorded_at=rec_iso,
            reason=f"REFUND_{reason}",
            ref_id=refund_id,
        )
    else:
        new_esc_a = Decimal(order["escrow_agent"])
        if a_delta != Decimal("0") and agent_id:
            apply_settled_delta(
                conn,
                entity_id=agent_id,
                currency=ccy,
                delta=a_delta,
                occurred_at=ref_iso,
                recorded_at=rec_iso,
                reason=f"REFUND_{reason}",
                ref_id=refund_id,
            )

    new_esc_r = apply_order_followup_delta_to_pools(
        conn,
        entity_id=rider_id,
        currency=ccy,
        delta=r_delta,
        funds_stage=funds_stage,
        current_escrow=Decimal(order["escrow_rider"]),
        occurred_at=ref_iso,
        recorded_at=rec_iso,
        reason=f"REFUND_{reason}",
        ref_id=refund_id,
    )
    if p_delta != Decimal("0"):
        apply_settled_delta(
            conn,
            entity_id="PLATFORM",
            currency=ccy,
            delta=p_delta,
            occurred_at=ref_iso,
            recorded_at=rec_iso,
            reason=f"REFUND_{reason}",
            ref_id=refund_id,
        )

    le_out = append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        country=order["country"],
        store_id=order["store_id"],
        merchant_id=merch_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=t_delta,
        customer_cash_delta=c_delta,
        occurred_at=ref_raw if isinstance(ref_raw, str) else ref_iso,
        recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
        explanation=f"Order refund {refund_id} ({reason})",
        ref_id=event_id,
    )
    eff_period = le_out["period"]

    cur_splits = json.loads(order["net_splits_json"] or "{}")
    updated_splits = {
        "customer_paid": fmt_amount(Decimal(cur_splits.get("customer_paid", "0")) + c_delta, decimals),
        "merchant_net": fmt_amount(Decimal(cur_splits.get("merchant_net", "0")) + m_delta, decimals),
        "platform_net": fmt_amount(Decimal(cur_splits.get("platform_net", "0")) + p_delta, decimals),
        "agent_net": fmt_amount(Decimal(cur_splits.get("agent_net", "0")) + a_delta, decimals),
        "rider_net": fmt_amount(Decimal(cur_splits.get("rider_net", "0")) + r_delta, decimals),
        "tax_amount": fmt_amount(Decimal(cur_splits.get("tax_amount", "0")) + t_delta, decimals),
    }

    splits_meta = (
        {}
        if reason == "GOODWILL"
        else {
            "p_item_rev": str(cur_p_item_rev),
            "a_item_rev": str(cur_a_item_rev),
            "p_deliv_rev": str(cur_p_deliv_rev),
            "rider_rev": str(cur_rider_rev),
        }
    )

    conn.execute(
        """
        INSERT INTO order_refunds (
            refund_id, event_id, order_id, reason, period, merchant_id,
            currency, currency_decimals, total_refund_order_ccy, total_refund_settle,
            refund_delivery_settle, line_refunds_settle_json, tax_breakdown_delta_json,
            splits_delta_json, refunded_at, refunded_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            eff_period,
            merch_id,
            ccy,
            decimals,
            fmt_amount(tot_ord, ord_decimals),
            str(tot_settle),
            str(deliv_ref_settle),
            json.dumps(line_ref_map, ensure_ascii=False),
            json.dumps(tax_bd_delta, ensure_ascii=False),
            json.dumps(splits_meta, ensure_ascii=False),
            ref_raw if isinstance(ref_raw, str) else ref_iso,
            ref_ms,
            rec_iso,
            rec_ms,
        ),
    )

    conn.execute(
        """
        UPDATE orders
        SET net_splits_json = ?,
            escrow_merchant = ?,
            escrow_agent = ?,
            escrow_rider = ?,
            refunded_comm_base_settle = ?,
            refunded_p_comm_settle = ?,
            refunded_a_comm_settle = ?
        WHERE order_id = ?
        """,
        (
            json.dumps(updated_splits, ensure_ascii=False),
            str(new_esc_m),
            str(new_esc_a),
            str(new_esc_r),
            str(new_ref_comm_base),
            str(new_ref_p_comm),
            str(new_ref_a_comm),
            order_id,
        ),
    )

    return {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }


def list_refunds_api(
    conn: sqlite3.Connection,
    order_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    orow = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if orow is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
    if as_of_ms is not None and int(orow["create_recorded_ms"]) > as_of_ms:
        raise ApiError(404, "ORDER_NOT_FOUND_AS_OF", f"在 as_of={as_of_raw} 时刻订单尚未创建")

    assert_order_access(
        conn,
        actor_id=actor_id,
        store_id=orow["store_id"],
        merchant_id_occ=orow["merchant_id_occ"],
        agent_id_occ=orow["agent_id_occ"],
        as_of_ms=as_of_ms,
    )

    decimals = int(orow["currency_decimals"])
    if as_of_ms is None:
        rows = conn.execute(
            "SELECT * FROM order_refunds WHERE order_id = ? ORDER BY seq ASC",
            (order_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM order_refunds WHERE order_id = ? AND recorded_ms <= ? ORDER BY seq ASC",
            (order_id, as_of_ms),
        ).fetchall()

    tot = Decimal("0")
    out_list: list[dict[str, Any]] = []
    for r in rows:
        amt = Decimal(r["total_refund_settle"])
        tot += amt
        out_list.append(
            {
                "refund_id": r["refund_id"],
                "reason": r["reason"],
                "total_refund_to_customer": fmt_amount(amt, decimals),
                "status": "APPLIED",
                "refunded_at": r["refunded_at"],
            }
        )

    return {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(out_list),
        "refunded_total": fmt_amount(tot, decimals),
        "refunds": out_list,
    }
