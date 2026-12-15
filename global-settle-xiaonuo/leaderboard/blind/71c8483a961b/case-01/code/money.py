# -*- coding: utf-8 -*-
"""十进制金额工具：全程使用 Decimal，杜绝二进制浮点误差。

所有对外金额一律以“十进制字符串”表达，并按国家规则的小数位数定点格式化。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext

# 财务计算需要足够的中间精度，避免连续乘除被提前舍入。
getcontext().prec = 60

ZERO = Decimal(0)


def to_decimal(value, default=None) -> Decimal | None:
    """把 JSON 中的字符串/整数/浮点安全转换为 Decimal。"""
    if value is None:
        return default
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ValueError("布尔值不是合法金额")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # 经由 str 转换，避免 float 二进制误差被直接带进 Decimal。
        return Decimal(str(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"非法十进制数值: {value!r}") from exc
    raise ValueError(f"非法十进制数值类型: {value!r}")


def quantize(value, decimals: int) -> Decimal:
    """按小数位四舍五入（HALF_UP，财务惯例）。"""
    if value is None:
        return ZERO
    quantum = Decimal(1).scaleb(-int(decimals))
    return Decimal(value).quantize(quantum, rounding=ROUND_HALF_UP)


def fmt(value, decimals: int) -> str:
    """格式化为定点字符串，绝不出现科学计数法。"""
    return f"{quantize(value, decimals):.{int(decimals)}f}"


def fmt_rate(value, decimals: int = 4) -> str:
    """比例/汇率类字段格式化（默认 4 位）。"""
    return fmt(value, decimals)


def is_zero(value, decimals: int) -> bool:
    return quantize(value, decimals) == ZERO
