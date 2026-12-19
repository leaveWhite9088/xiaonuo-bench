# -*- coding: utf-8 -*-
"""定点数金额运算与格式化工具（严禁使用二进制浮点数）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


def to_decimal(val: str | int | float | Decimal | None, default: str = "0") -> Decimal:
    if val is None:
        return Decimal(default)
    if isinstance(val, Decimal):
        return val
    if isinstance(val, bool):
        raise ValueError(f"非法数值: {val}")
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"非法数值: {val}") from exc


def quantize_amount(val: Decimal, decimals: int = 2) -> Decimal:
    if decimals <= 0:
        return val.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    exp = Decimal("10") ** (-decimals)
    return val.quantize(exp, rounding=ROUND_HALF_UP)


def fmt_amount(val: Decimal | str | int, decimals: int = 2) -> str:
    d = quantize_amount(to_decimal(val), decimals)
    if d == Decimal("0"):
        d = quantize_amount(Decimal("0"), decimals)
    return f"{d:.{max(0, decimals)}f}"


def fmt_rate(val: Decimal | str | int, decimals: int = 4) -> str:
    d = quantize_amount(to_decimal(val), decimals)
    return f"{d:.{max(0, decimals)}f}"
