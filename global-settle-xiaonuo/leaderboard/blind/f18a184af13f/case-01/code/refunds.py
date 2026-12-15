# -*- coding: utf-8 -*-
"""售后多次部分退款、骑手配送补贴调整与零尾差累计轧差。

**累计轧差机制**（本模块的核心设计）：

退款不是"每次独立算一遍"，而是维护订单维度的累计状态
（``refund_states``）：已退商品额 / 已退净额 / 已退税额 / 已退运费 / 已退现金，
以及各方累计回冲额。每次退款只按"新的累计比例"重算各方的**累计**回冲，
本次分录 = 新累计 − 旧累计。

这样做的两个好处：

1. **零尾差**：当累计退满 100% 时，各方累计回冲恰好等于其原始分录金额，
   剩余净额精确归零（不会出现残留 ±0.01 的死账）；
2. **多次退款不重复扣**：累计比例天然单调，不会因为多次部分退款而把
   佣金、税款重复回冲。

责任归属（``reason``）：

======================  =====================================================
reason                   责任划分
======================  =====================================================
ORDER_ABORTED           商品、税、平台/代理佣金按累计退还比例回冲；骑手配送费
                        按退还运费比例同步扣回
FOOD_QUALITY /          骑手配送收入一分不扣；退还给顾客的配送费窟窿由责任
MISSING_ITEM /          商家承担；商品与税仍按比例回冲
MERCHANT_DELAY
GOODWILL                骑手与商家均不担责，退款全部由平台承担（税与商家收入
                        不变）
======================  =====================================================
"""
from __future__ import annotations

import json
import sqlite3

import ledger
import timeutil
from money import ZERO, fmt, quantize, to_decimal
ONE = to_decimal("1")

REASON_ORDER_ABORTED = "ORDER_ABORTED"
REASON_MERCHANT_FAULT = ("FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY")
REASON_GOODWILL = "GOODWILL"
REFUND_REASONS = (REASON_ORDER_ABORTED,) + REASON_MERCHANT_FAULT + (REASON_GOODWILL,)

STATUS_APPLIED = "APPLIED"
STATUS_PENDING_ORDER = "PENDING_ORDER"


class RefundError(Exception):
    """退款相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


# ------------------------------------------------------- 订单结算事实 --------
def settlement_facts(conn: sqlite3.Connection, order) -> dict | None:
    """取订单的结算事实（供退款回冲使用）。

    第 1 轮创建的老订单没有新增的快照列，此时从总账分录 + 订单行反推，
    保证第 2 轮的新接口同样可以操作老订单。
    """
    row = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id=? AND entry_type=? ORDER BY seq DESC LIMIT 1",
        (order["order_id"], ledger.ENTRY_SETTLEMENT),
    ).fetchone()
    if row is None:
        return None
    lines = json.loads(order["lines"] or "[]")
    delivery = json.loads(order["delivery_pricing"] or "{}")
    gross_goods = sum((to_decimal(l.get("unit_price", "0")) * to_decimal(l.get("qty", 0)) for l in lines), ZERO)
    delivery_paid = to_decimal(delivery.get("customer_delivery_fee", "0"), "delivery")
    net_goods = to_decimal(order["net_goods"], "net_goods")
    if net_goods == ZERO:
        net_goods = to_decimal(row["net_goods"], "net_goods")
    rider_income = to_decimal(row["rider_delta"], "rider_delta")
    commission_platform = to_decimal(order["commission_platform"], "commission_platform")
    commission_agent = to_decimal(order["commission_agent"], "commission_agent")
    platform_net = to_decimal(row["platform_delta"], "platform_delta")
    if commission_platform == ZERO:
        # 老订单回推：平台净额 = 平台佣金 - (顾客实付配送费 - 骑手收入)
        commission_platform = platform_net + delivery_paid - rider_income
    if commission_agent == ZERO:
        commission_agent = to_decimal(row["agent_delta"], "agent_delta")
    return {
        "entry": row,
        "stage": row["stage"],
        "period": row["period"],
        "currency": row["currency"],
        "gross_goods": to_decimal(order["gross_goods"], "gross_goods") or gross_goods,
        "net_goods": net_goods,
        "tax": to_decimal(row["tax_delta"], "tax_delta"),
        "merchant_net": to_decimal(row["merchant_delta"], "merchant_delta"),
        "platform_net": platform_net,
        "agent_net": to_decimal(row["agent_delta"], "agent_delta"),
        "rider_income": rider_income,
        "delivery_paid": to_decimal(order["delivery_paid"], "delivery_paid") or delivery_paid,
        "commission_platform": commission_platform,
        "commission_agent": commission_agent,
        "tax_breakdown": json.loads(row["tax_breakdown"] or "{}"),
        "rule_id": order["rule_id"],
    }


def _state_row(conn: sqlite3.Connection, order_id: str):
    return conn.execute("SELECT * FROM refund_states WHERE order_id=?", (order_id,)).fetchone()


def _state_values(row) -> dict:
    if row is None:
        return {
            "refunded_gross": ZERO, "refunded_net": ZERO, "refunded_tax": ZERO,
            "refunded_delivery": ZERO, "cash_out": ZERO, "clawback_merchant": ZERO,
            "clawback_platform": ZERO, "clawback_agent": ZERO, "clawback_rider": ZERO,
            "clawback_tax": ZERO,
        }
    return {
        "refunded_gross": to_decimal(row["refunded_gross"], "refunded_gross"),
        "refunded_net": to_decimal(row["refunded_net"], "refunded_net"),
        "refunded_tax": to_decimal(row["refunded_tax"], "refunded_tax"),
        "refunded_delivery": to_decimal(row["refunded_delivery"], "refunded_delivery"),
        "cash_out": to_decimal(row["cash_out"], "cash_out"),
        "clawback_merchant": to_decimal(row["clawback_merchant"], "clawback_merchant"),
        "clawback_platform": to_decimal(row["clawback_platform"], "clawback_platform"),
        "clawback_agent": to_decimal(row["clawback_agent"], "clawback_agent"),
        "clawback_rider": to_decimal(row["clawback_rider"], "clawback_rider"),
        "clawback_tax": to_decimal(row["clawback_tax"], "clawback_tax"),
    }


def _save_state(conn: sqlite3.Connection, order_id: str, state: dict, decimals: int) -> None:
    conn.execute(
        "INSERT INTO refund_states(order_id, refunded_gross, refunded_net, refunded_tax,"
        " refunded_delivery, cash_out, clawback_merchant, clawback_platform, clawback_agent,"
        " clawback_rider, clawback_tax) VALUES(?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(order_id) DO UPDATE SET refunded_gross=excluded.refunded_gross,"
        " refunded_net=excluded.refunded_net, refunded_tax=excluded.refunded_tax,"
        " refunded_delivery=excluded.refunded_delivery, cash_out=excluded.cash_out,"
        " clawback_merchant=excluded.clawback_merchant, clawback_platform=excluded.clawback_platform,"
        " clawback_agent=excluded.clawback_agent, clawback_rider=excluded.clawback_rider,"
        " clawback_tax=excluded.clawback_tax",
        (
            order_id,
            fmt(state["refunded_gross"], decimals),
            fmt(state["refunded_net"], decimals),
            fmt(state["refunded_tax"], decimals),
            fmt(state["refunded_delivery"], decimals),
            fmt(state["cash_out"], decimals),
            fmt(state["clawback_merchant"], decimals),
            fmt(state["clawback_platform"], decimals),
            fmt(state["clawback_agent"], decimals),
            fmt(state["clawback_rider"], decimals),
            fmt(state["clawback_tax"], decimals),
        ),
    )


# ------------------------------------------------------------ 退款计算 --------
def _line_tax_split(facts: dict, order, amount, decimals: int) -> tuple:
    """把一笔商品退款额拆成 (净额, 税额)。"""
    rule = order.get("_rule") or {}
    tax_mode = str(rule.get("tax_mode") or "INCLUSIVE").upper()
    category = order.get("_refund_category") or ""
    rate = to_decimal(
        (rule.get("category_tax_rates") or {}).get(category, rule.get("default_tax_rate", "0")),
        "tax_rate",
    )
    amount = to_decimal(amount, "refund_amount")
    if tax_mode == "INCLUSIVE":
        net = quantize(amount / (1 + rate), decimals) if rate > ZERO else amount
        tax = amount - net
    else:
        net = amount
        tax = quantize(amount * rate, decimals)
    return net, tax


def _refunded_lines(conn: sqlite3.Connection, order_id: str) -> dict:
    """统计该订单历史上已按行退掉的金额（用于整单比例分摊时的余额扣减）。"""
    used: dict = {}
    for row in conn.execute("SELECT line_refunds FROM refunds WHERE order_id=?", (order_id,)):
        try:
            items = json.loads(row["line_refunds"] or "[]")
        except (TypeError, ValueError):
            continue
        for item in items:
            line_id = str(item.get("line_id"))
            used[line_id] = used.get(line_id, ZERO) + to_decimal(item.get("amount", "0"), "amount")
    return used


def _allocate_items(conn: sqlite3.Connection, facts: dict, order, payload: dict, decimals: int) -> tuple:
    """计算本次退款覆盖的商品行，返回 (净额, 税额, 明细)。

    * 指定了 ``line_refunds`` 则按行退额；
    * 否则按 ``refund_items_amount`` 在**尚未退完**的商品行之间按行原价占比分摊。
    """
    lines = json.loads(order["lines"] or "[]")
    rule = order.get("_rule") or {}
    rates = rule.get("category_tax_rates") or {}
    default_rate = to_decimal(rule.get("default_tax_rate", "0"), "default_tax_rate")
    tax_mode = str(rule.get("tax_mode") or "INCLUSIVE").upper()
    already = _refunded_lines(conn, order["order_id"])

    line_refunds = payload.get("line_refunds") or []
    items = []
    if line_refunds:
        for item in line_refunds:
            if not isinstance(item, dict):
                raise RefundError(400, "INVALID_REQUEST", "line_refunds 元素必须是对象")
            line_id = str(item.get("line_id") or "")
            amount = to_decimal(item.get("refund_amount", "0"), "refund_amount")
            if amount <= ZERO:
                continue
            match = next((l for l in lines if str(l.get("line_id")) == line_id), None)
            if match is None:
                raise RefundError(400, "INVALID_LINE", f"订单中不存在商品行: {line_id}")
            gross_line = to_decimal(match.get("unit_price", "0")) * to_decimal(match.get("qty", 0))
            used_line = already.get(line_id, ZERO)
            if used_line + amount > gross_line:
                raise RefundError(409, "REFUND_EXCEEDS_ORDER", f"商品行 {line_id} 退款超过可退余额")
            category = str(match.get("category") or "").upper()
            rate = to_decimal(rates.get(category, default_rate), "tax_rate")
            if tax_mode == "INCLUSIVE":
                net = quantize(amount / (1 + rate), decimals) if rate > ZERO else amount
                tax = amount - net
            else:
                net = amount
                tax = quantize(amount * rate, decimals)
            items.append({"line_id": line_id, "amount": amount, "net": net, "tax": tax})
    else:
        pool = to_decimal(payload.get("refund_items_amount", "0"), "refund_items_amount")
        if pool > ZERO:
            # 在尚未退完的商品行之间按行原价占比分摊
            remaining = []
            for line in lines:
                gross = to_decimal(line.get("unit_price", "0")) * to_decimal(line.get("qty", 0))
                left = gross - already.get(str(line.get("line_id")), ZERO)
                if left > ZERO:
                    remaining.append((line, left))
            total = sum((left for _, left in remaining), ZERO)
            if total <= ZERO:
                raise RefundError(409, "REFUND_EXCEEDS_ORDER", "订单商品金额已全部退完")
            if pool > total:
                raise RefundError(409, "REFUND_EXCEEDS_ORDER", "退款商品金额超过订单可退余额")
            allocated = []
            for index, (line, left) in enumerate(remaining):
                amount = quantize(pool * left / total, decimals)
                if index == len(remaining) - 1:
                    amount = pool - sum(a["amount"] for a in allocated)
                allocated.append({"line_id": str(line.get("line_id")), "amount": amount, "line": line})
            for item in allocated:
                category = str(item["line"].get("category") or "").upper()
                rate = to_decimal(rates.get(category, default_rate), "tax_rate")
                amount = item["amount"]
                if tax_mode == "INCLUSIVE":
                    net = quantize(amount / (1 + rate), decimals) if rate > ZERO else amount
                    tax = amount - net
                else:
                    net = amount
                    tax = quantize(amount * rate, decimals)
                item["net"] = net
                item["tax"] = tax
                items.append(item)

    net_sum = sum((i["net"] for i in items), ZERO)
    tax_sum = sum((i["tax"] for i in items), ZERO)
    gross_sum = sum((i["amount"] for i in items), ZERO)
    return net_sum, tax_sum, gross_sum, items


def apply_refund(conn: sqlite3.Connection, order, payload: dict, decimals: int) -> dict:
    """对已完单订单执行一次部分 / 全额退款。"""
    order_id = order["order_id"]
    reason = str(payload.get("reason") or "").strip().upper()
    if reason not in REFUND_REASONS:
        raise RefundError(400, "INVALID_REQUEST", f"退款原因非法: {reason}")
    refund_id = str(payload.get("refund_id") or "").strip()
    if not refund_id:
        raise RefundError(400, "INVALID_REQUEST", "refund_id 不能为空")

    existing = conn.execute("SELECT * FROM refunds WHERE refund_id=?", (refund_id,)).fetchone()
    if existing is not None:
        return {"ok": True, "refund_id": refund_id, "order_id": existing["order_id"],
                "duplicate": True, "status": existing["status"]}

    facts = settlement_facts(conn, order)
    if facts is None:
        raise RefundError(409, "ORDER_NOT_SETTLED", f"订单 {order_id} 尚未完单结算，无法退款")

    state = _state_values(_state_row(conn, order_id))
    order_rule = order.get("_rule") or {}
    order["_rule"] = order_rule
    order["_state"] = state

    net_sum, tax_sum, gross_sum, items = _allocate_items(conn, facts, order, payload, decimals)
    delivery_refund = to_decimal(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount")
    if delivery_refund < ZERO:
        raise RefundError(400, "INVALID_AMOUNT", "refund_delivery_amount 不能为负")
    explicit_tax = payload.get("refund_tax_amount")
    if explicit_tax is not None:
        tax_sum = to_decimal(explicit_tax, "refund_tax_amount")
    cash_out = net_sum + tax_sum + delivery_refund
    requested_total = payload.get("total_refund_to_customer")
    if requested_total is not None:
        cash_out = to_decimal(requested_total, "total_refund_to_customer")

    # ---- 累计状态推进 ----
    new_gross = state["refunded_gross"] + gross_sum
    new_net = state["refunded_net"] + net_sum
    new_tax = state["refunded_tax"] + tax_sum
    new_delivery = state["refunded_delivery"] + delivery_refund
    new_cash = state["cash_out"] + cash_out

    order_net = facts["net_goods"]
    delivery_paid = facts["delivery_paid"]
    ratio_g = (new_net / order_net) if order_net > ZERO else ZERO
    if ratio_g > ONE:
        ratio_g = ONE
    ratio_d = (new_delivery / delivery_paid) if delivery_paid > ZERO else ZERO
    if ratio_d > ONE:
        ratio_d = ONE

    pc = facts["commission_platform"]
    ac = facts["commission_agent"]
    full = ratio_g >= ONE and (delivery_paid <= ZERO or ratio_d >= ONE)

    # 回冲口径：平台 / 代理按"佣金 × 累计退还比例"回冲，商家拿回净额扣除佣金回冲
    platform_commission_c = pc * ratio_g
    agent_commission_c = ac * ratio_g
    if reason == REASON_ORDER_ABORTED:
        # 履约中止：商品、税、平台与代理佣金按累计退还比例轧差回冲，
        # 骑手配送费按退还运费比例同步扣回
        cum_merchant = new_net - platform_commission_c - agent_commission_c
        cum_agent = agent_commission_c
        cum_rider = facts["rider_income"] * ratio_d
        cum_tax = new_tax
        cum_platform = platform_commission_c + (delivery_paid - facts["rider_income"]) * ratio_d
    elif reason == REASON_GOODWILL:
        # 平台客服关怀：骑手与商家均不担责，税与商家收入不变
        cum_merchant = ZERO
        cum_agent = ZERO
        cum_rider = ZERO
        cum_tax = ZERO
        cum_platform = new_cash
    else:  # 商家责任：骑手配送收入一分不扣，配送费窟窿由责任商家承担
        cum_merchant = new_net - platform_commission_c - agent_commission_c + new_delivery
        cum_agent = agent_commission_c
        cum_rider = ZERO
        cum_tax = new_tax
        cum_platform = platform_commission_c

    if reason == REASON_ORDER_ABORTED and full:
        # 退满 100%：各方累计回冲精确等于原始分录，剩余净额严格归零（无 ±0.01 死账）
        cum_merchant = facts["merchant_net"]
        cum_agent = facts["agent_net"]
        cum_rider = facts["rider_income"]
        cum_tax = facts["tax"]
        cum_platform = facts["platform_net"]

    delta_merchant = cum_merchant - state["clawback_merchant"]
    delta_agent = cum_agent - state["clawback_agent"]
    delta_rider = cum_rider - state["clawback_rider"]
    delta_tax = cum_tax - state["clawback_tax"]
    delta_platform = cum_platform - state["clawback_platform"]
    delta_cash = -(new_cash - state["cash_out"])

    # 写入分录
    refunded_at = payload.get("refunded_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    refunded_ts = timeutil.sort_key(refunded_at, "refunded_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")
    count = conn.execute("SELECT COUNT(*) FROM refunds WHERE order_id=?", (order_id,)).fetchone()[0]
    entry_id = ledger.entry_id_for(int(order["seq"]), f"R{int(count) + 1}")
    occurred_ts = facts["entry"]["occurred_ts"]

    ledger.write_entry(
        conn,
        ledger.Entry(
            entry_id=entry_id,
            seq=int(order["seq"]) * 100 + int(count) + 1,
            order_id=order_id,
            event_type="REFUND",
            entry_type=ledger.ENTRY_REFUND,
            period=facts["period"],
            currency=facts["currency"],
            country=order["country"],
            merchant_id=order["merchant_id"],
            agent_id=order["agent_id"],
            rider_id=order["rider_id"],
            merchant_delta=-delta_merchant,
            platform_delta=-delta_platform,
            agent_delta=-delta_agent,
            rider_delta=-delta_rider,
            tax_delta=-delta_tax,
            customer_cash_delta=delta_cash,
            commission_platform=-platform_commission_c,
            commission_agent=-agent_commission_c,
            occurred_at=timeutil.display(refunded_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=occurred_ts,
            recorded_ts=recorded_ts,
            stage=facts["stage"],
            released_at=facts["entry"]["released_at"],
            released_ts=facts["entry"]["released_ts"],
            delay_days=int(facts["entry"]["delay_days"]),
            explanation=f"Order refund settlement ({reason})",
            gmv_contrib=-net_sum,
            net_goods=-net_sum,
            refund_id=refund_id,
            decimals=decimals,
        ),
    )

    new_state = {
        "refunded_gross": new_gross,
        "refunded_net": new_net,
        "refunded_tax": new_tax,
        "refunded_delivery": new_delivery,
        "cash_out": new_cash,
        "clawback_merchant": cum_merchant,
        "clawback_platform": cum_platform,
        "clawback_agent": cum_agent,
        "clawback_rider": cum_rider,
        "clawback_tax": cum_tax,
    }
    _save_state(conn, order_id, new_state, decimals)

    conn.execute(
        "INSERT INTO refunds(refund_id, order_id, event_id, reason, status, line_refunds,"
        " refund_items_amount, refund_delivery_amount, refund_tax_amount, total_refund_to_customer,"
        " cash_out, refunded_at, refunded_ts, recorded_at, recorded_ts, seq)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            refund_id,
            order_id,
            payload.get("event_id"),
            reason,
            STATUS_APPLIED,
            json.dumps(
                [
                    {
                        "line_id": item.get("line_id"),
                        "amount": fmt(item.get("amount", ZERO), decimals),
                        "net": fmt(item.get("net", ZERO), decimals),
                        "tax": fmt(item.get("tax", ZERO), decimals),
                    }
                    for item in items
                ],
                ensure_ascii=False,
            ),
            payload.get("refund_items_amount"),
            fmt(delivery_refund, decimals),
            payload.get("refund_tax_amount"),
            fmt(cash_out, decimals),
            fmt(cash_out, decimals),
            timeutil.display(refunded_at),
            refunded_ts,
            timeutil.display(recorded_at),
            recorded_ts,
            int(count) + 1,
        ),
    )
    return {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": False,
            "status": STATUS_APPLIED}


def list_refunds(conn: sqlite3.Connection, order_id: str, as_of_ts: str | None = None) -> dict:
    """#18 查询订单历史退款列表。"""
    sql = "SELECT * FROM refunds WHERE order_id=?"
    params: list = [order_id]
    if as_of_ts:
        sql += " AND recorded_ts<=?"
        params.append(as_of_ts)
    sql += " ORDER BY seq"
    rows = conn.execute(sql, params).fetchall()
    refunds = []
    total = ZERO
    for row in rows:
        refunds.append(
            {
                "refund_id": row["refund_id"],
                "reason": row["reason"],
                "total_refund_to_customer": row["total_refund_to_customer"],
                "status": row["status"],
                "refunded_at": row["refunded_at"],
            }
        )
        total += to_decimal(row["total_refund_to_customer"], "total_refund_to_customer")
    return {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(refunds),
        "refunded_total": fmt(total, 2),
        "refunds": refunds,
    }


# ------------------------------------------------- 配送补贴调整（#19）--------
def adjust_delivery(conn: sqlite3.Connection, order, payload: dict, decimals: int) -> dict:
    """#19 已完单追加骑手补贴（平台与代理按比例共担，顾客实付与商家货款不动）。"""
    order_id = order["order_id"]
    adjustment_id = str(payload.get("adjustment_id") or "").strip()
    if not adjustment_id:
        raise RefundError(400, "INVALID_REQUEST", "adjustment_id 不能为空")
    existing = conn.execute(
        "SELECT entry_id FROM ledger_entries WHERE adjustment_id=?", (adjustment_id,)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}

    extra = to_decimal(payload.get("extra_rider_payout", "0"), "extra_rider_payout")
    if extra <= ZERO:
        raise RefundError(400, "INVALID_AMOUNT", "extra_rider_payout 必须为正")
    platform_ratio = to_decimal(payload.get("platform_share_ratio", "1"), "platform_share_ratio")
    agent_ratio = to_decimal(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
    total_ratio = platform_ratio + agent_ratio
    if total_ratio <= ZERO:
        platform_ratio, agent_ratio = ONE, ZERO
    else:
        platform_ratio /= total_ratio
        agent_ratio /= total_ratio
    platform_share = quantize(extra * platform_ratio, decimals)
    agent_share = quantize(extra * agent_ratio, decimals)

    facts = settlement_facts(conn, order)
    if facts is None:
        raise RefundError(409, "ORDER_NOT_SETTLED", f"订单 {order_id} 尚未完单结算，无法追加补贴")

    occurred_at = payload.get("occurred_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    occurred_ts = timeutil.sort_key(occurred_at, "occurred_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")
    count = conn.execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE order_id=? AND entry_type=?",
        (order_id, ledger.ENTRY_DELIVERY_ADJUSTMENT),
    ).fetchone()[0]
    entry_id = ledger.entry_id_for(int(order["seq"]), f"D{int(count) + 1}")

    ledger.write_entry(
        conn,
        ledger.Entry(
            entry_id=entry_id,
            seq=int(order["seq"]) * 100 + 50 + int(count) + 1,
            order_id=order_id,
            event_type="DELIVERY_ADJUSTMENT",
            entry_type=ledger.ENTRY_DELIVERY_ADJUSTMENT,
            period=facts["period"],
            currency=facts["currency"],
            country=order["country"],
            merchant_id=None,
            agent_id=order["agent_id"],
            rider_id=order["rider_id"],
            merchant_delta=ZERO,
            platform_delta=-platform_share,
            agent_delta=-agent_share,
            rider_delta=extra,
            tax_delta=ZERO,
            customer_cash_delta=ZERO,
            occurred_at=timeutil.display(occurred_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=occurred_ts,
            recorded_ts=recorded_ts,
            stage=facts["stage"],
            released_at=facts["entry"]["released_at"],
            released_ts=facts["entry"]["released_ts"],
            delay_days=int(facts["entry"]["delay_days"]),
            explanation=payload.get("reason") or "Delivery adjustment",
            adjustment_id=adjustment_id,
            decimals=decimals,
        ),
    )
    return {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
