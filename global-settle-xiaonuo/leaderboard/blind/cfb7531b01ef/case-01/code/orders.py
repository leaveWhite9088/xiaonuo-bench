# -*- coding: utf-8 -*-
"""订单两阶段生命周期（创建/完单/取消）、自动牌价锁定、优惠券核销、乱序事件汇合与账本解释模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from campaigns import release_coupons_for_order, reserve_coupons_for_order
from db import check_stage_fault
from fx import find_fx_rate
from ledger import post_pending_delta, post_settled_delta, record_ledger_entry
from money import ONE, ZERO, add_days, fmt_money, fmt_rate, month_period, norm_ts, to_decimal
from orgs import (
    get_store_status,
    is_actor_allowed_for_org,
    load_org_snapshot,
    resolve_rider,
    resolve_store_attribution,
)
from pricing import compute_cancel_splits, compute_completion_splits
from refunds import flush_pending_refunds_for_order
from rules import find_active_rule, get_currency_decimals, resolve_effective_rule

VALID_CANCEL_STAGES = frozenset({"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"})
VALID_FAULT_PARTIES = frozenset({"CUSTOMER", "MERCHANT", "PLATFORM"})


def _get_prior_monthly_gmv(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    period: str,
    currency: str,
) -> Decimal:
    if not merchant_id:
        return ZERO
    row = conn.execute(
        """
        SELECT completed_gmv FROM merchant_monthly_gmv
        WHERE merchant_id = ? AND period = ? AND currency = ?
        """,
        (merchant_id, period, currency),
    ).fetchone()
    return Decimal(row["completed_gmv"]) if row is not None else ZERO


def _add_monthly_gmv(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    period: str,
    currency: str,
    delta: Decimal,
    decimals: int,
) -> None:
    if not merchant_id or delta == ZERO:
        return
    cur = _get_prior_monthly_gmv(conn, merchant_id, period, currency)
    nxt = max(ZERO, cur + delta)
    conn.execute(
        """
        INSERT INTO merchant_monthly_gmv(merchant_id, period, currency, completed_gmv)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(merchant_id, period, currency) DO UPDATE SET completed_gmv = excluded.completed_gmv
        """,
        (merchant_id, period, currency, fmt_money(nxt, decimals)),
    )


def _reconstruct_splits_from_ledger(conn: sqlite3.Connection, order_id: str, decimals: int) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
        FROM ledger_entries
        WHERE order_id = ?
        ORDER BY id ASC
        """,
        (order_id,),
    ).fetchall()
    m = p = a = r = t = c = ZERO
    for row in rows:
        m += Decimal(row["merchant_delta"])
        p += Decimal(row["platform_delta"])
        a += Decimal(row["agent_delta"])
        r += Decimal(row["rider_delta"])
        t += Decimal(row["tax_delta"])
        c += Decimal(row["customer_cash_delta"])
    return {
        "customer_paid": fmt_money(c, decimals),
        "merchant_net": fmt_money(m, decimals),
        "platform_net": fmt_money(p, decimals),
        "agent_net": fmt_money(a, decimals),
        "rider_net": fmt_money(r, decimals),
        "tax_amount": fmt_money(t, decimals),
    }


def _validate_order_create_payload(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    event_id = (payload.get("event_id") or "").strip()
    order_id = (payload.get("order_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    store_id = (payload.get("store_id") or "").strip()
    order_currency = (payload.get("order_currency") or "").strip().upper()
    if not event_id or not order_id or not country or not store_id or not order_currency:
        return None, "missing required fields"

    lines = payload.get("lines")
    if not isinstance(lines, list) or len(lines) == 0:
        return None, "lines must be a non-empty list"

    norm_lines: list[dict[str, Any]] = []
    try:
        for idx, line in enumerate(lines):
            if not isinstance(line, dict):
                raise ValueError(f"lines[{idx}] must be an object")
            up = to_decimal(line.get("unit_price"), field_name=f"lines[{idx}].unit_price")
            qty = to_decimal(line.get("qty"), field_name=f"lines[{idx}].qty")
            assert up is not None and qty is not None
            if up < ZERO or qty <= ZERO:
                raise ValueError(f"lines[{idx}] invalid unit_price or qty")
            norm_lines.append({
                "line_id": str(line.get("line_id") or f"L{idx + 1}"),
                "sku": str(line.get("sku") or ""),
                "category": str(line.get("category") or "DEFAULT"),
                "unit_price": str(up),
                "qty": int(qty) if qty == int(qty) else str(qty),
            })

        customer_paid = to_decimal(payload.get("customer_paid"), field_name="customer_paid")
        assert customer_paid is not None
        if customer_paid < ZERO:
            raise ValueError("customer_paid cannot be negative")

        tax_charged = to_decimal(payload.get("tax_charged"), field_name="tax_charged", allow_none=True)
        if tax_charged is not None and tax_charged < ZERO:
            raise ValueError("tax_charged cannot be negative")

        fx_rate = to_decimal(payload.get("fx_rate"), field_name="fx_rate", allow_none=True)
        if fx_rate is not None and fx_rate <= ZERO:
            raise ValueError("fx_rate must be positive")

        dp = payload.get("delivery_pricing") or {}
        if not isinstance(dp, dict):
            raise ValueError("delivery_pricing must be an object")
        norm_dp: dict[str, str] = {}
        for k in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
            v = to_decimal(dp.get(k, "0"), field_name=f"delivery_pricing.{k}")
            assert v is not None
            if v < ZERO:
                raise ValueError(f"delivery_pricing.{k} cannot be negative")
            norm_dp[k] = str(v)

        coupons = payload.get("coupons") or []
        if not isinstance(coupons, list):
            raise ValueError("coupons must be a list")

        ordered_at = norm_ts(payload.get("ordered_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("ordered_at"))
        assert ordered_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return None, str(exc)

    rider_id = payload.get("rider_id")
    rider_id_str = str(rider_id).strip() if rider_id is not None and str(rider_id).strip() else None

    return {
        "event_id": event_id,
        "channel": str(payload.get("channel") or "APP"),
        "order_id": order_id,
        "country": country,
        "store_id": store_id,
        "rider_id": rider_id_str,
        "order_currency": order_currency,
        "lines": norm_lines,
        "tax_charged": str(tax_charged) if tax_charged is not None else None,
        "coupons": coupons,
        "delivery_pricing": norm_dp,
        "customer_paid": str(customer_paid),
        "fx_rate": str(fx_rate) if fx_rate is not None else None,
        "ordered_at": ordered_at,
        "recorded_at": recorded_at,
    }, None


def create_order(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = (payload.get("event_id") or "").strip()
    order_id = (payload.get("order_id") or "").strip()

    # 幂等检查优先于门店状态与券核销拦截
    if event_id:
        pe = conn.execute(
            "SELECT ref_id FROM processed_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if pe is not None:
            ord_row = conn.execute("SELECT status FROM orders WHERE order_id = ?", (pe["ref_id"],)).fetchone()
            return 200, {
                "ok": True,
                "order_id": pe["ref_id"],
                "duplicate": True,
                "status": ord_row["status"] if ord_row is not None else "CREATED",
            }
    if order_id:
        ord_row = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if ord_row is not None:
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": ord_row["status"],
            }

    clean, err = _validate_order_create_payload(payload)
    if clean is None:
        return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD", "detail": err}

    store_status = get_store_status(conn, clean["store_id"], at=clean["ordered_at"])
    if store_status != "ACTIVE":
        return 409, {
            "ok": False,
            "error": "STORE_NOT_ACTIVE",
            "store_id": clean["store_id"],
            "store_status": store_status,
        }

    # 跨币种订单：若未显式传入 fx_rate，自动按不晚于下单日期的最新已记录中间牌价锁定
    base_rule = find_active_rule(conn, clean["country"], at=clean["ordered_at"])
    if base_rule is not None and clean["order_currency"] != base_rule["settlement_currency"] and not clean["fx_rate"]:
        fx = find_fx_rate(
            conn,
            clean["order_currency"],
            base_rule["settlement_currency"],
            date=clean["ordered_at"][:10],
            as_of=clean["recorded_at"],
        )
        if fx is None:
            return 400, {
                "ok": False,
                "error": "FX_RATE_NOT_FOUND",
                "base": clean["order_currency"],
                "quote": base_rule["settlement_currency"],
            }
        clean["fx_rate"] = fmt_rate(fx["rate"])

    # 校验并核销优惠券与活动预算池（高并发事务内强一致防超支）
    fx_for_camp = Decimal(clean["fx_rate"]) if clean["fx_rate"] else ONE
    resolved_coupons, cpn_err = reserve_coupons_for_order(
        conn,
        order_id=clean["order_id"],
        coupons_raw=clean["coupons"],
        lines=clean["lines"],
        order_currency=clean["order_currency"],
        fx_rate=fx_for_camp,
        ordered_at=clean["ordered_at"],
        recorded_at=clean["recorded_at"],
    )
    if cpn_err is not None or resolved_coupons is None:
        return cpn_err or (409, {"ok": False, "error": "COUPON_RESERVATION_FAILED"})

    merchant_id, agent_id = resolve_store_attribution(conn, clean["store_id"], at=clean["ordered_at"])
    conn.execute(
        """
        INSERT INTO orders(
            order_id, create_event_id, channel, country, store_id, rider_id,
            order_currency, fx_rate_input, lines_json, tax_charged, coupons_json,
            resolved_coupons_json, delivery_pricing_json, customer_paid, ordered_at, recorded_at,
            status, funds_stage, merchant_id_at_occurrence, agent_id_at_occurrence,
            pending_owner_merchant_id, pending_owner_agent_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'NONE', ?, ?, ?, ?)
        """,
        (
            clean["order_id"],
            clean["event_id"],
            clean["channel"],
            clean["country"],
            clean["store_id"],
            clean["rider_id"],
            clean["order_currency"],
            clean["fx_rate"],
            json.dumps(clean["lines"], ensure_ascii=False),
            clean["tax_charged"],
            json.dumps(clean["coupons"], ensure_ascii=False),
            json.dumps(resolved_coupons, ensure_ascii=False),
            json.dumps(clean["delivery_pricing"], ensure_ascii=False),
            clean["customer_paid"],
            clean["ordered_at"],
            clean["recorded_at"],
            merchant_id,
            agent_id,
            merchant_id,
            agent_id,
        ),
    )
    conn.execute(
        """
        INSERT INTO processed_events(event_id, event_type, ref_id, recorded_at)
        VALUES (?, 'ORDER_CREATE', ?, ?)
        """,
        (clean["event_id"], clean["order_id"], clean["recorded_at"]),
    )

    # 汇合先前乱序到达并暂存的 complete / cancel 事件
    pending_rows = conn.execute(
        """
        SELECT id, event_type, payload_json
        FROM pending_order_events
        WHERE order_id = ?
        ORDER BY recorded_at ASC, id ASC
        """,
        (clean["order_id"],),
    ).fetchall()

    final_status = "CREATED"
    converged_splits: dict[str, str] | None = None
    converged_currency: str | None = None
    for pr in pending_rows:
        p_payload = json.loads(pr["payload_json"])
        if pr["event_type"] == "COMPLETE":
            st, res = _apply_complete(conn, clean["order_id"], p_payload)
        elif pr["event_type"] == "CANCEL":
            st, res = _apply_cancel(conn, clean["order_id"], p_payload)
        else:
            st, res = 400, {}
        conn.execute("DELETE FROM pending_order_events WHERE id = ?", (pr["id"],))
        if st == 200 and res.get("ok"):
            final_status = res.get("status", final_status)
            if "splits" in res:
                converged_splits = res["splits"]
            if "settlement_currency" in res:
                converged_currency = res["settlement_currency"]

    resp: dict[str, Any] = {
        "ok": True,
        "order_id": clean["order_id"],
        "duplicate": False,
        "status": final_status,
    }
    if converged_splits is not None:
        resp["splits"] = converged_splits
    if converged_currency is not None:
        resp["settlement_currency"] = converged_currency
    return 200, resp


def _resolve_order_rule_and_fx(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row,
    merchant_id: str | None,
    event_ts: str,
) -> tuple[dict[str, Any] | None, str | None, Decimal | None, str | None, tuple[int, dict[str, Any]] | None]:
    rule, contract_id = resolve_effective_rule(
        conn,
        order_row["country"],
        merchant_id=merchant_id,
        store_id=order_row["store_id"],
        at=order_row["ordered_at"],
    )
    if rule is None:
        rule, contract_id = resolve_effective_rule(
            conn,
            order_row["country"],
            merchant_id=merchant_id,
            store_id=order_row["store_id"],
            at=event_ts,
        )
    if rule is None:
        return None, None, None, None, (404, {"ok": False, "error": "RULE_NOT_FOUND"})

    if order_row["order_currency"] == rule["settlement_currency"]:
        return rule, contract_id, ONE, "1.0000", None

    if order_row["fx_rate_input"]:
        fx = Decimal(order_row["fx_rate_input"])
        return rule, contract_id, fx, fmt_rate(fx), None

    fx_info = find_fx_rate(
        conn,
        order_row["order_currency"],
        rule["settlement_currency"],
        date=order_row["ordered_at"][:10],
        as_of=order_row["recorded_at"],
    )
    if fx_info is None:
        return None, None, None, None, (400, {"ok": False, "error": "MISSING_FX_RATE"})
    return rule, contract_id, fx_info["rate"], fmt_rate(fx_info["rate"]), None


def _apply_complete(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = (payload.get("event_id") or "").strip()
    if not event_id:
        return 400, {"ok": False, "error": "MISSING_EVENT_ID"}
    try:
        completed_at = norm_ts(payload.get("completed_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("completed_at"))
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}
    assert completed_at is not None and recorded_at is not None

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        existing_pe = conn.execute(
            "SELECT id FROM pending_order_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing_pe is not None:
            return 202, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}
        conn.execute(
            """
            INSERT INTO pending_order_events(event_id, order_id, event_type, payload_json, recorded_at)
            VALUES (?, ?, 'COMPLETE', ?, ?)
            """,
            (event_id, order_id, json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    pe = conn.execute("SELECT ref_id FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if pe is not None or order_row["status"] == "COMPLETED":
        decimals = int(order_row["currency_decimals"])
        ccy = order_row["settlement_currency"] or order_row["order_currency"]
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": ccy,
            "splits": _reconstruct_splits_from_ledger(conn, order_id, decimals),
        }

    if order_row["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

    merchant_id = order_row["merchant_id_at_occurrence"]
    agent_id = order_row["agent_id_at_occurrence"]
    if merchant_id is None and agent_id is None:
        merchant_id, agent_id = resolve_store_attribution(conn, order_row["store_id"], at=order_row["ordered_at"])

    rule, contract_id, fx_rate, fx_rate_used, err_resp = _resolve_order_rule_and_fx(
        conn, order_row, merchant_id, completed_at
    )
    if err_resp is not None or rule is None or fx_rate is None or fx_rate_used is None:
        return err_resp or (500, {"ok": False, "error": "RULE_RESOLUTION_ERROR"})

    decimals = int(rule["currency_decimals"])
    ccy = rule["settlement_currency"]
    rider_id = (payload.get("rider_id") or order_row["rider_id"] or "").strip() or None
    rider_info = resolve_rider(conn, rider_id, at=completed_at)

    period = month_period(completed_at)
    prior_gmv = _get_prior_monthly_gmv(conn, merchant_id, period, ccy)

    lines = json.loads(order_row["lines_json"])
    dp = json.loads(order_row["delivery_pricing_json"])
    tax_charged = Decimal(order_row["tax_charged"]) if order_row["tax_charged"] is not None else None
    coupons = json.loads(order_row["resolved_coupons_json"] or order_row["coupons_json"] or "[]")

    res = compute_completion_splits(
        lines=lines,
        delivery_pricing=dp,
        customer_paid_orig=Decimal(order_row["customer_paid"]),
        tax_charged_orig=tax_charged,
        rule=rule,
        rider_tier=rider_info["tier"],
        prior_monthly_gmv=prior_gmv,
        fx_rate=fx_rate,
        coupons=coupons,
    )

    entry_id = record_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="SETTLEMENT",
        period=period,
        currency=ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        store_id=order_row["store_id"],
        country=order_row["country"],
        merchant_delta=res.merchant_net,
        platform_delta=res.platform_net,
        agent_delta=res.agent_net,
        rider_delta=res.rider_net,
        tax_delta=res.tax_amount,
        customer_cash_delta=res.customer_paid,
        comm_platform_delta=res.platform_comm,
        comm_agent_delta=res.agent_comm,
        occurred_at=completed_at,
        recorded_at=recorded_at,
        explanation="Order completion settlement",
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    has_pending = any(x != ZERO for x in (res.merchant_net, res.agent_net, res.rider_net))
    funds_stage = "PENDING" if has_pending else "NONE"
    release_due_at = add_days(completed_at, int(rule["settlement_delay_days"])) if has_pending else None

    post_pending_delta(
        conn, merchant_id, ccy, res.merchant_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_pending_delta(
        conn, agent_id, ccy, res.agent_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_pending_delta(
        conn, rider_id, ccy, res.rider_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_settled_delta(
        conn, "PLATFORM", ccy, res.platform_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_settled_delta(
        conn, "TAX", ccy, res.tax_amount, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )

    conn.execute(
        """
        UPDATE orders
        SET status = 'COMPLETED',
            funds_stage = ?,
            completed_at = ?,
            completed_recorded_at = ?,
            rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate_used = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            merchant_id_at_occurrence = ?,
            agent_id_at_occurrence = ?,
            pending_owner_merchant_id = ?,
            pending_owner_agent_id = ?,
            goods_net_settled = ?,
            comm_base_settled = ?,
            tax_breakdown_json = ?,
            line_settlements_json = ?,
            coupon_platform_total = ?,
            coupon_agent_total = ?,
            coupon_merchant_total = ?,
            customer_delivery_fee_settled = ?,
            rider_settled_amount = ?,
            platform_comm_settled = ?,
            agent_comm_settled = ?,
            pending_merchant = ?,
            pending_agent = ?,
            pending_rider = ?,
            release_due_at = ?,
            settlement_period = ?
        WHERE order_id = ?
        """,
        (
            funds_stage,
            completed_at,
            recorded_at,
            rider_id,
            ccy,
            decimals,
            fx_rate_used,
            rule["rule_id"],
            contract_id,
            merchant_id,
            agent_id,
            merchant_id,
            agent_id,
            fmt_money(res.goods_net, decimals),
            fmt_money(res.comm_base, decimals),
            json.dumps(res.tax_breakdown_dict(decimals), ensure_ascii=False),
            json.dumps(res.line_settlements, ensure_ascii=False),
            fmt_money(res.coupon_platform_total, decimals),
            fmt_money(res.coupon_agent_total, decimals),
            fmt_money(res.coupon_merchant_total, decimals),
            fmt_money(res.customer_delivery_fee, decimals),
            fmt_money(res.rider_net, decimals),
            fmt_money(res.platform_comm, decimals),
            fmt_money(res.agent_comm, decimals),
            fmt_money(res.merchant_net, decimals),
            fmt_money(res.agent_net, decimals),
            fmt_money(res.rider_net, decimals),
            release_due_at,
            period,
            order_id,
        ),
    )

    _add_monthly_gmv(conn, merchant_id, period, ccy, res.comm_base, decimals)

    conn.execute(
        """
        INSERT INTO processed_events(event_id, event_type, ref_id, recorded_at)
        VALUES (?, 'ORDER_COMPLETE', ?, ?)
        """,
        (event_id, order_id, recorded_at),
    )

    # 完单落账后，自动汇合乱序早到的退款事件
    flush_pending_refunds_for_order(conn, order_id)

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": ccy,
        "splits": res.splits_dict(decimals),
    }


def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return _apply_complete(conn, order_id, payload)


def _apply_cancel(
    conn: sqlite3.Connection,
    order_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = (payload.get("event_id") or "").strip()
    stage = (payload.get("stage") or "").strip().upper()
    fault_party = (payload.get("fault_party") or "").strip().upper()
    if not event_id or stage not in VALID_CANCEL_STAGES or fault_party not in VALID_FAULT_PARTIES:
        return 400, {"ok": False, "error": "INVALID_CANCEL_PAYLOAD"}
    try:
        cancelled_at = norm_ts(payload.get("cancelled_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("cancelled_at"))
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}
    assert cancelled_at is not None and recorded_at is not None

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order_row is None:
        existing_pe = conn.execute(
            "SELECT id FROM pending_order_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing_pe is not None:
            return 202, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}
        conn.execute(
            """
            INSERT INTO pending_order_events(event_id, order_id, event_type, payload_json, recorded_at)
            VALUES (?, ?, 'CANCEL', ?, ?)
            """,
            (event_id, order_id, json.dumps(payload, ensure_ascii=False), recorded_at),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    pe = conn.execute("SELECT ref_id FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if pe is not None or order_row["status"] == "CANCELLED":
        decimals = int(order_row["currency_decimals"])
        ccy = order_row["settlement_currency"] or order_row["order_currency"]
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "CANCELLED",
            "settlement_currency": ccy,
            "splits": _reconstruct_splits_from_ledger(conn, order_id, decimals),
        }

    if order_row["status"] == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED"}

    merchant_id = order_row["merchant_id_at_occurrence"]
    agent_id = order_row["agent_id_at_occurrence"]
    if merchant_id is None and agent_id is None:
        merchant_id, agent_id = resolve_store_attribution(conn, order_row["store_id"], at=order_row["ordered_at"])

    rule, contract_id, fx_rate, fx_rate_used, err_resp = _resolve_order_rule_and_fx(
        conn, order_row, merchant_id, cancelled_at
    )
    if err_resp is not None or rule is None or fx_rate is None or fx_rate_used is None:
        return err_resp or (500, {"ok": False, "error": "RULE_RESOLUTION_ERROR"})

    decimals = int(rule["currency_decimals"])
    ccy = rule["settlement_currency"]
    rider_id = (payload.get("rider_id") or order_row["rider_id"] or "").strip() or None
    rider_info = resolve_rider(conn, rider_id, at=cancelled_at)

    period = month_period(cancelled_at)
    prior_gmv = _get_prior_monthly_gmv(conn, merchant_id, period, ccy)

    lines = json.loads(order_row["lines_json"])
    dp = json.loads(order_row["delivery_pricing_json"])
    tax_charged = Decimal(order_row["tax_charged"]) if order_row["tax_charged"] is not None else None

    res = compute_cancel_splits(
        stage=stage,
        fault_party=fault_party,
        lines=lines,
        delivery_pricing=dp,
        tax_charged_orig=tax_charged,
        rule=rule,
        rider_tier=rider_info["tier"],
        prior_monthly_gmv=prior_gmv,
        fx_rate=fx_rate,
    )

    entry_id = record_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="CANCEL_SETTLEMENT",
        period=period,
        currency=ccy,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        store_id=order_row["store_id"],
        country=order_row["country"],
        merchant_delta=res.merchant_net,
        platform_delta=res.platform_net,
        agent_delta=res.agent_net,
        rider_delta=res.rider_net,
        tax_delta=res.tax_amount,
        customer_cash_delta=res.customer_paid,
        occurred_at=cancelled_at,
        recorded_at=recorded_at,
        explanation=f"Order cancel settlement ({stage}/{fault_party})",
    )

    check_stage_fault("FAIL_MID_SETTLEMENT")

    if stage == "BEFORE_ACCEPT":
        release_coupons_for_order(conn, order_id=order_id, recorded_at=recorded_at)

    has_pending = any(x != ZERO for x in (res.merchant_net, res.agent_net, res.rider_net))
    funds_stage = "PENDING" if has_pending else "NONE"
    release_due_at = add_days(cancelled_at, int(rule["settlement_delay_days"])) if has_pending else None

    post_pending_delta(
        conn, merchant_id, ccy, res.merchant_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_pending_delta(
        conn, agent_id, ccy, res.agent_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_pending_delta(
        conn, rider_id, ccy, res.rider_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_settled_delta(
        conn, "PLATFORM", ccy, res.platform_net, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )
    post_settled_delta(
        conn, "TAX", ccy, res.tax_amount, decimals,
        order_id=order_id, ref_id=entry_id, recorded_at=recorded_at,
    )

    conn.execute(
        """
        UPDATE orders
        SET status = 'CANCELLED',
            funds_stage = ?,
            cancelled_at = ?,
            cancelled_recorded_at = ?,
            cancel_stage = ?,
            cancel_fault_party = ?,
            rider_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate_used = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            merchant_id_at_occurrence = ?,
            agent_id_at_occurrence = ?,
            pending_owner_merchant_id = ?,
            pending_owner_agent_id = ?,
            goods_net_settled = ?,
            tax_breakdown_json = ?,
            pending_merchant = ?,
            pending_agent = ?,
            pending_rider = ?,
            release_due_at = ?,
            settlement_period = ?
        WHERE order_id = ?
        """,
        (
            funds_stage,
            cancelled_at,
            recorded_at,
            stage,
            fault_party,
            rider_id,
            ccy,
            decimals,
            fx_rate_used,
            rule["rule_id"],
            contract_id,
            merchant_id,
            agent_id,
            merchant_id,
            agent_id,
            fmt_money(res.goods_net, decimals),
            json.dumps(res.tax_breakdown_dict(decimals), ensure_ascii=False),
            fmt_money(res.merchant_net, decimals),
            fmt_money(res.agent_net, decimals),
            fmt_money(res.rider_net, decimals),
            release_due_at,
            period,
            order_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO processed_events(event_id, event_type, ref_id, recorded_at)
        VALUES (?, 'ORDER_CANCEL', ?, ?)
        """,
        (event_id, order_id, recorded_at),
    )

    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "settlement_currency": ccy,
        "splits": res.splits_dict(decimals),
    }


def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return _apply_cancel(conn, order_id, payload)


def explain_order(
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
    if order_row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
    if as_of is not None and order_row["recorded_at"] > as_of:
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

    cur_merchant, cur_agent = resolve_store_attribution(
        conn, order_row["store_id"], as_of=as_of, snapshot=snapshot
    )

    if as_of is not None:
        entries = conn.execute(
            """
            SELECT * FROM ledger_entries
            WHERE order_id = ? AND recorded_at <= ?
            ORDER BY recorded_at ASC, id ASC
            """,
            (order_id, as_of),
        ).fetchall()
    else:
        entries = conn.execute(
            """
            SELECT * FROM ledger_entries
            WHERE order_id = ?
            ORDER BY recorded_at ASC, id ASC
            """,
            (order_id,),
        ).fetchall()

    ccy = order_row["settlement_currency"] or order_row["order_currency"]
    decimals = int(order_row["currency_decimals"]) if order_row["settlement_currency"] else get_currency_decimals(conn, ccy)

    if as_of is None:
        status = order_row["status"]
        funds_stage = order_row["funds_stage"]
    else:
        if order_row["completed_recorded_at"] and order_row["completed_recorded_at"] <= as_of:
            status = "COMPLETED"
        elif order_row["cancelled_recorded_at"] and order_row["cancelled_recorded_at"] <= as_of:
            status = "CANCELLED"
        else:
            status = "CREATED"

        if order_row["released_at"] and order_row["released_at"] <= as_of:
            funds_stage = "RELEASED"
        elif status in ("COMPLETED", "CANCELLED") and order_row["funds_stage"] in ("PENDING", "RELEASED"):
            funds_stage = "PENDING"
        else:
            funds_stage = "NONE"

    m = p = a = r = t = c = ZERO
    ledger_list: list[dict[str, Any]] = []
    for row in entries:
        m += Decimal(row["merchant_delta"])
        p += Decimal(row["platform_delta"])
        a += Decimal(row["agent_delta"])
        r += Decimal(row["rider_delta"])
        t += Decimal(row["tax_delta"])
        c += Decimal(row["customer_cash_delta"])
        ledger_list.append({
            "entry_id": row["entry_id"],
            "order_id": row["order_id"],
            "entry_type": row["entry_type"],
            "period": row["period"],
            "currency": row["currency"],
            "merchant_id": row["merchant_id"],
            "agent_id": row["agent_id"],
            "rider_id": row["rider_id"],
            "merchant_delta": fmt_money(row["merchant_delta"], decimals),
            "platform_delta": fmt_money(row["platform_delta"], decimals),
            "agent_delta": fmt_money(row["agent_delta"], decimals),
            "rider_delta": fmt_money(row["rider_delta"], decimals),
            "tax_delta": fmt_money(row["tax_delta"], decimals),
            "customer_cash_delta": fmt_money(row["customer_cash_delta"], decimals),
            "occurred_at": row["occurred_at"],
            "recorded_at": row["recorded_at"],
            "explanation": row["explanation"],
        })

    tax_bd = json.loads(order_row["tax_breakdown_json"] or "{}") if status != "CREATED" else {}
    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": status,
        "funds_stage": funds_stage,
        "as_of": as_of,
        "settlement_currency": ccy,
        "fx_rate_used": order_row["fx_rate_used"] or "1.0000",
        "rule_id_used": order_row["rule_id_used"],
        "attribution": {
            "store_id": order_row["store_id"],
            "merchant_id_at_occurrence": order_row["merchant_id_at_occurrence"],
            "agent_id_at_occurrence": order_row["agent_id_at_occurrence"],
            "current_merchant_id": cur_merchant,
            "current_agent_id": cur_agent,
        },
        "tax_breakdown": tax_bd,
        "net_splits": {
            "customer_paid": fmt_money(c, decimals),
            "merchant_net": fmt_money(m, decimals),
            "platform_net": fmt_money(p, decimals),
            "agent_net": fmt_money(a, decimals),
            "rider_net": fmt_money(r, decimals),
            "tax_amount": fmt_money(t, decimals),
        },
        "ledger_entries": ledger_list,
    }
