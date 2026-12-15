# -*- coding: utf-8 -*-
"""司库与会计期间工具（纯函数，零 IO）：汇率点差、跨币种打款折算、期间顺延与水单凑单。"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from money import ZERO, round_money

BPS_DIVISOR = Decimal("10000")
MAX_PERIOD_SHIFT = 240  # 顺延搜索上限（20 年），防御性兜底


def effective_rate(rate: Decimal, spread_bps: int) -> Decimal:
    """折后牌价：``rate * (1 - spread_bps / 10000)``。"""
    return Decimal(rate) * (Decimal(1) - Decimal(int(spread_bps)) / BPS_DIVISOR)


def convert_payout(amount: Decimal, rate: Decimal, spread_bps: int, decimals: int) -> Decimal:
    """跨境提现打款金额：扣除点差后按打款币种小数位四舍五入。"""
    if rate is None:
        return round_money(amount, decimals)
    return round_money(amount * effective_rate(rate, spread_bps), decimals)


def next_period(period: str) -> str:
    """``2026-12`` -> ``2027-01``。"""
    year, month = period.split("-")
    year_i = int(year)
    month_i = int(month) + 1
    if month_i > 12:
        month_i = 1
        year_i += 1
    return f"{year_i:04d}-{month_i:02d}"


def resolve_open_period(natural_period: str, sys_period: str, is_closed) -> str:
    """从 ``max(自然归属月, 系统记录月)`` 起找第一个未关账期间。"""
    start = natural_period if natural_period >= sys_period else sys_period
    period = start
    for _ in range(MAX_PERIOD_SHIFT):
        if not is_closed(period):
            return period
        period = next_period(period)
    return period


def find_subset(candidates: list[tuple[str, int]], target: int, max_states: int = 200_000) -> list[str] | None:
    """在候选提现单中按确定性顺序寻找金额之和恰为 ``target`` 的子集（自动凑单核销）。

    ``candidates`` 为 ``(withdrawal_id, payout_micro)``，调用方保证已按申请时间排序。
    采用「可达金额 -> (前驱金额, 候选下标)」的动态规划，状态数超限则放弃（返回 None）。
    """
    if target <= 0:
        return None
    reachable: dict[int, tuple[int, int]] = {0: (-1, -1)}
    for index, (_wid, amount) in enumerate(candidates):
        if amount <= 0:
            continue
        updates: dict[int, tuple[int, int]] = {}
        for current, _prev in reachable.items():
            new_sum = current + amount
            if new_sum > target or new_sum in reachable or new_sum in updates:
                continue
            updates[new_sum] = (current, index)
        if not updates:
            continue
        reachable.update(updates)
        if target in reachable:
            break
        if len(reachable) > max_states:
            return None

    if target not in reachable:
        return None

    picked: list[str] = []
    cursor = target
    while cursor != 0:
        prev_sum, index = reachable[cursor]
        picked.append(candidates[index][0])
        cursor = prev_sum
    picked.reverse()
    return picked


def subset_sum_matches(candidates: list[tuple[str, int]], target: int) -> bool:
    return find_subset(candidates, target) is not None


def five_party_conserved(entry) -> bool:
    """单条总账分录五方守恒校验。"""
    total = (
        int(entry["merchant_delta"]) + int(entry["platform_delta"]) + int(entry["agent_delta"])
        + int(entry["rider_delta"]) + int(entry["tax_delta"])
    )
    return total == int(entry["customer_cash_delta"])


def quantize_rate(value: Decimal, places: int = 4) -> str:
    quant = Decimal(1).scaleb(-places)
    return format(Decimal(value).quantize(quant, rounding=ROUND_HALF_UP), "f")
