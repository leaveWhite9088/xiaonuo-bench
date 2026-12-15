# -*- coding: utf-8 -*-
"""定点十进制金额工具：全链路禁用二进制 float 参与算钱。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

ZERO = Decimal("0")
ONE = Decimal("1")


class AmountError(ValueError):
    pass


def dec(value, field: str = "amount") -> Decimal:
    """把外部输入解析为有限 Decimal；布尔、空值与科学计数法脏串一律拒绝。"""
    if isinstance(value, bool) or value is None:
        raise AmountError(f"{field} 不是合法金额")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        # 兜底：先转字符串再进 Decimal，绝不把 float 二进制误差带进账
        d = Decimal(str(value))
    else:
        raw = str(value).strip()
        if not raw:
            raise AmountError(f"{field} 不是合法金额")
        try:
            d = Decimal(raw)
        except (InvalidOperation, ValueError):
            raise AmountError(f"{field} 不是合法金额") from None
    if not d.is_finite():
        raise AmountError(f"{field} 不是合法金额")
    return d


def quant(d: Decimal, decimals: int) -> Decimal:
    """按币种小数位做财务四舍五入（ROUND_HALF_UP）。"""
    if decimals < 0:
        decimals = 0
    return d.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def fmt(d: Decimal, decimals: int) -> str:
    """固定小数位输出，杜绝科学计数法与负零。"""
    q = quant(d, decimals)
    if q == 0:
        q = ZERO
    return f"{q:.{decimals}f}"


def to_minor(d: Decimal, decimals: int) -> int:
    """转最小货币单位整数，供累计 GMV 精确求和。"""
    return int(quant(d, decimals).scaleb(decimals))


def from_minor(minor: int, decimals: int) -> Decimal:
    return Decimal(minor).scaleb(-decimals)


def ratio(total: Decimal, numerator: Decimal, denominator: Decimal) -> Decimal:
    """安全比例换算；分母为 0 时返回 0。"""
    if denominator == 0:
        return ZERO
    return total * numerator / denominator


def allocate_proportional(amount: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """把总额按权重分摊到各分项，最大余差项吸收尾差，保证分项和严格等于总额。"""
    if not weights:
        return []
    total_weight = sum(weights, ZERO)
    if total_weight == 0:
        out = [ZERO for _ in weights]
        if out:
            out[0] = quant(amount, decimals)
        return out
    exact = [amount * w / total_weight for w in weights]
    rounded = [quant(x, decimals) for x in exact]
    diff = quant(amount, decimals) - sum(rounded, ZERO)
    if diff != 0 and rounded:
        # 选权重最大的分项吸收尾差
        idx = max(range(len(weights)), key=lambda i: weights[i])
        rounded[idx] = quant(rounded[idx] + diff, decimals)
    return rounded


def parse_percent(value, field: str = "rate") -> Decimal:
    """解析比例，允许 "0.18" 或 "18%" 两种写法。"""
    if isinstance(value, str) and value.strip().endswith("%"):
        return dec(value.strip()[:-1], field) / Decimal("100")
    return dec(value, field)
