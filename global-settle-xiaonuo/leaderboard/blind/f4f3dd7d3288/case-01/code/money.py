# -*- coding: utf-8 -*-
"""定点货币工具：全系统禁止浮点参与金额计算，统一 Decimal + ROUND_HALF_UP。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


class MoneyError(ValueError):
    """金额/比例字段无法解析为合法十进制数。"""


def parse_decimal(value, field: str = "amount", allow_none: bool = False) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise MoneyError(f"{field} 缺失")
    if isinstance(value, bool):
        raise MoneyError(f"{field} 不允许布尔值: {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        raise MoneyError(f"{field} 不允许浮点数: {value!r}")
    else:
        text = str(value).strip()
        if not text:
            raise MoneyError(f"{field} 为空")
        try:
            d = Decimal(text)
        except InvalidOperation:
            raise MoneyError(f"{field} 不是合法十进制数: {value!r}") from None
    if not d.is_finite():
        raise MoneyError(f"{field} 必须为有限十进制数: {value!r}")
    return d


def quantize(amount: Decimal, decimals: int) -> Decimal:
    return amount.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def fmt_money(amount: Decimal, decimals: int) -> str:
    """按币种小数位输出定点字符串（如 2 位 -> "0.00"，0 位 -> "0"），消除负零。"""
    q = quantize(amount, decimals)
    if q == 0:
        q = q.copy_abs()
    return f"{q:.{decimals}f}"


def fmt_fx(rate: Decimal) -> str:
    """汇率统一保留 4 位小数输出。"""
    q = rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if q == 0:
        q = q.copy_abs()
    return f"{q:.4f}"
