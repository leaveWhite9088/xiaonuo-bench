# -*- coding: utf-8 -*-
"""订单生命周期服务：创单券/预算锁、乱序暂存汇合、超额累进完单/取消、多次部分退款、追加骑手补贴与账本解释。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import DatabaseManager, check_stage_fault, get_actor_id
from ledger_service import format_ledger_entry_row, record_ledger_entry
from money import (
    ONE,
    ValidationError,
    ZERO,
    add_days_us,
    fmt_dec,
    fmt_money,
    fmt_rate,
    json_dumps,
    parse_iso,
    period_of_iso,
    q,
    to_dec,
)
from org_service import get_store_status_at, is_ancestor_or_self, is_hq_actor, resolve_lineage, resolve_rider
from promo_service import (
    PromoConflictError,
    PromoNotFoundError,
    load_order_coupons,
    reserve_and_record_order_coupons,
    resolve_effective_contract,
    restore_order_coupons,
)
from rule_service import resolve_active_rule, resolve_currency_decimals
from settlement_calc import calculate_cancel_splits, calculate_completion_splits, calculate_refund_splits
from treasury_service import resolve_effective_order_owner, resolve_fx_rate

VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}
VALID_REFUND_REASONS = {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}


class ConflictError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


class NotFoundError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def _d(raw: Any) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "order_amount")


def _format_splits(row, decimals: int) -> dict[str, str]:
    return {
        "customer_paid": fmt_money(_d(row["settled_customer_paid"]), decimals),
        "merchant_net": fmt_money(_d(row["merchant_net"]), decimals),
        "platform_net": fmt_money(_d(row["platform_net"]), decimals),
        "agent_net": fmt_money(_d(row["agent_net"]), decimals),
        "rider_net": fmt_money(_d(row["rider_net"]), decimals),
        "tax_amount": fmt_money(_d(row["tax_amount"]), decimals),
    }


def _merchant_prior_monthly_gmv(conn, merchant_id: str | None, period: str, country: str) -> Decimal:
    if not merchant_id:
        return ZERO
    rows = conn.execute(
        """
        SELECT goods_net_amount, effective_commission_base, refunded_commission_base
        FROM orders
        WHERE merchant_id_at_occurrence = ?
          AND country = ?
          AND status = 'COMPLETED'
          AND settled_period = ?
          AND goods_net_amount IS NOT NULL
        """,
        (merchant_id, country, period),
    ).fetchall()
    total = ZERO
    for r in rows:
        base_orig = _d(r["effective_commission_base"]) if r["effective_commission_base"] is not None else _d(r["goods_net_amount"])
        base_ref = _d(r["refunded_commission_base"])
        total += max(ZERO, base_orig - base_ref)
    return total


def _mark_event_processed(conn, event_id: str, event_type: str, ref_id: str, response: dict[str, Any], rec_us: int) -> None:
    conn.execute(
        """
        INSERT INTO processed_events(event_id, event_type, ref_id, response_json, recorded_at_us)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(event_id) DO NOTHING
        """,
        (event_id, event_type, ref_id, json_dumps(response), rec_us),
    )


def _stage_pending_event(
    conn,
    *,
    event_id: str,
    order_id: str,
    event_type: str,
    payload: dict[str, Any],
    rec_iso: str,
    rec_us: int,
) -> tuple[int, dict[str, Any]]:
    existing = conn.execute(
        "SELECT event_id FROM pending_order_events WHERE event_id=?",
        (event_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "PENDING_CREATE",
        }
    conn.execute(
        """
        INSERT INTO pending_order_events(
            event_id, order_id, event_type, payload_json, recorded_at, recorded_at_us, consumed
        ) VALUES (?, ?, ?, ?, ?, ?, 0)
        """,
        (event_id, order_id, event_type, json_dumps(payload), rec_iso, rec_us),
    )
    return 202, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "PENDING_CREATE",
    }


def _stage_pending_refund(
    conn,
    *,
    event_id: str,
    refund_id: str,
    order_id: str,
    payload: dict[str, Any],
    rec_iso: str,
    rec_us: int,
) -> tuple[int, dict[str, Any]]:
    dup = conn.execute(
        "SELECT refund_id FROM pending_refund_events WHERE event_id=? OR refund_id=?",
        (event_id, refund_id),
    ).fetchone()
    if dup is not None:
        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": True,
            "status": "PENDING_ORDER",
        }
    conn.execute(
        """
        INSERT INTO pending_refund_events(
            event_id, refund_id, order_id, payload_json, recorded_at, recorded_at_us, consumed
        ) VALUES (?, ?, ?, ?, ?, ?, 0)
        """,
        (event_id, refund_id, order_id, json_dumps(payload), rec_iso, rec_us),
    )
    return 202, {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "PENDING_ORDER",
    }


def _apply_refund_in_tx(conn, order_row, payload: dict[str, Any]) -> dict[str, Any]:
    order_id = str(order_row["order_id"])
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    if not event_id or not refund_id:
        raise ValidationError("refund 缺少 event_id 或 refund_id")
    if reason not in VALID_REFUND_REASONS:
        raise ValidationError(f"非法退款原因 reason: {reason}")
    if str(order_row["status"]) != "COMPLETED":
        raise ConflictError("ORDER_NOT_COMPLETED", f"订单状态 {order_row['status']} 不可发起售后退款")

    ref_iso, ref_us = parse_iso(payload.get("refunded_at"), "refunded_at")
    if payload.get("recorded_at") is None:
        rec_iso, rec_us = ref_iso, ref_us
    else:
        rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")

    decimals = int(order_row["currency_decimals"] or 2)
    ccy = str(order_row["settlement_currency"] or order_row["order_currency"])
    order_ccy = str(order_row["order_currency"])
    order_fx = _d(order_row["fx_rate_used"]) if order_row["fx_rate_used"] is not None else ONE
    fx_rate_raw = to_dec(payload.get("fx_rate"), "fx_rate", allow_none=True)
    if fx_rate_raw is not None:
        fx_rate_used = fx_rate_raw
    elif order_ccy != ccy:
        # 跨境订单退款未指定汇率时，默认沿用原单锁定的结算汇率
        fx_rate_used = order_fx
    else:
        fx_rate_used = ONE
    scale_fx = fx_rate_used if order_ccy != ccy else ONE

    dp = json.loads(order_row["delivery_pricing_json"] or "{}")
    orig_deliv = q(_d(dp.get("customer_delivery_fee", "0")), decimals)
    orig_cust_paid = _d(order_row["settled_customer_paid"])
    orig_goods_net = _d(order_row["goods_net_amount"])
    orig_tax = _d(order_row["tax_amount"])
    orig_tb_raw = json.loads(order_row["tax_breakdown_json"] or "{}")
    orig_tax_breakdown = {str(k): _d(v) for k, v in orig_tb_raw.items()}
    orig_comm_base = (
        _d(order_row["effective_commission_base"])
        if order_row["effective_commission_base"] is not None
        else orig_goods_net
    )
    orig_rider_net = _d(order_row["rider_net"])
    orig_deliv_sub = (
        _d(order_row["delivery_subsidy_amount"])
        if order_row["delivery_subsidy_amount"] is not None
        else (orig_rider_net - orig_deliv)
    )
    orig_plat_net = _d(order_row["platform_net"])
    orig_agent_net = _d(order_row["agent_net"])
    orig_merchant_net = _d(order_row["merchant_net"])
    orig_plat_sub = _d(order_row["coupon_platform_subsidy"])
    orig_agent_sub = _d(order_row["coupon_agent_subsidy"])
    orig_plat_comm = (
        _d(order_row["platform_commission_amount"])
        if order_row["platform_commission_amount"] is not None
        else (orig_plat_net + orig_plat_sub + orig_deliv_sub)
    )
    orig_agent_comm = (
        _d(order_row["agent_commission_amount"])
        if order_row["agent_commission_amount"] is not None
        else (orig_agent_net + orig_agent_sub)
    )

    prev_ref_total = _d(order_row["refunded_total"])
    prev_ref_deliv = _d(order_row["refunded_delivery"])
    prev_ref_goods_net = _d(order_row["refunded_goods_net"])
    prev_ref_comm_base = _d(order_row["refunded_commission_base"])
    prev_ref_plat_comm = _d(order_row["refunded_platform_comm"])
    prev_ref_agent_comm = _d(order_row["refunded_agent_comm"])
    prev_ref_plat_sub = _d(order_row["refunded_platform_sub"])
    prev_ref_agent_sub = _d(order_row["refunded_agent_sub"])
    prev_ref_m_abs = -_d(order_row["refunded_merchant_delta"])
    prev_ref_p_abs = -_d(order_row["refunded_platform_delta"])
    prev_ref_a_abs = -_d(order_row["refunded_agent_delta"])
    prev_ref_r_abs = -_d(order_row["refunded_rider_delta"])
    prev_ref_t_abs = -_d(order_row["refunded_tax_delta"])

    line_refunds_req = payload.get("line_refunds") or []
    if not isinstance(line_refunds_req, list):
        raise ValidationError("line_refunds 必须为数组")
    scaled_line_refunds: list[dict[str, Any]] = []
    line_sum = ZERO
    for lr in line_refunds_req:
        amt = to_dec(lr.get("refund_amount", "0"), "line_refunds.refund_amount")
        if amt < ZERO:
            raise ValidationError("line_refunds.refund_amount 不能为负")
        amt_q = q(amt * scale_fx, decimals)
        line_sum += amt_q
        scaled_line_refunds.append({"line_id": lr.get("line_id"), "refund_amount": fmt_dec(amt_q)})

    refund_delivery = q(to_dec(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount") * scale_fx, decimals)
    if refund_delivery < ZERO:
        raise ValidationError("refund_delivery_amount 不能为负")
    ref_items_raw = to_dec(payload.get("refund_items_amount"), "refund_items_amount", allow_none=True)
    ref_items_q = None if ref_items_raw is None else q(ref_items_raw * scale_fx, decimals)
    ref_tax_raw = to_dec(payload.get("refund_tax_amount"), "refund_tax_amount", allow_none=True)
    ref_tax_q = None if ref_tax_raw is None else q(ref_tax_raw * scale_fx, decimals)
    total_raw = to_dec(payload.get("total_refund_to_customer"), "total_refund_to_customer", allow_none=True)

    if total_raw is not None:
        total_refund = q(total_raw * scale_fx, decimals)
    elif scaled_line_refunds:
        total_refund = line_sum + refund_delivery + (ref_tax_q if ref_tax_q is not None else ZERO)
    elif ref_items_q is not None:
        total_refund = ref_items_q + refund_delivery + (ref_tax_q if ref_tax_q is not None else ZERO)
    else:
        total_refund = refund_delivery

    if total_refund <= ZERO:
        raise ValidationError("退款总额必须大于 0")
    if prev_ref_total + total_refund > orig_cust_paid:
        raise ConflictError(
            "OVER_REFUND",
            f"累计退款 {prev_ref_total + total_refund} 超过订单实付 {orig_cust_paid}",
        )
    if reason != "GOODWILL" and refund_delivery > orig_deliv - prev_ref_deliv:
        raise ConflictError("OVER_REFUND_DELIVERY", "退还配送费超出剩余可退配送费")

    line_snaps = json.loads(order_row["line_snapshots_json"] or "[]")
    prev_line_map_raw = json.loads(order_row["line_refunds_map_json"] or "{}")
    prev_line_map = {str(k): _d(v) for k, v in prev_line_map_raw.items()}

    calc = calculate_refund_splits(
        reason=reason,
        decimals=decimals,
        orig_cust_paid=orig_cust_paid,
        orig_deliv=orig_deliv,
        orig_goods_net=orig_goods_net,
        orig_tax=orig_tax,
        orig_tax_breakdown=orig_tax_breakdown,
        orig_comm_base=orig_comm_base,
        orig_plat_comm=orig_plat_comm,
        orig_agent_comm=orig_agent_comm,
        orig_plat_sub=orig_plat_sub,
        orig_agent_sub=orig_agent_sub,
        orig_deliv_sub=orig_deliv_sub,
        orig_merchant_net=orig_merchant_net,
        orig_platform_net=orig_plat_net,
        orig_agent_net=orig_agent_net,
        orig_rider_net=orig_rider_net,
        prev_refunded_total=prev_ref_total,
        prev_refunded_deliv=prev_ref_deliv,
        prev_refunded_goods_net=prev_ref_goods_net,
        prev_refunded_tax=_d(order_row["refunded_tax"]),
        prev_refunded_comm_base=prev_ref_comm_base,
        prev_refunded_plat_comm=prev_ref_plat_comm,
        prev_refunded_agent_comm=prev_ref_agent_comm,
        prev_refunded_plat_sub=prev_ref_plat_sub,
        prev_refunded_agent_sub=prev_ref_agent_sub,
        prev_refunded_merchant_abs=prev_ref_m_abs,
        prev_refunded_platform_abs=prev_ref_p_abs,
        prev_refunded_agent_abs=prev_ref_a_abs,
        prev_refunded_rider_abs=prev_ref_r_abs,
        prev_refunded_tax_abs=prev_ref_t_abs,
        line_snapshots=line_snaps,
        prev_line_refunds_map=prev_line_map,
        line_refunds_req=scaled_line_refunds,
        refund_delivery=refund_delivery,
        refund_tax_override=ref_tax_q,
        total_refund=total_refund,
    )

    pool_target = "PENDING" if str(order_row["funds_stage"]) == "PENDING" else "RELEASED"
    # 退款责任归属按双模式过户规则解析（ASSUME_LIABILITIES 过户后由新商家/新代理承担）
    eff_merchant_id, eff_agent_id = resolve_effective_order_owner(
        conn,
        str(order_row["store_id"]),
        int(order_row["ordered_at_us"]),
        order_row["merchant_id_at_occurrence"],
        order_row["agent_id_at_occurrence"],
        ref_us,
    )
    if pool_target == "PENDING" and order_row["pending_owner_merchant_id"]:
        eff_merchant_id = str(order_row["pending_owner_merchant_id"])
        eff_agent_id = order_row["pending_owner_agent_id"]

    # 退款自然归属月为原单 settled_period，若已关账则由 record_ledger_entry 自动顺延至开放期间
    period = str(order_row["settled_period"] or period_of_iso(ref_iso))
    target_year = int(str(order_row["occurred_at"] or ref_iso)[:4])

    check_stage_fault("FAIL_MID_REFUND")

    entry_id, _, _ = record_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=ccy,
        decimals=decimals,
        merchant_id=eff_merchant_id,
        agent_id=eff_agent_id,
        rider_id=order_row["rider_id"],
        merchant_delta=calc.merchant_delta,
        platform_delta=calc.platform_delta,
        agent_delta=calc.agent_delta,
        rider_delta=calc.rider_delta,
        tax_delta=calc.tax_delta,
        customer_cash_delta=calc.customer_cash_delta,
        funds_stage=pool_target,
        occurred_at=ref_iso,
        occurred_at_us=ref_us,
        recorded_at=rec_iso,
        recorded_at_us=rec_us,
        explanation=calc.explanation,
        source_event_id=event_id,
        goods_net_delta=calc.goods_net_delta,
        commission_base_delta=calc.commission_base_delta,
        platform_comm_delta=calc.platform_comm_delta,
        agent_comm_delta=calc.agent_comm_delta,
        tax_breakdown=calc.tax_breakdown_delta,
        store_id=str(order_row["store_id"]),
        country=str(order_row["country"]),
        target_year=target_year,
    )

    conn.execute(
        """
        INSERT INTO order_refunds(
            refund_id, event_id, order_id, reason, status,
            refund_items_gross, refund_delivery_amount, refund_tax_amount, total_refund_to_customer,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
            goods_net_delta, tax_breakdown_json, line_refunds_json, fx_rate_used,
            refunded_at, refunded_at_us, recorded_at, recorded_at_us, entry_id, pool_target
        ) VALUES (?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            fmt_dec(calc.items_refund_gross),
            fmt_dec(calc.delivery_refund),
            fmt_dec(calc.tax_refund),
            fmt_dec(total_refund),
            fmt_dec(calc.merchant_delta),
            fmt_dec(calc.platform_delta),
            fmt_dec(calc.agent_delta),
            fmt_dec(calc.rider_delta),
            fmt_dec(calc.tax_delta),
            fmt_dec(calc.goods_net_delta),
            json_dumps({k: fmt_money(v, decimals) for k, v in calc.tax_breakdown_delta.items()}),
            json_dumps(line_refunds_req),
            fmt_rate(fx_rate_used),
            ref_iso,
            ref_us,
            rec_iso,
            rec_us,
            entry_id,
            pool_target,
        ),
    )

    conn.execute(
        """
        UPDATE orders
        SET refunded_goods_gross=?,
            refunded_goods_net=?,
            refunded_delivery=?,
            refunded_tax=?,
            refunded_total=?,
            refunded_merchant_delta=?,
            refunded_platform_delta=?,
            refunded_agent_delta=?,
            refunded_rider_delta=?,
            refunded_tax_delta=?,
            refunded_commission_base=?,
            refunded_platform_comm=?,
            refunded_agent_comm=?,
            refunded_platform_sub=?,
            refunded_agent_sub=?,
            line_refunds_map_json=?
        WHERE order_id=?
        """,
        (
            fmt_dec(_d(order_row["refunded_goods_gross"]) + calc.items_refund_gross),
            fmt_dec(prev_ref_goods_net + (-calc.goods_net_delta)),
            fmt_dec(prev_ref_deliv + calc.delivery_refund),
            fmt_dec(_d(order_row["refunded_tax"]) + calc.tax_refund),
            fmt_dec(prev_ref_total + total_refund),
            fmt_dec(_d(order_row["refunded_merchant_delta"]) + calc.merchant_delta),
            fmt_dec(_d(order_row["refunded_platform_delta"]) + calc.platform_delta),
            fmt_dec(_d(order_row["refunded_agent_delta"]) + calc.agent_delta),
            fmt_dec(_d(order_row["refunded_rider_delta"]) + calc.rider_delta),
            fmt_dec(_d(order_row["refunded_tax_delta"]) + calc.tax_delta),
            fmt_dec(prev_ref_comm_base + (-calc.commission_base_delta)),
            fmt_dec(prev_ref_plat_comm + (-calc.platform_comm_delta)),
            fmt_dec(prev_ref_agent_comm + (-calc.agent_comm_delta)),
            fmt_dec(prev_ref_plat_sub + calc.platform_sub_back),
            fmt_dec(prev_ref_agent_sub + calc.agent_sub_back),
            json_dumps({k: fmt_dec(v) for k, v in calc.updated_line_refunds_map.items()}),
            order_id,
        ),
    )

    resp = {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
        "splits": {
            "merchant_delta": fmt_money(calc.merchant_delta, decimals),
            "platform_delta": fmt_money(calc.platform_delta, decimals),
            "agent_delta": fmt_money(calc.agent_delta, decimals),
            "rider_delta": fmt_money(calc.rider_delta, decimals),
            "tax_delta": fmt_money(calc.tax_delta, decimals),
            "customer_cash_delta": fmt_money(calc.customer_cash_delta, decimals),
        },
    }
    _mark_event_processed(conn, event_id, "REFUND", refund_id, resp, rec_us)
    return resp


def _drain_pending_refunds_in_tx(conn, order_id: str) -> None:
    pending_refs = conn.execute(
        """
        SELECT seq, payload_json
        FROM pending_refund_events
        WHERE order_id=? AND consumed=0
        ORDER BY seq ASC
        """,
        (order_id,),
    ).fetchall()
    for pr in pending_refs:
        ref_payload = json.loads(pr["payload_json"])
        ref_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        _apply_refund_in_tx(conn, ref_row, ref_payload)
        conn.execute("UPDATE pending_refund_events SET consumed=1 WHERE seq=?", (pr["seq"],))


def _apply_complete_in_tx(conn, order_row, payload: dict[str, Any]) -> dict[str, Any]:
    order_id = str(order_row["order_id"])
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        raise ValidationError("complete 缺少 event_id")

    rider_id = str(payload.get("rider_id") or order_row["rider_id"] or "").strip() or None
    cmp_iso, cmp_us = parse_iso(payload.get("completed_at"), "completed_at")
    if payload.get("recorded_at") is None:
        rec_iso, rec_us = cmp_iso, cmp_us
    else:
        rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")

    country = str(order_row["country"])
    ordered_at_us = int(order_row["ordered_at_us"])
    rule = resolve_active_rule(conn, country, ordered_at_us)
    if rule is None:
        rule = resolve_active_rule(conn, country, cmp_us)
    if rule is None:
        raise NotFoundError("RULE_NOT_FOUND", f"未找到国家 {country} 适用规则")

    decimals = int(rule["currency_decimals"])
    settlement_ccy = str(rule["settlement_currency"])
    store_id = str(order_row["store_id"])
    merchant_id, agent_id, _ = resolve_lineage(conn, store_id, at_us=cmp_us, as_of_us=rec_us)
    if merchant_id is None:
        merchant_id, agent_id, _ = resolve_lineage(conn, store_id, at_us=cmp_us)
    rider_info = resolve_rider(conn, rider_id, at_us=cmp_us, as_of_us=rec_us)
    if not rider_info.get("agent_id"):
        rider_info = resolve_rider(conn, rider_id, at_us=cmp_us)
    rider_tier = str(rider_info.get("tier") or "STANDARD")
    if agent_id is None:
        agent_id = rider_info.get("agent_id")

    contract = resolve_effective_contract(conn, store_id, merchant_id, ordered_at_us, rec_us)
    if contract is None:
        contract = resolve_effective_contract(conn, store_id, merchant_id, cmp_us)
    eff_tiers = (contract["commission_tiers"] if (contract and contract["commission_tiers"]) else rule["commission_tiers"])
    eff_delay = (
        contract["settlement_delay_days"]
        if (contract and contract["settlement_delay_days"] is not None)
        else int(rule["settlement_delay_days"])
    )
    contract_id_used = contract["contract_id"] if contract else None

    period = period_of_iso(cmp_iso)
    prior_gmv = _merchant_prior_monthly_gmv(conn, merchant_id, period, country)

    lines = json.loads(order_row["lines_json"])
    dp = json.loads(order_row["delivery_pricing_json"])
    tax_charged = to_dec(order_row["tax_charged"], "tax_charged", allow_none=True)
    customer_paid_raw = to_dec(order_row["customer_paid"], "customer_paid")
    order_ccy = str(order_row["order_currency"])
    fx_rate_saved = to_dec(order_row["fx_rate"], "fx_rate", allow_none=True)
    if order_ccy != settlement_ccy:
        if fx_rate_saved is not None:
            fx_rate_used = fx_rate_saved
        else:
            fx = resolve_fx_rate(conn, order_ccy, settlement_ccy, str(order_row["ordered_at"])[:10], rec_us)
            if fx is None:
                raise ConflictError("FX_RATE_NOT_FOUND", f"缺少汇率牌价 {order_ccy}->{settlement_ccy}")
            fx_rate_used = fx["rate"]
        lines = [
            {**ln, "unit_price": fmt_dec(to_dec(ln["unit_price"], "unit_price") * fx_rate_used)}
            for ln in lines
        ]
        dp = {k: fmt_dec(q(to_dec(v, k) * fx_rate_used, decimals)) for k, v in dp.items()}
        tax_charged = None if tax_charged is None else q(tax_charged * fx_rate_used, decimals)
        customer_paid_raw = q(customer_paid_raw * fx_rate_used, decimals)
        applied_coupons = [
            {
                **c,
                "discount_amount": fmt_dec(q(to_dec(c["discount_amount"], "d") * fx_rate_used, decimals)),
                "platform_subsidy": fmt_dec(q(to_dec(c["platform_subsidy"], "ps") * fx_rate_used, decimals)),
                "agent_subsidy": fmt_dec(q(to_dec(c["agent_subsidy"], "as") * fx_rate_used, decimals)),
                "merchant_discount": fmt_dec(q(to_dec(c["merchant_discount"], "md") * fx_rate_used, decimals)),
            }
            for c in load_order_coupons(conn, order_id)
        ]
    else:
        fx_rate_used = fx_rate_saved or ONE
        applied_coupons = load_order_coupons(conn, order_id)

    split = calculate_completion_splits(
        lines=lines,
        tax_mode=rule["tax_mode"],
        default_tax_rate=rule["default_tax_rate"],
        category_tax_rates=rule["category_tax_rates"],
        tax_charged=tax_charged,
        delivery_pricing=dp,
        customer_paid_raw=customer_paid_raw,
        rider_tier=rider_tier,
        ext_config=rule["ext_config"],
        commission_tiers=eff_tiers,
        prior_monthly_gmv=prior_gmv,
        decimals=decimals,
        applied_coupons=applied_coupons,
    )

    due_iso, due_us = add_days_us(cmp_us, eff_delay)
    has_funds = any(
        x != ZERO
        for x in (split.merchant_net, split.platform_net, split.agent_net, split.rider_net, split.tax_amount)
    )
    funds_stage = "PENDING" if has_funds else "NONE"
    breakdown_fmt = {cat: fmt_money(val, decimals) for cat, val in split.tax_breakdown.items()}

    conn.execute(
        """
        UPDATE orders
        SET rider_id=?, settlement_currency=?, currency_decimals=?, fx_rate_used=?,
            status='COMPLETED', funds_stage=?, rule_id_used=?, contract_id_used=?,
            merchant_id_at_occurrence=?, agent_id_at_occurrence=?, rider_tier_at_occurrence=?,
            goods_gross_amount=?, goods_net_amount=?, goods_tax_amount=?,
            tax_breakdown_json=?, settled_customer_paid=?,
            merchant_net=?, platform_net=?, agent_net=?, rider_net=?, tax_amount=?,
            effective_commission_base=?, platform_commission_amount=?, agent_commission_amount=?,
            coupon_platform_subsidy=?, coupon_agent_subsidy=?, coupon_merchant_discount=?,
            delivery_subsidy_amount=?, line_snapshots_json=?,
            occurred_at=?, occurred_at_us=?,
            settled_recorded_at=?, settled_recorded_at_us=?, settled_period=?,
            release_due_at=?, release_due_at_us=?, final_event_id=?
        WHERE order_id=?
        """,
        (
            rider_id,
            settlement_ccy,
            decimals,
            fmt_rate(fx_rate_used),
            funds_stage,
            rule["rule_id"],
            contract_id_used,
            merchant_id,
            agent_id,
            rider_tier,
            fmt_dec(split.goods_gross),
            fmt_dec(split.goods_net),
            fmt_dec(split.tax_amount),
            json_dumps(breakdown_fmt),
            fmt_dec(split.customer_paid),
            fmt_dec(split.merchant_net),
            fmt_dec(split.platform_net),
            fmt_dec(split.agent_net),
            fmt_dec(split.rider_net),
            fmt_dec(split.tax_amount),
            fmt_dec(split.commission_base),
            fmt_dec(split.platform_comm),
            fmt_dec(split.agent_comm),
            fmt_dec(split.platform_subsidy),
            fmt_dec(split.agent_subsidy),
            fmt_dec(split.merchant_discount),
            fmt_dec(split.delivery_subsidy),
            json_dumps(split.line_snapshots),
            cmp_iso,
            cmp_us,
            rec_iso,
            rec_us,
            period,
            due_iso,
            due_us,
            event_id,
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    record_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        period=period,
        currency=settlement_ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=split.merchant_net,
        platform_delta=split.platform_net,
        agent_delta=split.agent_net,
        rider_delta=split.rider_net,
        tax_delta=split.tax_amount,
        customer_cash_delta=split.customer_paid,
        funds_stage=funds_stage,
        occurred_at=cmp_iso,
        occurred_at_us=cmp_us,
        recorded_at=rec_iso,
        recorded_at_us=rec_us,
        explanation=split.explanation,
        source_event_id=event_id,
        goods_net_delta=split.goods_net,
        commission_base_delta=split.commission_base,
        platform_comm_delta=split.platform_comm,
        agent_comm_delta=split.agent_comm,
        tax_breakdown=split.tax_breakdown,
        store_id=store_id,
        country=country,
        target_year=int(cmp_iso[:4]),
    )

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": settlement_ccy,
        "splits": {
            "customer_paid": fmt_money(split.customer_paid, decimals),
            "merchant_net": fmt_money(split.merchant_net, decimals),
            "platform_net": fmt_money(split.platform_net, decimals),
            "agent_net": fmt_money(split.agent_net, decimals),
            "rider_net": fmt_money(split.rider_net, decimals),
            "tax_amount": fmt_money(split.tax_amount, decimals),
        },
    }
    _mark_event_processed(conn, event_id, "COMPLETE", order_id, resp, rec_us)
    # 汇合此前乱序暂存的售后退款
    _drain_pending_refunds_in_tx(conn, order_id)
    return resp


def _apply_cancel_in_tx(conn, order_row, payload: dict[str, Any]) -> dict[str, Any]:
    order_id = str(order_row["order_id"])
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    if not event_id:
        raise ValidationError("cancel 缺少 event_id")
    if stage not in VALID_CANCEL_STAGES:
        raise ValidationError(f"非法取消阶段 stage: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise ValidationError(f"非法取消责任方 fault_party: {fault_party}")

    can_iso, can_us = parse_iso(payload.get("cancelled_at"), "cancelled_at")
    if payload.get("recorded_at") is None:
        rec_iso, rec_us = can_iso, can_us
    else:
        rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")

    country = str(order_row["country"])
    ordered_at_us = int(order_row["ordered_at_us"])
    rule = resolve_active_rule(conn, country, ordered_at_us)
    if rule is None:
        rule = resolve_active_rule(conn, country, can_us)
    if rule is None:
        raise NotFoundError("RULE_NOT_FOUND", f"未找到国家 {country} 适用规则")

    decimals = int(rule["currency_decimals"])
    settlement_ccy = str(rule["settlement_currency"])
    store_id = str(order_row["store_id"])
    rider_id = str(payload.get("rider_id") or order_row["rider_id"] or "").strip() or None
    merchant_id, agent_id, _ = resolve_lineage(conn, store_id, at_us=can_us, as_of_us=rec_us)
    if merchant_id is None:
        merchant_id, agent_id, _ = resolve_lineage(conn, store_id, at_us=can_us)
    rider_info = resolve_rider(conn, rider_id, at_us=can_us, as_of_us=rec_us)
    if not rider_info.get("agent_id"):
        rider_info = resolve_rider(conn, rider_id, at_us=can_us)
    rider_tier = str(rider_info.get("tier") or "STANDARD")
    if agent_id is None:
        agent_id = rider_info.get("agent_id")

    contract = resolve_effective_contract(conn, store_id, merchant_id, ordered_at_us, rec_us)
    eff_tiers = (contract["commission_tiers"] if (contract and contract["commission_tiers"]) else rule["commission_tiers"])
    eff_delay = (
        contract["settlement_delay_days"]
        if (contract and contract["settlement_delay_days"] is not None)
        else int(rule["settlement_delay_days"])
    )

    period = period_of_iso(can_iso)
    prior_gmv = _merchant_prior_monthly_gmv(conn, merchant_id, period, country)

    lines = json.loads(order_row["lines_json"])
    dp = json.loads(order_row["delivery_pricing_json"])
    tax_charged = to_dec(order_row["tax_charged"], "tax_charged", allow_none=True)
    order_ccy = str(order_row["order_currency"])
    fx_rate_saved = to_dec(order_row["fx_rate"], "fx_rate", allow_none=True)
    if order_ccy != settlement_ccy:
        fx_rate_used = fx_rate_saved or (
            resolve_fx_rate(conn, order_ccy, settlement_ccy, str(order_row["ordered_at"])[:10], rec_us) or {"rate": ONE}
        )["rate"]
        lines = [{**ln, "unit_price": fmt_dec(to_dec(ln["unit_price"], "unit_price") * fx_rate_used)} for ln in lines]
        dp = {k: fmt_dec(q(to_dec(v, k) * fx_rate_used, decimals)) for k, v in dp.items()}
        tax_charged = None if tax_charged is None else q(tax_charged * fx_rate_used, decimals)
        applied_coupons = [
            {
                **c,
                "discount_amount": fmt_dec(q(to_dec(c["discount_amount"], "d") * fx_rate_used, decimals)),
                "platform_subsidy": fmt_dec(q(to_dec(c["platform_subsidy"], "ps") * fx_rate_used, decimals)),
                "agent_subsidy": fmt_dec(q(to_dec(c["agent_subsidy"], "as") * fx_rate_used, decimals)),
                "merchant_discount": fmt_dec(q(to_dec(c["merchant_discount"], "md") * fx_rate_used, decimals)),
            }
            for c in load_order_coupons(conn, order_id)
        ]
    else:
        fx_rate_used = fx_rate_saved or ONE
        applied_coupons = load_order_coupons(conn, order_id)

    split = calculate_cancel_splits(
        stage=stage,
        fault_party=fault_party,
        lines=lines,
        tax_mode=rule["tax_mode"],
        default_tax_rate=rule["default_tax_rate"],
        category_tax_rates=rule["category_tax_rates"],
        tax_charged=tax_charged,
        delivery_pricing=dp,
        rider_tier=rider_tier,
        ext_config=rule["ext_config"],
        commission_tiers=eff_tiers,
        prior_monthly_gmv=prior_gmv,
        decimals=decimals,
        applied_coupons=applied_coupons,
    )

    if stage == "BEFORE_ACCEPT":
        restore_order_coupons(conn, order_id, rec_us)

    due_iso, due_us = add_days_us(can_us, eff_delay)
    has_funds = any(
        x != ZERO
        for x in (split.merchant_net, split.platform_net, split.agent_net, split.rider_net, split.tax_amount)
    )
    funds_stage = "PENDING" if has_funds else "NONE"
    breakdown_fmt = {cat: fmt_money(val, decimals) for cat, val in split.tax_breakdown.items()}

    conn.execute(
        """
        UPDATE orders
        SET rider_id=?, settlement_currency=?, currency_decimals=?, fx_rate_used=?,
            status='CANCELLED', funds_stage=?, rule_id_used=?,
            contract_id_used=?,
            merchant_id_at_occurrence=?, agent_id_at_occurrence=?, rider_tier_at_occurrence=?,
            goods_gross_amount=?, goods_net_amount=?, goods_tax_amount=?,
            tax_breakdown_json=?, settled_customer_paid=?,
            merchant_net=?, platform_net=?, agent_net=?, rider_net=?, tax_amount=?,
            occurred_at=?, occurred_at_us=?,
            settled_recorded_at=?, settled_recorded_at_us=?, settled_period=?,
            release_due_at=?, release_due_at_us=?,
            cancel_stage=?, cancel_fault_party=?, final_event_id=?
        WHERE order_id=?
        """,
        (
            rider_id,
            settlement_ccy,
            decimals,
            fmt_rate(fx_rate_used),
            funds_stage,
            rule["rule_id"],
            contract["contract_id"] if contract else None,
            merchant_id,
            agent_id,
            rider_tier,
            fmt_dec(split.goods_gross),
            fmt_dec(split.goods_net),
            fmt_dec(split.tax_amount),
            json_dumps(breakdown_fmt),
            fmt_dec(split.customer_paid),
            fmt_dec(split.merchant_net),
            fmt_dec(split.platform_net),
            fmt_dec(split.agent_net),
            fmt_dec(split.rider_net),
            fmt_dec(split.tax_amount),
            can_iso,
            can_us,
            rec_iso,
            rec_us,
            period,
            due_iso,
            due_us,
            stage,
            fault_party,
            event_id,
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    record_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="CANCEL_SETTLEMENT",
        period=period,
        currency=settlement_ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=split.merchant_net,
        platform_delta=split.platform_net,
        agent_delta=split.agent_net,
        rider_delta=split.rider_net,
        tax_delta=split.tax_amount,
        customer_cash_delta=split.customer_paid,
        funds_stage=funds_stage,
        occurred_at=can_iso,
        occurred_at_us=can_us,
        recorded_at=rec_iso,
        recorded_at_us=rec_us,
        explanation=split.explanation,
        source_event_id=event_id,
        platform_comm_delta=split.platform_comm,
        agent_comm_delta=split.agent_comm,
        tax_breakdown=split.tax_breakdown,
        store_id=store_id,
        country=country,
        target_year=int(can_iso[:4]),
    )

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "settlement_currency": settlement_ccy,
        "splits": {
            "customer_paid": fmt_money(split.customer_paid, decimals),
            "merchant_net": fmt_money(split.merchant_net, decimals),
            "platform_net": fmt_money(split.platform_net, decimals),
            "agent_net": fmt_money(split.agent_net, decimals),
            "rider_net": fmt_money(split.rider_net, decimals),
            "tax_amount": fmt_money(split.tax_amount, decimals),
        },
    }
    _mark_event_processed(conn, event_id, "CANCEL", order_id, resp, rec_us)
    return resp


class OrderService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def create_order(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            order_id = str(payload.get("order_id") or "").strip()
            channel = str(payload.get("channel") or "APP").strip()
            country = str(payload.get("country") or "").strip().upper()
            store_id = str(payload.get("store_id") or "").strip()
            rider_raw = payload.get("rider_id")
            rider_id = None if rider_raw is None or not str(rider_raw).strip() else str(rider_raw).strip()
            order_ccy = str(payload.get("order_currency") or "").strip().upper()
            lines = payload.get("lines")
            if not event_id or not order_id or not country or not store_id or not order_ccy:
                raise ValidationError("event_id, order_id, country, store_id, order_currency 不能为空")
            if not isinstance(lines, list) or not lines:
                raise ValidationError("lines 必须为非空数组")
            norm_lines = []
            goods_gross_orig = ZERO
            for idx, ln in enumerate(lines):
                if not isinstance(ln, dict):
                    raise ValidationError(f"lines[{idx}] 非法对象")
                up = to_dec(ln.get("unit_price"), f"lines[{idx}].unit_price")
                qty = to_dec(ln.get("qty"), f"lines[{idx}].qty")
                if up < ZERO or qty <= ZERO:
                    raise ValidationError(f"lines[{idx}] 价格不能为负且数量必须大于 0")
                goods_gross_orig += up * qty
                norm_lines.append(
                    {
                        "line_id": str(ln.get("line_id") or f"L{idx + 1}"),
                        "sku": str(ln.get("sku") or ""),
                        "category": str(ln.get("category") or "DEFAULT"),
                        "unit_price": fmt_dec(up),
                        "qty": fmt_dec(qty),
                    }
                )

            tax_charged = to_dec(payload.get("tax_charged"), "tax_charged", allow_none=True)
            if tax_charged is not None and tax_charged < ZERO:
                raise ValidationError("tax_charged 不能为负")
            coupons = payload.get("coupons") or []
            if not isinstance(coupons, list):
                raise ValidationError("coupons 必须为数组")
            dp = payload.get("delivery_pricing") or {}
            if not isinstance(dp, dict):
                raise ValidationError("delivery_pricing 必须为对象")
            norm_dp = {}
            for key in (
                "customer_delivery_fee",
                "rider_base_fee",
                "distance_surcharge",
                "weather_surcharge",
                "night_surcharge",
            ):
                val = to_dec(dp.get(key, "0"), f"delivery_pricing.{key}")
                if val < ZERO:
                    raise ValidationError(f"delivery_pricing.{key} 不能为负")
                norm_dp[key] = fmt_dec(val)

            customer_paid = to_dec(payload.get("customer_paid"), "customer_paid")
            if customer_paid < ZERO:
                raise ValidationError("customer_paid 不能为负")
            fx_rate = to_dec(payload.get("fx_rate"), "fx_rate", allow_none=True)
            if fx_rate is not None and fx_rate <= ZERO:
                raise ValidationError("fx_rate 必须大于 0")

            ord_iso, ord_us = parse_iso(payload.get("ordered_at"), "ordered_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = ord_iso, ord_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        try:
            with self.db.transaction(immediate=True) as conn:
                dup_evt = conn.execute(
                    "SELECT ref_id FROM processed_events WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                if dup_evt is not None:
                    cur = conn.execute("SELECT order_id, status FROM orders WHERE order_id=?", (order_id,)).fetchone()
                    st_val = str(cur["status"]) if cur is not None else "CREATED"
                    return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": st_val}

                dup_ord = conn.execute("SELECT order_id, status FROM orders WHERE order_id=?", (order_id,)).fetchone()
                if dup_ord is not None:
                    return 200, {
                        "ok": True,
                        "order_id": order_id,
                        "duplicate": True,
                        "status": str(dup_ord["status"]),
                    }

                store_status = get_store_status_at(conn, store_id, ord_us)
                if store_status != "ACTIVE":
                    return 409, {
                        "ok": False,
                        "error": "STORE_NOT_ACTIVE",
                        "store_id": store_id,
                        "store_status": store_status,
                    }

                # 若订单币种与国家规则结算币种不同且未显式传入 fx_rate，校验并锁定下单当日最新中间牌价
                ord_rule = resolve_active_rule(conn, country, ord_us)
                if ord_rule is not None and str(ord_rule["settlement_currency"]) != order_ccy and fx_rate is None:
                    fx_info = resolve_fx_rate(conn, order_ccy, str(ord_rule["settlement_currency"]), ord_iso[:10], rec_us)
                    if fx_info is None:
                        return 409, {
                            "ok": False,
                            "error": "FX_RATE_NOT_FOUND",
                            "detail": f"缺少汇率牌价 {order_ccy}->{ord_rule['settlement_currency']}",
                        }
                    fx_rate = fx_info["rate"]

                # 原子校验单次券、扣减活动预算池（任一失败直接抛异常整体回滚）
                applied_coupons = reserve_and_record_order_coupons(
                    conn,
                    order_id=order_id,
                    coupons_input=coupons,
                    goods_gross_orig=goods_gross_orig,
                    order_currency=order_ccy,
                    ord_us=ord_us,
                    rec_us=rec_us,
                )
                c_disc_total = sum((_d(c["discount_amount"]) for c in applied_coupons), ZERO)
                c_plat_sub = sum((_d(c["platform_subsidy"]) for c in applied_coupons), ZERO)
                c_agent_sub = sum((_d(c["agent_subsidy"]) for c in applied_coupons), ZERO)
                c_merch_disc = sum((_d(c["merchant_discount"]) for c in applied_coupons), ZERO)

                conn.execute(
                    """
                    INSERT INTO orders(
                        order_id, create_event_id, channel, country, store_id, rider_id,
                        order_currency, lines_json, tax_charged, coupons_json,
                        delivery_pricing_json, customer_paid, fx_rate,
                        ordered_at, ordered_at_us, create_recorded_at, create_recorded_at_us,
                        status, funds_stage,
                        coupon_discount_total, coupon_platform_subsidy,
                        coupon_agent_subsidy, coupon_merchant_discount
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'NONE', ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        event_id,
                        channel,
                        country,
                        store_id,
                        rider_id,
                        order_ccy,
                        json_dumps(norm_lines),
                        None if tax_charged is None else fmt_dec(tax_charged),
                        json_dumps(coupons),
                        json_dumps(norm_dp),
                        fmt_dec(customer_paid),
                        None if fx_rate is None else fmt_dec(fx_rate),
                        ord_iso,
                        ord_us,
                        rec_iso,
                        rec_us,
                        fmt_dec(c_disc_total),
                        fmt_dec(c_plat_sub),
                        fmt_dec(c_agent_sub),
                        fmt_dec(c_merch_disc),
                    ),
                )

                base_resp: dict[str, Any] = {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "CREATED",
                }
                _mark_event_processed(conn, event_id, "CREATE", order_id, base_resp, rec_us)

                pending_rows = conn.execute(
                    """
                    SELECT seq, event_id, event_type, payload_json
                    FROM pending_order_events
                    WHERE order_id=? AND consumed=0
                    ORDER BY seq ASC
                    """,
                    (order_id,),
                ).fetchall()
                if pending_rows:
                    first = pending_rows[0]
                    p_payload = json.loads(first["payload_json"])
                    order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                    if first["event_type"] == "COMPLETE":
                        base_resp = _apply_complete_in_tx(conn, order_row, p_payload)
                    elif first["event_type"] == "CANCEL":
                        base_resp = _apply_cancel_in_tx(conn, order_row, p_payload)
                    conn.execute("UPDATE pending_order_events SET consumed=1 WHERE seq=?", (first["seq"],))
                    for extra in pending_rows[1:]:
                        conn.execute("UPDATE pending_order_events SET consumed=1 WHERE seq=?", (extra["seq"],))

                return 200, base_resp
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}
        except (NotFoundError, PromoNotFoundError) as exc:
            return 404, {"ok": False, "error": exc.code, "detail": exc.detail}
        except (ConflictError, PromoConflictError) as exc:
            return 409, {"ok": False, "error": exc.code, "detail": exc.detail}

    def complete_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            if not event_id:
                raise ValidationError("event_id 不能为空")
            cmp_iso, cmp_us = parse_iso(payload.get("completed_at"), "completed_at")
            rec_raw = payload.get("recorded_at")
            if rec_raw is None:
                rec_iso, rec_us = cmp_iso, cmp_us
            else:
                rec_iso, rec_us = parse_iso(rec_raw, "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        try:
            with self.db.transaction(immediate=True) as conn:
                dup = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                if dup is not None and dup["response_json"]:
                    saved = json.loads(dup["response_json"])
                    saved["duplicate"] = True
                    return 200, saved

                order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                if order_row is None:
                    return _stage_pending_event(
                        conn,
                        event_id=event_id,
                        order_id=order_id,
                        event_type="COMPLETE",
                        payload=payload,
                        rec_iso=rec_iso,
                        rec_us=rec_us,
                    )

                st = str(order_row["status"])
                if st == "COMPLETED":
                    dec = int(order_row["currency_decimals"] or 2)
                    return 200, {
                        "ok": True,
                        "order_id": order_id,
                        "duplicate": True,
                        "status": "COMPLETED",
                        "settlement_currency": order_row["settlement_currency"],
                        "splits": _format_splits(order_row, dec),
                    }
                if st == "CANCELLED":
                    return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED", "order_id": order_id}

                return 200, _apply_complete_in_tx(conn, order_row, payload)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}
        except NotFoundError as exc:
            return 404, {"ok": False, "error": exc.code, "detail": exc.detail}
        except ConflictError as exc:
            return 409, {"ok": False, "error": exc.code, "detail": exc.detail}

    def cancel_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            stage = str(payload.get("stage") or "").strip().upper()
            fault_party = str(payload.get("fault_party") or "").strip().upper()
            if not event_id:
                raise ValidationError("event_id 不能为空")
            if stage not in VALID_CANCEL_STAGES:
                raise ValidationError(f"非法取消阶段 stage: {stage}")
            if fault_party not in VALID_FAULT_PARTIES:
                raise ValidationError(f"非法责任方 fault_party: {fault_party}")
            can_iso, can_us = parse_iso(payload.get("cancelled_at"), "cancelled_at")
            rec_raw = payload.get("recorded_at")
            if rec_raw is None:
                rec_iso, rec_us = can_iso, can_us
            else:
                rec_iso, rec_us = parse_iso(rec_raw, "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        try:
            with self.db.transaction(immediate=True) as conn:
                dup = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                if dup is not None and dup["response_json"]:
                    saved = json.loads(dup["response_json"])
                    saved["duplicate"] = True
                    return 200, saved

                order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                if order_row is None:
                    return _stage_pending_event(
                        conn,
                        event_id=event_id,
                        order_id=order_id,
                        event_type="CANCEL",
                        payload=payload,
                        rec_iso=rec_iso,
                        rec_us=rec_us,
                    )

                st = str(order_row["status"])
                if st == "COMPLETED":
                    return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED", "order_id": order_id}
                if st == "CANCELLED":
                    dec = int(order_row["currency_decimals"] or 2)
                    return 200, {
                        "ok": True,
                        "order_id": order_id,
                        "duplicate": True,
                        "status": "CANCELLED",
                        "settlement_currency": order_row["settlement_currency"],
                        "splits": _format_splits(order_row, dec),
                    }

                return 200, _apply_cancel_in_tx(conn, order_row, payload)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}
        except NotFoundError as exc:
            return 404, {"ok": False, "error": exc.code, "detail": exc.detail}
        except ConflictError as exc:
            return 409, {"ok": False, "error": exc.code, "detail": exc.detail}

    def refund_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            refund_id = str(payload.get("refund_id") or "").strip()
            reason = str(payload.get("reason") or "").strip().upper()
            if not event_id or not refund_id:
                raise ValidationError("event_id, refund_id 不能为空")
            if reason not in VALID_REFUND_REASONS:
                raise ValidationError(f"非法退款原因 reason: {reason}")
            ref_iso, ref_us = parse_iso(payload.get("refunded_at"), "refunded_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = ref_iso, ref_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        try:
            with self.db.transaction(immediate=True) as conn:
                dup = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                if dup is not None and dup["response_json"]:
                    saved = json.loads(dup["response_json"])
                    saved["duplicate"] = True
                    return 200, saved

                dup_ref = conn.execute(
                    "SELECT refund_id, order_id, status FROM order_refunds WHERE refund_id=?",
                    (refund_id,),
                ).fetchone()
                if dup_ref is not None:
                    return 200, {
                        "ok": True,
                        "refund_id": refund_id,
                        "order_id": str(dup_ref["order_id"]),
                        "duplicate": True,
                        "status": str(dup_ref["status"]),
                    }

                order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                if order_row is None or str(order_row["status"]) == "CREATED":
                    return _stage_pending_refund(
                        conn,
                        event_id=event_id,
                        refund_id=refund_id,
                        order_id=order_id,
                        payload=payload,
                        rec_iso=rec_iso,
                        rec_us=rec_us,
                    )

                if str(order_row["status"]) == "CANCELLED":
                    return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED", "order_id": order_id}

                return 200, _apply_refund_in_tx(conn, order_row, payload)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}
        except NotFoundError as exc:
            return 404, {"ok": False, "error": exc.code, "detail": exc.detail}
        except ConflictError as exc:
            return 409, {"ok": False, "error": exc.code, "detail": exc.detail}

    def list_order_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        actor_id = get_actor_id()
        conn = self.db.connect()
        try:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            hq = is_hq_actor(conn, actor_id, as_of_us=as_of_us)
            if order_row is None:
                return (404, {"ok": False, "error": "ORDER_NOT_FOUND"}) if hq else (403, {"ok": False, "error": "FORBIDDEN"})
            store_id = str(order_row["store_id"])
            if not hq and not (
                actor_id == store_id
                or actor_id == order_row["rider_id"]
                or is_ancestor_or_self(conn, actor_id, store_id, at_us=as_of_us, as_of_us=as_of_us)
                or is_ancestor_or_self(conn, actor_id, order_row["merchant_id_at_occurrence"], at_us=as_of_us, as_of_us=as_of_us)
                or is_ancestor_or_self(conn, actor_id, order_row["agent_id_at_occurrence"], at_us=as_of_us, as_of_us=as_of_us)
            ):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            ccy = str(order_row["settlement_currency"] or order_row["order_currency"])
            dec = int(order_row["currency_decimals"]) if order_row["currency_decimals"] is not None else resolve_currency_decimals(conn, ccy)
            if as_of_us is None:
                rows = conn.execute(
                    "SELECT * FROM order_refunds WHERE order_id=? ORDER BY seq ASC",
                    (order_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM order_refunds WHERE order_id=? AND recorded_at_us <= ? ORDER BY seq ASC",
                    (order_id, as_of_us),
                ).fetchall()

            total = sum((_d(r["total_refund_to_customer"]) for r in rows), ZERO)
            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(rows),
                "refunded_total": fmt_money(total, dec),
                "refunds": [
                    {
                        "refund_id": str(r["refund_id"]),
                        "reason": str(r["reason"]),
                        "total_refund_to_customer": fmt_money(_d(r["total_refund_to_customer"]), dec),
                        "status": str(r["status"]),
                        "refunded_at": str(r["refunded_at"]),
                    }
                    for r in rows
                ],
            }
        finally:
            conn.close()

    def adjust_delivery(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            adj_id = str(payload.get("adjustment_id") or "").strip()
            reason = str(payload.get("reason") or "")
            if not adj_id:
                raise ValidationError("adjustment_id 不能为空")
            extra = to_dec(payload.get("extra_rider_payout"), "extra_rider_payout")
            p_ratio = to_dec(payload.get("platform_share_ratio", "1"), "platform_share_ratio")
            a_ratio = to_dec(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
            if extra <= ZERO:
                raise ValidationError("extra_rider_payout 必须大于 0")
            if p_ratio < ZERO or a_ratio < ZERO or p_ratio + a_ratio != ONE:
                raise ValidationError("platform_share_ratio + agent_share_ratio 必须等于 1")
            occ_iso, occ_us = parse_iso(payload.get("occurred_at"), "occurred_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = occ_iso, occ_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id=?",
                (adj_id,),
            ).fetchone()
            if existing is not None:
                return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id, "duplicate": True}

            order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order_row is None:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
            if str(order_row["status"]) != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

            dec = int(order_row["currency_decimals"] or 2)
            ccy = str(order_row["settlement_currency"])
            extra_q = q(extra, dec)
            p_share = q(extra_q * p_ratio, dec)
            a_share = extra_q - p_share
            pool_target = "PENDING" if str(order_row["funds_stage"]) == "PENDING" else "RELEASED"
            period = str(order_row["settled_period"] or period_of_iso(occ_iso))

            entry_id, _, _ = record_ledger_entry(
                conn,
                order_id=order_id,
                entry_type="DELIVERY_ADJUSTMENT",
                period=period,
                currency=ccy,
                decimals=dec,
                merchant_id=order_row["merchant_id_at_occurrence"],
                agent_id=order_row["agent_id_at_occurrence"],
                rider_id=order_row["rider_id"],
                merchant_delta=ZERO,
                platform_delta=-p_share,
                agent_delta=-a_share,
                rider_delta=extra_q,
                tax_delta=ZERO,
                customer_cash_delta=ZERO,
                funds_stage=pool_target,
                occurred_at=occ_iso,
                occurred_at_us=occ_us,
                recorded_at=rec_iso,
                recorded_at_us=rec_us,
                explanation=f"Delivery adjustment ({reason})" if reason else "Delivery adjustment",
                source_event_id=adj_id,
                store_id=str(order_row["store_id"]),
                country=str(order_row["country"]),
                target_year=int(str(order_row["occurred_at"] or occ_iso)[:4]),
            )
            conn.execute(
                """
                INSERT INTO delivery_adjustments(
                    adjustment_id, order_id, extra_rider_payout,
                    platform_delta, agent_delta, rider_delta,
                    occurred_at, occurred_at_us, recorded_at, recorded_at_us,
                    reason, entry_id, pool_target
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    adj_id,
                    order_id,
                    fmt_dec(extra_q),
                    fmt_dec(-p_share),
                    fmt_dec(-a_share),
                    fmt_dec(extra_q),
                    occ_iso,
                    occ_us,
                    rec_iso,
                    rec_us,
                    reason,
                    entry_id,
                    pool_target,
                ),
            )

        return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            as_of_iso, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        actor_id = get_actor_id()
        conn = self.db.connect()
        try:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            hq = is_hq_actor(conn, actor_id, as_of_us=as_of_us)
            if order_row is None:
                return (404, {"ok": False, "error": "ORDER_NOT_FOUND"}) if hq else (403, {"ok": False, "error": "FORBIDDEN"})

            store_id = str(order_row["store_id"])
            cur_merchant_id, cur_agent_id, _ = resolve_lineage(conn, store_id, at_us=as_of_us, as_of_us=as_of_us)
            occ_merchant_id = order_row["merchant_id_at_occurrence"] or cur_merchant_id
            occ_agent_id = order_row["agent_id_at_occurrence"] or cur_agent_id
            rider_id = order_row["rider_id"]

            if not hq:
                allowed = (
                    actor_id == store_id
                    or actor_id == rider_id
                    or is_ancestor_or_self(conn, actor_id, store_id, at_us=as_of_us, as_of_us=as_of_us)
                    or is_ancestor_or_self(conn, actor_id, occ_merchant_id, at_us=as_of_us, as_of_us=as_of_us)
                    or is_ancestor_or_self(conn, actor_id, occ_agent_id, at_us=as_of_us, as_of_us=as_of_us)
                )
                if not allowed:
                    return 403, {"ok": False, "error": "FORBIDDEN"}

            if as_of_us is not None:
                lrows = conn.execute(
                    """
                    SELECT * FROM ledger_entries
                    WHERE order_id=? AND recorded_at_us <= ?
                    ORDER BY seq ASC
                    """,
                    (order_id, as_of_us),
                ).fetchall()
                rel_row = conn.execute(
                    """
                    SELECT release_id FROM settlement_release_events
                    WHERE order_id=? AND recorded_at_us <= ?
                    LIMIT 1
                    """,
                    (order_id, as_of_us),
                ).fetchone()
                if order_row["settled_recorded_at_us"] is not None and int(order_row["settled_recorded_at_us"]) <= as_of_us:
                    status = str(order_row["status"])
                    if order_row["funds_stage"] == "NONE":
                        funds_stage = "NONE"
                    elif rel_row is not None:
                        funds_stage = "RELEASED"
                    else:
                        funds_stage = "PENDING"
                else:
                    status = "CREATED"
                    funds_stage = "NONE"
            else:
                lrows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE order_id=? ORDER BY seq ASC",
                    (order_id,),
                ).fetchall()
                status = str(order_row["status"])
                funds_stage = str(order_row["funds_stage"])

            ccy = str(order_row["settlement_currency"] or order_row["order_currency"])
            dec = int(order_row["currency_decimals"]) if order_row["currency_decimals"] is not None else resolve_currency_decimals(conn, ccy)

            cust_sum = sum((_d(r["customer_cash_delta"]) for r in lrows), ZERO)
            merch_sum = sum((_d(r["merchant_delta"]) for r in lrows), ZERO)
            plat_sum = sum((_d(r["platform_delta"]) for r in lrows), ZERO)
            agent_sum = sum((_d(r["agent_delta"]) for r in lrows), ZERO)
            rider_sum = sum((_d(r["rider_delta"]) for r in lrows), ZERO)
            tax_sum = sum((_d(r["tax_delta"]) for r in lrows), ZERO)

            tax_breakdown = (
                json.loads(order_row["tax_breakdown_json"])
                if order_row["tax_breakdown_json"] and status != "CREATED"
                else {}
            )

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": status,
                "funds_stage": funds_stage,
                "as_of": as_of_iso,
                "settlement_currency": ccy,
                "fx_rate_used": str(order_row["fx_rate_used"] or "1.0000"),
                "rule_id_used": order_row["rule_id_used"] if status != "CREATED" else None,
                "attribution": {
                    "store_id": store_id,
                    "merchant_id_at_occurrence": occ_merchant_id if status != "CREATED" else cur_merchant_id,
                    "agent_id_at_occurrence": occ_agent_id if status != "CREATED" else cur_agent_id,
                    "current_merchant_id": cur_merchant_id,
                    "current_agent_id": cur_agent_id,
                },
                "tax_breakdown": tax_breakdown,
                "net_splits": {
                    "customer_paid": fmt_money(cust_sum, dec),
                    "merchant_net": fmt_money(merch_sum, dec),
                    "platform_net": fmt_money(plat_sum, dec),
                    "agent_net": fmt_money(agent_sum, dec),
                    "rider_net": fmt_money(rider_sum, dec),
                    "tax_amount": fmt_money(tax_sum, dec),
                },
                "ledger_entries": [format_ledger_entry_row(r) for r in lrows],
            }
        finally:
            conn.close()
