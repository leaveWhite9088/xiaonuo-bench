# -*- coding: utf-8 -*-
"""定点金额工具：所有金额、税率、比例一律以 Decimal 承载。

清结算系统最忌讳二进制浮点误差（0.1 + 0.2 != 0.3），因此本模块禁止
float 直接参与运算：JSON 中以数字形式到达的浮点会先转成最短十进制
字符串再解析，随后所有加减乘除都在 Decimal 精度域内完成，并统一使用
ROUND_HALF_UP 收敛到对应币种的小数位。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext

# 40 位工作精度：足以覆盖"含税价 / (1+税率)"这类除法所需的中间精度
getcontext().prec = 40

ZERO = Decimal("0")
ONE = Decimal("1")
DEFAULT_DECIMALS = 2


class AmountError(ValueError):
    """金额 / 税率 / 数量解析失败（对外统一映射为 HTTP 400）。"""


def to_decimal(value: object, field: str = "value") -> Decimal:
    """把任意来源的标量安全地转成 Decimal。"""
    if value is None:
        raise AmountError(f"{field} 不能为空")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise AmountError(f"{field} 不允许布尔值")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # JSON 数字会以 float 落地；用 repr 取最短十进制表示再解析，
        # 避免 53.50 这类值在 float 域内先被截断成 53.4999999...
        return Decimal(repr(value))
    text = str(value).strip().replace(",", "").replace("_", "")
    if not text:
        raise AmountError(f"{field} 不能为空")
    try:
        return Decimal(text)
    except InvalidOperation as exc:  # pragma: no cover - 防御性
        raise AmountError(f"{field} 不是合法十进制数: {text}") from exc


def optional_decimal(value: object, field: str = "value") -> Decimal | None:
    """空值安全的解析：None / 空串返回 None。"""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return to_decimal(value, field)


def quantize(value: Decimal, decimals: int) -> Decimal:
    """按币种小数位收敛（ROUND_HALF_UP），并消除 -0.00 这类负零。"""
    exp = ONE.scaleb(-int(decimals))
    result = value.quantize(exp, rounding=ROUND_HALF_UP)
    if result == 0:
        result = abs(result)
    return result


def fmt(value: Decimal, decimals: int) -> str:
    """格式化为定点十进制字符串（2 位 -> "0.00"，0 位 -> "0"）。"""
    return format(quantize(value, decimals), "f")


def fmt_scaled(value: Decimal, decimals: int) -> str:
    """同上，但保留符号（用于需要显示负数的字段）。"""
    q = value.quantize(ONE.scaleb(-int(decimals)), rounding=ROUND_HALF_UP)
    if q == 0:
        q = abs(q)
    return format(q, "f")


def to_scaled_int(value: Decimal, decimals: int) -> int:
    """转成"放大 10^decimals 倍"的整数，用于资金池桶的高频整数加减。"""
    return int(quantize(value, decimals).scaleb(int(decimals)).to_integral_value())


def from_scaled_int(scaled: int, decimals: int) -> Decimal:
    """还原缩放整数为 Decimal。"""
    return Decimal(scaled).scaleb(-int(decimals))


def sum_decimals(values, field: str = "amount") -> Decimal:
    total = ZERO
    for item in values:
        total += to_decimal(item, field)
    return total


def is_non_negative(value: Decimal) -> bool:
    return value >= ZERO
