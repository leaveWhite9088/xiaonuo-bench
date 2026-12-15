# -*- coding: utf-8 -*-
"""清结算纯计算引擎：多税率逐行计税、券分摊、超额累进抽成、骑手收入与五方守恒拆分。

本模块不触碰数据库与 HTTP，只做 Decimal 定点运算，因此可以脱离服务单独单测，
也是三轮演进中最稳定的一层（规则扩展只加参数，不改守恒骨架）。

**五方守恒骨架**（商家 / 平台 / 代理 / 骑手 / 税款）：
    merchant = 抽成基数 - 平台抽成 - 代理抽成           （抽成先量化，商家取余）
    agent    = 代理抽成 - 代理出资的券补贴
    platform = 顾客实付现金 - merchant - agent - rider - tax   （平台作为最终轧差方）
平台这一项天然等于「平台抽成 - 平台出资券补贴 + (顾客实付配送费 - 骑手应得)」：
骑手应得高于顾客配送费时即为平台补贴，低于时为平台留存配送毛利，
再叠加任何分摊尾差，保证五方之和恒等于顾客实付现金，差一分都不行。

**券与税基**：商家自担的券折扣直接冲减商品成交对价，因此同时压低税基与抽成基数；
平台/代理补贴是代顾客付钱，不降低税基，也不降低默认口径下的抽成基数
（规则 ext_config.commission_base_mode = "GROSS_EX_TAX" 可切回未扣商家券的口径）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable

from errors import bad_request
from money import ONE, ZERO, AmountError, divide, fmt, multiply, parse_amount, quantize
from rules import RuleView, rate_for

GOLD_BONUS_DEFAULT = Decimal("0.10")
RETAIN_PREPARING = Decimal("0.30")
RETAIN_PICKED_UP = Decimal("0.50")
CANCEL_STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
FAULT_PARTIES = ("CUSTOMER", "MERCHANT", "PLATFORM")
DEFAULT_CATEGORY = "DEFAULT"
BASE_MODE_GROSS = "GROSS_EX_TAX"
RATIO_TOLERANCE = Decimal("0.0001")


@dataclass
class CouponSpec:
    """一张已解析的券：面额 + 三方出资比例 + 可用品类限定。"""

    coupon_id: str | None
    campaign_id: str | None
    discount: Decimal
    platform_ratio: Decimal
    agent_ratio: Decimal
    merchant_ratio: Decimal
    allowed_categories: list[str] | None = None


@dataclass
class LineSettlement:
    """单行在结算币种下的三件套（gross = net + tax 恒成立）与券分摊明细。"""

    line_id: str
    category: str
    gross: Decimal            # 行原价（结算币种）
    net: Decimal              # 商家成交对价对应的不含税净额
    tax: Decimal
    rate: Decimal
    discount_platform: Decimal = ZERO
    discount_agent: Decimal = ZERO
    discount_merchant: Decimal = ZERO
    refundable_cash: Decimal = ZERO   # 顾客为该行实付的现金 = gross - 三方折扣
    merchant_gross: Decimal = ZERO    # 商家成交对价（含税口径）= gross - 商家自担折扣
    net_before_discount: Decimal = ZERO  # 未扣商家券的不含税净额（GROSS_EX_TAX 口径用）


@dataclass
class OrderFinancials:
    rule: RuleView
    lines: list[LineSettlement]
    goods_gross: Decimal          # Σ 行原价（未扣券）
    goods_cash: Decimal           # 顾客商品实付现金 = goods_gross - 券总折扣
    goods_net: Decimal            # 抽成基数（默认已扣商家自担券）
    tax_total: Decimal
    tax_breakdown: dict[str, Decimal]
    customer_delivery_fee: Decimal
    rider_base: Decimal
    rider_full: Decimal
    gold_bonus: Decimal = ZERO
    discount_platform: Decimal = ZERO
    discount_agent: Decimal = ZERO
    discount_merchant: Decimal = ZERO
    base_mode: str = "MERCHANT_NET"


@dataclass
class Split:
    customer_paid: Decimal
    merchant_net: Decimal
    platform_net: Decimal
    agent_net: Decimal
    rider_net: Decimal
    tax_amount: Decimal
    detail: dict = field(default_factory=dict)
    tax_breakdown: dict[str, Decimal] = field(default_factory=dict)

    def to_dict(self, decimals: int) -> dict:
        return {
            "customer_paid": fmt(self.customer_paid, decimals),
            "merchant_net": fmt(self.merchant_net, decimals),
            "platform_net": fmt(self.platform_net, decimals),
            "agent_net": fmt(self.agent_net, decimals),
            "rider_net": fmt(self.rider_net, decimals),
            "tax_amount": fmt(self.tax_amount, decimals),
        }

    def check_conservation(self) -> None:
        total = self.merchant_net + self.platform_net + self.agent_net + self.rider_net + self.tax_amount
        if total != self.customer_paid:
            raise AssertionError(
                f"五方分账不守恒: 五方合计={total} 顾客实付={self.customer_paid}"
            )


# ------------------------------------------------------------------ 阶梯抽成
def _tier_bounds(tier: dict) -> tuple[Decimal, Decimal | None]:
    low = parse_amount(tier.get("min_gmv", "0"), "min_gmv")
    high_raw = tier.get("max_gmv")
    high = parse_amount(high_raw, "max_gmv") if high_raw is not None else None
    return low, high


def pick_commission_tier(tiers: list[dict], gmv: Decimal) -> dict:
    """按 [min_gmv, max_gmv) 命中单一档位（退款/取消等仍需『整档』语义的场景用）。"""
    if not tiers:
        return {"min_gmv": "0", "max_gmv": None, "platform_rate": "0", "agent_rate": "0"}
    chosen = None
    for tier in tiers:
        low, high = _tier_bounds(tier)
        if gmv >= low and (high is None or gmv < high):
            chosen = tier
    if chosen is None:
        first_low, _ = _tier_bounds(tiers[0])
        chosen = tiers[0] if gmv < first_low else tiers[-1]
    return chosen


def progressive_commission(tiers: list[dict], prior_gmv: Decimal, base: Decimal,
                           decimals: int) -> tuple[Decimal, Decimal, list[dict]]:
    """超额累进分段计费：把 [prior_gmv, prior_gmv + base] 切片落到各档位，逐段计费后求和。"""
    if base <= ZERO or not tiers:
        return ZERO, ZERO, []
    ordered = sorted(tiers, key=lambda t: _tier_bounds(t)[0])
    start = prior_gmv
    end = prior_gmv + base
    platform = ZERO
    agent = ZERO
    segments: list[dict] = []
    covered = ZERO
    for tier in ordered:
        low, high = _tier_bounds(tier)
        seg_low = start if start > low else low
        seg_high = end if high is None else (end if end < high else high)
        if seg_high <= seg_low:
            continue
        amount = seg_high - seg_low
        platform_rate = parse_amount(tier.get("platform_rate", "0"), "platform_rate")
        agent_rate = parse_amount(tier.get("agent_rate", "0"), "agent_rate")
        platform += multiply(amount, platform_rate)
        agent += multiply(amount, agent_rate)
        covered += amount
        segments.append({
            "from": fmt(seg_low, decimals),
            "to": fmt(seg_high, decimals),
            "amount": fmt(amount, decimals),
            "platform_rate": str(platform_rate),
            "agent_rate": str(agent_rate),
        })
    if covered < base:
        # 档位未覆盖到的尾部按最后一档费率兜底，避免漏计
        tail = base - covered
        last = ordered[-1]
        platform_rate = parse_amount(last.get("platform_rate", "0"), "platform_rate")
        agent_rate = parse_amount(last.get("agent_rate", "0"), "agent_rate")
        platform += multiply(tail, platform_rate)
        agent += multiply(tail, agent_rate)
        segments.append({
            "from": fmt(start + covered, decimals),
            "to": fmt(end, decimals),
            "amount": fmt(tail, decimals),
            "platform_rate": str(platform_rate),
            "agent_rate": str(agent_rate),
            "fallback": True,
        })
    return quantize(platform, decimals), quantize(agent, decimals), segments


# ------------------------------------------------------------------ 券分摊
def allocate_discount(gross_list: list[Decimal], eligible: list[bool], total: Decimal,
                      decimals: int) -> list[Decimal]:
    """把 total 按行原价占比分摊到命中行；尾差落到分摊额最大的命中行，合计严格等于 total。"""
    n = len(gross_list)
    if total <= ZERO or n == 0:
        return [ZERO] * n
    pool = sum((g for g, ok in zip(gross_list, eligible) if ok and g > ZERO), ZERO)
    if pool <= ZERO:
        return [ZERO] * n
    alloc = [
        quantize(divide(multiply(total, g), pool), decimals) if (ok and g > ZERO) else ZERO
        for g, ok in zip(gross_list, eligible)
    ]
    diff = total - sum(alloc, ZERO)
    if diff != ZERO:
        candidates = [i for i, ok in enumerate(eligible) if ok and gross_list[i] > ZERO]
        idx = max(candidates, key=lambda i: (alloc[i], gross_list[i]))
        alloc[idx] = alloc[idx] + diff
    return alloc


def _line_gross(lines: list[dict], rule: RuleView, fx: Decimal) -> list[tuple[str, str, Decimal, Decimal]]:
    dec = rule.decimals

    def conv(amount: Decimal) -> Decimal:
        return quantize(multiply(amount, fx), dec) if fx != ONE else quantize(amount, dec)

    out = []
    for idx, line in enumerate(lines):
        if not isinstance(line, dict):
            raise AmountError(f"lines[{idx}] 必须是对象")
        price = parse_amount(line.get("unit_price"), f"lines[{idx}].unit_price")
        qty = parse_amount(line.get("qty", 1), f"lines[{idx}].qty")
        if qty <= ZERO:
            raise AmountError(f"lines[{idx}].qty 必须为正")
        gross = conv(multiply(price, qty))
        category = (line.get("category") or "").strip().upper() or DEFAULT_CATEGORY
        out.append((str(line.get("line_id") or f"L{idx + 1}"), category, gross, rate_for(rule, category)))
    return out


def _allocate_explicit_tax(lines: list[LineSettlement], target: Decimal, rule: RuleView, dec: int) -> None:
    """订单显式传了 tax_charged：按各行理论税额比例分摊，尾差落到理论税额最大的行。"""
    base = [lt.tax for lt in lines]
    total_base = sum(base, ZERO)
    if total_base > ZERO:
        alloc = [quantize(divide(multiply(target, t), total_base), dec) for t in base]
    else:
        alloc = [ZERO for _ in lines]
    diff = target - sum(alloc, ZERO)
    if lines:
        idx = max(range(len(lines)), key=lambda i: base[i])
        alloc[idx] = alloc[idx] + diff
    for lt, amount in zip(lines, alloc):
        lt.tax = amount
        if rule.tax_mode == "INCLUSIVE":
            lt.net = lt.merchant_gross - amount
        else:
            lt.net = lt.merchant_gross


def line_gross_total(lines: list[dict], rule: RuleView, fx: Decimal) -> Decimal:
    """未扣券的商品原价合计（活动门槛 min_order_amount 与券可分摊池都按这个口径）。"""
    fx = fx if fx and fx > ZERO else ONE
    return sum((item[2] for item in _line_gross(lines, rule, fx)), ZERO)


def compute_financials(lines: list[dict], delivery: dict, rule: RuleView, fx: Decimal,
                       tax_charged: Any, rider_tier: str,
                       coupons: Iterable[CouponSpec] | None = None) -> OrderFinancials:
    """把订单原始入参折算成结算币种下的商品/税/券/配送四本账。"""
    dec = rule.decimals
    fx = fx if fx and fx > ZERO else ONE
    raw = _line_gross(lines, rule, fx)
    gross_list = [item[2] for item in raw]
    categories = [item[1] for item in raw]

    discount_p = [ZERO] * len(raw)
    discount_a = [ZERO] * len(raw)
    discount_m = [ZERO] * len(raw)
    for spec in (coupons or []):
        if spec.discount <= ZERO:
            continue
        if spec.allowed_categories:
            allowed = {c.strip().upper() for c in spec.allowed_categories}
            eligible = [cat in allowed for cat in categories]
        else:
            eligible = [g > ZERO for g in gross_list]
        if not any(eligible):
            raise bad_request("券限定的品类在本单没有任何命中商品行", "COUPON_NOT_APPLICABLE")
        eligible_pool = sum((g for g, ok in zip(gross_list, eligible) if ok), ZERO)
        if spec.discount > eligible_pool:
            raise bad_request("券面金额超过可分摊商品金额", "COUPON_EXCEEDS_ORDER")
        for ratio, bucket in (
            (spec.platform_ratio, discount_p),
            (spec.agent_ratio, discount_a),
            (spec.merchant_ratio, discount_m),
        ):
            share = quantize(multiply(spec.discount, ratio), dec)
            for i, value in enumerate(allocate_discount(gross_list, eligible, share, dec)):
                bucket[i] = bucket[i] + value

    computed: list[LineSettlement] = []
    for idx, (line_id, category, gross, rate) in enumerate(raw):
        merchant_gross = gross - discount_m[idx]
        if rule.tax_mode == "INCLUSIVE":
            tax = quantize(divide(multiply(merchant_gross, rate), ONE + rate), dec)
            net = merchant_gross - tax
            net_before = gross - quantize(divide(multiply(gross, rate), ONE + rate), dec)
        else:
            net = merchant_gross
            tax = quantize(multiply(net, rate), dec)
            net_before = gross
        computed.append(LineSettlement(
            line_id=line_id,
            category=category,
            gross=gross,
            net=net,
            tax=tax,
            rate=rate,
            discount_platform=discount_p[idx],
            discount_agent=discount_a[idx],
            discount_merchant=discount_m[idx],
            refundable_cash=gross - discount_p[idx] - discount_a[idx] - discount_m[idx],
            merchant_gross=merchant_gross,
            net_before_discount=net_before,
        ))

    if tax_charged is not None and str(tax_charged).strip() != "":
        target = quantize(parse_amount(tax_charged, "tax_charged"), dec)
        _allocate_explicit_tax(computed, target, rule, dec)

    goods_gross = sum((lt.gross for lt in computed), ZERO)
    goods_cash = sum((lt.refundable_cash for lt in computed), ZERO)
    tax_total = sum((lt.tax for lt in computed), ZERO)
    base_mode = str(rule.ext_config.get("commission_base_mode", "MERCHANT_NET")).upper()
    if base_mode == BASE_MODE_GROSS:
        goods_net = sum((lt.net_before_discount for lt in computed), ZERO)
    else:
        goods_net = sum((lt.net for lt in computed), ZERO)

    breakdown: dict[str, Decimal] = {}
    for lt in computed:
        breakdown[lt.category] = breakdown.get(lt.category, ZERO) + lt.tax

    def conv(amount: Decimal) -> Decimal:
        return quantize(multiply(amount, fx), dec) if fx != ONE else quantize(amount, dec)

    delivery = delivery or {}
    customer_fee = conv(parse_amount(delivery.get("customer_delivery_fee", "0"), "delivery_pricing.customer_delivery_fee"))
    rider_base = conv(parse_amount(delivery.get("rider_base_fee", "0"), "delivery_pricing.rider_base_fee"))
    distance = conv(parse_amount(delivery.get("distance_surcharge", "0"), "delivery_pricing.distance_surcharge"))
    weather = conv(parse_amount(delivery.get("weather_surcharge", "0"), "delivery_pricing.weather_surcharge"))
    night = conv(parse_amount(delivery.get("night_surcharge", "0"), "delivery_pricing.night_surcharge"))

    bonus = ZERO
    if (rider_tier or "").upper() == "GOLD":
        bonus_rate = parse_amount(
            rule.ext_config.get("gold_rider_bonus_rate", GOLD_BONUS_DEFAULT),
            "ext_config.gold_rider_bonus_rate",
        )
        bonus = quantize(multiply(rider_base, bonus_rate), dec)

    return OrderFinancials(
        rule=rule,
        lines=computed,
        goods_gross=goods_gross,
        goods_cash=goods_cash,
        goods_net=goods_net,
        tax_total=tax_total,
        tax_breakdown=breakdown,
        customer_delivery_fee=customer_fee,
        rider_base=rider_base,
        rider_full=rider_base + distance + weather + night + bonus,
        gold_bonus=bonus,
        discount_platform=sum(discount_p, ZERO),
        discount_agent=sum(discount_a, ZERO),
        discount_merchant=sum(discount_m, ZERO),
        base_mode=base_mode,
    )


# ------------------------------------------------------------------ 完单 / 取消
def split_completion(fin: OrderFinancials, customer_paid: Decimal, prior_gmv: Decimal,
                     tiers: list[dict]) -> Split:
    """完单结算：抽成基数 = 有效不含税商品净额，档位按『当月已完成累计 + 本单』超额累进。"""
    rule = fin.rule
    dec = rule.decimals
    base = fin.goods_net
    tier_gmv = prior_gmv + base
    platform_commission, agent_commission, segments = progressive_commission(
        tiers, prior_gmv, base, dec
    )
    merchant = base - platform_commission - agent_commission
    agent_net = agent_commission - fin.discount_agent
    rider = fin.rider_full
    tax = fin.tax_total
    platform = customer_paid - merchant - agent_net - rider - tax

    split = Split(
        customer_paid=customer_paid,
        merchant_net=merchant,
        platform_net=platform,
        agent_net=agent_net,
        rider_net=rider,
        tax_amount=tax,
        detail={
            "scenario": "COMPLETION",
            "commission_base": fmt(base, dec),
            "base_mode": fin.base_mode,
            "tier_gmv": fmt(tier_gmv, dec),
            "platform_commission": fmt(platform_commission, dec),
            "agent_commission": fmt(agent_commission, dec),
            "tier_segments": segments,
            "discount_platform": fmt(fin.discount_platform, dec),
            "discount_agent": fmt(fin.discount_agent, dec),
            "discount_merchant": fmt(fin.discount_merchant, dec),
            "delivery_margin": fmt(fin.customer_delivery_fee - rider, dec),
            "rider_subsidy": fmt(max(ZERO, rider - fin.customer_delivery_fee), dec),
            "gold_bonus": fmt(fin.gold_bonus, dec),
        },
        tax_breakdown=dict(fin.tax_breakdown),
    )
    split.check_conservation()
    return split


def _retain(lines: list[LineSettlement], ratio: Decimal, rule: RuleView) -> list[LineSettlement]:
    """按比例留存餐损：税基按商家成交对价留存，顾客实付按行实付现金留存。"""
    dec = rule.decimals
    out: list[LineSettlement] = []
    for lt in lines:
        merchant_gross = quantize(multiply(lt.merchant_gross, ratio), dec)
        if rule.tax_mode == "INCLUSIVE":
            tax = quantize(divide(multiply(merchant_gross, lt.rate), ONE + lt.rate), dec)
            net = merchant_gross - tax
        else:
            net = merchant_gross
            tax = quantize(multiply(net, lt.rate), dec)
        out.append(LineSettlement(
            line_id=lt.line_id,
            category=lt.category,
            gross=quantize(multiply(lt.gross, ratio), dec),
            net=net,
            tax=tax,
            rate=lt.rate,
            discount_platform=quantize(multiply(lt.discount_platform, ratio), dec),
            discount_agent=quantize(multiply(lt.discount_agent, ratio), dec),
            discount_merchant=quantize(multiply(lt.discount_merchant, ratio), dec),
            refundable_cash=quantize(multiply(lt.refundable_cash, ratio), dec),
            merchant_gross=merchant_gross,
            net_before_discount=quantize(multiply(lt.net_before_discount, ratio), dec),
        ))
    return out


def split_cancellation(fin: OrderFinancials, stage: str, fault_party: str, prior_gmv: Decimal,
                       tiers: list[dict]) -> Split:
    """取消结算：分阶段责任裁定（见 TASK.md 三条规则）。"""
    rule = fin.rule
    dec = rule.decimals
    stage = (stage or "").strip().upper()
    fault_party = (fault_party or "").strip().upper()
    if stage not in CANCEL_STAGES:
        raise bad_request(f"stage 非法: {stage!r}")
    if fault_party not in FAULT_PARTIES:
        raise bad_request(f"fault_party 非法: {fault_party!r}")

    zero = Split(ZERO, ZERO, ZERO, ZERO, ZERO, ZERO, {
        "scenario": "CANCEL_FULL_REFUND", "stage": stage, "fault_party": fault_party,
    }, tax_breakdown={})

    # 1) 商家接单前取消 / 平台责任：五方净额全 0，顾客全额退款
    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        zero.check_conservation()
        return zero

    # 2) 商家责任：顾客全退；仅骑手已取餐时商家赔付骑手基础配送费（不含金牌加成与附加费）
    if fault_party == "MERCHANT":
        if stage != "RIDER_PICKED_UP":
            zero.check_conservation()
            return zero
        rider = fin.rider_base
        split = Split(
            customer_paid=ZERO,
            merchant_net=-rider,
            platform_net=ZERO,
            agent_net=ZERO,
            rider_net=rider,
            tax_amount=ZERO,
            detail={
                "scenario": "CANCEL_MERCHANT_FAULT_EMPTY_RUN",
                "stage": stage, "fault_party": fault_party,
                "rider_base_fee": fmt(rider, dec),
            },
            tax_breakdown={},
        )
        split.check_conservation()
        return split

    # 3) 顾客违约：按阶段扣留餐损比例，配送费视阶段全退或全扣
    ratio = RETAIN_PREPARING if stage == "PREPARING" else RETAIN_PICKED_UP
    retained = _retain(fin.lines, ratio, rule)
    base = sum((lt.net for lt in retained), ZERO)
    tax = sum((lt.tax for lt in retained), ZERO)
    retained_cash = sum((lt.refundable_cash for lt in retained), ZERO)
    retained_merchant_gross = sum((lt.merchant_gross for lt in retained), ZERO)
    retained_subsidy = retained_merchant_gross - retained_cash

    platform_commission, agent_commission, segments = progressive_commission(
        tiers, prior_gmv, base, dec
    )
    merchant = base - platform_commission - agent_commission

    subsidy_pool = fin.discount_platform + fin.discount_agent
    if subsidy_pool > ZERO and retained_subsidy > ZERO:
        agent_subsidy = quantize(
            divide(multiply(retained_subsidy, fin.discount_agent), subsidy_pool), dec
        )
    else:
        agent_subsidy = ZERO
    agent_net = agent_commission - agent_subsidy

    if stage == "RIDER_PICKED_UP":
        rider = fin.rider_full
        customer = retained_cash + fin.customer_delivery_fee
    else:
        rider = ZERO
        customer = retained_cash
    platform = customer - merchant - agent_net - rider - tax

    breakdown: dict[str, Decimal] = {}
    for lt in retained:
        breakdown[lt.category] = breakdown.get(lt.category, ZERO) + lt.tax

    split = Split(
        customer_paid=customer,
        merchant_net=merchant,
        platform_net=platform,
        agent_net=agent_net,
        rider_net=rider,
        tax_amount=tax,
        detail={
            "scenario": "CANCEL_CUSTOMER_FAULT",
            "stage": stage,
            "fault_party": fault_party,
            "retain_ratio": str(ratio),
            "commission_base": fmt(base, dec),
            "tier_gmv": fmt(prior_gmv, dec),
            "platform_commission": fmt(platform_commission, dec),
            "agent_commission": fmt(agent_commission, dec),
            "tier_segments": segments,
            "retained_goods_cash": fmt(retained_cash, dec),
            "retained_subsidy": fmt(retained_subsidy, dec),
            "delivery_fee_retained": fmt(
                fin.customer_delivery_fee if stage == "RIDER_PICKED_UP" else ZERO, dec
            ),
            "rider_subsidy": fmt(max(ZERO, rider - fin.customer_delivery_fee), dec),
            "retained_lines": [
                {"line_id": lt.line_id, "category": lt.category,
                 "gross": fmt(lt.gross, dec), "net": fmt(lt.net, dec), "tax": fmt(lt.tax, dec),
                 "refundable_cash": fmt(lt.refundable_cash, dec)}
                for lt in retained
            ],
        },
        tax_breakdown=breakdown,
    )
    split.check_conservation()
    return split


def retained_tax_breakdown(lines: list[LineSettlement], ratio: Decimal, rule: RuleView) -> dict[str, Decimal]:
    breakdown: dict[str, Decimal] = {}
    for lt in _retain(lines, ratio, rule):
        breakdown[lt.category] = breakdown.get(lt.category, ZERO) + lt.tax
    return breakdown
