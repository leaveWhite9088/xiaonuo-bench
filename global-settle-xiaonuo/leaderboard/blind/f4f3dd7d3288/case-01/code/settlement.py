# -*- coding: utf-8 -*-
"""五方分账计算引擎（纯函数，不触碰数据库）。

守恒铁律：merchant + platform + agent + rider + tax == customer_paid（顾客实付现金变动）。
平台方差额（配送费盈亏、优惠尾差、外部实收税差）一律通过 platform_net 残差兜底，保证分毫不差。

Round 2 起阶梯佣金全面采用超额累进分段计费（类似个税边际税率）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from money import parse_decimal, quantize
from rules import RuleView

ZERO = Decimal("0")


@dataclass
class OrderLine:
    line_id: str
    sku: str | None
    category: str | None
    unit_price: Decimal
    qty: int

    @property
    def gross(self) -> Decimal:
        return self.unit_price * self.qty


@dataclass
class DeliveryPricing:
    customer_delivery_fee: Decimal
    rider_base_fee: Decimal
    distance_surcharge: Decimal
    weather_surcharge: Decimal
    night_surcharge: Decimal


@dataclass
class DiscountAllocation:
    """优惠在商品行间的分摊结果（各行之和严格等于券面总额，尾差落在最大行）。"""
    total: Decimal
    merchant_share: Decimal
    platform_share: Decimal
    agent_share: Decimal
    per_line: dict[str, Decimal] = field(default_factory=dict)            # 每行总折扣
    per_line_merchant: dict[str, Decimal] = field(default_factory=dict)   # 每行商家自担部分

    def line_total(self, line_id: str) -> Decimal:
        return self.per_line.get(line_id, ZERO)

    def line_merchant(self, line_id: str) -> Decimal:
        return self.per_line_merchant.get(line_id, ZERO)


@dataclass
class SplitResult:
    customer_paid: Decimal
    merchant_net: Decimal
    platform_net: Decimal
    agent_net: Decimal
    rider_net: Decimal
    tax_amount: Decimal
    tax_breakdown: dict[str, Decimal]
    goods_gross: Decimal
    goods_net: Decimal
    commission_base: Decimal = ZERO
    platform_comm: Decimal = ZERO
    agent_comm: Decimal = ZERO

    def check_conservation(self) -> None:
        total = self.merchant_net + self.platform_net + self.agent_net + self.rider_net + self.tax_amount
        if total != self.customer_paid:
            raise ArithmeticError(f"五方分账不守恒: {total} != {self.customer_paid}")


def parse_lines(raw_lines: list[dict]) -> list[OrderLine]:
    lines: list[OrderLine] = []
    for i, raw in enumerate(raw_lines or []):
        qty = raw.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ValueError(f"lines[{i}].qty 必须为正整数")
        lines.append(OrderLine(
            line_id=str(raw.get("line_id") or f"L{i + 1}"),
            sku=raw.get("sku"),
            category=raw.get("category"),
            unit_price=parse_decimal(raw.get("unit_price"), f"lines[{i}].unit_price"),
            qty=qty,
        ))
    return lines


def parse_delivery(raw: dict | None) -> DeliveryPricing:
    raw = raw or {}
    return DeliveryPricing(
        customer_delivery_fee=parse_decimal(raw.get("customer_delivery_fee") or "0", "customer_delivery_fee"),
        rider_base_fee=parse_decimal(raw.get("rider_base_fee") or "0", "rider_base_fee"),
        distance_surcharge=parse_decimal(raw.get("distance_surcharge") or "0", "distance_surcharge"),
        weather_surcharge=parse_decimal(raw.get("weather_surcharge") or "0", "weather_surcharge"),
        night_surcharge=parse_decimal(raw.get("night_surcharge") or "0", "night_surcharge"),
    )


# ---------------------------------------------------------------- 优惠分摊

def allocate_discount(lines: list[OrderLine], eligible_ids: set[str], total_discount: Decimal,
                      merchant_ratio: Decimal, decimals: int) -> DiscountAllocation:
    """按命中行原价占比分摊折扣；最大余数法闭合尾差，保证行分摊之和 == 券面总额。"""
    eligible = [l for l in lines if l.line_id in eligible_ids and l.gross > 0]
    total_discount = quantize(total_discount, decimals)
    if total_discount <= 0 or not eligible:
        return DiscountAllocation(total=ZERO, merchant_share=ZERO, platform_share=ZERO,
                                  agent_share=ZERO)
    base = sum(l.gross for l in eligible)
    raw_parts = [(l, total_discount * l.gross / base) for l in eligible]
    per_line = _largest_remainder([(l.line_id, part) for l, part in raw_parts],
                                  total_discount, decimals)
    merchant_total = quantize(total_discount * merchant_ratio, decimals)
    raw_md = [(l.line_id, per_line[l.line_id] * merchant_ratio) for l, _ in raw_parts]
    per_line_merchant = _largest_remainder(raw_md, merchant_total, decimals)
    return DiscountAllocation(
        total=total_discount,
        merchant_share=merchant_total,
        platform_share=ZERO,
        agent_share=ZERO,
        per_line=per_line,
        per_line_merchant=per_line_merchant,
    )


def combine_allocations(allocs: list[DiscountAllocation], decimals: int) -> DiscountAllocation:
    """多券叠加：逐券已各自闭合，合并时简单相加（行级求和）。"""
    out = DiscountAllocation(total=ZERO, merchant_share=ZERO, platform_share=ZERO, agent_share=ZERO)
    for a in allocs:
        out.total += a.total
        out.merchant_share += a.merchant_share
        out.platform_share += a.platform_share
        out.agent_share += a.agent_share
        for lid, v in a.per_line.items():
            out.per_line[lid] = out.per_line.get(lid, ZERO) + v
        for lid, v in a.per_line_merchant.items():
            out.per_line_merchant[lid] = out.per_line_merchant.get(lid, ZERO) + v
    return out


def _largest_remainder(parts: list[tuple[str, Decimal]], total: Decimal, decimals: int) -> dict[str, Decimal]:
    """最大余数法：先向下取整，再把剩余尾差按小数部分从大到小补齐到最大行。"""
    if not parts or total == 0:
        return {}
    unit = Decimal(1).scaleb(-decimals)
    floors: dict[str, Decimal] = {}
    remainders: list[tuple[Decimal, str]] = []
    acc = ZERO
    for key, raw in parts:
        floored = (raw / unit).to_integral_value(rounding="ROUND_FLOOR") * unit
        floors[key] = floored
        acc += floored
        remainders.append((raw - floored, key))
    gap = total - acc
    steps = int(gap / unit)
    for _, key in sorted(remainders, key=lambda t: (-t[0], t[1]))[:max(steps, 0)]:
        floors[key] += unit
    return {k: v for k, v in floors.items() if v != 0}


# ---------------------------------------------------------------- 税与净额

def line_tax(gross: Decimal, rate: Decimal, tax_mode: str, decimals: int) -> Decimal:
    """单行税额：含税价按 rate/(1+rate) 剥离，价外税按 rate 加征。"""
    if rate <= 0 or gross == 0:
        return ZERO
    if tax_mode == "INCLUSIVE":
        return quantize(gross * rate / (Decimal(1) + rate), decimals)
    return quantize(gross * rate, decimals)


def _line_base(line: OrderLine, decimals: int, ratio: Decimal | None,
               merchant_disc: dict[str, Decimal] | None,
               line_disc: dict[str, Decimal] | None) -> Decimal:
    base = line.gross
    if line_disc:
        base -= line_disc.get(line.line_id, ZERO)
    if merchant_disc:
        base -= merchant_disc.get(line.line_id, ZERO)
    if ratio is not None:
        base = quantize(base * ratio, decimals)
    return base


def compute_line_taxes(lines: list[OrderLine], rule: RuleView, decimals: int,
                       ratio: Decimal | None = None,
                       merchant_disc: dict[str, Decimal] | None = None,
                       line_disc: dict[str, Decimal] | None = None) -> tuple[Decimal, dict[str, Decimal]]:
    """逐行计税并按品类汇总。商家自担折扣冲减税基；ratio 用于取消留存按行缩放。"""
    total = ZERO
    breakdown: dict[str, Decimal] = {}
    for line in lines:
        base = _line_base(line, decimals, ratio, merchant_disc, line_disc)
        tax = line_tax(base, rule.tax_rate_for(line.category), rule.tax_mode, decimals)
        total += tax
        key = line.category or "DEFAULT"
        breakdown[key] = breakdown.get(key, ZERO) + tax
    return total, breakdown


def goods_net_of(lines: list[OrderLine], rule: RuleView, tax_total: Decimal,
                 decimals: int, ratio: Decimal | None = None,
                 merchant_disc: dict[str, Decimal] | None = None,
                 line_disc: dict[str, Decimal] | None = None) -> Decimal:
    gross = sum(_line_base(l, decimals, ratio, merchant_disc, line_disc) for l in lines)
    if rule.tax_mode == "INCLUSIVE":
        return gross - tax_total
    return gross


# ---------------------------------------------------------------- 阶梯佣金

def pick_commission_tier(rule_tiers: list[dict], month_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """（旧口径，供历史单重估）按累计 GMV 命中单一档位 [min_gmv, max_gmv)。"""
    tiers = sorted(rule_tiers or [], key=lambda t: parse_decimal(t.get("min_gmv") or "0"))
    chosen: dict | None = None
    for tier in tiers:
        lo = parse_decimal(tier.get("min_gmv") or "0")
        hi = parse_decimal(tier.get("max_gmv"), allow_none=True)
        if month_gmv >= lo and (hi is None or month_gmv < hi):
            chosen = tier
            break
        if month_gmv >= lo:
            chosen = tier
    if chosen is None and tiers:
        chosen = tiers[0]
    if chosen is None:
        return ZERO, ZERO
    return (parse_decimal(chosen.get("platform_rate") or "0"),
            parse_decimal(chosen.get("agent_rate") or "0"))


def progressive_commission(tiers: list[dict], gmv_before: Decimal, amount: Decimal,
                           decimals: int) -> tuple[Decimal, Decimal]:
    """超额累进分段计费：本单 amount 跨档时每段按各自费率边际计佣。"""
    def cumulative(gmv: Decimal) -> tuple[Decimal, Decimal]:
        tp = ta = ZERO
        for tier in sorted(tiers or [], key=lambda t: parse_decimal(t.get("min_gmv") or "0")):
            lo = parse_decimal(tier.get("min_gmv") or "0")
            hi = parse_decimal(tier.get("max_gmv"), allow_none=True)
            if gmv <= lo:
                continue
            seg = gmv - lo if hi is None else min(gmv, hi) - lo
            if seg <= 0:
                continue
            tp += seg * parse_decimal(tier.get("platform_rate") or "0")
            ta += seg * parse_decimal(tier.get("agent_rate") or "0")
        return tp, ta

    if amount <= 0:
        return ZERO, ZERO
    p0, a0 = cumulative(gmv_before)
    p1, a1 = cumulative(gmv_before + amount)
    return quantize(p1 - p0, decimals), quantize(a1 - a0, decimals)


def rider_total_fee(delivery: DeliveryPricing, tier: str, rule: RuleView, decimals: int,
                    base_only: bool = False) -> Decimal:
    """骑手应得：基础费 + 距离/天气/夜间加价；金牌加 10%（可由 ext_config 覆盖）。

    base_only=True 时仅算基础费（商家违约空跑赔付场景，不含金牌与附加费）。
    """
    base = quantize(delivery.rider_base_fee, decimals)
    if base_only:
        return base
    total = base
    total += quantize(delivery.distance_surcharge, decimals)
    total += quantize(delivery.weather_surcharge, decimals)
    total += quantize(delivery.night_surcharge, decimals)
    if tier == "GOLD":
        total += quantize(base * rule.gold_bonus_rate(), decimals)
    return total


def zero_split(decimals: int) -> SplitResult:
    return SplitResult(
        customer_paid=ZERO, merchant_net=ZERO, platform_net=ZERO,
        agent_net=ZERO, rider_net=ZERO, tax_amount=ZERO,
        tax_breakdown={}, goods_gross=ZERO, goods_net=ZERO,
    )


# ---------------------------------------------------------------- 完单结算

def settle_completion(lines: list[OrderLine], delivery: DeliveryPricing, rule: RuleView,
                      rider_tier: str, customer_paid: Decimal, gmv_before: Decimal,
                      decimals: int, tiers: list[dict], explicit_tax: Decimal | None = None,
                      allocation: DiscountAllocation | None = None,
                      subsidy_platform: Decimal = ZERO,
                      subsidy_agent: Decimal = ZERO) -> SplitResult:
    """完单结算：超额累进抽佣；商家自担券冲减税基与成交对价，平台/代理补贴代付不减税基。

    抽成基数默认取扣除商家自担券后的不含税商品净额；
    规则 ext_config.commission_base_mode = "GROSS_EX_TAX" 时按券前不含税净额。
    """
    md = allocation.per_line_merchant if allocation else None
    line_disc = allocation.per_line if allocation else None
    tax_total, breakdown = compute_line_taxes(lines, rule, decimals, merchant_disc=md)
    if explicit_tax is not None:
        tax_total = quantize(explicit_tax, decimals)

    goods_net = goods_net_of(lines, rule, tax_total, decimals, merchant_disc=md)
    goods_gross = goods_net_of(lines, rule, ZERO, decimals, line_disc=line_disc)  # 顾客应付商品额（不含价外税）
    if rule.tax_mode == "EXCLUSIVE":
        goods_gross += tax_total

    base_mode = str((rule.ext_config or {}).get("commission_base_mode") or "").upper()
    if base_mode == "GROSS_EX_TAX":
        tax_orig, _ = compute_line_taxes(lines, rule, decimals)
        commission_base = goods_net_of(lines, rule, tax_orig, decimals)
    else:
        commission_base = goods_net

    platform_comm, agent_comm = progressive_commission(tiers, gmv_before, commission_base, decimals)
    rider_fee = rider_total_fee(delivery, rider_tier, rule, decimals)

    merchant_net = goods_net - platform_comm - agent_comm
    agent_net = agent_comm - subsidy_agent
    platform_net = customer_paid - merchant_net - agent_net - rider_fee - tax_total

    result = SplitResult(
        customer_paid=customer_paid, merchant_net=merchant_net, platform_net=platform_net,
        agent_net=agent_net, rider_net=rider_fee, tax_amount=tax_total,
        tax_breakdown=breakdown, goods_gross=goods_gross, goods_net=goods_net,
        commission_base=commission_base, platform_comm=platform_comm, agent_comm=agent_comm,
    )
    result.check_conservation()
    return result


# ---------------------------------------------------------------- 取消结清

def settle_cancellation(lines: list[OrderLine], delivery: DeliveryPricing, rule: RuleView,
                        rider_tier: str, stage: str, fault_party: str, gmv_before: Decimal,
                        decimals: int, tiers: list[dict],
                        allocation: DiscountAllocation | None = None,
                        subsidy_platform: Decimal = ZERO,
                        subsidy_agent: Decimal = ZERO) -> SplitResult:
    """取消结清：按取消阶段与违约方裁定餐损留存、空跑赔付与配送费处置。

    有券订单：留存基数为券后行金额按阶段比例缩放，平台/代理补贴同比例留存。
    """
    stage = (stage or "").upper()
    fault = (fault_party or "").upper()

    if stage == "BEFORE_ACCEPT" or fault == "PLATFORM":
        return zero_split(decimals)

    if fault == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            rider_fee = rider_total_fee(delivery, rider_tier, rule, decimals, base_only=True)
            result = SplitResult(
                customer_paid=ZERO, merchant_net=-rider_fee, platform_net=ZERO,
                agent_net=ZERO, rider_net=rider_fee, tax_amount=ZERO,
                tax_breakdown={}, goods_gross=ZERO, goods_net=ZERO,
            )
            result.check_conservation()
            return result
        return zero_split(decimals)

    ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
    keep_delivery = stage == "RIDER_PICKED_UP"

    md = allocation.per_line_merchant if allocation else None
    line_disc = allocation.per_line if allocation else None
    # 税基只被商家自担券冲减；留存按商家成交对价（gross - 商家券）等比缩放
    tax_total, breakdown = compute_line_taxes(lines, rule, decimals, ratio=ratio,
                                              merchant_disc=md)
    consideration_net = goods_net_of(lines, rule, tax_total, decimals, ratio=ratio,
                                     merchant_disc=md)
    # 顾客实付留存 = 券后（含全部三方折扣）行金额等比缩放 + 留存配送费
    customer_goods = goods_net_of(lines, rule, ZERO, decimals, ratio=ratio,
                                  line_disc=line_disc)
    if rule.tax_mode == "EXCLUSIVE":
        customer_goods += tax_total

    platform_comm, agent_comm = progressive_commission(tiers, gmv_before, consideration_net, decimals)
    merchant_net = consideration_net - platform_comm - agent_comm

    rider_fee = rider_total_fee(delivery, rider_tier, rule, decimals) if keep_delivery else ZERO
    delivery_kept = quantize(delivery.customer_delivery_fee, decimals) if keep_delivery else ZERO
    sub_p = quantize(subsidy_platform * ratio, decimals)
    sub_a = quantize(subsidy_agent * ratio, decimals)
    customer_paid = customer_goods + delivery_kept

    agent_net = agent_comm - sub_a
    platform_net = customer_paid - merchant_net - agent_net - rider_fee - tax_total

    result = SplitResult(
        customer_paid=customer_paid, merchant_net=merchant_net, platform_net=platform_net,
        agent_net=agent_net, rider_net=rider_fee, tax_amount=tax_total,
        tax_breakdown=breakdown, goods_gross=customer_goods, goods_net=consideration_net,
        commission_base=consideration_net, platform_comm=platform_comm, agent_comm=agent_comm,
    )
    result.check_conservation()
    return result
