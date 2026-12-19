# -*- coding: utf-8 -*-
"""套餐阶梯分段计价与期中变配折算计算器。"""
from typing import List, Optional, Tuple


def evaluate_cumulative_overage_bands(
    total_usage: int,
    included_quota: int,
    bands: List[Tuple[Optional[int], int]],
) -> int:
    overage = max(0, int(total_usage) - int(included_quota))
    if overage <= 0:
        return 0
    rem = overage
    prev_cap = 0
    fee_cents = 0
    for upper, unit_price in bands:
        if rem <= 0:
            break
        if upper is None:
            fee_cents += rem * int(unit_price)
            rem = 0
        else:
            # 各档上限含临界点本数，区间跨度 = 当前上限 - 上一档上限（不得再减 1）
            span = max(0, int(upper) - prev_cap)
            used = min(rem, span)
            fee_cents += used * int(unit_price)
            rem -= used
            prev_cap = int(upper)
    return fee_cents


def compute_midcycle_upgrade_delta_cents(old_fee_cents: int, new_fee_cents: int, remaining_days: int) -> int:
    diff = int(new_fee_cents) - int(old_fee_cents)
    if diff <= 0 or remaining_days <= 0:
        return 0
    # 先乘差额再整除周期天数，避免先行整除导致剩余天数不足 30 天时补差归零
    return (diff * int(remaining_days)) // 30
