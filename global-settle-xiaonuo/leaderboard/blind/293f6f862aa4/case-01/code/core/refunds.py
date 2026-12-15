# -*- coding: utf-8 -*-
"""售后多次部分/全额退款（零尾差累计余额目标轧差法）、乱序退款暂存汇合与骑手异常补贴调整引擎。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.accounts import (
    apply_settled_credit_repaying_debt,
    apply_settled_deduction_with_debt,
    record_pool_deltas,
)
from core.contracts_brackets import extract_r1_compatible_order_commissions
from core.fx_transfer import resolve_post_event_liability_owners
from core.org_rider import can_actor_view_org, get_hq_id, resolve_org_snapshot, resolve_store_lineage
from core.periods import log_ooo_arrival, mark_ooo_resolved, resolve_posting_period
from core.rules import find_active_rule, get_currency_decimals
from core.utils import (
    BizError,
    allocate_proportional,
    fmt_money,
    max_iso,
    parse_iso_ts,
    quantize_money,
    to_dec,
    ts_to_period,
)
from db import TrackedConnection

VALID_REFUND_REASONS = {
    "ORDER_ABORTED",
    "FOOD_QUALITY",
    "MISSING_ITEM",
    "MERCHANT_DELAY",
    "GOODWILL",
}


def apply_entity_order_delta(
    conn: TrackedConnection,
    *,
    order_row: Any,
    pending_map: dict[str, Decimal],
    entity_id: str,
    currency: str,
    decimals: int,
    delta: Decimal,
    ref_type: str,
    ref_id: str,
    recorded_at: str,
    recorded_at_ts: int,
) -> None:
    """按订单当前资金所处阶段（PENDING vs RELEASED）冲抵或入账实体资金池，超扣差额自动计入 debt_balance。"""
    q_delta = quantize_money(delta, decimals)
    if q_delta == Decimal("0") or not entity_id:
        return

    is_pending_stage = str(order_row["funds_stage"]) == "PENDING"

    if q_delta > Decimal("0"):
        if is_pending_stage:
            record_pool_deltas(
                conn,
                entity_id=entity_id,
                currency=currency,
                decimals=decimals,
                ref_type=ref_type,
                ref_id=ref_id,
                recorded_at=recorded_at,
                recorded_at_ts=recorded_at_ts,
                d_pending=q_delta,
            )
            pending_map[entity_id] = quantize_money(pending_map.get(entity_id, Decimal("0")) + q_delta, decimals)
        else:
            apply_settled_credit_repaying_debt(
                conn,
                entity_id=entity_id,
                currency=currency,
                decimals=decimals,
                credit_amount=q_delta,
                ref_type=ref_type,
                ref_id=ref_id,
                recorded_at=recorded_at,
                recorded_at_ts=recorded_at_ts,
                from_pending=False,
            )
        return

    # q_delta < 0：冲减回扣
    abs_amt = abs(q_delta)
    if is_pending_stage:
        cur_ord_pending = pending_map.get(entity_id, Decimal("0"))
        from_pending = min(abs_amt, cur_ord_pending)
        if from_pending > Decimal("0"):
            record_pool_deltas(
                conn,
                entity_id=entity_id,
                currency=currency,
                decimals=decimals,
                ref_type=ref_type,
                ref_id=ref_id,
                recorded_at=recorded_at,
                recorded_at_ts=recorded_at_ts,
                d_pending=-from_pending,
            )
            new_p = quantize_money(cur_ord_pending - from_pending, decimals)
            if new_p > Decimal("0"):
                pending_map[entity_id] = new_p
            else:
                pending_map.pop(entity_id, None)
        leftover = quantize_money(abs_amt - from_pending, decimals)
        if leftover > Decimal("0"):
            apply_settled_deduction_with_debt(
                conn,
                entity_id=entity_id,
                currency=currency,
                decimals=decimals,
                deduction_abs=leftover,
                ref_type=ref_type,
                ref_id=ref_id,
                recorded_at=recorded_at,
                recorded_at_ts=recorded_at_ts,
            )
    else:
        apply_settled_deduction_with_debt(
            conn,
            entity_id=entity_id,
            currency=currency,
            decimals=decimals,
            deduction_abs=abs_amt,
            ref_type=ref_type,
            ref_id=ref_id,
            recorded_at=recorded_at,
            recorded_at_ts=recorded_at_ts,
        )


def _ensure_baseline_and_progress(
    conn: TrackedConnection,
    order_row: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """无损读取或为第 1 轮已落盘老订单在线重建完单初始基线与累计退款进度。"""
    decimals = int(order_row["currency_decimals"])
    init_raw = order_row["initial_settlement_json"] or "{}"
    prog_raw = order_row["refund_progress_json"] or "{}"

    if init_raw != "{}":
        baseline = json.loads(init_raw)
    else:
        # 针对第 1 轮快照期间已落盘老单的无损基线重建
        oid = str(order_row["order_id"])
        fx = Decimal(order_row["fx_rate_used"] or "1")
        rule_row = conn.execute(
            "SELECT * FROM settlement_rules WHERE rule_id = ?",
            (order_row["rule_id_used"],),
        ).fetchone()
        rule_tax_mode = str(rule_row["tax_mode"]) if rule_row else "INCLUSIVE"
        default_rate = Decimal(rule_row["default_tax_rate"]) if rule_row else Decimal("0")
        cat_rates = json.loads(rule_row["category_tax_rates_json"] or "{}") if rule_row else {}

        line_rows = conn.execute(
            "SELECT line_id, category, unit_price, qty FROM order_lines WHERE order_id = ? ORDER BY line_idx ASC",
            (oid,),
        ).fetchall()
        splits = json.loads(order_row["net_splits_json"] or "{}")
        dp = json.loads(order_row["delivery_pricing_json"] or "{}")
        cust_deliv_ccy = quantize_money(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx, decimals)
        comm_base, plat_comm, agent_comm = extract_r1_compatible_order_commissions(order_row)

        lines_meta: list[dict[str, Any]] = []
        for lr in line_rows:
            lid = str(lr["line_id"])
            cat = str(lr["category"]).upper()
            rate = Decimal(str(cat_rates.get(cat, default_rate)))
            amt_ccy = quantize_money(Decimal(lr["unit_price"]) * Decimal(int(lr["qty"])) * fx, decimals)
            if rule_tax_mode == "INCLUSIVE":
                t_i = quantize_money(Decimal("0"), decimals) if rate == Decimal("0") else quantize_money(amt_ccy - amt_ccy / (Decimal("1") + rate), decimals)
                ex_i = quantize_money(amt_ccy - t_i, decimals)
                cust_incl_i = amt_ccy
            else:
                ex_i = amt_ccy
                t_i = quantize_money(ex_i * rate, decimals)
                cust_incl_i = quantize_money(ex_i + t_i, decimals)
            lines_meta.append({
                "line_id": lid,
                "category": cat,
                "cust_incl_tax_ccy": fmt_money(cust_incl_i, decimals),
                "cust_ex_tax_ccy": fmt_money(ex_i, decimals),
                "comm_base_ccy": fmt_money(ex_i, decimals),
                "tax_ccy": fmt_money(t_i, decimals),
            })

        baseline = {
            "tax_mode": rule_tax_mode,
            "lines": lines_meta,
            "cust_delivery_ccy": fmt_money(cust_deliv_ccy, decimals),
            "rider_net_ccy": splits["rider_net"],
            "platform_comm_ccy": fmt_money(plat_comm, decimals),
            "agent_comm_ccy": fmt_money(agent_comm, decimals),
            "platform_subsidy_ccy": fmt_money(Decimal("0"), decimals),
            "agent_subsidy_ccy": fmt_money(Decimal("0"), decimals),
            "customer_paid_ccy": splits["customer_paid"],
        }

    if prog_raw != "{}":
        progress = json.loads(prog_raw)
    else:
        progress = {
            "cum_total_cust_refunded_ccy": fmt_money(Decimal("0"), decimals),
            "cum_goodwill_ccy": fmt_money(Decimal("0"), decimals),
            "cum_deliv_refunded_ccy": fmt_money(Decimal("0"), decimals),
            "line_cust_incl_refunded": {ln["line_id"]: fmt_money(Decimal("0"), decimals) for ln in baseline["lines"]},
            "line_cust_ex_refunded": {ln["line_id"]: fmt_money(Decimal("0"), decimals) for ln in baseline["lines"]},
            "cur_tax_by_line": {ln["line_id"]: ln["tax_ccy"] for ln in baseline["lines"]},
            "cur_plat_comm": baseline["platform_comm_ccy"],
            "cur_agent_comm": baseline["agent_comm_ccy"],
            "cur_plat_sub": baseline["platform_subsidy_ccy"],
            "cur_agent_sub": baseline["agent_subsidy_ccy"],
            "cur_rider_base_net": baseline["rider_net_ccy"],
        }
    return baseline, progress


def refund_order(
    conn: TrackedConnection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    refunded_at = str(payload.get("refunded_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or refunded_at).strip()

    if not event_id or not refund_id or not order_id or not refunded_at:
        raise BizError(400, "INVALID_REFUND", "缺少必填退款字段")
    if reason not in VALID_REFUND_REASONS:
        raise BizError(400, "INVALID_REFUND_REASON", f"非法退款原因: {reason}")

    to_dec(payload.get("total_refund_to_customer"), "total_refund_to_customer", allow_neg=False, allow_zero=False)
    if payload.get("refund_delivery_amount") is not None:
        to_dec(payload.get("refund_delivery_amount"), "refund_delivery_amount", allow_neg=False, allow_zero=True)
    if payload.get("refund_items_amount") is not None:
        to_dec(payload.get("refund_items_amount"), "refund_items_amount", allow_neg=False, allow_zero=True)
    if payload.get("refund_tax_amount") is not None:
        to_dec(payload.get("refund_tax_amount"), "refund_tax_amount", allow_neg=False, allow_zero=True)

    parse_iso_ts(refunded_at, "refunded_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    # 幂等去重：检查已执行退款或暂存退款
    applied = conn.execute(
        "SELECT refund_id, order_id FROM order_refunds WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if applied is not None:
        if applied["order_id"] != order_id or applied["refund_id"] != refund_id:
            raise BizError(409, "REFUND_ID_CONFLICT", "refund_id 或 event_id 与既有记录冲突")
        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": True,
            "status": "APPLIED",
        }

    staged = conn.execute(
        "SELECT refund_id, order_id FROM pending_refund_events WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if staged is not None:
        if staged["order_id"] != order_id or staged["refund_id"] != refund_id:
            raise BizError(409, "REFUND_ID_CONFLICT", "refund_id 或 event_id 与暂存记录冲突")
        return 202, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": True,
            "status": "PENDING_ORDER",
        }

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None or order_row["status"] == "CREATED":
        # 原单尚未到达或尚未完单，先暂存并在完单落账后自动依序回冲
        can_staged = conn.execute(
            "SELECT event_type FROM pending_order_events WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if can_staged is not None and can_staged["event_type"] == "CANCEL":
            raise BizError(409, "ORDER_CANCELLED", "已暂存取消的订单不可发起售后退款")

        resp = {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }
        conn.execute(
            """
            INSERT INTO pending_refund_events (refund_id, event_id, order_id, payload_json, recorded_at, recorded_at_ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (refund_id, event_id, order_id, json.dumps(payload, ensure_ascii=False), recorded_at, rec_ts),
        )
        log_ooo_arrival(
            conn,
            ooo_key=f"REF:{refund_id}",
            event_type="ORDER_REFUND_PENDING",
            target_id=order_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
            VALUES ('ORDER_REFUND_PENDING', ?, ?, ?, ?)
            """,
            (event_id, order_id, json.dumps(resp, ensure_ascii=False), rec_ts),
        )
        return 202, resp

    if order_row["status"] != "COMPLETED":
        raise BizError(409, "ORDER_NOT_COMPLETED", f"订单状态为 {order_row['status']}，不可发起售后退款")

    _execute_single_refund(conn, order_id, payload, from_pending_merge=False)
    return 200, {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }


def drain_pending_refunds_for_order(conn: TrackedConnection, order_id: str) -> None:
    """当订单完单结算后，自动按接收顺序回冲所有先到的暂存退款事件。"""
    rows = conn.execute(
        "SELECT seq, payload_json FROM pending_refund_events WHERE order_id = ? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    if not rows:
        return
    for r in rows:
        conn.execute("DELETE FROM pending_refund_events WHERE seq = ?", (r["seq"],))
        p_obj = json.loads(r["payload_json"])
        _execute_single_refund(conn, order_id, p_obj, from_pending_merge=True)
        ord_after = conn.execute("SELECT settled_recorded_at_ts FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        res_ts = max(int(ord_after["settled_recorded_at_ts"] or 0), parse_iso_ts(p_obj.get("recorded_at") or p_obj["refunded_at"]))
        mark_ooo_resolved(conn, f"REF:{p_obj['refund_id']}", res_ts)


def _execute_single_refund(
    conn: TrackedConnection,
    order_id: str,
    payload: dict[str, Any],
    *,
    from_pending_merge: bool = False,
) -> None:
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    event_id = str(payload["event_id"]).strip()
    refund_id = str(payload["refund_id"]).strip()
    reason = str(payload["reason"]).strip().upper()
    refunded_at = str(payload["refunded_at"]).strip()
    raw_rec_at = str(payload.get("recorded_at") or refunded_at).strip()
    refunded_at_ts = parse_iso_ts(refunded_at, "refunded_at")

    if from_pending_merge and order_row["settled_recorded_at"]:
        eff_rec_at, eff_rec_ts = max_iso(str(order_row["settled_recorded_at"]), raw_rec_at)
    else:
        eff_rec_at, eff_rec_ts = raw_rec_at, parse_iso_ts(raw_rec_at, "recorded_at")

    decimals = int(order_row["currency_decimals"])
    ccy = str(order_row["settlement_currency"])
    ord_ccy = str(order_row["order_currency"])
    if payload.get("fx_rate") is not None:
        fx = to_dec(payload["fx_rate"], "fx_rate", allow_neg=False, allow_zero=False)
    elif ord_ccy == ccy:
        fx = Decimal(order_row["fx_rate_used"] or "1")
    else:
        fx = Decimal(order_row["fx_rate_used"] or "1")

    baseline, progress = _ensure_baseline_and_progress(conn, order_row)

    total_ref_raw = to_dec(payload["total_refund_to_customer"], "total_refund_to_customer", allow_neg=False, allow_zero=False)
    total_ref_ccy = quantize_money(total_ref_raw * fx, decimals)
    deliv_ref_raw = to_dec(payload.get("refund_delivery_amount") or "0", "refund_delivery_amount")
    deliv_ref_ccy = quantize_money(deliv_ref_raw * fx, decimals)

    init_cust_paid = Decimal(baseline["customer_paid_ccy"])
    cum_cust_ref = Decimal(progress["cum_total_cust_refunded_ccy"])
    if cum_cust_ref + total_ref_ccy > init_cust_paid:
        raise BizError(
            409,
            "OVER_REFUND",
            f"累计退款额 {cum_cust_ref + total_ref_ccy} 超过顾客原实付额 {init_cust_paid}",
        )

    zero_q = quantize_money(Decimal("0"), decimals)
    lines_meta: list[dict[str, Any]] = baseline["lines"]
    cat_tax_delta: dict[str, Decimal] = {}
    for lm in lines_meta:
        cat_tax_delta.setdefault(lm["category"], zero_q)

    if reason == "GOODWILL":
        # 平台关怀赔付：商家、代理、骑手与税均不变，全额由平台承担
        customer_cash_delta = -total_ref_ccy
        platform_delta = -total_ref_ccy
        merchant_delta = zero_q
        agent_delta = zero_q
        rider_delta = zero_q
        tax_delta = zero_q
        progress["cum_total_cust_refunded_ccy"] = fmt_money(cum_cust_ref + total_ref_ccy, decimals)
        progress["cum_goodwill_ccy"] = fmt_money(Decimal(progress["cum_goodwill_ccy"]) + total_ref_ccy, decimals)
        new_comm_base = Decimal(order_row["comm_base_net"])
        new_plat_comm = Decimal(progress["cur_plat_comm"])
        new_agent_comm = Decimal(progress["cur_agent_comm"])
    else:
        init_cust_deliv = Decimal(baseline["cust_delivery_ccy"])
        cum_deliv_ref = Decimal(progress["cum_deliv_refunded_ccy"])
        if cum_deliv_ref + deliv_ref_ccy > init_cust_deliv:
            raise BizError(409, "OVER_REFUND_DELIVERY", "退还运费超过顾客原实付配送费")

        item_and_tax_ref_ccy = quantize_money(total_ref_ccy - deliv_ref_ccy, decimals)
        if item_and_tax_ref_ccy < Decimal("0"):
            raise BizError(400, "INVALID_REFUND_SPLIT", "total_refund_to_customer 小于 refund_delivery_amount")

        tax_mode = baseline["tax_mode"]
        line_map = {lm["line_id"]: lm for lm in lines_meta}
        raw_line_refs = payload.get("line_refunds") or []
        if not isinstance(raw_line_refs, list):
            raise BizError(400, "INVALID_LINE_REFUNDS", "line_refunds 必须为数组")

        rem_ratios: dict[str, Decimal] = {}

        if tax_mode == "INCLUSIVE" or (
            payload.get("refund_tax_amount") is None
            and (
                not raw_line_refs
                or quantize_money(
                    sum((to_dec(x.get("refund_amount"), "refund_amount") * fx for x in raw_line_refs), Decimal("0")),
                    decimals,
                )
                == item_and_tax_ref_ccy
            )
        ):
            # 按含税实付口径切分到各商品行
            if raw_line_refs:
                req_by_lid: dict[str, Decimal] = {}
                for item in raw_line_refs:
                    lid = str(item.get("line_id") or "").strip()
                    if lid not in line_map:
                        raise BizError(400, "UNKNOWN_LINE_ID", f"未知商品行: {lid}")
                    amt_c = quantize_money(to_dec(item.get("refund_amount"), "refund_amount") * fx, decimals)
                    req_by_lid[lid] = quantize_money(req_by_lid.get(lid, Decimal("0")) + amt_c, decimals)
                sum_lines = sum(req_by_lid.values(), Decimal("0"))
                tol = (Decimal(10) ** (-decimals)) if decimals > 0 else Decimal("1")
                if abs(sum_lines - item_and_tax_ref_ccy) > tol:
                    raise BizError(400, "REFUND_LINE_SUM_MISMATCH", "明细行退款汇总与商品退款总额不一致")
                # 消除 1 ulp 汇兑尾差
                if sum_lines != item_and_tax_ref_ccy and req_by_lid:
                    first_k = next(iter(req_by_lid))
                    req_by_lid[first_k] = quantize_money(req_by_lid[first_k] + (item_and_tax_ref_ccy - sum_lines), decimals)
            else:
                rem_caps = [
                    max(
                        Decimal("0"),
                        Decimal(lm["cust_incl_tax_ccy"]) - Decimal(progress["line_cust_incl_refunded"][lm["line_id"]]),
                    )
                    for lm in lines_meta
                ]
                if item_and_tax_ref_ccy > sum(rem_caps, Decimal("0")):
                    raise BizError(409, "OVER_REFUND_ITEMS", "商品退款额超过剩余可退商品总额")
                shares = allocate_proportional(item_and_tax_ref_ccy, rem_caps, decimals)
                req_by_lid = {lines_meta[i]["line_id"]: shares[i] for i in range(len(lines_meta))}

            for lm in lines_meta:
                lid = lm["line_id"]
                max_c = Decimal(lm["cust_incl_tax_ccy"])
                old_c = Decimal(progress["line_cust_incl_refunded"][lid])
                add_c = req_by_lid.get(lid, Decimal("0"))
                new_c = quantize_money(old_c + add_c, decimals)
                if new_c > max_c:
                    raise BizError(409, "OVER_REFUND_LINE", f"商品行 {lid} 累计退款 {new_c} 超过可退上限 {max_c}")
                progress["line_cust_incl_refunded"][lid] = fmt_money(new_c, decimals)
                rem_ratios[lid] = (max_c - new_c) / max_c if max_c > Decimal("0") else Decimal("0")
        else:
            # EXCLUSIVE 模式下按不含税商品行退额切分
            if raw_line_refs:
                req_ex_by_lid: dict[str, Decimal] = {}
                for item in raw_line_refs:
                    lid = str(item.get("line_id") or "").strip()
                    if lid not in line_map:
                        raise BizError(400, "UNKNOWN_LINE_ID", f"未知商品行: {lid}")
                    amt_c = quantize_money(to_dec(item.get("refund_amount"), "refund_amount") * fx, decimals)
                    req_ex_by_lid[lid] = quantize_money(req_ex_by_lid.get(lid, Decimal("0")) + amt_c, decimals)
            else:
                items_ex_ref = quantize_money(to_dec(payload.get("refund_items_amount") or "0", "refund_items_amount") * fx, decimals)
                rem_ex_caps = [
                    max(
                        Decimal("0"),
                        Decimal(lm["cust_ex_tax_ccy"]) - Decimal(progress["line_cust_ex_refunded"][lm["line_id"]]),
                    )
                    for lm in lines_meta
                ]
                if items_ex_ref > sum(rem_ex_caps, Decimal("0")):
                    raise BizError(409, "OVER_REFUND_ITEMS", "不含税商品退额超过剩余可退额")
                shares = allocate_proportional(items_ex_ref, rem_ex_caps, decimals)
                req_ex_by_lid = {lines_meta[i]["line_id"]: shares[i] for i in range(len(lines_meta))}

            for lm in lines_meta:
                lid = lm["line_id"]
                max_ex = Decimal(lm["cust_ex_tax_ccy"])
                old_ex = Decimal(progress["line_cust_ex_refunded"][lid])
                add_ex = req_ex_by_lid.get(lid, Decimal("0"))
                new_ex = quantize_money(old_ex + add_ex, decimals)
                if new_ex > max_ex:
                    raise BizError(409, "OVER_REFUND_LINE", f"商品行 {lid} 累计不含税退款超过上限")
                progress["line_cust_ex_refunded"][lid] = fmt_money(new_ex, decimals)
                rem_ratios[lid] = (max_ex - new_ex) / max_ex if max_ex > Decimal("0") else Decimal("0")

        # 1) 税款累计目标轧差
        explicit_ref_tax = payload.get("refund_tax_amount")
        if explicit_ref_tax is not None:
            tax_ref_ccy = quantize_money(to_dec(explicit_ref_tax, "refund_tax_amount") * fx, decimals)
            tax_delta = -tax_ref_ccy
            cur_line_taxes = [Decimal(progress["cur_tax_by_line"][lm["line_id"]]) for lm in lines_meta]
            line_tax_cuts = allocate_proportional(tax_ref_ccy, cur_line_taxes, decimals)
            for idx, lm in enumerate(lines_meta):
                lid = lm["line_id"]
                cut = line_tax_cuts[idx]
                progress["cur_tax_by_line"][lid] = fmt_money(cur_line_taxes[idx] - cut, decimals)
                cat_tax_delta[lm["category"]] = quantize_money(cat_tax_delta[lm["category"]] - cut, decimals)
        else:
            tax_delta = Decimal("0")
            for lm in lines_meta:
                lid = lm["line_id"]
                init_t = Decimal(lm["tax_ccy"])
                cur_t = Decimal(progress["cur_tax_by_line"][lid])
                target_t = quantize_money(init_t * rem_ratios[lid], decimals)
                d_t = quantize_money(target_t - cur_t, decimals)
                progress["cur_tax_by_line"][lid] = fmt_money(target_t, decimals)
                cat_tax_delta[lm["category"]] = quantize_money(cat_tax_delta[lm["category"]] + d_t, decimals)
                tax_delta = quantize_money(tax_delta + d_t, decimals)

        # 2) 抽成基数、平台/代理佣金与联合补贴累计目标轧差
        init_total_comm_base = sum((Decimal(lm["comm_base_ccy"]) for lm in lines_meta), Decimal("0"))
        new_comm_base = sum(
            (quantize_money(Decimal(lm["comm_base_ccy"]) * rem_ratios[lm["line_id"]], decimals) for lm in lines_meta),
            Decimal("0"),
        )
        overall_rem_ratio = (
            new_comm_base / init_total_comm_base
            if init_total_comm_base > Decimal("0")
            else Decimal("0")
        )

        init_plat_comm = Decimal(baseline["platform_comm_ccy"])
        init_agent_comm = Decimal(baseline["agent_comm_ccy"])
        init_plat_sub = Decimal(baseline["platform_subsidy_ccy"])
        init_agent_sub = Decimal(baseline["agent_subsidy_ccy"])

        new_plat_comm = quantize_money(init_plat_comm * overall_rem_ratio, decimals)
        new_agent_comm = quantize_money(init_agent_comm * overall_rem_ratio, decimals)
        new_plat_sub = quantize_money(init_plat_sub * overall_rem_ratio, decimals)
        new_agent_sub = quantize_money(init_agent_sub * overall_rem_ratio, decimals)

        d_plat_comm = quantize_money(new_plat_comm - Decimal(progress["cur_plat_comm"]), decimals)
        d_agent_comm = quantize_money(new_agent_comm - Decimal(progress["cur_agent_comm"]), decimals)
        d_plat_sub = quantize_money(new_plat_sub - Decimal(progress["cur_plat_sub"]), decimals)
        d_agent_sub = quantize_money(new_agent_sub - Decimal(progress["cur_agent_sub"]), decimals)

        progress["cur_plat_comm"] = fmt_money(new_plat_comm, decimals)
        progress["cur_agent_comm"] = fmt_money(new_agent_comm, decimals)
        progress["cur_plat_sub"] = fmt_money(new_plat_sub, decimals)
        progress["cur_agent_sub"] = fmt_money(new_agent_sub, decimals)

        agent_delta = quantize_money(d_agent_comm - d_agent_sub, decimals)
        plat_item_delta = quantize_money(d_plat_comm - d_plat_sub, decimals)

        # 3) 配送费与骑手收入责任裁定
        new_cum_deliv_ref = quantize_money(cum_deliv_ref + deliv_ref_ccy, decimals)
        progress["cum_deliv_refunded_ccy"] = fmt_money(new_cum_deliv_ref, decimals)
        progress["cum_total_cust_refunded_ccy"] = fmt_money(cum_cust_ref + total_ref_ccy, decimals)

        if reason == "ORDER_ABORTED":
            if init_cust_deliv > Decimal("0"):
                rem_deliv_ratio = (init_cust_deliv - new_cum_deliv_ref) / init_cust_deliv
            else:
                rem_deliv_ratio = overall_rem_ratio
            init_rider = Decimal(baseline["rider_net_ccy"])
            target_rider = quantize_money(init_rider * rem_deliv_ratio, decimals)
            cur_rider = Decimal(progress["cur_rider_base_net"])
            rider_delta = quantize_money(target_rider - cur_rider, decimals)
            progress["cur_rider_base_net"] = fmt_money(target_rider, decimals)
            plat_deliv_delta = quantize_money(-deliv_ref_ccy - rider_delta, decimals)
            platform_delta = quantize_money(plat_item_delta + plat_deliv_delta, decimals)
        else:
            # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手一分不扣，退运费窟窿由商家承担
            rider_delta = zero_q
            platform_delta = plat_item_delta

        customer_cash_delta = -total_ref_ccy
        merchant_delta = quantize_money(
            customer_cash_delta - platform_delta - agent_delta - rider_delta - tax_delta,
            decimals,
        )

    # 确定入账归属主体（支持门店 ASSUME_LIABILITIES 过户后的承债归属切换）与跨关账期路由
    merch_id, agent_id = resolve_post_event_liability_owners(conn, order_row, refunded_at_ts, eff_rec_ts)
    hq_id = str(order_row["hq_id_occ"] or "HQ")
    rider_id = str(order_row["rider_id"] or "")
    country = str(order_row["country"])
    period = resolve_posting_period(conn, country, ts_to_period(refunded_at), eff_rec_at)

    cur = conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
        ) VALUES (NULL, ?, 'REFUND', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            country,
            period,
            ccy,
            decimals,
            order_row["store_id"],
            merch_id,
            agent_id,
            rider_id,
            fmt_money(merchant_delta, decimals),
            fmt_money(platform_delta, decimals),
            fmt_money(agent_delta, decimals),
            fmt_money(rider_delta, decimals),
            fmt_money(tax_delta, decimals),
            fmt_money(customer_cash_delta, decimals),
            json.dumps({k: fmt_money(v, decimals) for k, v in cat_tax_delta.items()}, ensure_ascii=False),
            refunded_at,
            refunded_at_ts,
            eff_rec_at,
            eff_rec_ts,
            f"Order refund {refund_id} ({reason})",
        ),
    )
    seq = int(cur.lastrowid)
    conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (f"LE_{seq:04d}", seq))

    pending_raw = json.loads(order_row["pending_entity_amounts_json"] or "{}")
    pending_map = {k: Decimal(v) for k, v in pending_raw.items()}

    for ent_id, d_val in (
        (merch_id, merchant_delta),
        (hq_id, platform_delta),
        (agent_id, agent_delta),
        (rider_id, rider_delta),
    ):
        apply_entity_order_delta(
            conn,
            order_row=order_row,
            pending_map=pending_map,
            entity_id=ent_id,
            currency=ccy,
            decimals=decimals,
            delta=d_val,
            ref_type="ORDER_REFUND",
            ref_id=refund_id,
            recorded_at=eff_rec_at,
            recorded_at_ts=eff_rec_ts,
        )

    # 更新订单净分账、分类税余额与退款记录
    old_splits = json.loads(order_row["net_splits_json"] or "{}")
    new_splits = {
        "customer_paid": fmt_money(Decimal(old_splits["customer_paid"]) + customer_cash_delta, decimals),
        "merchant_net": fmt_money(Decimal(old_splits["merchant_net"]) + merchant_delta, decimals),
        "platform_net": fmt_money(Decimal(old_splits["platform_net"]) + platform_delta, decimals),
        "agent_net": fmt_money(Decimal(old_splits["agent_net"]) + agent_delta, decimals),
        "rider_net": fmt_money(Decimal(old_splits["rider_net"]) + rider_delta, decimals),
        "tax_amount": fmt_money(Decimal(old_splits["tax_amount"]) + tax_delta, decimals),
    }

    old_tb = json.loads(order_row["tax_breakdown_json"] or "{}")
    new_tb = {
        cat: fmt_money(Decimal(old_tb.get(cat, "0")) + cat_tax_delta.get(cat, Decimal("0")), decimals)
        for cat in old_tb
    }

    conn.execute(
        """
        UPDATE orders SET
            initial_settlement_json = ?,
            refund_progress_json = ?,
            comm_base_net = ?,
            platform_comm_net = ?,
            agent_comm_net = ?,
            tax_breakdown_json = ?,
            net_splits_json = ?,
            pending_entity_amounts_json = ?
        WHERE order_id = ?
        """,
        (
            json.dumps(baseline, ensure_ascii=False),
            json.dumps(progress, ensure_ascii=False),
            fmt_money(new_comm_base, decimals),
            fmt_money(new_plat_comm, decimals),
            fmt_money(new_agent_comm, decimals),
            json.dumps(new_tb, ensure_ascii=False),
            json.dumps(new_splits, ensure_ascii=False),
            json.dumps({k: fmt_money(v, decimals) for k, v in pending_map.items()}, ensure_ascii=False),
            order_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO order_state_events (
            order_id, status, funds_stage, settlement_currency, currency_decimals,
            fx_rate_used, rule_id_used, merchant_id_occ, agent_id_occ,
            tax_breakdown_json, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            order_row["status"],
            order_row["funds_stage"],
            ccy,
            decimals,
            order_row["fx_rate_used"],
            order_row["rule_id_used"],
            merch_id,
            agent_id,
            json.dumps(new_tb, ensure_ascii=False),
            eff_rec_at,
            eff_rec_ts,
        ),
    )

    ord_dec = decimals if ord_ccy == ccy else get_currency_decimals(conn, ord_ccy)
    conn.execute(
        """
        INSERT INTO order_refunds (
            refund_id, event_id, order_id, reason,
            total_refund_to_customer, total_refund_ccy, status, payload_json,
            refunded_at, refunded_at_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            fmt_money(total_ref_raw, ord_dec),
            fmt_money(total_ref_ccy, decimals),
            json.dumps(payload, ensure_ascii=False),
            refunded_at,
            refunded_at_ts,
            eff_rec_at,
            eff_rec_ts,
        ),
    )


def list_order_refunds(
    conn: TrackedConnection,
    actor_id: str,
    order_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        raise BizError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")

    store_id = str(order_row["store_id"])
    orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
    if store_id not in orgs:
        orgs = resolve_org_snapshot(conn)

    allowed = (
        not actor_id
        or actor_id == "HQ"
        or (actor_id in orgs and orgs[actor_id]["node_type"] == "HQ")
        or can_actor_view_org(orgs, actor_id, store_id)
        or actor_id in (order_row["merchant_id_occ"], order_row["agent_id_occ"])
    )
    if not allowed:
        raise BizError(403, "FORBIDDEN", "无权查看该订单退款记录")

    if as_of_ts is not None:
        rows = conn.execute(
            """
            SELECT refund_id, reason, total_refund_to_customer, status, refunded_at
            FROM order_refunds
            WHERE order_id = ? AND recorded_at_ts <= ?
            ORDER BY seq ASC
            """,
            (order_id, as_of_ts),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT refund_id, reason, total_refund_to_customer, status, refunded_at
            FROM order_refunds
            WHERE order_id = ?
            ORDER BY seq ASC
            """,
            (order_id,),
        ).fetchall()

    decimals = int(order_row["currency_decimals"] or 2)
    tot = sum((Decimal(r["total_refund_to_customer"]) for r in rows), Decimal("0"))
    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(rows),
        "refunded_total": fmt_money(tot, decimals),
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


def adjust_delivery_subsidy(
    conn: TrackedConnection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    adjustment_id = str(payload.get("adjustment_id") or "").strip()
    reason = str(payload.get("reason") or "")
    occurred_at = str(payload.get("occurred_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or occurred_at).strip()

    if not adjustment_id or not order_id or not occurred_at:
        raise BizError(400, "INVALID_DELIVERY_ADJUSTMENT", "缺少 adjustment_id, order_id 或 occurred_at")

    extra = to_dec(payload.get("extra_rider_payout"), "extra_rider_payout", allow_neg=False, allow_zero=False)
    p_ratio = to_dec(payload.get("platform_share_ratio"), "platform_share_ratio", allow_neg=False, allow_zero=True)
    a_ratio = to_dec(payload.get("agent_share_ratio"), "agent_share_ratio", allow_neg=False, allow_zero=True)
    if (p_ratio + a_ratio) != Decimal("1"):
        raise BizError(400, "INVALID_SHARE_RATIOS", "platform_share_ratio + agent_share_ratio 必须等于 1")

    occ_ts = parse_iso_ts(occurred_at, "occurred_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT order_id FROM delivery_adjustments WHERE adjustment_id = ?",
        (adjustment_id,),
    ).fetchone()
    if existing is not None:
        if existing["order_id"] != order_id:
            raise BizError(409, "ADJUSTMENT_CONFLICT", "adjustment_id 已绑定其他订单")
        return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        raise BizError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
    if order_row["status"] != "COMPLETED":
        raise BizError(409, "ORDER_NOT_COMPLETED", "仅已完单订单支持追加骑手补贴")

    decimals = int(order_row["currency_decimals"])
    ccy = str(order_row["settlement_currency"])
    rider_delta = quantize_money(extra, decimals)
    agent_cut = quantize_money(rider_delta * a_ratio, decimals)
    plat_cut = quantize_money(rider_delta - agent_cut, decimals)
    platform_delta = -plat_cut
    agent_delta = -agent_cut
    zero_q = quantize_money(Decimal("0"), decimals)

    merch_id = str(order_row["merchant_id_occ"])
    agent_id = str(order_row["agent_id_occ"])
    hq_id = str(order_row["hq_id_occ"] or "HQ")
    rider_id = str(order_row["rider_id"] or "")
    country = str(order_row["country"])
    period = resolve_posting_period(conn, country, ts_to_period(occurred_at), recorded_at)

    cur = conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
        ) VALUES (NULL, ?, 'DELIVERY_ADJUSTMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            country,
            period,
            ccy,
            decimals,
            order_row["store_id"],
            merch_id,
            agent_id,
            rider_id,
            fmt_money(zero_q, decimals),
            fmt_money(platform_delta, decimals),
            fmt_money(agent_delta, decimals),
            fmt_money(rider_delta, decimals),
            fmt_money(zero_q, decimals),
            fmt_money(zero_q, decimals),
            occurred_at,
            occ_ts,
            recorded_at,
            rec_ts,
            f"Delivery subsidy adjustment ({reason})",
        ),
    )
    seq = int(cur.lastrowid)
    conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (f"LE_{seq:04d}", seq))

    pending_raw = json.loads(order_row["pending_entity_amounts_json"] or "{}")
    pending_map = {k: Decimal(v) for k, v in pending_raw.items()}
    for ent_id, d_val in ((hq_id, platform_delta), (agent_id, agent_delta), (rider_id, rider_delta)):
        apply_entity_order_delta(
            conn,
            order_row=order_row,
            pending_map=pending_map,
            entity_id=ent_id,
            currency=ccy,
            decimals=decimals,
            delta=d_val,
            ref_type="DELIVERY_ADJUSTMENT",
            ref_id=adjustment_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
        )

    old_splits = json.loads(order_row["net_splits_json"] or "{}")
    new_splits = {
        "customer_paid": old_splits["customer_paid"],
        "merchant_net": old_splits["merchant_net"],
        "platform_net": fmt_money(Decimal(old_splits["platform_net"]) + platform_delta, decimals),
        "agent_net": fmt_money(Decimal(old_splits["agent_net"]) + agent_delta, decimals),
        "rider_net": fmt_money(Decimal(old_splits["rider_net"]) + rider_delta, decimals),
        "tax_amount": old_splits["tax_amount"],
    }
    conn.execute(
        """
        UPDATE orders SET net_splits_json = ?, pending_entity_amounts_json = ? WHERE order_id = ?
        """,
        (
            json.dumps(new_splits, ensure_ascii=False),
            json.dumps({k: fmt_money(v, decimals) for k, v in pending_map.items()}, ensure_ascii=False),
            order_id,
        ),
    )
    conn.execute(
        """
        INSERT INTO delivery_adjustments (
            adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
            agent_share_ratio, reason, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            adjustment_id,
            order_id,
            fmt_money(rider_delta, decimals),
            str(p_ratio),
            str(a_ratio),
            reason,
            occurred_at,
            occ_ts,
            recorded_at,
            rec_ts,
        ),
    )
    return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
