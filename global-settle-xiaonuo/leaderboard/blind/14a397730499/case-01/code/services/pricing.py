# -*- coding: utf-8 -*-
"""定价上下文服务：把一行订单还原成“规则 + 专属协议 + 折算金额 + 券分摊后的价税拆分”。

下单、结算、退款、报表都从这里拿同一份 OrderPricing，保证任何时点对同一订单的口径完全一致。
联合券的分摊结果在下单时就锁定在 orders.coupon_plan 里，之后不再随活动配置变化。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal

from domain.contracts import Contract
from domain.coupons import CouponAllocation
from domain.order import parse_create_payload
from domain.pricing import GoodsBreakdown, OrderMoney, build_goods, line_discounts, to_settlement_money
from domain.rules import CommissionTier, Rule
from services.contracts import ContractService
from services.rules import RuleService


@dataclass(frozen=True)
class OrderPricing:
    rule: Rule                       # 下单时命中的国家规则版本
    contract: Contract | None        # 下单时命中的专属协议（门店协议优先于商家协议）
    money: OrderMoney                # 折算到结算币种的订单金额
    goods: GoodsBreakdown            # 全部商品行的价税 / 补贴 / 计佣基数拆分

    @property
    def tiers(self) -> tuple[CommissionTier, ...]:
        return self.contract.commission_tiers if self.contract is not None else self.rule.commission_tiers

    @property
    def delay_days(self) -> int:
        return self.contract.settlement_delay_days if self.contract is not None else self.rule.settlement_delay_days

    @property
    def currency(self) -> str:
        return self.money.currency

    @property
    def decimals(self) -> int:
        return self.money.decimals


class PricingService:
    def __init__(self, rules: RuleService, contracts: ContractService) -> None:
        self.rules = rules
        self.contracts = contracts

    def for_order(self, conn, order) -> OrderPricing:
        rule = self.rules.by_seq(conn, order["rule_seq"])
        contract = self.contracts.by_seq(conn, order["contract_seq"])
        request = parse_create_payload(json.loads(order["payload"]))
        plan = json.loads(order["coupon_plan"]) if order["coupon_plan"] else []
        allocations = [CouponAllocation.from_json(item) for item in plan]
        money = to_settlement_money(request, rule, Decimal(order["fx_rate"]))
        goods = build_goods(money, rule, line_discounts(allocations))
        return OrderPricing(rule=rule, contract=contract, money=money, goods=goods)
