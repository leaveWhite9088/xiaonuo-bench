# -*- coding: utf-8 -*-
"""超额累进佣金：像个人所得税一样，成交额落在各阶梯区间内的部分分别按该档费率计费。

例：阶梯 [0, 10000) 收 18%+4%、[10000, ∞) 收 14%+3%；商家当月此前累计 9000、本单 3000，
则 1000 按一档、2000 按二档。实时结算与月度清算（periods/settle-brackets）共用本函数，
保证“无退款 ⇒ 清算差额恒为 0”。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from domain.rules import CommissionTier


@dataclass(frozen=True)
class CommissionCharge:
    """一次计佣的结果与留痕。"""

    platform: Decimal
    agent: Decimal
    start: Decimal                       # 本单之前商家当月累计有效成交额
    end: Decimal                         # 本单之后的累计
    segments: tuple[dict, ...]           # [{"from", "to", "amount", "platform_rate", "agent_rate"}]

    @property
    def base(self) -> Decimal:
        return self.end - self.start


def progressive_commission(
    base: Decimal, start: Decimal, tiers: tuple[CommissionTier, ...], decimals: int,
) -> CommissionCharge:
    """对 [start, start+base) 这段成交额按阶梯分段计费，平台/代理佣金各在最后量化一次。"""
    if base <= 0:
        return CommissionCharge(m.ZERO, m.ZERO, start, start, ())
    end = start + base
    platform = agent = m.ZERO
    cursor = start
    segments: list[dict] = []
    for index, tier in enumerate(tiers):
        # 首档下限以下、末档上限以上的成交额没有独立费率，分别兜底首档 / 末档
        lower = cursor if index == 0 else max(cursor, tier.min_gmv)
        last = index == len(tiers) - 1
        upper = end if (last or tier.max_gmv is None or tier.max_gmv >= end) else tier.max_gmv
        if upper > lower:
            amount = upper - lower
            platform += amount * tier.platform_rate
            agent += amount * tier.agent_rate
            segments.append({
                "from": lower, "to": upper, "amount": amount,
                "platform_rate": tier.platform_rate, "agent_rate": tier.agent_rate,
            })
            cursor = upper
        if cursor >= end:
            break
    return CommissionCharge(
        m.quantize(platform, decimals), m.quantize(agent, decimals), start, end, tuple(segments)
    )
