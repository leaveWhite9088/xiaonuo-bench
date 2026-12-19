# -*- coding: utf-8 -*-
"""定点金额工具。

设计原则：**绝不使用二进制浮点参与记账**。
- 外部一律以十进制字符串（或 int / Decimal）输入输出；
- 内部一律换算为**整数最小货币单位**（如 EUR 的分）落库与运算；
- 只有在生成对外 JSON 时才由 `fmt_minor` 渲染成对齐 `currency_decimals` 的字符串。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

ONE = Decimal(1)
ZERO = Decimal(0)


class AmountError(ValueError):
    """金额/数值字段非法（对应 HTTP 400）。"""


def parse_decimal(value, field: str = "amount", *, allow_none: bool = False) -> Decimal | None:
    """把 JSON 里的十进制字面量安全解析为 Decimal（拒绝浮点与 NaN/Inf）。"""
    if value is None:
        if allow_none:
            return None
        raise AmountError(f"{field} 不能为空")
    if isinstance(value, bool):
        raise AmountError(f"{field} 不能是布尔值")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise AmountError(f"{field} 不能为空字符串")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:  # pragma: no cover - 防御性
            raise AmountError(f"{field} 不是合法十进制数: {value!r}") from exc
    elif isinstance(value, float):
        # 契约要求十进制字符串；浮点一律拒绝，避免二进制误差渗入账本。
        raise AmountError(f"{field} 禁止使用浮点数，请传十进制字符串")
    else:
        raise AmountError(f"{field} 类型不支持: {type(value).__name__}")
    if not dec.is_finite():
        raise AmountError(f"{field} 必须是有限数")
    return dec


def parse_non_negative(value, field: str) -> Decimal:
    dec = parse_decimal(value, field)
    if dec < ZERO:
        raise AmountError(f"{field} 不能为负数")
    return dec


def to_minor(amount: Decimal, decimals: int) -> int:
    """十进制金额 → 整数最小货币单位（银行家之外统一四舍五入 HALF_UP）。"""
    scaled = amount * (Decimal(10) ** int(decimals))
    return int(scaled.quantize(ONE, rounding=ROUND_HALF_UP))


def from_minor(minor: int, decimals: int) -> Decimal:
    return Decimal(int(minor)).scaleb(-int(decimals))


def fmt_minor(minor: int, decimals: int) -> str:
    """整数最小单位 → 对齐币种小数位的十进制字符串（如 "0.00" / "3750"）。"""
    dec = int(decimals)
    value = from_minor(minor, dec)
    return format(value, f".{dec}f")


def round_minor(amount: Decimal) -> int:
    """对已处于“最小单位”标度的 Decimal 做一次 HALF_UP 取整。"""
    return int(amount.quantize(ONE, rounding=ROUND_HALF_UP))


def scale_minor(amount: Decimal, rate: Decimal) -> int:
    """amount * rate 四舍五入到整数最小单位。"""
    return round_minor(amount * rate)


def allocate_proportional(total: int, weights: list[int]) -> list[int]:
    """按权重把整数总额拆成整数份，保证各项之和精确等于 total（最大余额法）。"""
    n = len(weights)
    if n == 0:
        return []
    positive = [w if w > 0 else 0 for w in weights]
    base = sum(positive)
    if base == 0:
        out = [0] * n
        out[0] = total
        return out
    raw = [Decimal(total) * Decimal(w) / Decimal(base) for w in positive]
    floors = [int(x.to_integral_value(rounding="ROUND_FLOOR")) for x in raw]
    remainder = total - sum(floors)
    order = sorted(
        range(n),
        key=lambda i: (raw[i] - floors[i], -i),
        reverse=True,
    )
    for i in order[: max(0, remainder)]:
        floors[i] += 1
    # 负数总额场景下 remainder 可能为负，逐一回吐
    idx = 0
    while remainder < 0 and idx < len(order):
        i = order[idx]
        if floors[i] > 0:
            floors[i] -= 1
            remainder += 1
        idx += 1
    return floors
