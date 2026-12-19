# -*- coding: utf-8 -*-
"""分账定价内核（纯函数，无 IO）。

不变量（贯穿三轮）：**单笔分账的
merchant + platform + agent + rider + tax 五方变动之和，必须精确等于
customer_cash_delta（顾客实付现金变动），差一分都不允许**。
所有运算都在整数最小货币单位上进行，最后一步用「残差轧差」把尾差钉死在商家科目，
从而保证任何舍入组合下五方守恒。

第二轮新增：
- 三方联合券折扣按行原价占比分摊，并区分「商家自担（降低税基）」与
  「平台/代理补贴（代顾客付钱，不降低税基）」；
- 阶梯抽成升级为**超额累进分段计费**；
- 退款/争议/补贴调整按原因决定五方责任归属，并以「累计目标额求差」保证
  退满 100% 时精确归零。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from money import allocate_proportional, parse_decimal, round_minor, scale_minor, to_minor
from rules_engine import category_rate, gold_bonus_rate, progressive_commission

TAX_MODES = ("INCLUSIVE", "EXCLUSIVE")
REFUND_REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")
RIDER_PROTECTED_REASONS = ("FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY")


class PricingError(ValueError):
    """订单定价参数非法（对应 HTTP 400）。"""


@dataclass
class LineTax:
    line_no: int
    line_id: str | None
    sku: str | None
    category: str | None
    unit_price: str
    qty: int
    tax_rate: str
    gross_minor: int
    net_minor: int
    tax_minor: int
    coupon_minor: int = 0
    merchant_discount_minor: int = 0

    @property
    def effective_gross_minor(self) -> int:
        return self.gross_minor - self.merchant_discount_minor


@dataclass
class OrderTaxResult:
    lines: list[LineTax] = field(default_factory=list)
    net_total: int = 0
    tax_total: int = 0
    gross_total: int = 0
    effective_gross_total: int = 0
    tax_breakdown: dict[str, int] = field(default_factory=dict)


@dataclass
class CouponAllocation:
    """券折扣分摊结果。"""

    line_coupon: list[int] = field(default_factory=list)
    line_merchant: list[int] = field(default_factory=list)
    total_discount: int = 0
    platform_subsidy: int = 0
    agent_subsidy: int = 0
    merchant_borne: int = 0
    applied: list[bool] = field(default_factory=list)


def _split_tax(gross: int, rate: Decimal, mode: str) -> tuple[int, int]:
    if mode == "INCLUSIVE":
        net = round_minor(Decimal(gross) / (Decimal(1) + rate))
        return net, gross - net
    return gross, round_minor(Decimal(gross) * rate)


def compute_order_tax(payload: dict, rule: dict, coupons: list[dict] | None = None) -> tuple[OrderTaxResult, CouponAllocation]:
    """逐行计税：含税价剥离内含税 / 价外税外加税；并叠加联合券折扣。"""
    decimals = int(rule["currency_decimals"])
    mode = str(rule.get("tax_mode") or "INCLUSIVE").upper()
    if mode not in TAX_MODES:
        raise PricingError(f"未知 tax_mode: {mode}")

    raw_lines = payload.get("lines") or []
    if not isinstance(raw_lines, list) or not raw_lines:
        raise PricingError("lines 不能为空")

    base_lines: list[LineTax] = []
    for idx, line in enumerate(raw_lines):
        if not isinstance(line, dict):
            raise PricingError(f"lines[{idx}] 结构非法")
        try:
            qty = int(line.get("qty", 1))
        except (TypeError, ValueError) as exc:
            raise PricingError(f"lines[{idx}].qty 非法") from exc
        if qty <= 0:
            raise PricingError(f"lines[{idx}].qty 必须为正整数")
        unit_price = parse_decimal(line.get("unit_price"), f"lines[{idx}].unit_price")
        if unit_price < 0:
            raise PricingError(f"lines[{idx}].unit_price 不能为负")
        category = line.get("category")
        rate = category_rate(rule, category)
        gross = to_minor(unit_price * qty, decimals)
        base_lines.append(
            LineTax(
                line_no=idx + 1,
                line_id=line.get("line_id"),
                sku=line.get("sku"),
                category=category,
                unit_price=str(line.get("unit_price")),
                qty=qty,
                tax_rate=format(rate, "f"),
                gross_minor=gross,
                net_minor=0,
                tax_minor=0,
            )
        )

    allocation = allocate_coupons(base_lines, coupons or [], rule, decimals)

    result = OrderTaxResult()
    for idx, line in enumerate(base_lines):
        coupon = allocation.line_coupon[idx] if idx < len(allocation.line_coupon) else 0
        merchant_disc = allocation.line_merchant[idx] if idx < len(allocation.line_merchant) else 0
        taxable = line.gross_minor - merchant_disc
        if taxable < 0:
            taxable = 0
        rate = parse_decimal(line.tax_rate, "tax_rate")
        net, tax = _split_tax(taxable, rate, mode)
        line.coupon_minor = coupon
        line.merchant_discount_minor = merchant_disc
        line.net_minor = net
        line.tax_minor = tax
        result.lines.append(line)

    result.net_total = sum(line.net_minor for line in result.lines)
    result.tax_total = sum(line.tax_minor for line in result.lines)
    result.gross_total = sum(line.gross_minor for line in result.lines)
    result.effective_gross_total = sum(line.effective_gross_minor for line in result.lines)

    breakdown: dict[str, int] = {}
    for line in result.lines:
        key = str(line.category or "DEFAULT")
        breakdown[key] = breakdown.get(key, 0) + line.tax_minor

    explicit = payload.get("tax_charged")
    if explicit is not None:
        target = to_minor(parse_decimal(explicit, "tax_charged"), decimals)
        if target < 0:
            raise PricingError("tax_charged 不能为负")
        if target != result.tax_total:
            keys = list(breakdown.keys())
            allocated = allocate_proportional(target, [breakdown[k] for k in keys])
            breakdown = dict(zip(keys, allocated))
            result.tax_total = target
    result.tax_breakdown = breakdown
    return result, allocation


def allocate_coupons(lines: list[LineTax], coupons: list[dict], rule: dict, decimals: int) -> CouponAllocation:
    """把每张券的折扣按行原价占比分摊到命中商品行，尾差闭合到最大金额行。

    券字段约定（已由 campaigns 层归一化为最小单位）：
    `_discount_minor` / `_platform_minor` / `_agent_minor` / `_merchant_minor` / `_allowed_categories`
    """
    n = len(lines)
    out = CouponAllocation(line_coupon=[0] * n, line_merchant=[0] * n, applied=[False] * len(coupons))
    if not coupons:
        return out

    for cidx, coupon in enumerate(coupons):
        discount = int(coupon.get("_discount_minor") or 0)
        if discount <= 0:
            continue
        allowed = coupon.get("_allowed_categories") or []
        eligible = [
            i
            for i, line in enumerate(lines)
            if line.gross_minor > 0 and (not allowed or line.category in allowed)
        ]
        if not eligible:
            continue
        out.applied[cidx] = True
        weights = [lines[i].gross_minor for i in eligible]
        shares = allocate_proportional(discount, weights)
        platform = int(coupon.get("_platform_minor") or 0)
        agent = int(coupon.get("_agent_minor") or 0)
        merchant = int(coupon.get("_merchant_minor") or 0)
        if platform + agent + merchant != discount:
            # 出资比例之和不为 1 时，剩余部分由商家兜底，确保总折扣闭合
            merchant = discount - platform - agent
        # 商家自担部分按各行折扣占比分摊（逐行降低税基）
        merchant_shares = allocate_proportional(merchant, shares)
        for pos, i in enumerate(eligible):
            out.line_coupon[i] += shares[pos]
            out.line_merchant[i] += merchant_shares[pos]
        out.total_discount += discount
        out.platform_subsidy += platform
        out.agent_subsidy += agent
        out.merchant_borne += merchant
    return out


def rider_earnings(delivery: dict, rider_tier: str, rule: dict, decimals: int) -> int:
    """骑手应得配送收入 = 基础费 + 距离 + 天气 + 夜间 + 金牌激励。"""
    base = to_minor(parse_decimal(delivery.get("rider_base_fee", "0"), "rider_base_fee"), decimals)
    distance = to_minor(parse_decimal(delivery.get("distance_surcharge", "0"), "distance_surcharge"), decimals)
    weather = to_minor(parse_decimal(delivery.get("weather_surcharge", "0"), "weather_surcharge"), decimals)
    night = to_minor(parse_decimal(delivery.get("night_surcharge", "0"), "night_surcharge"), decimals)
    bonus = 0
    if str(rider_tier).upper() == "GOLD":
        bonus = scale_minor(Decimal(base), gold_bonus_rate(rule))
    total = base + distance + weather + night + bonus
    if total < 0:
        raise PricingError("骑手配送收入不能为负")
    return total


@dataclass
class SplitResult:
    customer_paid: int
    merchant_net: int
    platform_net: int
    agent_net: int
    rider_net: int
    tax_amount: int
    tax_breakdown: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, str]:
        return {
            "customer_paid": str(self.customer_paid),
            "merchant_net": str(self.merchant_net),
            "platform_net": str(self.platform_net),
            "agent_net": str(self.agent_net),
            "rider_net": str(self.rider_net),
            "tax_amount": str(self.tax_amount),
        }


def delivery_fee(delivery: dict, decimals: int) -> int:
    return to_minor(parse_decimal(delivery.get("customer_delivery_fee", "0"), "customer_delivery_fee"), decimals)


def assemble_completion_split(
    *,
    tax: OrderTaxResult,
    allocation: CouponAllocation,
    fee: int,
    rider: int,
    platform_commission: int,
    agent_commission: int,
    customer_paid_input,
    decimals: int,
) -> SplitResult:
    """完单分账（含联合券三方出资）。"""
    platform = platform_commission + (fee - rider) - allocation.platform_subsidy
    agent = agent_commission - allocation.agent_subsidy
    merchant = tax.net_total - platform_commission - agent_commission
    expected = tax.net_total + tax.tax_total + fee - (allocation.platform_subsidy + allocation.agent_subsidy)

    if customer_paid_input is None:
        paid = expected
    else:
        paid = to_minor(parse_decimal(customer_paid_input, "customer_paid"), decimals)
        if paid < 0:
            raise PricingError("customer_paid 不能为负")

    merchant += paid - expected  # 尾差与额外折让由商家科目吸收，保证五方守恒

    return SplitResult(
        customer_paid=paid,
        merchant_net=merchant,
        platform_net=platform,
        agent_net=agent,
        rider_net=rider,
        tax_amount=tax.tax_total,
        tax_breakdown=tax.tax_breakdown,
    )


CANCEL_STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
FAULT_PARTIES = ("CUSTOMER", "MERCHANT", "PLATFORM")


def assemble_cancellation_split(
    *,
    tax: OrderTaxResult,
    delivery: dict,
    rider_tier: str,
    rule: dict,
    stage: str,
    fault_party: str,
    rider_total: int,
    withheld_platform_commission: int,
    withheld_agent_commission: int,
    decimals: int,
) -> SplitResult:
    """分阶段取消责任裁定（第 1 轮语义，抽成升级为超额累进）。

    `withheld_platform_commission` / `withheld_agent_commission` 已经是针对
    “被扣留商品净额”直接计算出的佣金，本函数不再二次缩放。
    """
    if stage not in CANCEL_STAGES:
        raise PricingError(f"未知取消阶段: {stage}")
    if fault_party not in FAULT_PARTIES:
        raise PricingError(f"未知责任方: {fault_party}")

    zero = dict(customer_paid=0, merchant_net=0, platform_net=0, agent_net=0, rider_net=0, tax_amount=0)
    if fault_party == "PLATFORM" or stage == "BEFORE_ACCEPT":
        return SplitResult(tax_breakdown={}, **zero)

    if fault_party == "MERCHANT":
        if stage != "RIDER_PICKED_UP":
            return SplitResult(tax_breakdown={}, **zero)
        base = to_minor(parse_decimal(delivery.get("rider_base_fee", "0"), "rider_base_fee"), decimals)
        return SplitResult(
            customer_paid=0,
            merchant_net=-base,
            platform_net=0,
            agent_net=0,
            rider_net=base,
            tax_amount=0,
            tax_breakdown={},
        )

    ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
    withheld_net = scale_minor(Decimal(tax.net_total), ratio)
    withheld_tax = scale_minor(Decimal(tax.tax_total), ratio)
    pc = int(withheld_platform_commission)
    ac = int(withheld_agent_commission)
    merchant = withheld_net - pc - ac

    if stage == "PREPARING":
        rider = 0
        fee = 0
        platform = pc
        customer_paid = withheld_net + withheld_tax
    else:
        rider = rider_total
        fee = delivery_fee(delivery, decimals)
        platform = pc + (fee - rider)
        customer_paid = withheld_net + withheld_tax + fee

    scaled = {key: scale_minor(Decimal(value), ratio) for key, value in (tax.tax_breakdown or {}).items()}
    if scaled:
        drift = withheld_tax - sum(scaled.values())
        scaled[next(iter(scaled))] += drift

    return SplitResult(
        customer_paid=customer_paid,
        merchant_net=merchant,
        platform_net=platform,
        agent_net=ac,
        rider_net=rider,
        tax_amount=withheld_tax,
        tax_breakdown=scaled,
    )


@dataclass
class RefundDeltas:
    merchant: int
    platform: int
    agent: int
    rider: int
    tax: int
    customer: int


def refund_deltas(
    *,
    reason: str,
    net_refund: int,
    tax_refund: int,
    delivery_refund: int,
    pc_back: int,
    ac_back: int,
    sp_back: int,
    sa_back: int,
    rider_back: int,
) -> RefundDeltas:
    """按退款原因计算五方差额（负数=冲减）。

    入参 `*_back` 均为**本次退款对应的累计回冲差额**（由调用方按“累计目标额求差”
    算出），从而保证多次部分退款后，退满 100% 时五方剩余净额精确归零。
    """
    if reason not in REFUND_REASONS:
        raise PricingError(f"未知退款原因: {reason}")

    customer = -(net_refund + tax_refund + delivery_refund) + sp_back + sa_back

    if reason == "ORDER_ABORTED":
        return RefundDeltas(
            merchant=-(net_refund - pc_back - ac_back),
            platform=-(pc_back + delivery_refund - rider_back - sp_back),
            agent=-(ac_back - sa_back),
            rider=-rider_back,
            tax=-tax_refund,
            customer=customer,
        )
    if reason in RIDER_PROTECTED_REASONS:
        # 骑手已完成履约不担责：未追回的配送费窟窿由责任商家吸收
        return RefundDeltas(
            merchant=-(net_refund - pc_back - ac_back) - delivery_refund,
            platform=-pc_back + sp_back,
            agent=-(ac_back - sa_back),
            rider=0,
            tax=-tax_refund,
            customer=customer,
        )
    # GOODWILL：平台客服关怀赔付，商家与骑手均不担责，税与商家收入不变
    return RefundDeltas(
        merchant=0,
        platform=-(net_refund + tax_refund + delivery_refund) + sp_back + sa_back,
        agent=0,
        rider=0,
        tax=0,
        customer=customer,
    )


def assert_conserved(splits) -> None:
    """五方守恒断言：任何漏项都在写入前就地爆炸，绝不落库。"""
    if isinstance(splits, RefundDeltas):
        total = splits.merchant + splits.platform + splits.agent + splits.rider + splits.tax
        if total != splits.customer:
            raise AssertionError(f"退款五方不守恒: {total} != customer={splits.customer}")
        return
    total = (
        splits.merchant_net
        + splits.platform_net
        + splits.agent_net
        + splits.rider_net
        + splits.tax_amount
    )
    if total != splits.customer_paid:
        raise AssertionError(
            f"五方分账不守恒: merchant={splits.merchant_net} platform={splits.platform_net} "
            f"agent={splits.agent_net} rider={splits.rider_net} tax={splits.tax_amount} "
            f"sum={total} != customer_paid={splits.customer_paid}"
        )
