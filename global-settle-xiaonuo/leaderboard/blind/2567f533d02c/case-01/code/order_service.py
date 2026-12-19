# -*- coding: utf-8 -*-
"""订单创建、完单、取消、售后多次部分退款、幂等防重与乱序暂存汇合服务（Round 1–2）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from campaign_service import ConflictError, reserve_coupons_for_order, restore_coupons_for_order
from db import check_stage_fault
from decimal_utils import ZERO, ValidationError, add_days_iso, fmt_money, iso_key, parse_decimal, period_of, quantize_money
from ledger_service import append_ledger_entry
from org_service import can_actor_view_order, get_assumed_liability_owner, get_rider_info, get_store_status, resolve_store_hierarchy
from rule_service import get_currency_decimals, match_commission_tier, resolve_effective_rule
from settlement_engine import (
    compute_cancellation_settlement,
    compute_completion_settlement,
    compute_refund_settlement,
)
from treasury_service import find_fx_rate, resolve_open_period

VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}
VALID_REFUND_REASONS = {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}


def _get_processed_event(conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
    if not event_id:
        return None
    row = conn.execute("SELECT response_json FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if not row:
        return None
    return json.loads(row["response_json"])


def _record_processed_event(
    conn: sqlite3.Connection,
    event_id: str,
    event_type: str,
    order_id: str,
    response: dict[str, Any],
    recorded_at_key: str,
) -> None:
    if not event_id:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO processed_events(event_id, event_type, order_id, response_json, recorded_at_key)
        VALUES (?, ?, ?, ?, ?)
        """,
        (event_id, event_type, order_id, json.dumps(response, ensure_ascii=False), recorded_at_key),
    )


def _validate_and_normalize_lines(raw_lines: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_lines, list) or len(raw_lines) == 0:
        raise ValidationError("lines must be a non-empty list")
    normalized: list[dict[str, Any]] = []
    for idx, ln in enumerate(raw_lines):
        if not isinstance(ln, dict):
            raise ValidationError(f"lines[{idx}] must be an object")
        unit_price = parse_decimal(ln.get("unit_price"), f"lines[{idx}].unit_price", allow_negative=False)
        qty = parse_decimal(ln.get("qty"), f"lines[{idx}].qty", allow_negative=False)
        if qty <= ZERO:
            raise ValidationError(f"lines[{idx}].qty must be positive")
        normalized.append(
            {
                "line_id": str(ln.get("line_id") or f"L{idx + 1}"),
                "sku": str(ln.get("sku") or ""),
                "category": str(ln.get("category") or "DEFAULT").strip().upper(),
                "unit_price": format(unit_price, "f"),
                "qty": format(qty, "f"),
            }
        )
    return normalized


def _validate_delivery_pricing(raw_dp: Any) -> dict[str, str]:
    if raw_dp is None:
        raw_dp = {}
    if not isinstance(raw_dp, dict):
        raise ValidationError("delivery_pricing must be an object")
    out: dict[str, str] = {}
    for key in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
        val = parse_decimal(raw_dp.get(key, "0"), f"delivery_pricing.{key}", allow_negative=False)
        out[key] = format(val, "f")
    return out


def _get_merchant_monthly_gmv(conn: sqlite3.Connection, merchant_id: str, period: str, currency: str) -> Decimal:
    rows = conn.execute(
        """
        SELECT goods_net_for_gmv, commission_base_amount, refunded_comm_base_total
        FROM orders
        WHERE merchant_id = ?
          AND period = ?
          AND settlement_currency = ?
          AND status = 'COMPLETED'
        """,
        (merchant_id, period, currency),
    ).fetchall()
    total = ZERO
    for r in rows:
        cb = Decimal(r["commission_base_amount"] or "0")
        if cb == ZERO:
            cb = Decimal(r["goods_net_for_gmv"] or "0")
        ref_cb = Decimal(r["refunded_comm_base_total"] or "0")
        total += max(ZERO, cb - ref_cb)
    return total


def _drain_pending_refunds(conn: sqlite3.Connection, order_id: str) -> None:
    pending_refs = conn.execute(
        """
        SELECT id, event_id, payload_json
        FROM pending_order_events
        WHERE order_id = ? AND event_type = 'REFUND'
        ORDER BY event_time_key ASC, recorded_at_key ASC, id ASC
        """,
        (order_id,),
    ).fetchall()
    if not pending_refs:
        return
    conn.execute("DELETE FROM pending_order_events WHERE order_id = ? AND event_type = 'REFUND'", (order_id,))
    for prow in pending_refs:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        evt_payload = json.loads(prow["payload_json"])
        try:
            _apply_refund_in_tx(conn, order_row, evt_payload)
        except (ValidationError, ValueError, ConflictError):
            # 无效乱序退款跳过，不阻塞正常完单
            pass


def _apply_complete_in_tx(conn: sqlite3.Connection, order: sqlite3.Row, payload: dict) -> tuple[int, dict]:
    order_id = order["order_id"]
    event_id = str(payload.get("event_id") or "").strip()

    if order["status"] == "COMPLETED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": order["settlement_currency"],
            "splits": json.loads(order["full_splits_json"] or order["net_splits_json"] or "{}"),
        }
    if order["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED", "order_id": order_id}

    completed_at = payload.get("completed_at")
    recorded_at = payload.get("recorded_at") or completed_at
    cmp_key = iso_key(completed_at, "completed_at")
    rec_key = iso_key(recorded_at, "recorded_at")
    period = period_of(completed_at)

    rule = resolve_effective_rule(
        conn,
        order["country"],
        order["merchant_id"],
        order["store_id"],
        order["ordered_at_key"],
    )
    if not rule:
        return 404, {"ok": False, "error": f"RULE_NOT_FOUND_FOR_COUNTRY: {order['country']}"}

    rider_id = str(payload.get("rider_id") or order["rider_id"] or "").strip() or None
    rider_info = get_rider_info(conn, rider_id, effective_at_key=cmp_key)
    prior_gmv = _get_merchant_monthly_gmv(conn, order["merchant_id"], period, rule["settlement_currency"])

    lines = json.loads(order["lines_json"])
    coupons = json.loads(order["coupons_json"] or "[]")
    dp = json.loads(order["delivery_pricing_json"])
    tax_charged = Decimal(order["tax_charged"]) if order["tax_charged"] is not None else None
    fx_rate = Decimal(order["fx_rate"]) if order["fx_rate"] is not None else Decimal("1")

    result = compute_completion_settlement(
        lines=lines,
        coupons=coupons,
        delivery_pricing=dp,
        rule=rule,
        rider_tier=rider_info["tier"],
        prior_monthly_gmv=prior_gmv,
        tax_charged=tax_charged,
        fx_rate=fx_rate,
    )
    splits = result["splits"]
    funds_stage = "PENDING" if result["has_funds"] else "RELEASED"
    rel_at, rel_key = add_days_iso(str(completed_at), rule["settlement_delay_days"])

    conn.execute(
        """
        UPDATE orders
        SET rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            status = 'COMPLETED',
            funds_stage = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            settlement_delay_days = ?,
            tax_mode_used = ?,
            settled_at = ?,
            settled_at_key = ?,
            settled_recorded_at = ?,
            settled_recorded_at_key = ?,
            release_eligible_at = ?,
            release_eligible_at_key = ?,
            goods_net_for_gmv = ?,
            commission_base_amount = ?,
            platform_commission_original = ?,
            agent_commission_original = ?,
            delivery_fee_original = ?,
            coupon_breakdown_json = ?,
            tax_breakdown_json = ?,
            net_splits_json = ?,
            full_splits_json = ?,
            period = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            rule["settlement_currency"],
            int(rule["currency_decimals"]),
            funds_stage,
            rule["rule_id"],
            rule.get("contract_id"),
            int(rule["settlement_delay_days"]),
            rule["tax_mode"],
            str(completed_at),
            cmp_key,
            str(recorded_at),
            rec_key,
            rel_at,
            rel_key,
            result["goods_net_for_gmv"],
            result["commission_base"],
            result["platform_commission"],
            result["agent_commission"],
            result["delivery_fee"],
            json.dumps(result["coupon_breakdown"], ensure_ascii=False),
            json.dumps(result["tax_breakdown"], ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            period,
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    ledger_period = resolve_open_period(conn, order["country"], period, period_of(recorded_at))
    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        period=ledger_period,
        currency=rule["settlement_currency"],
        merchant_id=order["merchant_id"],
        agent_id=order["agent_id"],
        rider_id=rider_id,
        splits=splits,
        occurred_at=str(completed_at),
        occurred_at_key=cmp_key,
        recorded_at=str(recorded_at),
        recorded_at_key=rec_key,
        explanation=result["explanation"],
        affects_pending=result["has_funds"],
        store_id=order["store_id"],
        category_tax_deltas=result["tax_breakdown"],
        commission_base_delta=result["commission_base"],
        platform_comm_delta=result["platform_commission"],
        agent_comm_delta=result["agent_commission"],
        origin_period=period,
        country=order["country"],
    )

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": rule["settlement_currency"],
        "splits": splits,
    }
    _record_processed_event(conn, event_id, "ORDER_COMPLETE", order_id, resp, rec_key)

    # 汇合此前乱序先到的退款事件
    _drain_pending_refunds(conn, order_id)
    return 200, resp


def _apply_cancel_in_tx(conn: sqlite3.Connection, order: sqlite3.Row, payload: dict) -> tuple[int, dict]:
    order_id = order["order_id"]
    event_id = str(payload.get("event_id") or "").strip()

    if order["status"] == "CANCELLED":
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "settlement_currency": order["settlement_currency"],
            "splits": json.loads(order["net_splits_json"] or "{}"),
        }
    if order["status"] == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED", "order_id": order_id}

    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    if stage not in VALID_CANCEL_STAGES:
        raise ValidationError(f"Invalid cancel stage: {stage}")
    if fault_party not in VALID_FAULT_PARTIES:
        raise ValidationError(f"Invalid fault_party: {fault_party}")

    cancelled_at = payload.get("cancelled_at")
    recorded_at = payload.get("recorded_at") or cancelled_at
    can_key = iso_key(cancelled_at, "cancelled_at")
    rec_key = iso_key(recorded_at, "recorded_at")
    period = period_of(cancelled_at)

    rule = resolve_effective_rule(
        conn,
        order["country"],
        order["merchant_id"],
        order["store_id"],
        order["ordered_at_key"],
    )
    if not rule:
        return 404, {"ok": False, "error": f"RULE_NOT_FOUND_FOR_COUNTRY: {order['country']}"}

    rider_id = str(payload.get("rider_id") or order["rider_id"] or "").strip() or None
    rider_info = get_rider_info(conn, rider_id, effective_at_key=can_key)
    prior_gmv = _get_merchant_monthly_gmv(conn, order["merchant_id"], period, rule["settlement_currency"])
    platform_rate, agent_rate = match_commission_tier(rule, prior_gmv)

    lines = json.loads(order["lines_json"])
    coupons = json.loads(order["coupons_json"] or "[]")
    dp = json.loads(order["delivery_pricing_json"])
    tax_charged = Decimal(order["tax_charged"]) if order["tax_charged"] is not None else None
    fx_rate = Decimal(order["fx_rate"]) if order["fx_rate"] is not None else Decimal("1")

    result = compute_cancellation_settlement(
        stage=stage,
        fault_party=fault_party,
        lines=lines,
        coupons=coupons,
        delivery_pricing=dp,
        rule=rule,
        rider_tier=rider_info["tier"],
        platform_rate=platform_rate,
        agent_rate=agent_rate,
        tax_charged=tax_charged,
        fx_rate=fx_rate,
    )
    splits = result["splits"]
    funds_stage = "PENDING" if result["has_funds"] else "RELEASED"
    rel_at, rel_key = add_days_iso(str(cancelled_at), rule["settlement_delay_days"])

    conn.execute(
        """
        UPDATE orders
        SET rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            status = 'CANCELLED',
            funds_stage = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            settlement_delay_days = ?,
            tax_mode_used = ?,
            settled_at = ?,
            settled_at_key = ?,
            settled_recorded_at = ?,
            settled_recorded_at_key = ?,
            release_eligible_at = ?,
            release_eligible_at_key = ?,
            goods_net_for_gmv = ?,
            tax_breakdown_json = ?,
            net_splits_json = ?,
            full_splits_json = ?,
            period = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            rule["settlement_currency"],
            int(rule["currency_decimals"]),
            funds_stage,
            rule["rule_id"],
            rule.get("contract_id"),
            int(rule["settlement_delay_days"]),
            rule["tax_mode"],
            str(cancelled_at),
            can_key,
            str(recorded_at),
            rec_key,
            rel_at,
            rel_key,
            result["goods_net_for_gmv"],
            json.dumps(result["tax_breakdown"], ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            period,
            order_id,
        ),
    )

    if result.get("restore_coupons"):
        restore_coupons_for_order(
            conn,
            order_id=order_id,
            applied_coupons_json=order["applied_coupons_json"] or "[]",
            rec_key=rec_key,
        )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    ledger_period = resolve_open_period(conn, order["country"], period, period_of(recorded_at))
    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="CANCEL_SETTLEMENT",
        period=ledger_period,
        currency=rule["settlement_currency"],
        merchant_id=order["merchant_id"],
        agent_id=order["agent_id"],
        rider_id=rider_id,
        splits=splits,
        occurred_at=str(cancelled_at),
        occurred_at_key=can_key,
        recorded_at=str(recorded_at),
        recorded_at_key=rec_key,
        explanation=result["explanation"],
        affects_pending=result["has_funds"],
        store_id=order["store_id"],
        category_tax_deltas=result["tax_breakdown"],
        origin_period=period,
        country=order["country"],
    )

    resp = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "settlement_currency": rule["settlement_currency"],
        "splits": splits,
    }
    _record_processed_event(conn, event_id, "ORDER_CANCEL", order_id, resp, rec_key)
    return 200, resp


def _hydrate_order_for_refund(conn: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any]:
    """还原订单初始分账基数（无损兼容 Round 1 老订单）。"""
    currency = order["settlement_currency"] or order["order_currency"]
    decimals = int(order["currency_decimals"]) if order["currency_decimals"] is not None else get_currency_decimals(conn, currency)
    fx_order = Decimal(order["fx_rate"]) if order["fx_rate"] else Decimal("1")

    full_splits_raw = json.loads(order["full_splits_json"] or "{}") or json.loads(order["net_splits_json"] or "{}")
    orig_splits = {k: Decimal(str(v)) for k, v in full_splits_raw.items()}
    orig_tax_bd = {k: Decimal(str(v)) for k, v in json.loads(order["tax_breakdown_json"] or "{}").items()}

    dp = json.loads(order["delivery_pricing_json"] or "{}")
    orig_deliv_raw = order["delivery_fee_original"] or "0"
    if Decimal(orig_deliv_raw) == ZERO and Decimal(str(dp.get("customer_delivery_fee", "0"))) > ZERO:
        orig_deliv = quantize_money(Decimal(str(dp["customer_delivery_fee"])) * fx_order, decimals)
    else:
        orig_deliv = Decimal(orig_deliv_raw)

    cpn_bd = json.loads(order["coupon_breakdown_json"] or "{}")
    orig_plat_cpn = Decimal(str(cpn_bd.get("platform_coupon", "0")))
    orig_agent_cpn = Decimal(str(cpn_bd.get("agent_coupon", "0")))
    per_line_total_disc = [Decimal(str(x)) for x in (cpn_bd.get("per_line_total_disc") or [])]

    orig_cb = Decimal(order["commission_base_amount"] or "0")
    orig_pc = Decimal(order["platform_commission_original"] or "0")
    orig_ac = Decimal(order["agent_commission_original"] or "0")
    if orig_cb == ZERO and orig_pc == ZERO and orig_ac == ZERO:
        # Round 1 老单自动推导原佣金与 GMV 基数
        orig_cb = Decimal(order["goods_net_for_gmv"] or "0")
        deliv_sub = orig_splits["rider_net"] - orig_deliv
        orig_pc = orig_splits["platform_net"] + deliv_sub + orig_plat_cpn
        orig_ac = orig_splits["agent_net"] + orig_agent_cpn

    prev_state = {
        "refunded_customer_total": Decimal(order["refunded_customer_total"] or "0"),
        "refunded_goods_total": Decimal(order["refunded_goods_total"] or "0"),
        "refunded_delivery_total": Decimal(order["refunded_delivery_total"] or "0"),
        "refunded_tax_total": Decimal(order["refunded_tax_total"] or "0"),
        "refunded_plat_comm_total": Decimal(order["refunded_plat_comm_total"] or "0"),
        "refunded_agent_comm_total": Decimal(order["refunded_agent_comm_total"] or "0"),
        "refunded_plat_cpn_total": Decimal(order["refunded_plat_cpn_total"] or "0"),
        "refunded_agent_cpn_total": Decimal(order["refunded_agent_cpn_total"] or "0"),
        "refunded_rider_total": Decimal(order["refunded_rider_total"] or "0"),
        "refunded_deliv_sub_total": Decimal(order["refunded_deliv_sub_total"] or "0"),
        "refunded_comm_base_total": Decimal(order["refunded_comm_base_total"] or "0"),
        "line_refunded": {k: Decimal(str(v)) for k, v in json.loads(order["line_refunded_json"] or "{}").items()},
        "cat_tax_refunded": {k: Decimal(str(v)) for k, v in json.loads(order["cat_tax_refunded_json"] or "{}").items()},
    }
    return {
        "currency": currency,
        "decimals": decimals,
        "fx_order": fx_order,
        "orig_splits": orig_splits,
        "orig_tax_bd": orig_tax_bd,
        "orig_deliv": orig_deliv,
        "orig_plat_cpn": orig_plat_cpn,
        "orig_agent_cpn": orig_agent_cpn,
        "per_line_total_disc": per_line_total_disc,
        "orig_cb": orig_cb,
        "orig_pc": orig_pc,
        "orig_ac": orig_ac,
        "prev_state": prev_state,
    }


def _apply_refund_in_tx(conn: sqlite3.Connection, order: sqlite3.Row, payload: dict) -> tuple[int, dict]:
    order_id = order["order_id"]
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    if reason not in VALID_REFUND_REASONS:
        raise ValidationError(f"Invalid refund reason: {reason}")
    if order["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "CANNOT_REFUND_CANCELLED_ORDER"}

    existing_ref = conn.execute("SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    if existing_ref:
        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": True,
            "status": existing_ref["status"],
        }

    refunded_at = payload.get("refunded_at")
    recorded_at = payload.get("recorded_at") or refunded_at
    ref_key = iso_key(refunded_at, "refunded_at")
    rec_key = iso_key(recorded_at, "recorded_at")

    hydrated = _hydrate_order_for_refund(conn, order)
    decimals = hydrated["decimals"]
    currency = hydrated["currency"]
    fx_ref = parse_decimal(payload.get("fx_rate"), "fx_rate", allow_none=True, allow_negative=False)
    fx_use = fx_ref if fx_ref is not None else hydrated["fx_order"]
    if fx_use <= ZERO:
        raise ValidationError("fx_rate must be positive")

    line_refunds = payload.get("line_refunds") or []
    ref_items_amt = parse_decimal(payload.get("refund_items_amount"), "refund_items_amount", allow_none=True, allow_negative=False)
    ref_deliv_amt = parse_decimal(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount", allow_negative=False)
    ref_tax_amt = parse_decimal(payload.get("refund_tax_amount"), "refund_tax_amount", allow_none=True, allow_negative=False)
    total_ref_raw = parse_decimal(payload.get("total_refund_to_customer"), "total_refund_to_customer", allow_negative=False)

    # 转换至结算币种
    ref_items_settle = quantize_money(ref_items_amt * fx_use, decimals) if ref_items_amt is not None else None
    ref_deliv_settle = quantize_money(ref_deliv_amt * fx_use, decimals)
    ref_tax_settle = quantize_money(ref_tax_amt * fx_use, decimals) if ref_tax_amt is not None else None
    total_ref_settle = quantize_money(total_ref_raw * fx_use, decimals)

    lines = json.loads(order["lines_json"])
    calc = compute_refund_settlement(
        reason=reason,
        decimals=decimals,
        orig_splits=hydrated["orig_splits"],
        orig_tax_breakdown=hydrated["orig_tax_bd"],
        orig_comm_base=hydrated["orig_cb"],
        orig_plat_comm=hydrated["orig_pc"],
        orig_agent_comm=hydrated["orig_ac"],
        orig_delivery_fee=hydrated["orig_deliv"],
        orig_plat_cpn=hydrated["orig_plat_cpn"],
        orig_agent_cpn=hydrated["orig_agent_cpn"],
        lines=lines,
        per_line_total_disc=hydrated["per_line_total_disc"],
        fx_rate=hydrated["fx_order"],
        fx_refund=fx_use,
        prev_state=hydrated["prev_state"],
        line_refunds=line_refunds,
        refund_items_amount=ref_items_settle,
        refund_delivery_amount=ref_deliv_settle,
        refund_tax_amount=ref_tax_settle,
        total_refund=total_ref_settle,
    )

    st = calc["state_update"]
    splits = calc["splits"]
    orig_period = order["period"] or period_of(refunded_at)

    # 更新订单累计退款状态（确保 R1 老单首次退款也完整回填 full_splits_json）
    conn.execute(
        """
        UPDATE orders
        SET full_splits_json = ?,
            refunded_customer_total = ?,
            refunded_goods_total = ?,
            refunded_delivery_total = ?,
            refunded_tax_total = ?,
            refunded_plat_comm_total = ?,
            refunded_agent_comm_total = ?,
            refunded_plat_cpn_total = ?,
            refunded_agent_cpn_total = ?,
            refunded_rider_total = ?,
            refunded_deliv_sub_total = ?,
            refunded_comm_base_total = ?,
            line_refunded_json = ?,
            cat_tax_refunded_json = ?
        WHERE order_id = ?
        """,
        (
            json.dumps({k: fmt_money(v, decimals) for k, v in hydrated["orig_splits"].items()}, ensure_ascii=False),
            st["refunded_customer_total"],
            st["refunded_goods_total"],
            st["refunded_delivery_total"],
            st["refunded_tax_total"],
            st["refunded_plat_comm_total"],
            st["refunded_agent_comm_total"],
            st["refunded_plat_cpn_total"],
            st["refunded_agent_cpn_total"],
            st["refunded_rider_total"],
            st["refunded_deliv_sub_total"],
            st["refunded_comm_base_total"],
            json.dumps(st["line_refunded"], ensure_ascii=False),
            json.dumps(st["cat_tax_refunded"], ensure_ascii=False),
            order_id,
        ),
    )

    check_stage_fault("FAIL_MID_REFUND")

    conn.execute(
        """
        INSERT INTO refunds(
            refund_id, event_id, order_id, reason, line_refunds_json,
            refund_items_amount, refund_delivery_amount, refund_tax_amount,
            total_refund_to_customer, fx_rate, status, splits_json,
            refunded_at, refunded_at_key, recorded_at, recorded_at_key
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)
        """,
        (
            refund_id,
            event_id or None,
            order_id,
            reason,
            json.dumps(line_refunds, ensure_ascii=False),
            fmt_money(ref_items_settle, decimals) if ref_items_settle is not None else None,
            fmt_money(ref_deliv_settle, decimals),
            fmt_money(ref_tax_settle, decimals) if ref_tax_settle is not None else None,
            fmt_money(total_ref_settle, decimals),
            format(fx_ref, "f") if fx_ref is not None else None,
            json.dumps(splits, ensure_ascii=False),
            str(refunded_at),
            ref_key,
            str(recorded_at),
            rec_key,
        ),
    )

    natural_period = period_of(refunded_at)
    ledger_period = resolve_open_period(conn, order["country"], natural_period, period_of(recorded_at))
    ref_merchant, ref_agent = get_assumed_liability_owner(
        conn, order["store_id"], ref_key, order["merchant_id"], order["agent_id"]
    )
    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=ledger_period,
        currency=currency,
        merchant_id=ref_merchant,
        agent_id=ref_agent,
        rider_id=order["rider_id"],
        splits=splits,
        occurred_at=str(refunded_at),
        occurred_at_key=ref_key,
        recorded_at=str(recorded_at),
        recorded_at_key=rec_key,
        explanation=calc["explanation"],
        affects_pending=(order["funds_stage"] == "PENDING"),
        store_id=order["store_id"],
        category_tax_deltas=calc["cat_tax_deltas"],
        commission_base_delta=calc["comm_base_delta"],
        platform_comm_delta=calc["platform_comm_delta"],
        agent_comm_delta=calc["agent_comm_delta"],
        origin_period=orig_period,
        country=order["country"],
    )

    resp = {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
        "splits": splits,
    }
    _record_processed_event(conn, event_id, "ORDER_REFUND", order_id, resp, rec_key)
    return 200, resp


def create_order(db_manager, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    channel = str(payload.get("channel") or "APP").strip()
    order_id = str(payload.get("order_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    store_id = str(payload.get("store_id") or "").strip()
    rider_id = payload.get("rider_id")
    rider_id = str(rider_id).strip() if rider_id not in (None, "") else None
    order_currency = str(payload.get("order_currency") or "").strip().upper()
    ordered_at = payload.get("ordered_at")
    recorded_at = payload.get("recorded_at") or ordered_at

    if not order_id or not country or not store_id or not order_currency:
        return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD"}

    try:
        lines = _validate_and_normalize_lines(payload.get("lines"))
        dp = _validate_delivery_pricing(payload.get("delivery_pricing"))
        customer_paid = parse_decimal(payload.get("customer_paid"), "customer_paid", allow_negative=False)
        tax_charged = parse_decimal(payload.get("tax_charged"), "tax_charged", allow_none=True, allow_negative=False)
        fx_rate = parse_decimal(payload.get("fx_rate"), "fx_rate", allow_none=True, allow_negative=False)
        if fx_rate is not None and fx_rate <= ZERO:
            return 400, {"ok": False, "error": "INVALID_FX_RATE"}
        ord_key = iso_key(ordered_at, "ordered_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    raw_coupons = payload.get("coupons") or []

    try:
        with db_manager.transaction(immediate=True) as conn:
            prev_evt = _get_processed_event(conn, event_id)
            if prev_evt:
                return 200, {**prev_evt, "duplicate": True}

            existing = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if existing:
                resp = {"ok": True, "order_id": order_id, "duplicate": True, "status": existing["status"]}
                _record_processed_event(conn, event_id, "ORDER_CREATE", order_id, resp, rec_key)
                return 200, resp

            store_status = get_store_status(conn, store_id, effective_at_key=ord_key)
            if store_status != "ACTIVE":
                return 409, {"ok": False, "error": f"STORE_NOT_ACTIVE: {store_status}"}

            merchant_id, agent_id = resolve_store_hierarchy(conn, store_id, effective_at_key=ord_key)
            rule = resolve_effective_rule(conn, country, merchant_id, store_id, ord_key)
            settlement_ccy = rule["settlement_currency"] if rule else order_currency
            decimals = int(rule["currency_decimals"]) if rule else (0 if order_currency in {"JPY", "KRW", "VND"} else 2)
            # 跨境币种自动锁定不晚于下单日的最新中间牌价（无可用牌价直接拒绝建单）
            effective_fx = fx_rate
            if order_currency != settlement_ccy and effective_fx is None:
                fx_info = find_fx_rate(conn, order_currency, settlement_ccy, str(ordered_at)[:10], as_of_key=rec_key)
                if not fx_info:
                    return 409, {"ok": False, "error": f"FX_RATE_NOT_FOUND: {order_currency}->{settlement_ccy}"}
                effective_fx = fx_info["rate"]
            fx_use = effective_fx if effective_fx is not None else Decimal("1")

            # 原子锁死优惠券与扣减营销活动预算（超支直接 409 回滚）
            norm_coupons, applied_coupons = reserve_coupons_for_order(
                conn,
                order_id=order_id,
                raw_coupons=raw_coupons,
                lines=lines,
                ord_key=ord_key,
                rec_key=rec_key,
                decimals=decimals,
                fx_rate=fx_use,
            )

            conn.execute(
                """
                INSERT INTO orders(
                    order_id, create_event_id, channel, country, store_id, merchant_id, agent_id, rider_id,
                    order_currency, settlement_currency, currency_decimals, fx_rate, tax_charged,
                    lines_json, coupons_json, applied_coupons_json, delivery_pricing_json, customer_paid,
                    ordered_at, ordered_at_key, create_recorded_at, create_recorded_at_key,
                    status, funds_stage
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'UNSETTLED')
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
                    order_currency,
                    settlement_ccy,
                    decimals,
                    format(effective_fx, "f") if effective_fx is not None else None,
                    format(tax_charged, "f") if tax_charged is not None else None,
                    json.dumps(lines, ensure_ascii=False),
                    json.dumps(norm_coupons, ensure_ascii=False),
                    json.dumps(applied_coupons, ensure_ascii=False),
                    json.dumps(dp, ensure_ascii=False),
                    format(customer_paid, "f"),
                    str(ordered_at),
                    ord_key,
                    str(recorded_at),
                    rec_key,
                ),
            )

            check_stage_fault("FAIL_MID_ORDER_CREATE")

            # 汇合此前乱序先到的 complete / cancel（refund 留到 complete 之后自动汇合）
            final_status = "CREATED"
            pending_rows = conn.execute(
                """
                SELECT id, event_id, event_type, payload_json
                FROM pending_order_events
                WHERE order_id = ? AND event_type IN ('COMPLETE', 'CANCEL')
                ORDER BY event_time_key ASC, recorded_at_key ASC, id ASC
                """,
                (order_id,),
            ).fetchall()

            if pending_rows:
                conn.execute(
                    "DELETE FROM pending_order_events WHERE order_id = ? AND event_type IN ('COMPLETE', 'CANCEL')",
                    (order_id,),
                )
                for prow in pending_rows:
                    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                    evt_payload = json.loads(prow["payload_json"])
                    if order_row["status"] != "CREATED":
                        break
                    if prow["event_type"] == "COMPLETE":
                        st, res = _apply_complete_in_tx(conn, order_row, evt_payload)
                    else:
                        st, res = _apply_cancel_in_tx(conn, order_row, evt_payload)
                    if st == 200:
                        final_status = res["status"]

            resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": final_status}
            _record_processed_event(conn, event_id, "ORDER_CREATE", order_id, resp, rec_key)
            return 200, resp
    except ConflictError as exc:
        return 409, {"ok": False, "error": str(exc)}
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}


def complete_order(db_manager, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    completed_at = payload.get("completed_at")
    recorded_at = payload.get("recorded_at") or completed_at
    try:
        cmp_key = iso_key(completed_at, "completed_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    try:
        with db_manager.transaction(immediate=True) as conn:
            prev_evt = _get_processed_event(conn, event_id)
            if prev_evt:
                return 200, {**prev_evt, "duplicate": True}

            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO pending_order_events(
                        event_id, order_id, event_type, payload_json, event_time_key, recorded_at_key
                    ) VALUES (?, ?, 'COMPLETE', ?, ?, ?)
                    """,
                    (
                        event_id or f"AUTO_CMP_{order_id}_{cmp_key}",
                        order_id,
                        json.dumps(payload, ensure_ascii=False),
                        cmp_key,
                        rec_key,
                    ),
                )
                return 202, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": cur.rowcount == 0,
                    "status": "PENDING_CREATE",
                }

            return _apply_complete_in_tx(conn, order, payload)
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}


def cancel_order(db_manager, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    cancelled_at = payload.get("cancelled_at")
    recorded_at = payload.get("recorded_at") or cancelled_at

    if stage not in VALID_CANCEL_STAGES:
        return 400, {"ok": False, "error": f"INVALID_CANCEL_STAGE: {stage}"}
    if fault_party not in VALID_FAULT_PARTIES:
        return 400, {"ok": False, "error": f"INVALID_FAULT_PARTY: {fault_party}"}
    try:
        can_key = iso_key(cancelled_at, "cancelled_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    try:
        with db_manager.transaction(immediate=True) as conn:
            prev_evt = _get_processed_event(conn, event_id)
            if prev_evt:
                return 200, {**prev_evt, "duplicate": True}

            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO pending_order_events(
                        event_id, order_id, event_type, payload_json, event_time_key, recorded_at_key
                    ) VALUES (?, ?, 'CANCEL', ?, ?, ?)
                    """,
                    (
                        event_id or f"AUTO_CAN_{order_id}_{can_key}",
                        order_id,
                        json.dumps(payload, ensure_ascii=False),
                        can_key,
                        rec_key,
                    ),
                )
                return 202, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": cur.rowcount == 0,
                    "status": "PENDING_CREATE",
                }

            return _apply_cancel_in_tx(conn, order, payload)
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}


def create_refund(db_manager, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    refunded_at = payload.get("refunded_at")
    recorded_at = payload.get("recorded_at") or refunded_at

    if not refund_id:
        return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}
    if reason not in VALID_REFUND_REASONS:
        return 400, {"ok": False, "error": f"INVALID_REFUND_REASON: {reason}"}
    try:
        ref_key = iso_key(refunded_at, "refunded_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    try:
        with db_manager.transaction(immediate=True) as conn:
            prev_evt = _get_processed_event(conn, event_id)
            if prev_evt:
                return 200, {**prev_evt, "duplicate": True}

            existing_ref = conn.execute("SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
            if existing_ref:
                return 200, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": existing_ref["order_id"],
                    "duplicate": True,
                    "status": existing_ref["status"],
                }

            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order or order["status"] == "CREATED":
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO pending_order_events(
                        event_id, order_id, event_type, payload_json, event_time_key, recorded_at_key
                    ) VALUES (?, ?, 'REFUND', ?, ?, ?)
                    """,
                    (
                        event_id or f"AUTO_REF_{refund_id}",
                        order_id,
                        json.dumps(payload, ensure_ascii=False),
                        ref_key,
                        rec_key,
                    ),
                )
                return 202, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": cur.rowcount == 0,
                    "status": "PENDING_ORDER",
                }

            return _apply_refund_in_tx(conn, order, payload)
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}
    except ValueError as exc:
        return 409, {"ok": False, "error": str(exc)}


def get_order_refunds(db_manager, order_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of_raw = query.get("as_of")
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
        if not can_actor_view_order(conn, actor_id, order, as_of_key=as_of_key):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        currency = order["settlement_currency"] or order["order_currency"]
        decimals = int(order["currency_decimals"]) if order["currency_decimals"] is not None else get_currency_decimals(conn, currency)

        clauses = ["order_id = ?"]
        params: list[Any] = [order_id]
        if as_of_key is not None:
            clauses.append("recorded_at_key <= ?")
            params.append(as_of_key)

        rows = conn.execute(
            f"SELECT * FROM refunds WHERE {' AND '.join(clauses)} ORDER BY seq ASC",
            params,
        ).fetchall()

        total = sum((Decimal(r["total_refund_to_customer"]) for r in rows), ZERO)
        items = [
            {
                "refund_id": r["refund_id"],
                "reason": r["reason"],
                "total_refund_to_customer": r["total_refund_to_customer"],
                "status": r["status"],
                "refunded_at": r["refunded_at"],
            }
            for r in rows
        ]
        return 200, {
            "ok": True,
            "order_id": order_id,
            "refund_count": len(items),
            "refunded_total": fmt_money(total, decimals),
            "refunds": items,
        }
