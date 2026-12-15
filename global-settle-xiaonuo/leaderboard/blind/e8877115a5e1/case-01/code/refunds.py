# -*- coding: utf-8 -*-
"""售后退款（多次部分退）与已完单骑手补贴追加。

**零尾差铁律的实现**：不做「每次按比例算增量」，而是维护每个当事方的**累计应回冲目标**，
本次分录 = 新目标 − 旧目标。目标按『累计已回冲商品现金 / 商品可退现金』的累计比例量化，
且四项目标之和被强制校正为累计回冲现金（尾差落商家）。因此当累计退满 100% 时，
各项目标恰好等于原分账额，五方剩余净额精确归零，不会残留 ±1 分钱死账。

责任归属（见 TASK_ROUND2.md）：
- ORDER_ABORTED        商品/税/佣金按累计比例回冲，骑手配送费按退还运费比例同步扣回；
- FOOD_QUALITY 等商家责任  骑手一分不扣，退给顾客的运费由责任商家承担；
- GOODWILL             骑手与商家均不担责，关怀金额全部由平台承担。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import ledger
from errors import bad_request, conflict
from money import ONE, ZERO, AmountError, divide, fmt, multiply, parse_amount, quantize
from pricing import CouponSpec, compute_financials, allocate_discount
from timeutil import period_of

REFUND_REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")
MERCHANT_FAULT_REASONS = ("FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY")
GOODS_PARTIES = ("merchant", "platform", "agent", "tax")
DELIVERY_PARTIES = ("rider", "platform", "agent")


def _dec(value: Any, field: str = "amount") -> Decimal:
    return parse_amount(value, field, allow_negative=True)


@dataclass
class OrderComponents:
    """把已结算订单的五方净额拆成『商品侧』与『配送侧』两本账。"""

    goods_cash: Decimal
    merchant_goods: Decimal
    platform_goods: Decimal
    agent_goods: Decimal
    tax: Decimal
    base: Decimal
    delivery_fee: Decimal
    rider_delivery: Decimal
    platform_delivery: Decimal
    agent_delivery: Decimal
    platform_commission: Decimal = ZERO   # 纯佣金（不含平台出资的券补贴）
    agent_commission: Decimal = ZERO


def order_components(conn, order, decimals: int = 2) -> OrderComponents:
    splits = json.loads(order["splits_json"] or "{}")
    merchant = _dec(splits.get("merchant_net", "0"))
    platform = _dec(splits.get("platform_net", "0"))
    agent = _dec(splits.get("agent_net", "0"))
    rider = _dec(splits.get("rider_net", "0"))
    tax = _dec(splits.get("tax_amount", "0"))
    delivery_fee = _dec(order["delivery_fee"] or "0")
    customer_paid = _dec(order["customer_paid"] or "0")
    goods_cash = customer_paid - delivery_fee
    platform_delivery = delivery_fee - rider

    rider_adj = ZERO
    platform_adj = ZERO
    agent_adj = ZERO
    for row in conn.execute(
        "SELECT rider_delta, platform_delta, agent_delta FROM delivery_adjustments WHERE order_id = ?",
        (order["order_id"],),
    ).fetchall():
        rider_adj += _dec(row["rider_delta"])
        platform_adj += _dec(row["platform_delta"])
        agent_adj += _dec(row["agent_delta"])

    # 纯佣金 = 净额 + 该方出资的券补贴（券补贴是代顾客付钱，不属于佣金）
    specs = coupon_specs_from_json(json.loads(order["coupons_json"] or "[]"))
    discount_platform = sum(
        (quantize(multiply(s.discount, s.platform_ratio), decimals) for s in specs), ZERO
    )
    discount_agent = sum(
        (quantize(multiply(s.discount, s.agent_ratio), decimals) for s in specs), ZERO
    )

    return OrderComponents(
        goods_cash=goods_cash,
        merchant_goods=merchant,
        platform_goods=platform - platform_delivery,
        agent_goods=agent,
        tax=tax,
        base=_dec(order["goods_net"] or "0"),
        delivery_fee=delivery_fee,
        rider_delivery=rider + rider_adj,
        platform_delivery=platform_delivery + platform_adj,
        agent_delivery=agent_adj,
        platform_commission=(platform - platform_delivery) + discount_platform,
        agent_commission=agent + discount_agent,
    )


def rebuild_financials(order, rule):
    """用订单落盘的原始入参重算逐行金额（老订单同样适用，无需额外冗余字段）。"""
    lines = json.loads(order["lines_json"] or "[]")
    delivery = json.loads(order["delivery_json"] or "{}")
    fx = parse_amount(order["fx_rate"] or "1", "fx_rate")
    coupons = coupon_specs_from_json(json.loads(order["coupons_json"] or "[]"))
    return compute_financials(
        lines, delivery, rule, fx, order["tax_charged"],
        order["rider_tier"] or "STANDARD", coupons,
    )


def coupon_specs_from_json(raw: list) -> list[CouponSpec]:
    specs = []
    for item in raw or []:
        if not isinstance(item, dict) or "discount" not in item:
            continue
        specs.append(CouponSpec(
            coupon_id=item.get("coupon_id"),
            campaign_id=item.get("campaign_id"),
            discount=parse_amount(item.get("discount", "0"), "discount"),
            platform_ratio=parse_amount(item.get("platform_ratio", "0"), "platform_ratio"),
            agent_ratio=parse_amount(item.get("agent_ratio", "0"), "agent_ratio"),
            merchant_ratio=parse_amount(item.get("merchant_ratio", "0"), "merchant_ratio"),
            allowed_categories=item.get("allowed_categories"),
        ))
    return specs


def specs_to_json(specs: list[CouponSpec]) -> list[dict]:
    return [{
        "coupon_id": s.coupon_id,
        "campaign_id": s.campaign_id,
        "discount": str(s.discount),
        "platform_ratio": str(s.platform_ratio),
        "agent_ratio": str(s.agent_ratio),
        "merchant_ratio": str(s.merchant_ratio),
        "allowed_categories": s.allowed_categories,
    } for s in specs]


def _cumulative(conn, order_id: str) -> dict:
    rows = conn.execute(
        "SELECT * FROM refunds WHERE order_id = ? AND status = 'APPLIED' ORDER BY id ASC",
        (order_id,),
    ).fetchall()
    state = {
        "goods_refund": ZERO,
        "delivery_refund": ZERO,
        "goods_reversed": ZERO,
        "delivery_reversed": ZERO,
        "base_reversed": ZERO,
        "goods_targets": {k: ZERO for k in GOODS_PARTIES},
        "delivery_targets": {k: ZERO for k in DELIVERY_PARTIES},
        "commission_targets": {"platform": ZERO, "agent": ZERO},
        "count": 0,
    }
    for row in rows:
        state["goods_refund"] += _dec(row["goods_refund"])
        state["delivery_refund"] += _dec(row["delivery_refund"])
        state["goods_reversed"] += _dec(row["goods_reversed"])
        state["delivery_reversed"] += _dec(row["delivery_reversed"])
        state["base_reversed"] += _dec(row["base_reversed"])
        state["count"] += 1
        components = json.loads(row["components_json"] or "{}")
        for key in ("goods_targets", "delivery_targets", "commission_targets"):
            for party, value in (components.get(key) or {}).items():
                if party in state[key]:
                    state[key][party] = _dec(value)
    return state


def _resolve_goods_refund(payload: dict, fin, state: dict, decimals: int,
                          rate: Decimal = ONE) -> tuple[Decimal, dict[str, Decimal]]:
    """解析本次商品退款：按行明细优先，否则按 refund_items_amount 在剩余可退行间比例分摊。"""
    refundable = {lt.line_id: lt.refundable_cash for lt in fin.lines}
    already = state.get("line_refunded", {})
    per_line: dict[str, Decimal] = {}

    line_refunds = payload.get("line_refunds")
    if line_refunds:
        if not isinstance(line_refunds, list):
            raise bad_request("line_refunds 必须是数组")
        for item in line_refunds:
            if not isinstance(item, dict):
                raise bad_request("line_refunds 元素必须是对象")
            line_id = (item.get("line_id") or "").strip()
            if line_id not in refundable:
                raise bad_request(f"未知商品行: {line_id!r}")
            amount = parse_amount(item.get("refund_amount"), "refund_amount")
            if rate != ONE:
                amount = quantize(multiply(amount, rate), decimals)
            per_line[line_id] = per_line.get(line_id, ZERO) + amount
    else:
        raw = payload.get("refund_items_amount")
        if raw is not None and str(raw).strip() != "":
            total = parse_amount(raw, "refund_items_amount")
            if rate != ONE:
                total = quantize(multiply(total, rate), decimals)
            remaining = [lt.line_id for lt in fin.lines
                         if refundable[lt.line_id] - already.get(lt.line_id, ZERO) > ZERO]
            pool = sum((refundable[lid] - already.get(lid, ZERO) for lid in remaining), ZERO)
            if pool <= ZERO:
                raise conflict("商品已无可退余额", "REFUND_EXCEEDS_ORDER")
            if total > pool:
                raise conflict("退款金额超过剩余可退商品金额", "REFUND_EXCEEDS_ORDER")
            alloc = allocate_discount(
                [refundable[lid] - already.get(lid, ZERO) for lid in remaining],
                [True] * len(remaining), total, decimals,
            )
            for lid, value in zip(remaining, alloc):
                if value > ZERO:
                    per_line[lid] = value

    for line_id, amount in per_line.items():
        left = refundable[line_id] - already.get(line_id, ZERO)
        if amount > left:
            raise conflict(
                f"商品行 {line_id} 累计退款超过可退金额（剩余 {left}）", "REFUND_EXCEEDS_ORDER"
            )
    return sum(per_line.values(), ZERO), per_line


def apply_refund(conn, order, payload: dict, recorded_at: str, rule, decimals: int,
                 currency: str) -> dict:
    """对已完单订单执行一次售后退款：算五方回冲 → 写总账 → 冲资金池 → 回冲阶梯 GMV。"""
    refund_id = (payload.get("refund_id") or "").strip()
    if not refund_id:
        raise bad_request("refund_id 缺失")
    order_id = order["order_id"]

    existing = conn.execute("SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    if existing is not None and existing["status"] == "APPLIED":
        return {"ok": True, "refund_id": refund_id, "order_id": order_id,
                "duplicate": True, "status": "APPLIED"}

    reason = (payload.get("reason") or "").strip().upper()
    if reason not in REFUND_REASONS:
        raise bad_request(f"reason 非法: {reason!r}")

    refunded_at = payload["_refunded_at"]
    fin = rebuild_financials(order, rule)
    state = _cumulative(conn, order_id)
    state["line_refunded"] = _line_refunded(conn, order_id)
    comp = order_components(conn, order, decimals)

    # 退款金额按订单币种给出：未单独指定 fx_rate 时沿用原单锁定的结算汇率，避免汇兑损益错配
    raw_fx = payload.get("fx_rate")
    order_fx = parse_amount(order["fx_rate"] or "1", "fx_rate")
    rate = (parse_amount(raw_fx, "fx_rate")
            if raw_fx is not None and str(raw_fx).strip() != "" else order_fx)

    delivery_refund = parse_amount(payload.get("refund_delivery_amount") or "0", "refund_delivery_amount")
    if rate != ONE:
        delivery_refund = quantize(multiply(delivery_refund, rate), decimals)
    if state["delivery_refund"] + delivery_refund > comp.delivery_fee:
        raise conflict("运费累计退款超过顾客实付配送费", "REFUND_EXCEEDS_ORDER")

    if reason == "GOODWILL":
        goods_refund = ZERO
        per_line: dict[str, Decimal] = {}
        total_refund = payload.get("total_refund_to_customer")
        total_refund = (parse_amount(total_refund, "total_refund_to_customer")
                        if total_refund is not None else delivery_refund)
        if rate != ONE:
            total_refund = quantize(multiply(total_refund, rate), decimals)
        if total_refund > _dec(order["customer_paid"] or "0"):
            raise conflict("关怀赔付金额超过顾客实付总额", "REFUND_EXCEEDS_ORDER")
        if total_refund < delivery_refund:
            raise bad_request("total_refund_to_customer 不能小于退还运费")
    else:
        goods_refund, per_line = _resolve_goods_refund(payload, fin, state, decimals, rate)
        expected_total = goods_refund + delivery_refund
        total_refund = payload.get("total_refund_to_customer")
        if total_refund is not None and str(total_refund).strip() != "":
            total_refund = parse_amount(total_refund, "total_refund_to_customer")
            if rate != ONE:
                total_refund = quantize(multiply(total_refund, rate), decimals)
            if total_refund != expected_total:
                raise bad_request(
                    f"total_refund_to_customer({total_refund}) 与商品+运费退款({expected_total}) 不一致",
                    "REFUND_AMOUNT_MISMATCH",
                )
        else:
            total_refund = expected_total

    # ---------------- 商品侧：累计比例轧差 ----------------
    new_goods_cum = state["goods_reversed"] + goods_refund
    if comp.goods_cash > ZERO:
        ratio_g = divide(new_goods_cum, comp.goods_cash)
    else:
        ratio_g = ZERO
    goods_targets = {
        "merchant": quantize(multiply(comp.merchant_goods, ratio_g), decimals),
        "platform": quantize(multiply(comp.platform_goods, ratio_g), decimals),
        "agent": quantize(multiply(comp.agent_goods, ratio_g), decimals),
        "tax": quantize(multiply(comp.tax, ratio_g), decimals),
    }
    tail = new_goods_cum - sum(goods_targets.values(), ZERO)
    goods_targets["merchant"] = goods_targets["merchant"] + tail
    tax_override = payload.get("refund_tax_amount")
    if tax_override is not None and str(tax_override).strip() != "":
        # 显式指定退税额：采信外部税额，差额由商家吸收以保持商品侧合计不变
        tax_delta_abs = parse_amount(tax_override, "refund_tax_amount")
        if rate != ONE:
            tax_delta_abs = quantize(multiply(tax_delta_abs, rate), decimals)
        new_tax_target = state["goods_targets"]["tax"] + tax_delta_abs
        if new_tax_target > comp.tax:
            raise conflict("累计退税额超过订单已缴税额", "REFUND_EXCEEDS_ORDER")
        shift = new_tax_target - goods_targets["tax"]
        goods_targets["tax"] = new_tax_target
        goods_targets["merchant"] = goods_targets["merchant"] - shift

    base_target = quantize(multiply(comp.base, ratio_g), decimals)
    commission_targets = {
        "platform": quantize(multiply(comp.platform_commission, ratio_g), decimals),
        "agent": quantize(multiply(comp.agent_commission, ratio_g), decimals),
    }

    # ---------------- 配送侧 ----------------
    delivery_targets = dict(state["delivery_targets"])
    merchant_borne = ZERO
    if reason == "ORDER_ABORTED":
        new_delivery_cum = state["delivery_reversed"] + delivery_refund
        ratio_d = divide(new_delivery_cum, comp.delivery_fee) if comp.delivery_fee > ZERO else ZERO
        delivery_targets = {
            "rider": quantize(multiply(comp.rider_delivery, ratio_d), decimals),
            "platform": quantize(multiply(comp.platform_delivery, ratio_d), decimals),
            "agent": quantize(multiply(comp.agent_delivery, ratio_d), decimals),
        }
        d_tail = new_delivery_cum - sum(delivery_targets.values(), ZERO)
        delivery_targets["platform"] = delivery_targets["platform"] + d_tail
        delivery_reversed_delta = delivery_refund
    elif reason in MERCHANT_FAULT_REASONS:
        merchant_borne = delivery_refund
        delivery_reversed_delta = ZERO
    else:
        delivery_reversed_delta = ZERO

    # 目标是「累计应回冲额」，落到分录上是从各方扣回，因此本次分录 = 旧目标 - 新目标
    goods_deltas = {k: state["goods_targets"][k] - goods_targets[k] for k in GOODS_PARTIES}
    delivery_deltas = {k: state["delivery_targets"][k] - delivery_targets[k] for k in DELIVERY_PARTIES}

    merchant_delta = goods_deltas["merchant"] - merchant_borne
    platform_delta = goods_deltas["platform"] + delivery_deltas["platform"]
    agent_delta = goods_deltas["agent"] + delivery_deltas["agent"]
    rider_delta = delivery_deltas["rider"]
    tax_delta = goods_deltas["tax"]
    if reason == "GOODWILL":
        platform_delta = platform_delta - total_refund
    customer_cash_delta = -total_refund

    total_check = (merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta)
    if total_check != customer_cash_delta:
        raise AssertionError(
            f"退款五方不守恒: 五方={total_check} 顾客={customer_cash_delta}"
        )

    period = period_of(refunded_at)
    # 门店过户承债交割后，历史老单新发生的退款责任改由新商家（及其上级代理）承担
    import transfers
    resp_merchant, resp_agent = transfers.resolve_responsibility(conn, order, refunded_at)
    entry_id = ledger.post_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=currency,
        merchant_id=resp_merchant,
        agent_id=resp_agent,
        rider_id=order["rider_id"],
        merchant_delta=merchant_delta,
        platform_delta=platform_delta,
        agent_delta=agent_delta,
        rider_delta=rider_delta,
        tax_delta=tax_delta,
        customer_cash_delta=customer_cash_delta,
        occurred_at=refunded_at,
        recorded_at=recorded_at,
        explanation=f"After-sales refund ({reason})",
        ref_id=refund_id,
    )

    order_pending = order["funds_stage"] == "PENDING"
    for entity_id, delta in (
        (resp_merchant, merchant_delta),
        (resp_agent, agent_delta),
        (order["rider_id"], rider_delta),
    ):
        ledger.apply_order_delta(conn, entity_id, currency, delta, order_id, entry_id,
                                 refunded_at, recorded_at, order_pending)

    base_delta = base_target - state["base_reversed"]
    if base_delta != ZERO:
        ledger.add_merchant_gmv(conn, order["merchant_id"], period, currency, -base_delta, recorded_at)

    tax_by_category = _refund_tax_by_category(fin, per_line, tax_delta, decimals)

    conn.execute(
        """INSERT INTO refunds
           (refund_id, order_id, event_id, reason, status, currency, goods_refund, delivery_refund,
            total_refund, goods_reversed, delivery_reversed, base_reversed,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            components_json, line_refunds_json, tax_by_category_json, refunded_at, recorded_at, applied_at)
           VALUES (?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            refund_id, order_id, payload.get("event_id"), reason, currency,
            str(goods_refund), str(delivery_refund), str(total_refund),
            str(goods_refund), str(delivery_reversed_delta), str(base_delta),
            str(merchant_delta), str(platform_delta), str(agent_delta), str(rider_delta),
            str(tax_delta), str(customer_cash_delta),
            json.dumps({
                "goods_targets": {k: str(v) for k, v in goods_targets.items()},
                "delivery_targets": {k: str(v) for k, v in delivery_targets.items()},
                "commission_targets": {k: str(v) for k, v in commission_targets.items()},
                "base_target": str(base_target),
                "merchant_borne_delivery": str(merchant_borne),
            }, ensure_ascii=False),
            json.dumps({k: str(v) for k, v in per_line.items()}, ensure_ascii=False),
            json.dumps({k: str(v) for k, v in tax_by_category.items()}, ensure_ascii=False),
            refunded_at, recorded_at, recorded_at,
        ),
    )
    return {"ok": True, "refund_id": refund_id, "order_id": order_id,
            "duplicate": False, "status": "APPLIED"}


def _line_refunded(conn, order_id: str) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for row in conn.execute(
        "SELECT line_refunds_json FROM refunds WHERE order_id = ? AND status = 'APPLIED'",
        (order_id,),
    ).fetchall():
        for line_id, value in json.loads(row["line_refunds_json"] or "{}").items():
            out[line_id] = out.get(line_id, ZERO) + _dec(value)
    return out


def _refund_tax_by_category(fin, per_line: dict[str, Decimal], tax_delta: Decimal,
                            decimals: int) -> dict[str, Decimal]:
    """按本次退款的行税额结构分摊税目回冲，尾差落到税额最大的品类。"""
    if tax_delta == ZERO or not per_line:
        return {}
    line_tax = {lt.line_id: lt.tax for lt in fin.lines}
    pool = sum((line_tax.get(lid, ZERO) for lid in per_line), ZERO)
    if pool <= ZERO:
        return {}
    out: dict[str, Decimal] = {}
    for lt in fin.lines:
        if lt.line_id not in per_line:
            continue
        out[lt.category] = out.get(lt.category, ZERO) + quantize(
            divide(multiply(tax_delta, lt.tax), pool), decimals
        )
    diff = tax_delta - sum(out.values(), ZERO)
    if out:
        top = max(out, key=lambda k: (out[k], k))
        out[top] = out[top] + diff
    return out


def list_refunds(conn, order_id: str, as_of: str | None, decimals: int) -> dict:
    sql = "SELECT * FROM refunds WHERE order_id = ? AND status = 'APPLIED'"
    params: list[Any] = [order_id]
    if as_of:
        sql += " AND recorded_at <= ?"
        params.append(as_of)
    sql += " ORDER BY id ASC"
    rows = conn.execute(sql, params).fetchall()
    total = sum((_dec(row["total_refund"]) for row in rows), ZERO)
    return {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(rows),
        "refunded_total": fmt(total, decimals),
        "refunds": [{
            "refund_id": row["refund_id"],
            "reason": row["reason"],
            "total_refund_to_customer": fmt(_dec(row["total_refund"]), decimals),
            "status": row["status"],
            "refunded_at": row["refunded_at"],
        } for row in rows],
    }


# ------------------------------------------------------------------ 追加骑手补贴
def apply_delivery_adjustment(conn, order, payload: dict, recorded_at: str,
                              decimals: int, currency: str) -> dict:
    """已完单追加骑手补贴：平台与代理按比例共担，不动顾客实付与商家货款（五方和为 0）。"""
    adjustment_id = (payload.get("adjustment_id") or "").strip()
    if not adjustment_id:
        raise bad_request("adjustment_id 缺失")
    order_id = order["order_id"]
    existing = conn.execute(
        "SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id = ?", (adjustment_id,)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id, "duplicate": True}

    extra = parse_amount(payload.get("extra_rider_payout"), "extra_rider_payout")
    agent_ratio = parse_amount(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
    agent_share = quantize(multiply(extra, agent_ratio), decimals)
    platform_share = extra - agent_share
    occurred_at = payload["_occurred_at"]

    entry_id = ledger.post_entry(
        conn,
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=period_of(occurred_at),
        currency=currency,
        merchant_id=order["merchant_id"],
        agent_id=order["agent_id"],
        rider_id=order["rider_id"],
        merchant_delta=ZERO,
        platform_delta=-platform_share,
        agent_delta=-agent_share,
        rider_delta=extra,
        tax_delta=ZERO,
        customer_cash_delta=ZERO,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=payload.get("reason") or "Rider delivery subsidy adjustment",
        ref_id=adjustment_id,
    )
    order_pending = order["funds_stage"] == "PENDING"
    ledger.apply_order_delta(conn, order["rider_id"], currency, extra, order_id, entry_id,
                             occurred_at, recorded_at, order_pending)
    ledger.apply_order_delta(conn, order["agent_id"], currency, -agent_share, order_id, entry_id,
                             occurred_at, recorded_at, order_pending)

    conn.execute(
        """INSERT INTO delivery_adjustments
           (adjustment_id, order_id, extra_rider_payout, platform_delta, agent_delta, rider_delta,
            platform_share_ratio, agent_share_ratio, reason, currency, occurred_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            adjustment_id, order_id, str(extra), str(-platform_share), str(-agent_share), str(extra),
            str(payload.get("platform_share_ratio") or "0"), str(agent_ratio),
            payload.get("reason"), currency, occurred_at, recorded_at,
        ),
    )
    return {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id, "duplicate": False}
