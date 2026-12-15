# -*- coding: utf-8 -*-
"""定价引擎（纯计算，无 IO）：券分摊后的价税拆分 → 超额累进佣金 → 骑手收入 → 五方分录。

完单与取消共用同一条计算链路，区别只在“哪部分金额参与分账”与“骑手怎么拿钱”，
最终都经 FiveWaySplit.balance() 轧差并强制校验五方守恒（平台为轧差方）。

联合券口径：商家自担折扣冲减商品计税对价；平台 / 代理补贴是“代顾客付钱”，商家照收，
但顾客实付相应减少。每一行的钱分成：net（商家不含税净额）+ tax（税）− 平台补贴 − 代理补贴 = 顾客实付。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from domain.commission import CommissionCharge
from domain.coupons import CouponAllocation
from domain.order import FAULT_CUSTOMER, FAULT_MERCHANT, FAULT_PLATFORM, CreateRequest
from domain.rules import BASE_GROSS_EX_TAX, EXCLUSIVE, INCLUSIVE, Rule
from domain.splits import FiveWaySplit

KIND_COMPLETE = "COMPLETE"
KIND_CANCEL = "CANCEL"

RIDER_TIER_GOLD = "GOLD"
UNSPECIFIED_CATEGORY = "UNSPECIFIED"

# 顾客违约餐损：按取消阶段扣留商品金额的比例（备餐中 30%，骑手已取餐 50%）
MEAL_LOSS_RATIO = {"PREPARING": Decimal("0.30"), "RIDER_PICKED_UP": Decimal("0.50")}


class RiderPay:
    """取消时骑手的拿钱方式。"""
    NONE = "NONE"              # 不拿
    BASE_ONLY = "BASE_ONLY"    # 只拿空跑基础费（由违约商家赔付，不含金牌加成与附加费）
    FULL = "FULL"              # 照拿全额配送收入（含附加费与金牌加成）


@dataclass(frozen=True)
class PricedLine:
    line_id: str
    sku: str
    category: str | None
    qty: Decimal
    unit_price: Decimal    # 结算币种单价（已折算并量化）
    gross: Decimal         # 券前行成交额：含税口径 = 价税合计；价外口径 = 不含税净额


@dataclass(frozen=True)
class OrderMoney:
    """订单全部金额折算到结算币种并量化后的视图。"""

    currency: str
    decimals: int
    lines: tuple[PricedLine, ...]
    customer_delivery_fee: Decimal
    rider_base_fee: Decimal
    distance_surcharge: Decimal
    weather_surcharge: Decimal
    night_surcharge: Decimal
    customer_paid: Decimal
    tax_charged: Decimal | None


@dataclass(frozen=True)
class LineDiscount:
    """某一行分摊到的折扣三方拆分。"""
    line_id: str
    merchant: Decimal
    platform: Decimal
    agent: Decimal


@dataclass(frozen=True)
class GoodsLine:
    """一行商品在券分摊之后的完整金额拆分。"""

    line_id: str
    category: str | None
    rate: Decimal
    net: Decimal                    # 不含税净额（已扣商家自担折扣）
    tax: Decimal
    subsidy_platform: Decimal       # 平台补贴（代顾客付给商家）
    subsidy_agent: Decimal          # 代理补贴（代顾客付给商家）
    base: Decimal                   # 计佣基数

    @property
    def taxable(self) -> Decimal:
        return self.net + self.tax                  # 商家的含税收款 = 顾客实付 + 平台/代理补贴

    @property
    def subsidy(self) -> Decimal:
        return self.subsidy_platform + self.subsidy_agent

    @property
    def paid(self) -> Decimal:
        return self.taxable - self.subsidy          # 顾客为该行实付

    def to_json(self) -> dict:
        return {
            "line_id": self.line_id, "category": self.category, "rate": str(self.rate), "net": str(self.net),
            "tax": str(self.tax), "subsidy_platform": str(self.subsidy_platform),
            "subsidy_agent": str(self.subsidy_agent), "base": str(self.base),
        }


@dataclass(frozen=True)
class GoodsBreakdown:
    """订单全部商品行的价税 / 补贴 / 计佣基数拆分。"""

    mode: str
    lines: tuple[GoodsLine, ...]

    @property
    def net(self) -> Decimal:
        return sum((line.net for line in self.lines), m.ZERO)

    @property
    def tax(self) -> Decimal:
        return sum((line.tax for line in self.lines), m.ZERO)

    @property
    def subsidy_platform(self) -> Decimal:
        return sum((line.subsidy_platform for line in self.lines), m.ZERO)

    @property
    def subsidy_agent(self) -> Decimal:
        return sum((line.subsidy_agent for line in self.lines), m.ZERO)

    @property
    def subsidy(self) -> Decimal:
        return self.subsidy_platform + self.subsidy_agent

    @property
    def charged(self) -> Decimal:
        """商家含税收款（价税合计）。"""
        return self.net + self.tax

    @property
    def paid(self) -> Decimal:
        """顾客为商品实付。"""
        return self.charged - self.subsidy

    @property
    def base(self) -> Decimal:
        return sum((line.base for line in self.lines), m.ZERO)

    def by_category(self) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for line in self.lines:
            key = line.category or UNSPECIFIED_CATEGORY
            out[key] = out.get(key, m.ZERO) + line.tax
        return out

    def retained(self, ratio: Decimal, decimals: int) -> "GoodsBreakdown":
        """按比例留存：含税价从留存含税额里剥离税款；价外税则净额与税款同比例留存；补贴同比例留存。"""
        kept = []
        for line in self.lines:
            if self.mode == INCLUSIVE:
                taxable = m.quantize(line.taxable * ratio, decimals)
                net = m.quantize(taxable / (m.ONE + line.rate), decimals)
                tax = taxable - net
            else:
                net = m.quantize(line.net * ratio, decimals)
                tax = m.quantize(line.tax * ratio, decimals)
            kept.append(GoodsLine(
                line.line_id, line.category, line.rate, net, tax,
                m.quantize(line.subsidy_platform * ratio, decimals),
                m.quantize(line.subsidy_agent * ratio, decimals),
                m.quantize(line.base * ratio, decimals),
            ))
        return GoodsBreakdown(self.mode, tuple(kept))

    def to_json(self) -> dict:
        return {"mode": self.mode, "lines": [line.to_json() for line in self.lines]}

    @classmethod
    def from_json(cls, data: dict) -> "GoodsBreakdown":
        return cls(data["mode"], tuple(
            GoodsLine(
                item["line_id"], item["category"], Decimal(item["rate"]), Decimal(item["net"]), Decimal(item["tax"]),
                Decimal(item["subsidy_platform"]), Decimal(item["subsidy_agent"]), Decimal(item["base"]),
            )
            for item in data["lines"]
        ))


@dataclass(frozen=True)
class RiderIncome:
    tier: str
    pay_mode: str
    base: Decimal
    distance: Decimal
    weather: Decimal
    night: Decimal
    gold_bonus: Decimal

    @property
    def total(self) -> Decimal:
        return self.base + self.distance + self.weather + self.night + self.gold_bonus

    def to_json(self) -> dict:
        return {
            "tier": self.tier, "pay_mode": self.pay_mode, "base": str(self.base), "distance": str(self.distance),
            "weather": str(self.weather), "night": str(self.night), "gold_bonus": str(self.gold_bonus),
            "total": str(self.total),
        }


@dataclass(frozen=True)
class CancelTerms:
    goods_retention_ratio: Decimal   # 扣留的商品金额比例（餐损）
    delivery_retained: bool          # 顾客实付配送费是否不退
    rider_pay: str                   # RiderPay.*
    restores_coupons: bool           # 全额无责退款：退回已核销的券并归还活动预算


@dataclass(frozen=True)
class SettlementPlan:
    """一次结算的完整定价留痕。"""

    kind: str
    stage: str | None
    fault_party: str | None
    retention_ratio: Decimal
    currency: str
    decimals: int
    full: GoodsBreakdown               # 订单全额（券分摊后）
    base: GoodsBreakdown               # 实际参与分账的部分（取消时为留存部分）
    charge: CommissionCharge           # 超额累进计佣结果
    customer_delivery_fee: Decimal
    delivery_retained: Decimal
    rider: RiderIncome
    platform_subsidy: Decimal          # 骑手收入超出顾客实付配送费、由平台吸收的部分（与联合券补贴是两回事）
    splits: FiveWaySplit

    def to_detail(self) -> dict:
        d = self.decimals

        def money(value: Decimal) -> str:
            return m.fmt_money(value, d)

        return {
            "version": 2,
            "kind": self.kind,
            "stage": self.stage,
            "fault_party": self.fault_party,
            "retention_ratio": str(self.retention_ratio),
            "goods": self.base.to_json(),
            "goods_net": money(self.base.net),
            "tax_amount": money(self.base.tax),
            # 按品类拆的是实际参与分账的税额（取消单为留存部分），保证与 tax_amount、splits 对得上
            "tax_breakdown": {category: money(tax) for category, tax in self.base.by_category().items()},
            "subsidy_platform": money(self.base.subsidy_platform),
            "subsidy_agent": money(self.base.subsidy_agent),
            "commission_base": money(self.base.base),
            "gmv_before": money(self.charge.start),
            "segments": [
                {key: str(value) for key, value in segment.items()} for segment in self.charge.segments
            ],
            "platform_commission": money(self.charge.platform),
            "agent_commission": money(self.charge.agent),
            "customer_delivery_fee": money(self.customer_delivery_fee),
            "delivery_retained": money(self.delivery_retained),
            "rider": self.rider.to_json(),
            "platform_subsidy": money(self.platform_subsidy),
            "splits": self.splits.to_json(d),
        }


# ---------------------------------------------------------------- 金额折算
def to_settlement_money(request: CreateRequest, rule: Rule, fx_rate: Decimal) -> OrderMoney:
    """把订单币种金额按 fx_rate 折算并量化到结算币种小数位。"""
    d = rule.currency_decimals

    def convert(amount: Decimal) -> Decimal:
        return m.quantize(amount * fx_rate, d)

    lines = tuple(
        PricedLine(
            line_id=line.line_id, sku=line.sku, category=line.category, qty=line.qty,
            unit_price=convert(line.unit_price), gross=convert(line.unit_price * line.qty),
        )
        for line in request.lines
    )
    return OrderMoney(
        currency=rule.settlement_currency, decimals=d, lines=lines,
        customer_delivery_fee=convert(request.customer_delivery_fee),
        rider_base_fee=convert(request.rider_base_fee),
        distance_surcharge=convert(request.distance_surcharge),
        weather_surcharge=convert(request.weather_surcharge),
        night_surcharge=convert(request.night_surcharge),
        customer_paid=convert(request.customer_paid),
        tax_charged=None if request.tax_charged is None else convert(request.tax_charged),
    )


# ---------------------------------------------------------------- 价税 / 补贴拆分
def line_discounts(allocations: list[CouponAllocation]) -> dict[str, LineDiscount]:
    """把各券的行分摊汇总成每行一份三方折扣。"""
    merged: dict[str, list[Decimal]] = {}
    for allocation in allocations:
        for line_id, parts in allocation.lines.items():
            slots = merged.setdefault(line_id, [m.ZERO, m.ZERO, m.ZERO])
            for index, part in enumerate(parts):
                slots[index] += part
    return {
        line_id: LineDiscount(line_id, parts[0], parts[1], parts[2]) for line_id, parts in merged.items()
    }


def build_goods(money: OrderMoney, rule: Rule, discounts: dict[str, LineDiscount] | None = None) -> GoodsBreakdown:
    """逐行扣除商家自担折扣后拆分价税，并按规则口径给出计佣基数。

    含税价：net = taxable / (1 + rate)，tax = taxable − net（行内严格自洽）；
    价外税：net = taxable，tax = taxable × rate；若订单显式传了 tax_charged，则以实收税额为准，
    按行应计税额等比摊分并把尾差并入成交额最大的行。
    """
    d = money.decimals
    gross_mode = rule.commission_base_mode == BASE_GROSS_EX_TAX
    lines = []
    for line in money.lines:
        discount = (discounts or {}).get(line.line_id)
        taxable = line.gross - (discount.merchant if discount else m.ZERO)
        rate = rule.tax_rate_for(line.category)
        if rule.tax_mode == INCLUSIVE:
            net = m.quantize(taxable / (m.ONE + rate), d)
            tax = taxable - net
            gross_net = m.quantize(line.gross / (m.ONE + rate), d)
        else:
            net = taxable
            tax = m.quantize(taxable * rate, d)
            gross_net = line.gross
        lines.append(GoodsLine(
            line.line_id, line.category, rate, net, tax,
            discount.platform if discount else m.ZERO,
            discount.agent if discount else m.ZERO,
            gross_net if gross_mode else net,
        ))
    if rule.tax_mode == EXCLUSIVE and money.tax_charged is not None:
        lines = _rescale_tax(lines, money.tax_charged, d)
    return GoodsBreakdown(rule.tax_mode, tuple(lines))


def _rescale_tax(lines: list[GoodsLine], target: Decimal, decimals: int) -> list[GoodsLine]:
    computed = sum((line.tax for line in lines), m.ZERO)
    if not lines:
        return lines
    anchor = max(range(len(lines)), key=lambda i: (lines[i].taxable + lines[i].subsidy, -i))
    if computed == m.ZERO:
        scaled = [m.ZERO] * len(lines)
        scaled[anchor] = target
    else:
        factor = target / computed
        scaled = [m.quantize(line.tax * factor, decimals) for line in lines]
        scaled[anchor] += target - sum(scaled, m.ZERO)
    return [
        GoodsLine(line.line_id, line.category, line.rate, line.net, tax,
                  line.subsidy_platform, line.subsidy_agent, line.base)
        for line, tax in zip(lines, scaled)
    ]


def expected_customer_paid(money: OrderMoney, rule: Rule, discounts: dict[str, LineDiscount] | None = None) -> Decimal:
    """顾客应付（结算币种）= 商品价税合计 + 配送费 − 平台/代理联合补贴，取各分项折算取整后的和。"""
    goods = build_goods(money, rule, discounts)
    return goods.charged + money.customer_delivery_fee - goods.subsidy


def expected_paid_in_order_currency(request: CreateRequest, rule: Rule, discounts: dict[str, LineDiscount] | None,
                                    fx_rate: Decimal) -> Decimal:
    """顾客应付（订单币种，精确不取整）：跨境订单用它校验顾客实付。

    各金额分项折算到结算币种时分别取整，其和可能与“总额一次性折算”相差一个最小单位；
    所以跨境订单在订单币种下做精确校验，结算币种金额再取分项折算之和，保证五方分录守恒。
    """
    goods = sum((line.unit_price * line.qty for line in request.lines), m.ZERO)
    if rule.tax_mode == EXCLUSIVE:
        goods += request.tax_charged if request.tax_charged is not None else sum(
            (line.unit_price * line.qty * rule.tax_rate_for(line.category) for line in request.lines), m.ZERO
        )
    subsidy = sum((item.platform + item.agent for item in (discounts or {}).values()), m.ZERO) / fx_rate
    return goods + request.customer_delivery_fee - subsidy


# ---------------------------------------------------------------- 骑手与取消裁定
def rider_income(money: OrderMoney, rule: Rule, tier: str, pay_mode: str) -> RiderIncome:
    """骑手应得：基础费 + 距离 / 天气 / 夜间加价 +（金牌）基础费 × 激励比例。"""
    zeros = (m.ZERO, m.ZERO, m.ZERO, m.ZERO)
    if pay_mode == RiderPay.FULL:
        bonus = (
            m.quantize(money.rider_base_fee * rule.gold_rider_bonus_rate, money.decimals)
            if tier == RIDER_TIER_GOLD else m.ZERO
        )
        return RiderIncome(tier, pay_mode, money.rider_base_fee, money.distance_surcharge,
                           money.weather_surcharge, money.night_surcharge, bonus)
    if pay_mode == RiderPay.BASE_ONLY:
        return RiderIncome(tier, pay_mode, money.rider_base_fee, *zeros)
    return RiderIncome(tier, pay_mode, m.ZERO, *zeros)


def cancellation_policy(stage: str, fault_party: str) -> CancelTerms:
    """分阶段取消责任裁定（TASK.md §一.3）。"""
    if stage == "BEFORE_ACCEPT" or fault_party == FAULT_PLATFORM:
        # 全额无责退还顾客：已核销的券退回可用，活动预算同步归还
        return CancelTerms(m.ZERO, False, RiderPay.NONE, True)
    if fault_party == FAULT_MERCHANT:
        if stage == "RIDER_PICKED_UP":
            return CancelTerms(m.ZERO, False, RiderPay.BASE_ONLY, False)      # 空跑费由商家赔
        return CancelTerms(m.ZERO, False, RiderPay.NONE, False)
    if fault_party == FAULT_CUSTOMER and stage in MEAL_LOSS_RATIO:
        picked_up = stage == "RIDER_PICKED_UP"
        return CancelTerms(MEAL_LOSS_RATIO[stage], picked_up, RiderPay.FULL if picked_up else RiderPay.NONE, False)
    return CancelTerms(m.ZERO, False, RiderPay.NONE, False)


# ---------------------------------------------------------------- 定价
def _split(money: OrderMoney, base: GoodsBreakdown, charge: CommissionCharge, rider: RiderIncome,
           delivery_retained: Decimal) -> FiveWaySplit:
    """五方分录：平台为轧差方，余数必须等于「佣金 + 配送费差 − 平台补贴」。

    现金流：顾客实付 = 价税合计 − 平台/代理补贴；平台与代理各出一笔补贴替顾客把钱付齐，
    所以商家的货款与无券时完全一样（不含税净额 − 佣金），平台 / 代理的净额则要扣掉各自的出资。
    """
    return FiveWaySplit.balance(
        merchant=base.net - charge.platform - charge.agent,
        platform=charge.platform + delivery_retained - rider.total - base.subsidy_platform,
        agent=charge.agent - base.subsidy_agent,
        rider=rider.total,
        tax=base.tax,
        customer_paid=base.charged + delivery_retained - base.subsidy,
    )


def price_completion(money: OrderMoney, rule: Rule, goods: GoodsBreakdown, charge: CommissionCharge,
                     tier: str) -> SettlementPlan:
    """完单结算：全部商品参与分账；佣金按超额累进 charge；骑手拿全额配送收入。"""
    rider = rider_income(money, rule, tier, RiderPay.FULL)
    splits = _split(money, goods, charge, rider, money.customer_delivery_fee)
    return SettlementPlan(
        kind=KIND_COMPLETE, stage=None, fault_party=None, retention_ratio=m.ONE,
        currency=money.currency, decimals=money.decimals, full=goods, base=goods, charge=charge,
        customer_delivery_fee=money.customer_delivery_fee, delivery_retained=money.customer_delivery_fee,
        rider=rider, platform_subsidy=max(m.ZERO, rider.total - money.customer_delivery_fee), splits=splits,
    )


def price_cancellation(money: OrderMoney, rule: Rule, goods: GoodsBreakdown, charge: CommissionCharge,
                       tier: str, stage: str, fault_party: str) -> SettlementPlan:
    """取消结算：按阶段与责任方确定留存商品额、配送费与骑手收入，留存部分照常拆税与抽成。"""
    terms = cancellation_policy(stage, fault_party)
    base = goods.retained(terms.goods_retention_ratio, money.decimals)
    rider = rider_income(money, rule, tier, terms.rider_pay)
    delivery_retained = money.customer_delivery_fee if terms.delivery_retained else m.ZERO
    if terms.rider_pay == RiderPay.BASE_ONLY:
        # 顾客全额退款；空跑费由违约商家直接赔付给骑手（商家记负、骑手记正，五方合计为 0）
        splits = FiveWaySplit.balance(
            merchant=-rider.total, platform=m.ZERO, agent=m.ZERO, rider=rider.total, tax=m.ZERO, customer_paid=m.ZERO,
        )
    else:
        splits = _split(money, base, charge, rider, delivery_retained)
    return SettlementPlan(
        kind=KIND_CANCEL, stage=stage, fault_party=fault_party, retention_ratio=terms.goods_retention_ratio,
        currency=money.currency, decimals=money.decimals, full=goods, base=base, charge=charge,
        customer_delivery_fee=money.customer_delivery_fee, delivery_retained=delivery_retained,
        rider=rider, platform_subsidy=max(m.ZERO, rider.total - delivery_retained), splits=splits,
    )
