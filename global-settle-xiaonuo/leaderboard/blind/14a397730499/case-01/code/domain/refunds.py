# -*- coding: utf-8 -*-
"""售后退款的冲回数学（纯计算）：按“累计退还比例”轧差回冲，保证退满 100% 时五方剩余净额精确归零。

为什么用累计口径：每次退款都先算“截至今日本应回冲的总额”（原始金额 × 累计比例，量化一次），
再减去此前已回冲的部分。这样无论分多少次、每次比例多零碎，累计退满时每一方都恰好回冲到原始金额，
不会残留 ±1 分钱舍入死账。

责任归属决定谁出钱、谁是轧差方：
- ORDER_ABORTED：商品、税、平台/代理佣金按比例回冲（平台 / 代理同时按比例收回联合补贴，各自净头寸等比收缩），
  骑手配送费按退还运费比例同步扣回，商家为轧差方；
- FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY（商家责任）：商品侧同样回冲，但骑手一分不扣，
  退还给顾客的配送费由商家承担，商家为轧差方；
- GOODWILL（平台关怀）：骑手与商家均不担责、不做任何回冲，退款全额由平台承担，平台为轧差方。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field, replace
from decimal import Decimal

from core import money as m
from core import validate as v
from core.errors import ApiError, bad_request
from domain.coupons import allocate_amount
from domain.pricing import GoodsBreakdown
from domain.rules import EXCLUSIVE
from domain.splits import ConservationError, FiveWaySplit

REASON_ORDER_ABORTED = "ORDER_ABORTED"
REASON_FOOD_QUALITY = "FOOD_QUALITY"
REASON_MISSING_ITEM = "MISSING_ITEM"
REASON_MERCHANT_DELAY = "MERCHANT_DELAY"
REASON_GOODWILL = "GOODWILL"
REFUND_REASONS = (REASON_ORDER_ABORTED, REASON_FOOD_QUALITY, REASON_MISSING_ITEM, REASON_MERCHANT_DELAY, REASON_GOODWILL)

GOODS_REVERSING_REASONS = frozenset({REASON_ORDER_ABORTED, REASON_FOOD_QUALITY, REASON_MISSING_ITEM, REASON_MERCHANT_DELAY})
MERCHANT_FAULT_REASONS = frozenset({REASON_FOOD_QUALITY, REASON_MISSING_ITEM, REASON_MERCHANT_DELAY})
RIDER_CLAWBACK_REASONS = frozenset({REASON_ORDER_ABORTED})

STATUS_APPLIED = "APPLIED"
STATUS_PENDING_ORDER = "PENDING_ORDER"
STATUS_REJECTED = "REJECTED"


@dataclass(frozen=True)
class RefundRequest:
    event_id: str
    refund_id: str
    reason: str
    line_refunds: tuple[tuple[str, Decimal], ...]     # 指定明细行退额；为空表示按 refund_items_amount 分摊
    refund_items_amount: Decimal | None
    refund_delivery_amount: Decimal
    refund_tax_amount: Decimal | None
    total_refund_to_customer: Decimal
    fx_rate: Decimal | None          # None = 未单独指定，沿用原单锁定的结算汇率
    refunded_at: dt.datetime
    recorded_at: dt.datetime


def parse_refund_payload(payload: dict) -> RefundRequest:
    if not isinstance(payload, dict):
        raise bad_request("INVALID_REQUEST", "请求体必须是 JSON 对象")
    raw_lines = v.optional_list(payload, "line_refunds")
    line_refunds = []
    for index, item in enumerate(raw_lines):
        if not isinstance(item, dict):
            raise bad_request("INVALID_REQUEST", f"line_refunds[{index}] 必须是 JSON 对象")
        line_refunds.append((
            v.require_str(item, "line_id", max_len=64),
            m.parse_amount(item.get("refund_amount"), f"line_refunds[{index}].refund_amount"),
        ))
    raw_fx = payload.get("fx_rate")
    refunded_at = v.require_time(payload, "refunded_at")
    return RefundRequest(
        event_id=v.require_str(payload, "event_id"),
        refund_id=v.require_str(payload, "refund_id"),
        reason=v.require_enum(payload, "reason", REFUND_REASONS),
        line_refunds=tuple(line_refunds),
        refund_items_amount=(
            None if payload.get("refund_items_amount") is None
            else m.parse_amount(payload.get("refund_items_amount"), "refund_items_amount")
        ),
        refund_delivery_amount=m.parse_amount(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount"),
        refund_tax_amount=(
            None if payload.get("refund_tax_amount") is None
            else m.parse_amount(payload.get("refund_tax_amount"), "refund_tax_amount")
        ),
        total_refund_to_customer=m.parse_amount(payload.get("total_refund_to_customer"), "total_refund_to_customer"),
        fx_rate=None if raw_fx is None else m.parse_positive(raw_fx, "fx_rate"),
        refunded_at=refunded_at,
        recorded_at=v.optional_time(payload, "recorded_at") or refunded_at,
    )


# ---------------------------------------------------------------- 累计状态
@dataclass
class LineRefundState:
    refunded: Decimal = m.ZERO      # 累计退给顾客的金额（含关怀赔付，用于超退校验）
    reversed: Decimal = m.ZERO      # 累计参与回冲的金额（不含关怀赔付，用于回冲比例）


@dataclass
class RefundState:
    """一个订单截至当前已退款 / 已回冲的累计额（全部为结算币种、量化后的定点数）。"""

    lines: dict[str, LineRefundState] = field(default_factory=dict)
    delivery_refunded: Decimal = m.ZERO
    delivery_reversed: Decimal = m.ZERO
    rider_reversed: Decimal = m.ZERO
    tax_reversed: Decimal = m.ZERO
    platform_commission_reversed: Decimal = m.ZERO
    agent_commission_reversed: Decimal = m.ZERO
    base_reversed: Decimal = m.ZERO

    def line(self, line_id: str) -> LineRefundState:
        return self.lines.setdefault(line_id, LineRefundState())

    def copy(self) -> "RefundState":
        return replace(
            self, lines={key: LineRefundState(value.refunded, value.reversed) for key, value in self.lines.items()}
        )

    def to_json(self) -> dict:
        return {
            "lines": {key: {"refunded": str(value.refunded), "reversed": str(value.reversed)}
                      for key, value in self.lines.items()},
            "delivery_refunded": str(self.delivery_refunded), "delivery_reversed": str(self.delivery_reversed),
            "rider_reversed": str(self.rider_reversed), "tax_reversed": str(self.tax_reversed),
            "platform_commission_reversed": str(self.platform_commission_reversed),
            "agent_commission_reversed": str(self.agent_commission_reversed),
            "base_reversed": str(self.base_reversed),
        }

    @classmethod
    def from_json(cls, data: dict | None) -> "RefundState":
        if not data:
            return cls()
        return cls(
            lines={key: LineRefundState(Decimal(item["refunded"]), Decimal(item["reversed"]))
                   for key, item in data.get("lines", {}).items()},
            delivery_refunded=Decimal(data["delivery_refunded"]), delivery_reversed=Decimal(data["delivery_reversed"]),
            rider_reversed=Decimal(data["rider_reversed"]), tax_reversed=Decimal(data["tax_reversed"]),
            platform_commission_reversed=Decimal(data["platform_commission_reversed"]),
            agent_commission_reversed=Decimal(data["agent_commission_reversed"]),
            base_reversed=Decimal(data["base_reversed"]),
        )


# ---------------------------------------------------------------- 退款依据
@dataclass(frozen=True)
class RefundBasis:
    """完单结算留在账上的原始金额，退款只能在这些金额之内回冲。"""

    goods: GoodsBreakdown
    customer_delivery_fee: Decimal
    rider_total: Decimal
    customer_paid: Decimal
    platform_commission: Decimal
    agent_commission: Decimal
    decimals: int


@dataclass
class Reversal:
    """本次退款对各金额组成部分的回冲额（正数表示冲减）。在 plan_refund 内逐项累加，故可变。"""

    net: Decimal = m.ZERO
    tax: Decimal = m.ZERO
    subsidy_platform: Decimal = m.ZERO
    subsidy_agent: Decimal = m.ZERO
    base: Decimal = m.ZERO
    platform_commission: Decimal = m.ZERO
    agent_commission: Decimal = m.ZERO
    rider: Decimal = m.ZERO


@dataclass(frozen=True)
class RefundPlan:
    reason: str
    line_amounts: dict[str, Decimal]     # 本次各行退给顾客的金额（含税口径）
    items: Decimal
    delivery: Decimal
    total: Decimal                        # 退给顾客的合计
    reversal: Reversal
    splits: FiveWaySplit                  # 五方变动（customer_paid = −total）
    state: RefundState                    # 退款之后的累计状态


def plan_refund(basis: RefundBasis, state: RefundState, request: RefundRequest) -> RefundPlan:
    d = basis.decimals

    def q(value: Decimal) -> Decimal:
        return m.quantize(value, d)

    lines = {line.line_id: line for line in basis.goods.lines}

    # ---- 1. 本次各行退给顾客的金额 ----
    if request.line_refunds:
        raw: dict[str, Decimal] = {}
        for line_id, amount in request.line_refunds:
            if line_id not in lines:
                raise bad_request("INVALID_REQUEST", f"line_refunds 引用了不存在的商品行 {line_id}")
            raw[line_id] = raw.get(line_id, m.ZERO) + q(amount * request.fx_rate)
    else:
        # 没给 line_refunds：按 refund_items_amount 分摊；缺省（只退配送费）视为不退商品
        remaining = {lid: line.paid - state.line(lid).refunded for lid, line in lines.items()}
        remaining = {lid: value for lid, value in remaining.items() if value > 0}
        amount = q((request.refund_items_amount or m.ZERO) * request.fx_rate)
        if amount == 0:
            raw = {}                                           # 商品已退完（或不退商品），只退配送费
        elif amount > sum(remaining.values(), m.ZERO):
            raise ApiError(409, "REFUND_EXCEEDS_REFUNDABLE", "退款商品金额超过订单剩余可退的商品金额")
        else:
            raw = allocate_amount(amount, remaining, d)
    delivery = q(request.refund_delivery_amount * request.fx_rate)
    total = q(request.total_refund_to_customer * request.fx_rate)

    customer = dict(raw)
    items = sum(raw.values(), m.ZERO)
    tax_override = None
    if total != items + delivery and request.fx_rate != m.ONE and basis.goods.mode != EXCLUSIVE             and abs(total - items - delivery) <= m.unit(d) * (1 + len(raw)):
        # 跨境订单：商品退额逐行折算取整，其和与总额一次性折算可能相差最小单位的整数倍；
        # 以分项折算之和为准（保证冲回精确），退给顾客的总额随之校正
        total = items + delivery
    if total != items + delivery:
        # 价外税口径：行金额不含税，税额另计
        if basis.goods.mode != EXCLUSIVE:
            raise bad_request(
                "INVALID_AMOUNT",
                f"total_refund_to_customer={m.fmt_money(total, d)} 应等于 商品退额 {m.fmt_money(items, d)} + 配送退额 {m.fmt_money(delivery, d)}",
            )
        tax_guess = request.refund_tax_amount
        if tax_guess is None:
            tax_guess = sum(
                (q(raw[lid] * lines[lid].tax / lines[lid].net) for lid in raw if lines[lid].net > 0), m.ZERO
            )
        else:
            tax_guess = q(tax_guess * request.fx_rate)
        if total != items + delivery + tax_guess:
            raise bad_request("INVALID_AMOUNT", "total_refund_to_customer 与 商品退额 + 税额 + 配送退额 不一致")
        tax_override = tax_guess
        for line_id, share in allocate_amount(tax_guess, raw, d).items():
            customer[line_id] += share
        items = sum(customer.values(), m.ZERO)
    elif request.refund_tax_amount is not None:
        tax_override = q(request.refund_tax_amount * request.fx_rate)

    if total <= 0:
        raise bad_request("INVALID_REQUEST", "退款金额必须大于 0")

    # ---- 2. 累计超退校验 ----
    for line_id, amount in customer.items():
        line = lines[line_id]
        if state.line(line_id).refunded + amount > line.paid:
            raise ApiError(409, "REFUND_EXCEEDS_REFUNDABLE", f"商品行 {line_id} 累计退款超过该行顾客实付 {m.fmt_money(line.paid, d)}")
    if state.delivery_refunded + delivery > basis.customer_delivery_fee:
        raise ApiError(409, "REFUND_EXCEEDS_REFUNDABLE", "累计退还的配送费超过顾客实付配送费")
    if tax_override is not None and state.tax_reversed + tax_override > basis.goods.tax:
        raise ApiError(409, "REFUND_EXCEEDS_REFUNDABLE", "累计回冲的税额超过订单税额")

    # ---- 3. 回冲（累计口径） ----
    rev = Reversal()
    platform_delivery_return = m.ZERO
    if request.reason in GOODS_REVERSING_REASONS:
        base_before = base_after = m.ZERO
        for line_id, line in lines.items():
            if line.paid <= 0:
                continue
            before = state.line(line_id).reversed
            after = before + customer.get(line_id, m.ZERO)
            ratio_before, ratio_after = before / line.paid, after / line.paid
            rev.net += q(line.net * ratio_after) - q(line.net * ratio_before)
            rev.tax += q(line.tax * ratio_after) - q(line.tax * ratio_before)
            rev.subsidy_platform += q(line.subsidy_platform * ratio_after) - q(line.subsidy_platform * ratio_before)
            rev.subsidy_agent += q(line.subsidy_agent * ratio_after) - q(line.subsidy_agent * ratio_before)
            base_after += q(line.base * ratio_after)
            base_before += q(line.base * ratio_before)
        rev.base = base_after - base_before
        if basis.goods.base > 0:
            rev.platform_commission = (
                q(basis.platform_commission * base_after / basis.goods.base) - state.platform_commission_reversed
            )
            rev.agent_commission = q(basis.agent_commission * base_after / basis.goods.base) - state.agent_commission_reversed
        if request.reason in RIDER_CLAWBACK_REASONS and basis.rider_total > 0:
            # 骑手配送费按“退还运费比例”同步扣回；免运费订单（骑手收入全靠平台补贴）没有这个比例，
            # 回退为按商品回冲比例扣回，保证退满 100% 时五方剩余净额精确归零
            if basis.customer_delivery_fee > 0:
                claw_ratio = (state.delivery_reversed + delivery) / basis.customer_delivery_fee
            elif basis.goods.paid > 0:
                reversed_items = sum(line.reversed for line in state.lines.values())
                claw_ratio = (reversed_items + sum(customer.values(), m.ZERO)) / basis.goods.paid
            else:
                claw_ratio = Decimal(0)
            rev.rider = q(basis.rider_total * claw_ratio) - state.rider_reversed
            platform_delivery_return = delivery - rev.rider       # 平台同时退回自己那份配送费差
    if tax_override is not None:
        rev.tax = tax_override

    # ---- 4. 五方变动 ----
    # 每一方的净头寸都恰好按退款比例收缩：平台 / 代理“退回佣金、收回补贴”，净流出 = 佣金回冲 − 补贴收回
    platform = -(rev.platform_commission - rev.subsidy_platform + platform_delivery_return)
    agent = -(rev.agent_commission - rev.subsidy_agent)
    rider, tax = -rev.rider, -rev.tax
    if request.reason == REASON_GOODWILL:
        merchant, platform, agent, rider, tax = m.ZERO, -total, m.ZERO, m.ZERO, m.ZERO
    else:
        merchant = -total - (platform + agent + rider + tax)
        expected = -(rev.net - rev.platform_commission - rev.agent_commission)
        if request.reason in MERCHANT_FAULT_REASONS:
            expected -= delivery                                  # 退还的配送费由责任商家承担
        if abs(merchant - expected) > Decimal("0.05") * max(1, len(lines)):
            raise ConservationError(f"退款轧差额 {merchant} 与商家应承担额 {expected} 相差过大")
    splits = FiveWaySplit.balance(merchant=merchant, platform=platform, agent=agent, rider=rider, tax=tax,
                                  customer_paid=-total)

    # ---- 5. 推进累计状态 ----
    after = state.copy()
    for line_id, amount in customer.items():
        after.line(line_id).refunded += amount
        if request.reason in GOODS_REVERSING_REASONS:
            after.line(line_id).reversed += amount
    after.delivery_refunded += delivery
    if request.reason in RIDER_CLAWBACK_REASONS:
        after.delivery_reversed += delivery
    after.rider_reversed += rev.rider
    after.tax_reversed += rev.tax
    after.platform_commission_reversed += rev.platform_commission
    after.agent_commission_reversed += rev.agent_commission
    after.base_reversed += rev.base
    return RefundPlan(request.reason, customer, items, delivery, total, rev, splits, after)
