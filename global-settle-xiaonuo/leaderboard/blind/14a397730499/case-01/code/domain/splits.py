# -*- coding: utf-8 -*-
"""五方分录（FiveWaySplit）：单笔分账里 商家 / 平台 / 代理 / 骑手 / 税款 的净额与顾客实付现金变动。

不变量：merchant + platform + agent + rider + tax == customer_paid（差一分都不行）。
构造入口只有 ``balance()``：其余四方按各自规则算出后，平台取“顾客实付 − 其余四方”的轧差余数，
并校验该余数与平台的直接归集额（佣金 + 配送费差）完全一致——不一致说明定价公式有缺陷，
直接抛 ConservationError 让整个事务回滚，绝不把坏账落库。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from domain.parties import PARTIES

# 契约输出键 → 五方字段
OUTPUT_KEYS = (
    ("customer_paid", "customer_paid"),
    ("merchant_net", "merchant"),
    ("platform_net", "platform"),
    ("agent_net", "agent"),
    ("rider_net", "rider"),
    ("tax_amount", "tax"),
)


class ConservationError(RuntimeError):
    """五方分录不守恒：只可能由程序缺陷触发，必须让事务回滚。"""


@dataclass(frozen=True)
class FiveWaySplit:
    merchant: Decimal
    platform: Decimal
    agent: Decimal
    rider: Decimal
    tax: Decimal
    customer_paid: Decimal

    @classmethod
    def balance(
        cls, *, merchant: Decimal, platform: Decimal, agent: Decimal, rider: Decimal,
        tax: Decimal, customer_paid: Decimal,
    ) -> "FiveWaySplit":
        """平台为轧差方：余数必须等于平台的直接归集额，否则判定公式失守。"""
        residual = customer_paid - (merchant + agent + rider + tax)
        if residual != platform:
            raise ConservationError(
                f"五方分录不守恒: 平台轧差余数 {residual} != 平台直接归集额 {platform}（顾客实付 {customer_paid}）"
            )
        return cls(merchant, platform, agent, rider, tax, customer_paid)

    @classmethod
    def zeros(cls) -> "FiveWaySplit":
        return cls(m.ZERO, m.ZERO, m.ZERO, m.ZERO, m.ZERO, m.ZERO)

    @classmethod
    def from_row(cls, row, customer_key: str = "customer_cash_delta") -> "FiveWaySplit":
        """从 ledger_entries 行还原。"""
        return cls(*(Decimal(row[f"{party}_delta"]) for party in PARTIES), Decimal(row[customer_key]))

    @property
    def total(self) -> Decimal:
        return self.merchant + self.platform + self.agent + self.rider + self.tax

    def is_balanced(self) -> bool:
        return self.total == self.customer_paid

    def deltas(self) -> dict[str, Decimal]:
        return {party: getattr(self, party) for party in PARTIES}

    def to_json(self, decimals: int) -> dict[str, str]:
        return {key: m.fmt_money(getattr(self, party), decimals) for key, party in OUTPUT_KEYS}

    @classmethod
    def zero_json(cls, decimals: int) -> dict[str, str]:
        return {key: m.fmt_money(m.ZERO, decimals) for key, _ in OUTPUT_KEYS}
