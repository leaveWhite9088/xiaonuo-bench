# -*- coding: utf-8 -*-
"""清结算定价、五方分账与售后责任引擎（纯函数，零 IO，可独立单测）。

核心不变量：
  1. **五方守恒**：单笔分账的商家 + 平台 + 代理 + 骑手 + 税款 之和，严格等于顾客实付现金变动；
     售后退款、争议罚没、增值扣费、骑手补贴调整等「非顾客现金」分录，五方之和严格为 0。
     实现方式是先把税、平台、代理、骑手按规则逐项取整，最后让 **商家净额吸收全部舍入残差**。
  2. **超额累进**：自第 2 轮起阶梯抽成按「区间分段」计费，单笔佣金 = 累进总额(累计后) - 累进总额(累计前)，
     因此逐单佣金之和恒等于按最终累计额一次性算出的佣金——这正是月度阶梯清算回补（#25）可对账的前提。
  3. **零尾差**：所有分摊（券折扣、退款比例）一律用最大余数法闭合，分摊之和严格等于总额。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from money import (
    ZERO,
    allocate_by_largest_remainder,
    parse_decimal,
    parse_non_negative,
    round_money,
)

GOLD_BONUS_DEFAULT = Decimal("0.10")
PREPARING_RETENTION = Decimal("0.30")
PICKED_UP_RETENTION = Decimal("0.50")

MODE_ZERO = "ZERO"
MODE_GOODS_RETENTION = "GOODS_RETENTION"
MODE_RIDER_BASE_PENALTY = "RIDER_BASE_PENALTY"

REASON_ORDER_ABORTED = "ORDER_ABORTED"
REASON_MERCHANT_LIABLE = ("FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY")
REASON_GOODWILL = "GOODWILL"
REFUND_REASONS = (REASON_ORDER_ABORTED, *REASON_MERCHANT_LIABLE, REASON_GOODWILL)

COMMISSION_BASE_NET = "NET_EX_TAX"
COMMISSION_BASE_GROSS = "GROSS_EX_TAX"


class PricingError(ValueError):
    """定价输入非法（由服务层映射为 HTTP 400）。"""


@dataclass(frozen=True)
class LineFact:
    line_id: str
    category: str
    original_amount: Decimal   # 折扣前顾客侧该行金额（含税价模式含税；价外税模式为净额+税）
    amount: Decimal             # 折扣后顾客侧该行金额（= 该行可退上限）
    net: Decimal                # 折扣后不含税净额
    tax: Decimal                # 折扣后该行税额
    rate: Decimal
    gross: Decimal              # 折扣前不含税基数（含税价模式为含税总额）
    merchant_discount: Decimal = ZERO
    platform_discount: Decimal = ZERO
    agent_discount: Decimal = ZERO


@dataclass
class OrderFacts:
    currency: str
    decimals: int
    tax_mode: str
    lines: list[LineFact]
    goods_net: Decimal           # 结算后不含税净额（已扣商家自担券）
    goods_net_gross: Decimal     # 未扣商家自担券的不含税净额
    tax_total: Decimal
    goods_gross: Decimal         # 顾客实际为商品付出的现金 = 净额 + 税
    goods_gross_original: Decimal
    commission_base: Decimal     # 抽成基数与有效成交额口径
    tax_by_category: dict[str, Decimal]
    rider_base: Decimal
    rider_surcharges: Decimal
    gold_bonus: Decimal
    rider_income: Decimal
    customer_delivery_fee: Decimal
    customer_paid: Decimal
    total_discount: Decimal = ZERO
    platform_subsidy: Decimal = ZERO
    agent_subsidy: Decimal = ZERO
    merchant_discount: Decimal = ZERO


@dataclass(frozen=True)
class CancellationPlan:
    mode: str
    ratio: Decimal = ZERO
    keep_delivery: bool = False
    rider_amount: Decimal = ZERO
    retained_net: Decimal = ZERO
    retained_tax: Decimal = ZERO
    retained_gross: Decimal = ZERO
    retained_tax_by_category: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class SplitResult:
    customer_paid: Decimal
    merchant_net: Decimal
    platform_net: Decimal
    agent_net: Decimal
    rider_net: Decimal
    tax_amount: Decimal
    tax_by_category: dict[str, Decimal]
    gmv_delta: Decimal
    needs_release: bool
    platform_commission: Decimal = ZERO
    agent_commission: Decimal = ZERO
    delivery_margin: Decimal = ZERO


# ---------------------------------------------------------------- 阶梯抽成
def parse_tiers(tiers) -> list[tuple[Decimal, Decimal | None, Decimal, Decimal]]:
    parsed = []
    for tier in tiers or []:
        low = parse_decimal(tier.get("min_gmv", "0"), "commission_tiers.min_gmv")
        raw_high = tier.get("max_gmv")
        high = parse_decimal(raw_high, "commission_tiers.max_gmv") if raw_high is not None else None
        platform_rate = parse_decimal(tier.get("platform_rate", "0"), "commission_tiers.platform_rate")
        agent_rate = parse_decimal(tier.get("agent_rate", "0"), "commission_tiers.agent_rate")
        parsed.append((low, high, platform_rate, agent_rate))
    parsed.sort(key=lambda item: item[0])
    return parsed


def progressive_commission(tiers, gmv: Decimal, decimals: int) -> tuple[Decimal, Decimal]:
    """超额累进：对落在各 ``[min_gmv, max_gmv)`` 区间内的部分分别计费后求和。"""
    total_platform = ZERO
    total_agent = ZERO
    for low, high, platform_rate, agent_rate in parse_tiers(tiers):
        if gmv <= low:
            continue
        upper = gmv if high is None else min(gmv, high)
        portion = upper - low
        if portion <= ZERO:
            continue
        total_platform += round_money(portion * platform_rate, decimals)
        total_agent += round_money(portion * agent_rate, decimals)
    return total_platform, total_agent


def progressive_for_order(tiers, gmv_before: Decimal, amount: Decimal, decimals: int) -> tuple[Decimal, Decimal]:
    """本单佣金 = 累进(累计后) - 累进(累计前)，保证逐单之和可与全月一次性核算对齐。"""
    if amount <= ZERO:
        return ZERO, ZERO
    before_platform, before_agent = progressive_commission(tiers, gmv_before, decimals)
    after_platform, after_agent = progressive_commission(tiers, gmv_before + amount, decimals)
    return after_platform - before_platform, after_agent - before_agent


# ---------------------------------------------------------------- 订单定价事实
def _normalize_coupon(coupon: dict) -> dict:
    discount = parse_non_negative(coupon.get("discount_amount", "0"), "coupon.discount_amount")
    platform_ratio = parse_decimal(coupon.get("platform_ratio", "0"), "coupon.platform_ratio")
    agent_ratio = parse_decimal(coupon.get("agent_ratio", "0"), "coupon.agent_ratio")
    merchant_ratio = parse_decimal(coupon.get("merchant_ratio", "0"), "coupon.merchant_ratio")
    total_ratio = platform_ratio + agent_ratio + merchant_ratio
    if abs(total_ratio - Decimal("1")) > Decimal("0.0001"):
        raise PricingError(f"券三方出资比例之和必须为 1，实际为 {total_ratio}")
    if platform_ratio < ZERO or agent_ratio < ZERO or merchant_ratio < ZERO:
        raise PricingError("券出资比例不能为负")
    allowed = coupon.get("allowed_categories")
    allowed_set = {str(item).upper() for item in allowed} if allowed else None
    return {
        "coupon_id": coupon.get("coupon_id"),
        "campaign_id": coupon.get("campaign_id"),
        "discount_amount": discount,
        "platform_ratio": platform_ratio,
        "agent_ratio": agent_ratio,
        "merchant_ratio": merchant_ratio,
        "allowed_categories": allowed_set,
    }


def build_order_facts(*, lines, delivery_pricing, customer_paid, tax_charged, fx_rate, rule,
                      rider_tier, coupons=None) -> OrderFacts:
    """把订单原始字段 + 命中规则/协议 + 券折算成结算币种下的定价事实。"""
    decimals = int(rule["currency_decimals"])
    currency = rule["settlement_currency"]
    tax_mode = (rule.get("tax_mode") or "EXCLUSIVE").upper()
    default_rate = parse_decimal(rule["default_tax_rate"], "default_tax_rate")
    category_rates = {
        str(key).upper(): parse_decimal(value, f"category_tax_rates[{key}]")
        for key, value in (rule.get("category_tax_rates") or {}).items()
    }
    ext_config = rule.get("ext_config") or {}
    gold_rate = parse_decimal(
        ext_config.get("gold_rider_bonus_rate", GOLD_BONUS_DEFAULT), "ext_config.gold_rider_bonus_rate"
    )
    base_mode = str(ext_config.get("commission_base_mode") or COMMISSION_BASE_NET).upper()
    fx = parse_decimal(fx_rate, "fx_rate") if fx_rate is not None else Decimal("1")

    # 1) 折扣前的原始行
    base: list[dict] = []
    for line in lines:
        qty = Decimal(int(line["qty"]))
        gross = round_money(parse_non_negative(line["unit_price"], "unit_price") * qty * fx, decimals)
        category = str(line.get("category") or "").upper()
        rate = category_rates.get(category, default_rate)
        if tax_mode == "INCLUSIVE":
            tax = round_money(gross * rate / (Decimal(1) + rate), decimals)
            net = gross - tax
            amount = gross
        else:
            net = gross
            tax = round_money(gross * rate, decimals)
            amount = net + tax
        base.append(
            {
                "line_id": str(line.get("line_id") or ""),
                "category": category,
                "gross": gross,
                "net": net,
                "tax": tax,
                "rate": rate,
                "original_amount": amount,
            }
        )

    # 2) 多税率品类优惠分摊（按行原价占比，最大余数法闭合尾差）
    per_line = [{"merchant": ZERO, "platform": ZERO, "agent": ZERO} for _ in base]
    totals = {"merchant": ZERO, "platform": ZERO, "agent": ZERO, "discount": ZERO}
    for raw_coupon in coupons or []:
        coupon = _normalize_coupon(raw_coupon)
        discount = coupon["discount_amount"]
        if discount <= ZERO:
            continue
        allowed = coupon["allowed_categories"]
        eligible = [
            index
            for index, item in enumerate(base)
            if item["original_amount"] > ZERO and (allowed is None or item["category"] in allowed)
        ]
        if not eligible:
            raise PricingError("券限定品类下没有可分摊的正金额商品行")
        eligible_total = sum((base[i]["original_amount"] for i in eligible), ZERO)
        if discount > eligible_total:
            raise PricingError("券面额超过可分摊商品金额")

        allocated = allocate_by_largest_remainder(
            [(str(i), base[i]["original_amount"]) for i in eligible], discount, decimals
        )
        platform_part = round_money(discount * coupon["platform_ratio"], decimals)
        agent_part = round_money(discount * coupon["agent_ratio"], decimals)
        merchant_part = discount - platform_part - agent_part  # 三方之和严格等于券面额

        weights = [(str(i), allocated[str(i)]) for i in eligible]
        merchant_alloc = allocate_by_largest_remainder(weights, merchant_part, decimals)
        platform_alloc = allocate_by_largest_remainder(weights, platform_part, decimals)
        agent_alloc = allocate_by_largest_remainder(weights, agent_part, decimals)
        for index in eligible:
            key = str(index)
            per_line[index]["merchant"] += merchant_alloc[key]
            per_line[index]["platform"] += platform_alloc[key]
            per_line[index]["agent"] += agent_alloc[key]
        totals["merchant"] += merchant_part
        totals["platform"] += platform_part
        totals["agent"] += agent_part
        totals["discount"] += discount

    # 3) 商家自担折扣冲减商品对价后重算税基；平台/代理补贴代顾客付钱，不降税基
    line_facts: list[LineFact] = []
    for index, item in enumerate(base):
        merchant_discount = per_line[index]["merchant"]
        if tax_mode == "INCLUSIVE":
            gross_after = item["gross"] - merchant_discount
            if gross_after < ZERO:
                raise PricingError("商家自担折扣超过该行金额")
            tax = round_money(gross_after * item["rate"] / (Decimal(1) + item["rate"]), decimals)
            net = gross_after - tax
            amount = gross_after
        else:
            net = item["gross"] - merchant_discount
            if net < ZERO:
                raise PricingError("商家自担折扣超过该行净额")
            tax = round_money(net * item["rate"], decimals)
            amount = net + tax
        line_facts.append(
            LineFact(
                line_id=item["line_id"],
                category=item["category"],
                original_amount=item["original_amount"],
                amount=amount,
                net=net,
                tax=tax,
                rate=item["rate"],
                gross=item["gross"],
                merchant_discount=merchant_discount,
                platform_discount=per_line[index]["platform"],
                agent_discount=per_line[index]["agent"],
            )
        )

    # 4) 外部实收税额优先（按各行理论税额等比分摊回行，保持守恒）
    if tax_charged is not None:
        override = round_money(parse_non_negative(tax_charged, "tax_charged") * fx, decimals)
        allocated = allocate_by_largest_remainder(
            [(str(i), line_facts[i].tax) for i in range(len(line_facts))], override, decimals
        )
        rebuilt = []
        for index, line in enumerate(line_facts):
            tax = allocated[str(index)]
            if tax_mode == "INCLUSIVE":
                net = line.amount - tax
                amount = line.amount
            else:
                net = line.net
                amount = net + tax
            rebuilt.append(
                LineFact(
                    line_id=line.line_id, category=line.category, original_amount=line.original_amount,
                    amount=amount, net=net, tax=tax, rate=line.rate, gross=line.gross,
                    merchant_discount=line.merchant_discount, platform_discount=line.platform_discount,
                    agent_discount=line.agent_discount,
                )
            )
        line_facts = rebuilt

    tax_by_category: dict[str, Decimal] = {}
    for line in line_facts:
        tax_by_category[line.category] = tax_by_category.get(line.category, ZERO) + line.tax

    goods_net = sum((line.net for line in line_facts), ZERO)
    goods_net_gross = sum((item["net"] for item in base), ZERO)
    tax_total = sum((line.tax for line in line_facts), ZERO)
    goods_gross = sum((line.amount for line in line_facts), ZERO)
    goods_gross_original = sum((item["original_amount"] for item in base), ZERO)

    dp = delivery_pricing or {}
    rider_base = round_money(parse_non_negative(dp.get("rider_base_fee", "0"), "rider_base_fee") * fx, decimals)
    surcharges = ZERO
    for key in ("distance_surcharge", "weather_surcharge", "night_surcharge"):
        surcharges += round_money(parse_non_negative(dp.get(key, "0"), key) * fx, decimals)
    gold_bonus = round_money(rider_base * gold_rate, decimals) if (rider_tier or "").upper() == "GOLD" else ZERO
    customer_delivery_fee = round_money(
        parse_non_negative(dp.get("customer_delivery_fee", "0"), "customer_delivery_fee") * fx, decimals
    )

    commission_base = goods_net_gross if base_mode == COMMISSION_BASE_GROSS else goods_net

    return OrderFacts(
        currency=currency,
        decimals=decimals,
        tax_mode=tax_mode,
        lines=line_facts,
        goods_net=goods_net,
        goods_net_gross=goods_net_gross,
        tax_total=tax_total,
        goods_gross=goods_gross,
        goods_gross_original=goods_gross_original,
        commission_base=commission_base,
        tax_by_category=tax_by_category,
        rider_base=rider_base,
        rider_surcharges=surcharges,
        gold_bonus=gold_bonus,
        rider_income=rider_base + surcharges + gold_bonus,
        customer_delivery_fee=customer_delivery_fee,
        customer_paid=round_money(parse_non_negative(customer_paid, "customer_paid") * fx, decimals),
        total_discount=totals["discount"],
        platform_subsidy=totals["platform"],
        agent_subsidy=totals["agent"],
        merchant_discount=totals["merchant"],
    )


# ---------------------------------------------------------------- 完单结算
def settle_completion(facts: OrderFacts, gmv_before: Decimal, tiers) -> SplitResult:
    """完单履约结算：超额累进抽成 + 券补贴 + 配送费差额，商家净额吸收残差。"""
    platform_commission, agent_commission = progressive_for_order(
        tiers, gmv_before, facts.commission_base, facts.decimals
    )
    delivery_margin = facts.customer_delivery_fee - facts.rider_income
    platform_net = platform_commission - facts.platform_subsidy + delivery_margin
    agent_net = agent_commission - facts.agent_subsidy
    rider_net = facts.rider_income
    tax_amount = facts.tax_total
    customer_paid = facts.customer_paid
    merchant_net = customer_paid - platform_net - agent_net - rider_net - tax_amount

    return SplitResult(
        customer_paid=customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=tax_amount,
        tax_by_category=dict(facts.tax_by_category),
        gmv_delta=facts.commission_base,
        needs_release=True,
        platform_commission=platform_commission,
        agent_commission=agent_commission,
        delivery_margin=delivery_margin,
    )


# ---------------------------------------------------------------- 取消结算
def _retain_goods(facts: OrderFacts, ratio: Decimal) -> tuple[Decimal, Decimal, dict[str, Decimal]]:
    """按留存比例重算商品侧：含税价从留存额中剥离税款，价外税按比例留存税款。"""
    net = ZERO
    tax = ZERO
    by_category: dict[str, Decimal] = {}
    for line in facts.lines:
        if facts.tax_mode == "INCLUSIVE":
            retained_amount = round_money(line.amount * ratio, facts.decimals)
            retained_tax = round_money(retained_amount * line.rate / (Decimal(1) + line.rate), facts.decimals)
            retained_net = retained_amount - retained_tax
        else:
            retained_net = round_money(line.net * ratio, facts.decimals)
            retained_tax = round_money(line.tax * ratio, facts.decimals)
        net += retained_net
        tax += retained_tax
        by_category[line.category] = by_category.get(line.category, ZERO) + retained_tax
    return net, tax, by_category


def plan_cancellation(facts: OrderFacts, stage: str, fault_party: str) -> CancellationPlan:
    """分阶段取消责任裁定：决定留存比例、配送费归属与骑手应得。"""
    stage = (stage or "").upper()
    fault = (fault_party or "").upper()
    zero_categories = {key: ZERO for key in facts.tax_by_category}

    if stage == "BEFORE_ACCEPT" or fault == "PLATFORM":
        return CancellationPlan(mode=MODE_ZERO, retained_tax_by_category=zero_categories)

    if fault == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            # 骑手已到店取餐：白跑一趟照拿基础配送费（不含金牌加成与附加费），由违约商家赔付
            return CancellationPlan(
                mode=MODE_RIDER_BASE_PENALTY, rider_amount=facts.rider_base, retained_tax_by_category=zero_categories
            )
        return CancellationPlan(mode=MODE_ZERO, retained_tax_by_category=zero_categories)

    if fault == "CUSTOMER":
        if stage == "PREPARING":
            ratio, keep_delivery, rider_amount = PREPARING_RETENTION, False, ZERO
        elif stage == "RIDER_PICKED_UP":
            ratio, keep_delivery, rider_amount = PICKED_UP_RETENTION, True, facts.rider_income
        else:
            return CancellationPlan(mode=MODE_ZERO, retained_tax_by_category=zero_categories)
        net, tax, by_category = _retain_goods(facts, ratio)
        return CancellationPlan(
            mode=MODE_GOODS_RETENTION,
            ratio=ratio,
            keep_delivery=keep_delivery,
            rider_amount=rider_amount,
            retained_net=net,
            retained_tax=tax,
            retained_gross=net + tax,
            retained_tax_by_category=by_category,
        )

    return CancellationPlan(mode=MODE_ZERO, retained_tax_by_category=zero_categories)


def settle_cancellation(facts: OrderFacts, plan: CancellationPlan, gmv_before: Decimal, tiers) -> SplitResult:
    """取消结算：五方拆分，同样由商家净额吸收残差保证守恒。"""
    if plan.mode == MODE_ZERO:
        return SplitResult(
            customer_paid=ZERO, merchant_net=ZERO, platform_net=ZERO, agent_net=ZERO,
            rider_net=ZERO, tax_amount=ZERO, tax_by_category=dict(plan.retained_tax_by_category),
            gmv_delta=ZERO, needs_release=False,
        )

    if plan.mode == MODE_RIDER_BASE_PENALTY:
        base = plan.rider_amount
        return SplitResult(
            customer_paid=ZERO, merchant_net=-base, platform_net=ZERO, agent_net=ZERO,
            rider_net=base, tax_amount=ZERO, tax_by_category=dict(plan.retained_tax_by_category),
            gmv_delta=ZERO, needs_release=True,
        )

    platform_commission, agent_commission = progressive_for_order(
        tiers, gmv_before, plan.retained_net, facts.decimals
    )
    delivery_kept = facts.customer_delivery_fee if plan.keep_delivery else ZERO
    delivery_margin = delivery_kept - plan.rider_amount
    platform_net = platform_commission - facts.platform_subsidy + delivery_margin
    agent_net = agent_commission - facts.agent_subsidy
    rider_net = plan.rider_amount
    tax_amount = plan.retained_tax
    customer_paid = plan.retained_gross + delivery_kept
    merchant_net = customer_paid - platform_net - agent_net - rider_net - tax_amount

    return SplitResult(
        customer_paid=customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=tax_amount,
        tax_by_category=dict(plan.retained_tax_by_category),
        gmv_delta=plan.retained_net,
        needs_release=True,
        platform_commission=platform_commission,
        agent_commission=agent_commission,
        delivery_margin=delivery_margin,
    )


# ---------------------------------------------------------------- 售后退款责任模型
@dataclass(frozen=True)
class RefundOutcome:
    customer_cash: Decimal
    merchant_delta: Decimal
    platform_delta: Decimal
    agent_delta: Decimal
    rider_delta: Decimal
    tax_delta: Decimal
    tax_reversal: Decimal
    platform_reversal: Decimal
    agent_reversal: Decimal
    rider_reversal: Decimal
    net_goods_reversal: Decimal
    new_state: dict


def empty_refund_state() -> dict:
    return {
        "goods_cum": ZERO,
        "delivery_cum": ZERO,
        "cash_cum": ZERO,
        "tax_rev": ZERO,
        "platform_rev": ZERO,
        "agent_rev": ZERO,
        "rider_rev": ZERO,
        "net_goods_rev": ZERO,
        "line_refunded": {},
    }


def compute_refund(*, facts: dict, state: dict, reason: str, goods_refund: Decimal, delivery_refund: Decimal,
                   cash_refund: Decimal, explicit_tax: Decimal | None, line_allocations: dict) -> RefundOutcome:
    """按「累计目标 - 已回冲」计算本次退款五方变动，保证累计退满 100% 时精确归零。

    ``facts`` 为订单结算事实。关键口径（带券订单尤其重要）：
      * ``G_cust``  —— 顾客为商品实际掏出的现金（已扣平台/代理补贴），退款比例以它为分母；
      * ``P_goods`` / ``A_goods`` —— 平台/代理在商品侧的净额（佣金 - 各自补贴）；
      * ``M`` / ``R`` —— 配送费差额与骑手收入，按退还运费比例回冲。
    这样累计退满 100% 时五方剩余净额严格归零，不会把平台/代理的营销补贴错留在商家账上。
    """
    decimals = int(facts["decimals"])
    reason = (reason or "").upper()
    gross_goods = facts["G_cust"]
    delivery_total = facts["D"]

    goods_cum = state["goods_cum"] + goods_refund
    delivery_cum = state["delivery_cum"] + delivery_refund
    cash_cum = state["cash_cum"] + cash_refund
    ratio_goods = (goods_cum / gross_goods) if gross_goods > ZERO else ZERO
    ratio_delivery = (delivery_cum / delivery_total) if delivery_total > ZERO else ZERO

    if reason == REASON_GOODWILL:
        # 平台客服关怀：税与商家收入不变，骑手不担责，平台全额承担
        platform_target = state["platform_rev"] + cash_refund
        tax_target = state["tax_rev"]
        agent_target = state["agent_rev"]
        rider_target = state["rider_rev"]
        net_goods_target = state["net_goods_rev"]
    else:
        tax_target = round_money(facts["T"] * ratio_goods, decimals)
        platform_target = round_money(facts["P_goods"] * ratio_goods, decimals)
        agent_target = round_money(facts["A_goods"] * ratio_goods, decimals)
        net_goods_target = round_money(facts["commission_base"] * ratio_goods, decimals)
        if reason == REASON_ORDER_ABORTED:
            # 履约中止：配送费与骑手收入、平台配送差额按退还运费比例同步回冲
            platform_target += round_money(facts["M"] * ratio_delivery, decimals)
            rider_target = round_money(facts["R"] * ratio_delivery, decimals)
        else:
            # 商家餐损/漏发/超时：骑手已完成履约，配送收入一分不扣，窟窿由责任商家承担
            rider_target = state["rider_rev"]

    tax_reversal = tax_target - state["tax_rev"]
    if explicit_tax is not None:
        tax_reversal = explicit_tax
        tax_target = state["tax_rev"] + explicit_tax
    platform_reversal = platform_target - state["platform_rev"]
    agent_reversal = agent_target - state["agent_rev"]
    rider_reversal = rider_target - state["rider_rev"]
    net_goods_reversal = net_goods_target - state["net_goods_rev"]
    merchant_reversal = cash_refund - (tax_reversal + platform_reversal + agent_reversal + rider_reversal)

    new_state = {
        "goods_cum": goods_cum,
        "delivery_cum": delivery_cum,
        "cash_cum": cash_cum,
        "tax_rev": tax_target,
        "platform_rev": platform_target,
        "agent_rev": agent_target,
        "rider_rev": rider_target,
        "net_goods_rev": net_goods_target,
        "line_refunded": {**state["line_refunded"], **line_allocations},
    }

    return RefundOutcome(
        customer_cash=-cash_refund,
        merchant_delta=-merchant_reversal,
        platform_delta=-platform_reversal,
        agent_delta=-agent_reversal,
        rider_delta=-rider_reversal,
        tax_delta=-tax_reversal,
        tax_reversal=tax_reversal,
        platform_reversal=platform_reversal,
        agent_reversal=agent_reversal,
        rider_reversal=rider_reversal,
        net_goods_reversal=net_goods_reversal,
        new_state=new_state,
    )


# ---------------------------------------------------------------- 骑手补贴调整
def split_delivery_adjustment(extra: Decimal, platform_ratio: Decimal, agent_ratio: Decimal, decimals: int):
    """追加骑手补贴：平台与代理按比例共担，五方变动之和严格为 0。"""
    agent_share = round_money(extra * agent_ratio, decimals)
    platform_share = extra - agent_share  # 残差归平台，保证共担总额严格等于追加额
    return platform_share, agent_share
