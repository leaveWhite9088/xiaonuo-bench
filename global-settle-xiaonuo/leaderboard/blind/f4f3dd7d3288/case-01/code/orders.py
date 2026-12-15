# -*- coding: utf-8 -*-
"""订单两阶段生命周期：create / complete / cancel、乱序暂存汇合与严格幂等。

- complete/cancel/refund 先于 create（或完单）到达：挂入 pending_events，条件满足后自动汇合；
- 同一事件（event_id）或同一终态动作多渠道重复推送：返回首次结算快照，duplicate=true；
- 已 COMPLETED 不可再 cancel（反之亦然），冲突返回 409；
- Round 2 起：下单支持联合券（预算池校验不过当场 409 拒单），
  结算采用协议覆盖（门店>商家>国家）下的超额累进分段抽佣。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import campaigns
import contracts
from db import check_stage_fault
from ledger import write_entry
from money import MoneyError, fmt_money, fmt_fx, parse_decimal, quantize
from orgs import current_org, current_store_status, org_at, rider_tier
from rules import RuleView, active_rule
from settlement import (
    DeliveryPricing,
    OrderLine,
    parse_delivery,
    parse_lines,
    settle_cancellation,
    settle_completion,
)
from timeutil import parse_ts, period_of

_TERMINAL = {"COMPLETED", "CANCELLED"}


class OrderError(Exception):
    def __init__(self, status: int, payload: dict) -> None:
        super().__init__(payload.get("error"))
        self.status = status
        self.payload = payload


# ---------------------------------------------------------------- 辅助

def _event_lookup(conn: sqlite3.Connection, event_id: str | None) -> sqlite3.Row | None:
    if not event_id:
        return None
    return conn.execute("SELECT * FROM order_events WHERE event_id = ?", (event_id,)).fetchone()


def _record_event(conn: sqlite3.Connection, *, event_id: str | None, order_id: str,
                  event_type: str, payload: dict, occurred_at: str | None,
                  recorded_at: str, status_after: str, result: dict) -> None:
    if not event_id:
        return
    conn.execute(
        """INSERT OR IGNORE INTO order_events
           (event_id, order_id, event_type, payload_json, occurred_at, recorded_at, status_after, result_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (event_id, order_id, event_type, json.dumps(payload), occurred_at,
         recorded_at, status_after, json.dumps(result)),
    )


def _stored_duplicate(event: sqlite3.Row) -> tuple[int, dict]:
    result = json.loads(event["result_json"]) if event["result_json"] else {"ok": True}
    result = dict(result)
    result["duplicate"] = True
    return 200, result


def _month_completed_gmv(conn: sqlite3.Connection, merchant_id: str | None,
                         period: str, exclude_order_id: str) -> Decimal:
    """商家当月前序已完成且未退的有效不含税商品成交额（超额累进的 GMV 起点）。"""
    if not merchant_id:
        return Decimal("0")
    total = Decimal("0")
    for row in conn.execute(
        """SELECT commission_base, goods_net, refunded_net_total FROM orders
           WHERE merchant_id = ? AND status = 'COMPLETED' AND order_id != ?
             AND substr(settled_at, 1, 7) = ?""",
        (merchant_id, exclude_order_id, period),
    ).fetchall():
        base = parse_decimal(row["commission_base"] or row["goods_net"] or "0")
        refunded = parse_decimal(row["refunded_net_total"] or "0")
        effective = base - refunded
        if effective > 0:
            total += effective
    return total


def _resolve_fx(order_currency: str, rule: RuleView, fx_raw, locked: str | None = None) -> Decimal:
    if order_currency == rule.settlement_currency:
        return Decimal("1")
    fx = parse_decimal(locked, "fx_rate", allow_none=True)
    if fx is None:
        fx = parse_decimal(fx_raw, "fx_rate", allow_none=True)
    if fx is None or fx <= 0:
        raise OrderError(400, {"ok": False, "error": "INVALID_FX_RATE",
                               "detail": "订单币种与结算币种不同，必须提供正数 fx_rate 或已配置牌价"})
    return fx


def _convert_lines(lines: list[OrderLine], fx: Decimal, decimals: int) -> list[OrderLine]:
    if fx == 1:
        return lines
    return [OrderLine(l.line_id, l.sku, l.category,
                      quantize(l.unit_price * fx, decimals), l.qty) for l in lines]


def _convert_delivery(d: DeliveryPricing, fx: Decimal, decimals: int) -> DeliveryPricing:
    if fx == 1:
        return d
    q = lambda v: quantize(v * fx, decimals)  # noqa: E731
    return DeliveryPricing(q(d.customer_delivery_fee), q(d.rider_base_fee),
                           q(d.distance_surcharge), q(d.weather_surcharge), q(d.night_surcharge))


def _splits_payload(splits, decimals: int) -> dict:
    return {
        "customer_paid": fmt_money(splits.customer_paid, decimals),
        "merchant_net": fmt_money(splits.merchant_net, decimals),
        "platform_net": fmt_money(splits.platform_net, decimals),
        "agent_net": fmt_money(splits.agent_net, decimals),
        "rider_net": fmt_money(splits.rider_net, decimals),
        "tax_amount": fmt_money(splits.tax_amount, decimals),
    }


def _resolve_tiers_and_delay(conn: sqlite3.Connection, order: sqlite3.Row,
                             rule: RuleView) -> tuple[list[dict], int, str | None]:
    """协议覆盖优先级：门店协议 > 商家协议 > 国家通用规则。"""
    contract = contracts.resolve_contract(
        conn, order["store_id"], order["merchant_id"], order["ordered_at"])
    if contract is not None:
        tiers = contract.commission_tiers or rule.commission_tiers
        delay = (contract.settlement_delay_days
                 if contract.settlement_delay_days is not None
                 else rule.settlement_delay_days)
        return tiers, delay, contract.contract_id
    return rule.commission_tiers, rule.settlement_delay_days, None


# ---------------------------------------------------------------- #07 创建订单

def create_order(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    event_id = payload.get("event_id")
    order_id = payload.get("order_id")
    if not order_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "order_id 必填"}

    dup = _event_lookup(conn, event_id)
    if dup is not None:
        status, result = _stored_duplicate(dup)
        current = conn.execute(
            "SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if current is not None and result.get("status") == "CREATED":
            result["status"] = current["status"]
        return status, result

    existing = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "order_id": order_id, "duplicate": True,
                     "status": existing["status"]}

    try:
        lines = parse_lines(payload.get("lines"))
        if not lines:
            raise MoneyError("lines 不能为空")
        delivery = parse_delivery(payload.get("delivery_pricing"))
        customer_paid = parse_decimal(payload.get("customer_paid"), "customer_paid")
        if customer_paid < 0:
            raise MoneyError("customer_paid 不能为负")
        parse_decimal(payload.get("tax_charged"), "tax_charged", allow_none=True)
        parse_decimal(payload.get("fx_rate"), "fx_rate", allow_none=True)
    except (MoneyError, ValueError) as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}

    store_id = payload.get("store_id")
    store_node = current_org(conn, store_id) if store_id else None
    if store_node is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "store_id": store_id}
    if current_store_status(conn, store_id) != "ACTIVE":
        return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "store_id": store_id}

    # 联合券解析 + 活动预算校验扣减（高并发下同事务串行，预算不足当场 409）
    try:
        resolved = campaigns.resolve_coupons(
            conn, payload.get("coupons") or [], payload.get("ordered_at"))
        goods_gross = sum(l.gross for l in lines)
        campaigns.check_and_consume_budget(conn, resolved, goods_gross, order_id)
    except campaigns.CampaignError as e:
        return e.status, e.payload
    sub_p = sum((c.subsidy_platform for c in resolved), Decimal("0"))
    sub_a = sum((c.subsidy_agent for c in resolved), Decimal("0"))

    # 过户感知归属：按下单业务时间裁定门店所属商家（effective_from 后归新商家）
    ordered_at = payload.get("ordered_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or ordered_at
    store_at = org_at(conn, store_id, ordered_at) or store_node
    merchant_id = store_at["parent_id"]
    agent_id = None
    if merchant_id:
        merchant_node = org_at(conn, merchant_id, ordered_at) or current_org(conn, merchant_id)
        agent_id = merchant_node["parent_id"] if merchant_node else None

    country = payload.get("country") or store_node["country"]

    # 跨境锁汇：下单未显式传 fx_rate 时，取不晚于下单日最新牌价锁定（无牌价拒单）
    order_currency = payload.get("order_currency")
    fx_locked = parse_decimal(payload.get("fx_rate"), "fx_rate", allow_none=True)
    if order_currency and fx_locked is None:
        rule_now = active_rule(conn, country, ordered_at)
        if rule_now is not None and order_currency != rule_now.settlement_currency:
            from fx import find_rate
            view = find_rate(conn, order_currency, rule_now.settlement_currency,
                             (ordered_at or "")[:10])
            if view is None:
                return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND",
                             "detail": f"缺少 {order_currency}->{rule_now.settlement_currency} 牌价"}
            fx_locked = view.rate

    conn.execute(
        """INSERT INTO orders
           (order_id, event_id, channel, country, store_id, rider_id, merchant_id, agent_id,
            order_currency, customer_paid, payload_json, status, ordered_at, recorded_at,
            coupon_json, subsidy_platform, subsidy_agent, fx_rate)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', ?, ?, ?, ?, ?, ?)""",
        (
            order_id, event_id, payload.get("channel"), country, store_id,
            payload.get("rider_id"), merchant_id, agent_id,
            order_currency, str(customer_paid),
            json.dumps(payload), ordered_at, recorded_at,
            campaigns.resolved_to_json(resolved) if resolved else None,
            str(sub_p) if resolved else None,
            str(sub_a) if resolved else None,
            fmt_fx(fx_locked) if fx_locked is not None else None,
        ),
    )
    result = {"ok": True, "order_id": order_id, "duplicate": False, "status": "CREATED"}
    _record_event(conn, event_id=event_id, order_id=order_id, event_type="CREATE",
                  payload=payload, occurred_at=ordered_at, recorded_at=recorded_at,
                  status_after="CREATED", result=result)
    check_stage_fault("FAIL_MID_CREATE")

    # 乱序汇合：此前暂存的 complete/cancel 自动补结算（按业务时间先到者生效）
    _drain_pending(conn, order_id)
    return 200, result


def _drain_pending(conn: sqlite3.Connection, order_id: str) -> None:
    import refunds  # 延迟导入避免循环依赖

    rows = conn.execute(
        "SELECT * FROM pending_events WHERE order_id = ? ORDER BY rowid", (order_id,)
    ).fetchall()
    if not rows:
        return
    rows = sorted(rows, key=lambda r: (parse_ts(r["occurred_at"]) or parse_ts(r["recorded_at"]), r["event_id"]))
    for row in rows:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        payload = json.loads(row["payload_json"])
        if row["event_type"] == "REFUND":
            if order["status"] == "COMPLETED":
                try:
                    refunds.apply_refund(conn, order, payload, event_id=row["event_id"],
                                         from_pending=True)
                except refunds.RefundError:
                    refunds.mark_refund_rejected(conn, order, payload, row["event_id"],
                                                 "REFUND_REJECTED")
            elif order["status"] == "CANCELLED":
                refunds.mark_refund_rejected(conn, order, payload, row["event_id"],
                                             "ORDER_NOT_COMPLETED")
            else:
                continue  # 订单仍 CREATED：退款保持暂存，等完单落账后自动回冲
        elif order["status"] in _TERMINAL:
            # 已有终态：后续暂存事件判为迟到冲突，仅留痕
            _record_event(conn, event_id=row["event_id"], order_id=order_id,
                          event_type=row["event_type"], payload=payload,
                          occurred_at=row["occurred_at"], recorded_at=row["recorded_at"],
                          status_after=order["status"],
                          result={"ok": False, "error": "ORDER_ALREADY_SETTLED"})
        elif row["event_type"] == "COMPLETE":
            _do_complete(conn, order, payload, event_id=row["event_id"], from_pending=True)
        elif row["event_type"] == "CANCEL":
            _do_cancel(conn, order, payload, event_id=row["event_id"], from_pending=True)
        conn.execute("DELETE FROM pending_events WHERE event_id = ?", (row["event_id"],))


# ---------------------------------------------------------------- #08 完单

def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = payload.get("event_id")
    dup = _event_lookup(conn, event_id)
    if dup is not None:
        return _stored_duplicate(dup)

    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        return _stash_pending(conn, order_id, "COMPLETE", payload)
    if order["status"] == "COMPLETED":
        result = {"ok": True, "order_id": order_id, "duplicate": True, "status": "COMPLETED",
                  "settlement_currency": order["settlement_currency"],
                  "splits": json.loads(order["splits_json"])}
        return 200, result
    if order["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED", "order_id": order_id}

    return _do_complete(conn, order, payload, event_id=event_id)


def _do_complete(conn: sqlite3.Connection, order: sqlite3.Row, payload: dict,
                 event_id: str | None, from_pending: bool = False) -> tuple[int, dict]:
    import refunds  # 延迟导入避免循环依赖

    completed_at = payload.get("completed_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or completed_at
    rider_id = payload.get("rider_id") or order["rider_id"]

    rule = active_rule(conn, order["country"], order["ordered_at"])
    if rule is None:
        raise OrderError(400, {"ok": False, "error": "RULE_NOT_FOUND", "country": order["country"]})
    decimals = rule.currency_decimals
    original = json.loads(order["payload_json"])

    try:
        lines = parse_lines(original.get("lines"))
        delivery = parse_delivery(original.get("delivery_pricing"))
        customer_paid = parse_decimal(order["customer_paid"], "customer_paid")
        explicit_tax = parse_decimal(original.get("tax_charged"), "tax_charged", allow_none=True)
        fx = _resolve_fx(order["order_currency"] or rule.settlement_currency, rule,
                         original.get("fx_rate"), locked=order["fx_rate"])
    except (MoneyError, ValueError) as e:
        raise OrderError(400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}) from e

    lines = _convert_lines(lines, fx, decimals)
    delivery = _convert_delivery(delivery, fx, decimals)
    customer_paid = quantize(customer_paid * fx, decimals)
    if explicit_tax is not None:
        explicit_tax = quantize(explicit_tax * fx, decimals)

    tiers, delay, contract_id = _resolve_tiers_and_delay(conn, order, rule)
    resolved = campaigns.scale_resolved(campaigns.resolved_from_order(order), fx)
    allocation, sub_p, sub_a = campaigns.build_allocation(resolved, lines, decimals)

    period = period_of(parse_ts(completed_at))
    gmv_before = _month_completed_gmv(conn, order["merchant_id"], period, order["order_id"])
    tier = rider_tier(conn, rider_id)

    splits = settle_completion(lines, delivery, rule, tier, customer_paid, gmv_before,
                               decimals, tiers, explicit_tax=explicit_tax,
                               allocation=allocation, subsidy_platform=sub_p, subsidy_agent=sub_a)
    check_stage_fault("FAIL_MID_SETTLEMENT")

    splits_payload = _splits_payload(splits, decimals)
    tax_breakdown = {k: fmt_money(v, decimals) for k, v in splits.tax_breakdown.items()}
    conn.execute(
        """UPDATE orders SET status = 'COMPLETED', rider_id = ?, settlement_currency = ?,
           goods_gross = ?, goods_net = ?, delivery_fee = ?, tax_total = ?,
           tax_breakdown_json = ?, splits_json = ?, rule_id = ?, fx_rate = ?,
           settled_at = ?, settled_recorded_at = ?,
           commission_base = ?, platform_comm = ?, agent_comm = ?,
           delay_days = ?, contract_id = ?, merchant_discount = ?
           WHERE order_id = ?""",
        (
            rider_id, rule.settlement_currency,
            fmt_money(splits.goods_gross, decimals), fmt_money(splits.goods_net, decimals),
            fmt_money(delivery.customer_delivery_fee, decimals),
            fmt_money(splits.tax_amount, decimals),
            json.dumps(tax_breakdown), json.dumps(splits_payload), rule.rule_id,
            fmt_fx(fx), completed_at, recorded_at,
            fmt_money(splits.commission_base, decimals),
            fmt_money(splits.platform_comm, decimals),
            fmt_money(splits.agent_comm, decimals),
            delay, contract_id,
            fmt_money(allocation.merchant_share, decimals) if allocation else None,
            order["order_id"],
        ),
    )
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order["order_id"],)).fetchone()
    write_entry(conn, order=order, entry_type="SETTLEMENT", splits=splits,
                currency=rule.settlement_currency, decimals=decimals,
                occurred_at=completed_at, recorded_at=recorded_at,
                explanation="Order completion settlement")

    result = {"ok": True, "order_id": order["order_id"], "duplicate": False,
              "status": "COMPLETED", "settlement_currency": rule.settlement_currency,
              "splits": splits_payload}
    _record_event(conn, event_id=event_id, order_id=order["order_id"], event_type="COMPLETE",
                  payload=payload, occurred_at=completed_at, recorded_at=recorded_at,
                  status_after="COMPLETED", result=result)

    # 完单落账后：此前暂存的售后退款依序自动回冲
    refunds.drain_pending_refunds(conn, order["order_id"])
    return 200, result


# ---------------------------------------------------------------- #09 取消

def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = payload.get("event_id")
    dup = _event_lookup(conn, event_id)
    if dup is not None:
        return _stored_duplicate(dup)

    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        return _stash_pending(conn, order_id, "CANCEL", payload)
    if order["status"] == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED", "order_id": order_id}
    if order["status"] == "CANCELLED":
        result = {"ok": True, "order_id": order_id, "duplicate": True, "status": "CANCELLED",
                  "splits": json.loads(order["splits_json"])}
        return 200, result

    return _do_cancel(conn, order, payload, event_id=event_id)


def _do_cancel(conn: sqlite3.Connection, order: sqlite3.Row, payload: dict,
               event_id: str | None, from_pending: bool = False) -> tuple[int, dict]:
    stage = (payload.get("stage") or "").upper()
    fault = (payload.get("fault_party") or "").upper()
    if stage not in {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}:
        raise OrderError(400, {"ok": False, "error": "INVALID_STAGE", "stage": stage})
    if fault not in {"CUSTOMER", "MERCHANT", "PLATFORM"}:
        raise OrderError(400, {"ok": False, "error": "INVALID_FAULT_PARTY", "fault_party": fault})
    cancelled_at = payload.get("cancelled_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or cancelled_at

    rule = active_rule(conn, order["country"], order["ordered_at"])
    if rule is None:
        raise OrderError(400, {"ok": False, "error": "RULE_NOT_FOUND", "country": order["country"]})
    decimals = rule.currency_decimals
    original = json.loads(order["payload_json"])

    try:
        lines = parse_lines(original.get("lines"))
        delivery = parse_delivery(original.get("delivery_pricing"))
        fx = _resolve_fx(order["order_currency"] or rule.settlement_currency, rule,
                         original.get("fx_rate"), locked=order["fx_rate"])
    except (MoneyError, ValueError) as e:
        raise OrderError(400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}) from e

    lines = _convert_lines(lines, fx, decimals)
    delivery = _convert_delivery(delivery, fx, decimals)

    tiers, delay, contract_id = _resolve_tiers_and_delay(conn, order, rule)
    resolved = campaigns.scale_resolved(campaigns.resolved_from_order(order), fx)
    allocation, sub_p, sub_a = campaigns.build_allocation(resolved, lines, decimals)

    period = period_of(parse_ts(cancelled_at))
    gmv_before = _month_completed_gmv(conn, order["merchant_id"], period, order["order_id"])
    tier = rider_tier(conn, order["rider_id"])

    splits = settle_cancellation(lines, delivery, rule, tier, stage, fault, gmv_before,
                                 decimals, tiers, allocation=allocation,
                                 subsidy_platform=sub_p, subsidy_agent=sub_a)
    check_stage_fault("FAIL_MID_SETTLEMENT")

    # 全额无责取消：券退回可用 + 活动预算退回
    if stage == "BEFORE_ACCEPT" or fault == "PLATFORM":
        campaigns.restore_budget_and_coupons(conn, order)

    splits_payload = _splits_payload(splits, decimals)
    tax_breakdown = {k: fmt_money(v, decimals) for k, v in splits.tax_breakdown.items()}
    conn.execute(
        """UPDATE orders SET status = 'CANCELLED', cancel_stage = ?, fault_party = ?,
           settlement_currency = ?, goods_gross = ?, goods_net = ?, delivery_fee = ?,
           tax_total = ?, tax_breakdown_json = ?, splits_json = ?, rule_id = ?, fx_rate = ?,
           settled_at = ?, settled_recorded_at = ?,
           commission_base = ?, platform_comm = ?, agent_comm = ?,
           delay_days = ?, contract_id = ?, merchant_discount = ?
           WHERE order_id = ?""",
        (
            stage, fault, rule.settlement_currency,
            fmt_money(splits.goods_gross, decimals), fmt_money(splits.goods_net, decimals),
            fmt_money(delivery.customer_delivery_fee, decimals),
            fmt_money(splits.tax_amount, decimals),
            json.dumps(tax_breakdown), json.dumps(splits_payload), rule.rule_id,
            fmt_fx(fx), cancelled_at, recorded_at,
            fmt_money(splits.commission_base, decimals),
            fmt_money(splits.platform_comm, decimals),
            fmt_money(splits.agent_comm, decimals),
            delay, contract_id,
            fmt_money(allocation.merchant_share, decimals) if allocation else None,
            order["order_id"],
        ),
    )
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order["order_id"],)).fetchone()
    write_entry(conn, order=order, entry_type="CANCELLATION", splits=splits,
                currency=rule.settlement_currency, decimals=decimals,
                occurred_at=cancelled_at, recorded_at=recorded_at,
                explanation=f"Order cancellation settlement (stage={stage}, fault={fault})")

    result = {"ok": True, "order_id": order["order_id"], "duplicate": False,
              "status": "CANCELLED", "splits": splits_payload}
    _record_event(conn, event_id=event_id, order_id=order["order_id"], event_type="CANCEL",
                  payload=payload, occurred_at=cancelled_at, recorded_at=recorded_at,
                  status_after="CANCELLED", result=result)
    return 200, result


# ---------------------------------------------------------------- 乱序暂存

def _stash_pending(conn: sqlite3.Connection, order_id: str, event_type: str,
                   payload: dict) -> tuple[int, dict]:
    event_id = payload.get("event_id")
    if not event_id:
        raise OrderError(400, {"ok": False, "error": "MISSING_FIELD", "detail": "event_id 必填"})
    occurred_at = (payload.get("completed_at") or payload.get("cancelled_at")
                   or payload.get("refunded_at") or payload.get("recorded_at"))
    recorded_at = payload.get("recorded_at") or occurred_at
    existing = conn.execute(
        "SELECT event_id FROM pending_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    duplicate = existing is not None
    if not duplicate:
        conn.execute(
            """INSERT INTO pending_events (event_id, order_id, event_type, payload_json, occurred_at, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (event_id, order_id, event_type, json.dumps(payload), occurred_at, recorded_at),
        )
    status = "PENDING_ORDER" if event_type == "REFUND" else "PENDING_CREATE"
    result = {"ok": True, "order_id": order_id, "duplicate": duplicate, "status": status}
    if event_type == "REFUND":
        result["refund_id"] = payload.get("refund_id")
    return 202, result
