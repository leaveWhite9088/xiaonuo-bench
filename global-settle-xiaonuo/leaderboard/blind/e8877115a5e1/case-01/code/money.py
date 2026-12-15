# -*- coding: utf-8 -*-
"""定点金额工具。

全系统金额一律使用 Decimal 运算，按币种小数位（currency_decimals）量化与格式化；
严禁 float 参与任何金额计算，避免二进制浮点误差。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")
_CALC_PRECISION = 40


class AmountError(ValueError):
    """金额/比例字段非法（由服务层映射为 400 INVALID_AMOUNT）。"""


def parse_amount(value: Any, field: str = "amount", *, allow_negative: bool = False) -> Decimal:
    """把请求里的十进制字符串/数字解析为 Decimal；非法值抛 AmountError。"""
    if value is None:
        raise AmountError(f"{field} 缺失")
    if isinstance(value, bool):
        raise AmountError(f"{field} 类型非法")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        d = Decimal(repr(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise AmountError(f"{field} 为空")
        try:
            d = Decimal(text)
        except InvalidOperation as exc:
            raise AmountError(f"{field} 不是合法十进制数: {value!r}") from exc
    else:
        raise AmountError(f"{field} 类型非法: {type(value).__name__}")
    if not d.is_finite():
        raise AmountError(f"{field} 不是有限数值")
    if not allow_negative and d < ZERO:
        raise AmountError(f"{field} 不能为负: {value!r}")
    return d


def parse_optional(value: Any, field: str, default: Decimal | None = None, *, allow_negative: bool = False):
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    return parse_amount(value, field, allow_negative=allow_negative)


def quantize(amount: Decimal, decimals: int) -> Decimal:
    """按币种小数位四舍五入（ROUND_HALF_UP），0 位小数即取整。"""
    if decimals < 0:
        decimals = 0
    step = Decimal(1).scaleb(-decimals)
    with localcontext() as ctx:
        ctx.prec = _CALC_PRECISION
        return amount.quantize(step, rounding=ROUND_HALF_UP)


def fmt(amount: Decimal, decimals: int) -> str:
    """输出契约要求的定点十进制字符串，绝不出现科学计数法或 -0.00。"""
    value = quantize(amount, decimals)
    if value == ZERO:
        value = value.copy_abs()
    return f"{value:.{decimals}f}"


def multiply(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _CALC_PRECISION
        return a * b


def divide(numerator: Decimal, denominator: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _CALC_PRECISION
        return numerator / denominator
