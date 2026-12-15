# -*- coding: utf-8 -*-
"""订单两阶段生命周期：创建 / 完单 / 取消，含乱序暂存汇合与严格幂等。

真实外卖不是"下单即分钱"，而是：

    create ──┬── complete（履约送达 → 五方分账 → 进担保池）
             └── cancel  （中途取消 → 责任裁定 → 五方分账/全退）

消息队列乱序是常态，因此：

* ``complete`` / ``cancel`` / ``refund`` 先于 ``create`` 到达时 **不报错丢单**，
  而是先落 ``staged_events`` 暂存区，返回 ``202``；等 ``create`` 到达后自动
  汇合结算（退款暂存则返回 ``status=PENDING_ORDER``）。
* 同一事件（``event_id``）或同一订单的终态事件重复推送时 **严格幂等**：
  不会二次分账，重复请求返回既有结算结果。

第 2 轮增量：下单支持三方联合营销券（核销即扣活动预算）、商家 / 门店专属
协议覆盖（阶梯与担保期）、超额累进分段抽成。
"""
from __future__ import annotations

import json
import sqlite3

import campaigns
import contracts
import db as dbmod
import ledger
import orgs
import pricing
import rules
import timeutil
from money import ZERO, fmt, quantize, to_decimal
from pricing import KIND_CANCEL, KIND_COMPLETE, PricingError

STATUS_CREATED = "CREATED"
STATUS_COMPLETED = "COMPLETED"
STATUS_CANCELLED = "CANCELLED"
STATUS_PENDING_CREATE = "PENDING_CREATE"

EVENT_COMPLETE = "COMPLETE"
EVENT_CANCEL = "CANCEL"
EVENT_REFUND = "REFUND"


class OrderError(Exception):
    """订单域业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _json_load(text, default):
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _next_order_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM orders").fetchone()
    return int(row[0]) + 1


def _order_row(conn: sqlite3.Connection, order_id: str):
    return conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()


def _record_event(conn: sqlite3.Connection, event_id: str, order_id: str, event_type: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO order_events(event_id, order_id, event_type, payload, received_at, received_ts)"
        " VALUES(?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING",
        (
            event_id,
            order_id,
            event_type,
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            timeutil.now_display(),
            timeutil.now_sort(),
        ),
    )


# ------------------------------------------------------------ 券状态 --------
def _coupon_state(order) -> dict:
    """读取订单上的联合营销券状态（兼容第 1 轮老订单的纯数组格式）。"""
    raw = _json_load(order["coupons"], [])
    if isinstance(raw, dict):
        return raw
    return {
        "line_discounts": [],
        "line_merchant_discounts": [],
        "total_discount": "0",
        "platform_subsidy": "0",
        "agent_subsidy": "0",
        "merchant_discount": "0",
        "campaign_ids": [],
        "coupon_ids": [],
    }


# --------------------------------------------------------------- 创建 ------
def create_order(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#07 创建订单。"""
    order_id = str(payload.get("order_id") or "").strip()
    if not order_id:
        raise OrderError(400, "INVALID_REQUEST", "order_id 不能为空")
    country = str(payload.get("country") or "").strip().upper()
    if not country:
        raise OrderError(400, "INVALID_REQUEST", "country 不能为空")

    existing = _order_row(conn, order_id)
    if existing is not None:
        # 幂等：同一订单重复创建返回既有状态，不产生第二张订单
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": existing["status"],
        }

    store_id = str(payload.get("store_id") or "").strip()
    if not store_id:
        raise OrderError(400, "INVALID_REQUEST", "store_id 不能为空")
    store = orgs.current_node(conn, store_id)
    if store is None or store["node_type"] != "STORE":
        raise OrderError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")

    ordered_at = payload.get("ordered_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    ordered_ts = timeutil.sort_key(ordered_at, "ordered_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    # 新单准入双闸门：下单时刻的门店状态与当前门店状态都必须可接单
    status_at_order = orgs.store_status_at(conn, store_id, ordered_ts, timeutil.now_sort())
    status_now = orgs.store_status_at(conn, store_id, timeutil.now_sort(), timeutil.now_sort())
    if status_at_order != "ACTIVE" or status_now != "ACTIVE":
        raise OrderError(
            409, "STORE_NOT_ACCEPTING", f"门店 {store_id} 当前不可接新订单 ({status_at_order}/{status_now})"
        )

    rule = rules.active_rule(conn, country, ordered_ts, recorded_ts)
    if rule is None:
        rule = rules.active_rule(conn, country, ordered_ts, timeutil.now_sort())
    if rule is None:
        raise OrderError(404, "RULE_NOT_FOUND", f"未命中 {country} 的清结算规则")

    try:
        lines = pricing.parse_lines(payload.get("lines"))
        delivery = pricing.parse_delivery(payload.get("delivery_pricing"))
        customer_paid = to_decimal(payload.get("customer_paid"), "customer_paid")
    except (PricingError, ValueError) as exc:
        raise OrderError(400, "INVALID_AMOUNT", str(exc)) from exc
    if customer_paid < ZERO:
        raise OrderError(400, "INVALID_AMOUNT", "customer_paid 不能为负")

    decimals = int(rule["currency_decimals"])
    gross_total = sum((line["gross"] for line in lines), ZERO)

    # 三方联合营销券：先做只读校验（券状态 / 活动生效 / 门槛）
    try:
        specs = campaigns.resolve_coupon_specs(conn, payload.get("coupons"), ordered_ts, gross_total)
    except campaigns.CampaignError as exc:
        raise OrderError(exc.status, exc.error, exc.detail) from exc

    order_currency = str(payload.get("order_currency") or rule["settlement_currency"]).strip().upper()
    settlement_currency = rule["settlement_currency"]
    fx_rate = payload.get("fx_rate")
    if fx_rate is not None:
        try:
            fx_rate = to_decimal(fx_rate, "fx_rate")
        except ValueError as exc:
            raise OrderError(400, "INVALID_AMOUNT", str(exc)) from exc
    elif order_currency != settlement_currency:
        # 未显式给汇率：按下单日不晚于的最新中间牌价锁定折算汇率
        import fx

        found = fx.lookup_rate(conn, order_currency, settlement_currency, ordered_at[:10], recorded_ts)
        if found is None:
            raise OrderError(
                400,
                "FX_RATE_NOT_FOUND",
                f"未配置 {order_currency}/{settlement_currency} 在 {ordered_at[:10]} 的牌价",
            )
        fx_rate = found["rate"]

    merchant_id, agent_id = orgs.store_chain(conn, store_id)
    seq = _next_order_seq(conn)
    event_id = str(payload.get("event_id") or "").strip() or f"EVT_ORD_{order_id}"

    conn.execute(
        "INSERT INTO orders(order_id, seq, event_id, channel, country, store_id, rider_id, order_currency,"
        " settlement_currency, customer_paid, fx_rate, lines, coupons, delivery_pricing, tax_charged,"
        " ordered_at, ordered_ts, recorded_at, recorded_ts, status, merchant_id, agent_id, rule_id, tax_mode)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            order_id,
            seq,
            event_id,
            payload.get("channel"),
            country,
            store_id,
            payload.get("rider_id"),
            order_currency,
            settlement_currency,
            fmt(customer_paid, decimals),
            fmt(fx_rate, 8) if fx_rate is not None else None,
            json.dumps(
                [
                    {
                        "line_id": line["line_id"],
                        "sku": line["sku"],
                        "category": line["category"],
                        "unit_price": fmt(line["unit_price"], decimals),
                        "qty": line["qty"],
                    }
                    for line in lines
                ],
                ensure_ascii=False,
            ),
            "[]",
            json.dumps({k: fmt(v, decimals) for k, v in delivery.items()}, ensure_ascii=False),
            payload.get("tax_charged"),
            timeutil.display(ordered_at),
            ordered_ts,
            timeutil.display(recorded_at),
            recorded_ts,
            STATUS_CREATED,
            merchant_id,
            agent_id,
            rule["rule_id"],
            rule["tax_mode"],
        ),
    )
    _record_event(conn, event_id, order_id, "CREATE", payload)

    # 核销券：分摊折扣 + 校验并扣减活动预算 + 置券为已使用（同一事务，预算绝不扣穿）
    if specs:
        try:
            coupon_state = campaigns.consume_coupons(conn, specs, lines, decimals, order_id)
        except campaigns.CampaignError as exc:
            raise OrderError(exc.status, exc.error, exc.detail) from exc
        conn.execute(
            "UPDATE orders SET coupons=? WHERE order_id=?",
            (json.dumps(coupon_state, ensure_ascii=False), order_id),
        )

    dbmod.check_stage_fault("FAIL_BEFORE_CONVERGE")

    # 乱序汇合：此前暂存的完单 / 取消事件此刻立即结算
    status = STATUS_CREATED
    staged = conn.execute(
        "SELECT event_type, event_id, payload FROM staged_events WHERE order_id=? ORDER BY received_ts, event_id",
        (order_id,),
    ).fetchall()
    for row in staged:
        event_payload = _json_load(row["payload"], {})
        try:
            if row["event_type"] == EVENT_COMPLETE:
                _apply_complete(conn, order_id, event_payload)
                status = STATUS_COMPLETED
            elif row["event_type"] == EVENT_CANCEL:
                _apply_cancel(conn, order_id, event_payload)
                status = STATUS_CANCELLED
        except OrderError:
            pass
        break  # 一笔订单只会落到一个终态，先到者生效

    return 200, {"ok": True, "order_id": order_id, "duplicate": False, "status": status}


# --------------------------------------------------------------- 完单 ------
def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    """#08 订单完单履约结算。"""
    order = _order_row(conn, order_id)
    if order is None:
        # 乱序：先暂存，等 create 到达后汇合
        _stage_event(conn, order_id, EVENT_COMPLETE, payload)
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": STATUS_PENDING_CREATE}
    if order["status"] == STATUS_COMPLETED:
        splits = _existing_splits(conn, order_id)
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": STATUS_COMPLETED,
            "settlement_currency": order["settlement_currency"],
            "splits": splits,
        }
    if order["status"] == STATUS_CANCELLED:
        raise OrderError(409, "ORDER_ALREADY_CANCELLED", f"订单 {order_id} 已取消，不能再完单")
    splits = _apply_complete(conn, order_id, payload)
    currency = order["settlement_currency"]
    return 200, {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": STATUS_COMPLETED,
        "settlement_currency": currency,
        "splits": splits,
    }


def _settlement_context(conn: sqlite3.Connection, order, at_ts: str) -> dict:
    """解析结算所需的国家规则、门店 / 商家协议与券状态。"""
    rule = _rule_for(conn, order)
    decimals = int(rule["currency_decimals"])
    contract = contracts.effective_contract(
        conn, order["store_id"], order["merchant_id"], at_ts, timeutil.now_sort()
    )
    tiers = None
    delay = int(rule["settlement_delay_days"])
    if contract is not None:
        if contract.get("commission_tiers"):
            tiers = contract["commission_tiers"]
        if contract.get("settlement_delay_days") is not None:
            delay = int(contract["settlement_delay_days"])
    if tiers is None:
        tiers = rule.get("commission_tiers") or []
    coupon_state = _coupon_state(order)
    return {
        "rule": rule,
        "decimals": decimals,
        "tiers": tiers,
        "delay_days": delay,
        "contract_id": contract["contract_id"] if contract else None,
        "coupon": coupon_state,
    }


def _taxable_weights(lines: list[dict], coupon_state: dict) -> list:
    """各行"扣除商家自担券后的应税毛额"。"""
    weights = [line["gross"] for line in lines]
    merchant_discounts = coupon_state.get("line_merchant_discounts") or []
    if not merchant_discounts:
        return weights
    out = []
    for index, line in enumerate(lines):
        discount = (
            to_decimal(merchant_discounts[index], "merchant_discount")
            if index < len(merchant_discounts)
            else ZERO
        )
        value = line["gross"] - discount
        out.append(value if value > ZERO else ZERO)
    return out


def _apply_complete(conn: sqlite3.Connection, order_id: str, payload: dict) -> dict:
    order = _order_row(conn, order_id)
    if order is None:
        raise OrderError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
    completed_at = payload.get("completed_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    completed_ts = timeutil.sort_key(completed_at, "completed_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")
    ctx = _settlement_context(conn, order, completed_ts)
    rule = ctx["rule"]
    decimals = ctx["decimals"]
    coupon_state = ctx["coupon"]

    rider_id = str(payload.get("rider_id") or order["rider_id"] or "")
    tier = "STANDARD"
    if rider_id:
        rider = orgs.rider_record(conn, rider_id, completed_ts, timeutil.now_sort())
        if rider:
            tier = rider["tier"]

    lines = pricing.parse_lines(_json_load(order["lines"], []))
    delivery = pricing.parse_delivery(_json_load(order["delivery_pricing"], {}))
    customer_paid = to_decimal(order["customer_paid"], "customer_paid")
    weights = _taxable_weights(lines, coupon_state)
    platform_subsidy = to_decimal(coupon_state.get("platform_subsidy", "0"), "platform_subsidy")
    agent_subsidy = to_decimal(coupon_state.get("agent_subsidy", "0"), "agent_subsidy")

    merchant_id = order["merchant_id"]
    agent_id = order["agent_id"]
    period = timeutil.period_of(completed_ts)
    prior_gmv = ledger.merchant_gmv(conn, merchant_id, period)

    split = pricing.build_split(
        kind=KIND_COMPLETE,
        fx_rate=to_decimal(order["fx_rate"], "fx_rate") if order["fx_rate"] else None,
        lines=lines,
        rule=rule,
        decimals=decimals,
        tier=tier,
        delivery=delivery,
        customer_paid=customer_paid,
        tax_charged=order["tax_charged"],
        platform_subsidy=platform_subsidy,
        agent_subsidy=agent_subsidy,
        line_taxable_grosses=weights,
        commission_tiers=ctx["tiers"],
        prior_gmv=prior_gmv,
    )

    dbmod.check_stage_fault("FAIL_BEFORE_BOOKING")
    ledger.write_entry(
        conn,
        ledger.Entry(
            entry_id=ledger.entry_id_for(int(order["seq"])),
            seq=int(order["seq"]) * 100,
            order_id=order_id,
            event_type=EVENT_COMPLETE,
            entry_type=ledger.ENTRY_SETTLEMENT,
            settlement_kind=KIND_COMPLETE,
            period=period,
            currency=order["settlement_currency"],
            country=order["country"],
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id or None,
            merchant_delta=split.merchant_net,
            platform_delta=split.platform_net,
            agent_delta=split.agent_net,
            rider_delta=split.rider_net,
            tax_delta=split.tax_amount,
            customer_cash_delta=split.customer_paid,
            commission_platform=split.platform_commission,
            commission_agent=split.agent_commission_raw,
            delivery_paid=delivery["customer_delivery_fee"],
            rider_income=split.rider_net,
            occurred_at=timeutil.display(completed_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=completed_ts,
            recorded_ts=recorded_ts,
            delay_days=ctx["delay_days"],
            stage=ledger.STAGE_PENDING,
            explanation="Order completion settlement",
            net_goods=split.net_goods,
            gmv_contrib=split.gmv_contrib,
            tax_breakdown=split.tax_breakdown,
            campaign_id=(coupon_state.get("campaign_ids") or [None])[0],
            decimals=decimals,
        ),
    )
    dbmod.check_stage_fault("FAIL_MID_SETTLEMENT")
    conn.execute(
        "UPDATE orders SET status=?, rider_id=?, gross_goods=?, net_goods=?, tax_total=?,"
        " commission_platform=?, commission_agent=?, delivery_paid=?, rider_income=?,"
        " discount_total=?, platform_subsidy=?, agent_subsidy=?, merchant_discount=?, tax_base=?"
        " WHERE order_id=?",
        (
            STATUS_COMPLETED,
            rider_id or None,
            fmt(split.gross_goods, decimals),
            fmt(split.net_goods, decimals),
            fmt(split.tax_amount, decimals),
            fmt(split.platform_commission, decimals),
            fmt(split.agent_commission_raw, decimals),
            fmt(delivery["customer_delivery_fee"], decimals),
            fmt(split.rider_net, decimals),
            fmt(to_decimal(coupon_state.get("total_discount", "0"), "total_discount"), decimals),
            fmt(platform_subsidy, decimals),
            fmt(agent_subsidy, decimals),
            fmt(to_decimal(coupon_state.get("merchant_discount", "0"), "merchant_discount"), decimals),
            fmt(split.net_goods + split.tax_amount, decimals),
            order_id,
        ),
    )
    event_id = str(payload.get("event_id") or "").strip()
    if event_id:
        _record_event(conn, event_id, order_id, EVENT_COMPLETE, payload)
    conn.execute("DELETE FROM staged_events WHERE order_id=? AND event_type=?", (order_id, EVENT_COMPLETE))

    # 乱序汇合：完单落账后自动依序回冲此前暂存的退款
    _drain_staged_refunds(conn, order_id, rule)
    return split.as_payload(decimals)


# --------------------------------------------------------------- 取消 ------
def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    """#09 订单取消与违约餐损结算。"""
    order = _order_row(conn, order_id)
    if order is None:
        _stage_event(conn, order_id, EVENT_CANCEL, payload)
        return 202, {"ok": True, "order_id": order_id, "status": STATUS_PENDING_CREATE}
    if order["status"] == STATUS_CANCELLED:
        splits = _existing_splits(conn, order_id)
        return 200, {"ok": True, "order_id": order_id, "status": STATUS_CANCELLED, "splits": splits}
    if order["status"] == STATUS_COMPLETED:
        raise OrderError(409, "ORDER_ALREADY_COMPLETED", f"订单 {order_id} 已完单，不能再取消")
    splits = _apply_cancel(conn, order_id, payload)
    return 200, {"ok": True, "order_id": order_id, "status": STATUS_CANCELLED, "splits": splits}


def _apply_cancel(conn: sqlite3.Connection, order_id: str, payload: dict) -> dict:
    order = _order_row(conn, order_id)
    if order is None:
        raise OrderError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
    stage = str(payload.get("stage") or "").strip().upper()
    fault_party = str(payload.get("fault_party") or "").strip().upper()
    if stage not in pricing.STAGES:
        raise OrderError(400, "INVALID_REQUEST", f"取消阶段非法: {stage}")
    if fault_party not in pricing.FAULT_PARTIES:
        raise OrderError(400, "INVALID_REQUEST", f"责任方非法: {fault_party}")
    cancelled_at = payload.get("cancelled_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    cancelled_ts = timeutil.sort_key(cancelled_at, "cancelled_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")
    ctx = _settlement_context(conn, order, cancelled_ts)
    rule = ctx["rule"]
    decimals = ctx["decimals"]
    coupon_state = ctx["coupon"]

    rider_id = str(payload.get("rider_id") or order["rider_id"] or "")
    tier = "STANDARD"
    if rider_id:
        rider = orgs.rider_record(conn, rider_id, cancelled_ts, timeutil.now_sort())
        if rider:
            tier = rider["tier"]

    lines = pricing.parse_lines(_json_load(order["lines"], []))
    delivery = pricing.parse_delivery(_json_load(order["delivery_pricing"], {}))
    customer_paid = to_decimal(order["customer_paid"], "customer_paid")
    weights = _taxable_weights(lines, coupon_state)
    platform_subsidy = to_decimal(coupon_state.get("platform_subsidy", "0"), "platform_subsidy")
    agent_subsidy = to_decimal(coupon_state.get("agent_subsidy", "0"), "agent_subsidy")
    scenario = pricing.cancel_scenario(stage, fault_party, delivery, decimals)

    merchant_id = order["merchant_id"]
    agent_id = order["agent_id"]
    period = timeutil.period_of(cancelled_ts)
    prior_gmv = ledger.merchant_gmv(conn, merchant_id, period)

    split = pricing.build_split(
        kind=KIND_CANCEL,
        fx_rate=to_decimal(order["fx_rate"], "fx_rate") if order["fx_rate"] else None,
        lines=lines,
        rule=rule,
        decimals=decimals,
        tier=tier,
        delivery=delivery,
        customer_paid=customer_paid,
        retention=scenario["retention"],
        delivery_kept=scenario["delivery_kept"],
        rider_income_amount=scenario["rider_income"],
        merchant_compensation=scenario["merchant_compensation"],
        platform_subsidy=platform_subsidy,
        agent_subsidy=agent_subsidy,
        line_taxable_grosses=weights,
        commission_tiers=ctx["tiers"],
        prior_gmv=prior_gmv,
    )

    dbmod.check_stage_fault("FAIL_BEFORE_BOOKING")
    ledger.write_entry(
        conn,
        ledger.Entry(
            entry_id=ledger.entry_id_for(int(order["seq"])),
            seq=int(order["seq"]) * 100,
            order_id=order_id,
            event_type=EVENT_CANCEL,
            entry_type=ledger.ENTRY_SETTLEMENT,
            settlement_kind=KIND_CANCEL,
            period=period,
            currency=order["settlement_currency"],
            country=order["country"],
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id or None,
            merchant_delta=split.merchant_net,
            platform_delta=split.platform_net,
            agent_delta=split.agent_net,
            rider_delta=split.rider_net,
            tax_delta=split.tax_amount,
            customer_cash_delta=split.customer_paid,
            commission_platform=split.platform_commission,
            commission_agent=split.agent_commission_raw,
            delivery_paid=delivery["customer_delivery_fee"],
            rider_income=split.rider_net,
            occurred_at=timeutil.display(cancelled_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=cancelled_ts,
            recorded_ts=recorded_ts,
            delay_days=ctx["delay_days"],
            stage=ledger.STAGE_PENDING,
            explanation=f"Order cancellation settlement ({stage}/{fault_party})",
            net_goods=split.net_goods,
            gmv_contrib=split.gmv_contrib,
            tax_breakdown=split.tax_breakdown,
            campaign_id=(coupon_state.get("campaign_ids") or [None])[0],
            decimals=decimals,
        ),
    )
    dbmod.check_stage_fault("FAIL_MID_SETTLEMENT")
    conn.execute(
        "UPDATE orders SET status=?, gross_goods=?, net_goods=?, tax_total=?, commission_platform=?,"
        " commission_agent=?, delivery_paid=?, rider_income=?, discount_total=?, platform_subsidy=?,"
        " agent_subsidy=?, merchant_discount=?, tax_base=? WHERE order_id=?",
        (
            STATUS_CANCELLED,
            fmt(split.gross_goods, decimals),
            fmt(split.net_goods, decimals),
            fmt(split.tax_amount, decimals),
            fmt(split.platform_commission, decimals),
            fmt(split.agent_commission_raw, decimals),
            fmt(delivery["customer_delivery_fee"], decimals),
            fmt(split.rider_net, decimals),
            fmt(to_decimal(coupon_state.get("total_discount", "0"), "total_discount"), decimals),
            fmt(platform_subsidy, decimals),
            fmt(agent_subsidy, decimals),
            fmt(to_decimal(coupon_state.get("merchant_discount", "0"), "merchant_discount"), decimals),
            fmt(split.net_goods + split.tax_amount, decimals),
            order_id,
        ),
    )
    event_id = str(payload.get("event_id") or "").strip()
    if event_id:
        _record_event(conn, event_id, order_id, EVENT_CANCEL, payload)
    conn.execute("DELETE FROM staged_events WHERE order_id=? AND event_type=?", (order_id, EVENT_CANCEL))

    # BEFORE_ACCEPT 无责全额取消：券退回可用状态并退还活动预算
    if stage == pricing.STAGE_BEFORE_ACCEPT:
        campaigns.release_coupons(conn, order_id, decimals)
    return split.as_payload(decimals)


# --------------------------------------------------------------- 工具 ------
def _rule_for(conn: sqlite3.Connection, order) -> dict:
    rule = rules.rule_by_id(conn, order["rule_id"])
    if rule is not None:
        return rule
    rule = rules.active_rule(conn, order["country"], order["ordered_ts"], timeutil.now_sort())
    if rule is None:
        raise OrderError(404, "RULE_NOT_FOUND", f"订单 {order['order_id']} 命中的规则已失效")
    return rule


def _stage_event(conn: sqlite3.Connection, order_id: str, event_type: str, payload: dict) -> None:
    event_id = str(payload.get("event_id") or "").strip() or f"STG_{event_type}_{order_id}"
    conn.execute(
        "INSERT INTO staged_events(order_id, event_type, event_id, payload, received_at, received_ts)"
        " VALUES(?,?,?,?,?,?) ON CONFLICT(order_id, event_type, event_id) DO NOTHING",
        (
            order_id,
            event_type,
            event_id,
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            timeutil.now_display(),
            timeutil.now_sort(),
        ),
    )


def stage_refund_event(conn: sqlite3.Connection, order_id: str, payload: dict) -> None:
    """暂存一笔尚未落账的退款事件（乱序到达时用）。"""
    _stage_event(conn, order_id, EVENT_REFUND, payload)


def staged_refunds(conn: sqlite3.Connection, order_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM staged_events WHERE order_id=? AND event_type=? ORDER BY received_ts, event_id",
        (order_id, EVENT_REFUND),
    ).fetchall()
    return [_json_load(row["payload"], {}) for row in rows]


def _drain_staged_refunds(conn: sqlite3.Connection, order_id: str, rule: dict) -> None:
    """完单落账后自动依序回冲此前暂存的退款事件。"""
    import refunds as refunds_mod

    payloads = staged_refunds(conn, order_id)
    if not payloads:
        return
    order = _order_row(conn, order_id)
    if order is None:
        return
    decimals = int(rule["currency_decimals"])
    order_ctx = dict(order)
    order_ctx["_rule"] = rule
    for payload in payloads:
        try:
            refunds_mod.apply_refund(conn, order_ctx, payload, decimals)
        except refunds_mod.RefundError:
            continue
    conn.execute("DELETE FROM staged_events WHERE order_id=? AND event_type=?", (order_id, EVENT_REFUND))


def _existing_splits(conn: sqlite3.Connection, order_id: str) -> dict:
    row = conn.execute(
        "SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,"
        " currency FROM ledger_entries WHERE order_id=? AND entry_type=? ORDER BY seq DESC LIMIT 1",
        (order_id, ledger.ENTRY_SETTLEMENT),
    ).fetchone()
    if row is None:
        return {
            "customer_paid": "0.00",
            "merchant_net": "0.00",
            "platform_net": "0.00",
            "agent_net": "0.00",
            "rider_net": "0.00",
            "tax_amount": "0.00",
        }
    return {
        "customer_paid": row["customer_cash_delta"],
        "merchant_net": row["merchant_delta"],
        "platform_net": row["platform_delta"],
        "agent_net": row["agent_delta"],
        "rider_net": row["rider_delta"],
        "tax_amount": row["tax_delta"],
    }


def order_detail(conn: sqlite3.Connection, order_id: str):
    return _order_row(conn, order_id)


def order_rule(conn: sqlite3.Connection, order) -> dict:
    """给退款模块使用的规则上下文。"""
    return _rule_for(conn, order)
