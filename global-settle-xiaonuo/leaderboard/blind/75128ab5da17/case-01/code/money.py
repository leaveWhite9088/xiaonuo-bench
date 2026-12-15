# -*- coding: utf-8 -*-
"""定点数金融运算工具：全程使用 Decimal，严禁 float 算钱。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable

ZERO = Decimal("0")
ONE = Decimal("1")


class ValidationError(ValueError):
    """输入金额或参数非法。"""


def to_decimal(val: object, field_name: str = "amount") -> Decimal:
    """严格解析为有限 Decimal，拒绝 bool/NaN/Infinity。"""
    if isinstance(val, bool) or val is None:
        raise ValidationError(f"字段 {field_name} 不能为空或布尔值")
    if isinstance(val, float):
        # 即使调用方传入 JSON 数字也用 str 转换，避免二进制浮点放大误差
        s = repr(val)
    else:
        s = str(val).strip()
    if not s:
        raise ValidationError(f"字段 {field_name} 不能为空字符串")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValidationError(f"字段 {field_name} 数值非法: {val!r}") from exc
    if not d.is_finite():
        raise ValidationError(f"字段 {field_name} 必须为有限数: {val!r}")
    return d


def to_non_negative_decimal(val: object, field_name: str = "amount") -> Decimal:
    d = to_decimal(val, field_name)
    if d < ZERO:
        raise ValidationError(f"字段 {field_name} 不能为负数: {d}")
    return d


def quantize_amount(d: Decimal, decimals: int) -> Decimal:
    """按币种小数位数四舍五入（ROUND_HALF_UP）并消除 -0。"""
    step = Decimal(10) ** (-int(decimals))
    q = d.quantize(step, rounding=ROUND_HALF_UP)
    if q == ZERO:
        return ZERO.quantize(step)
    return q


def fmt_amount(d: Decimal | str | int, decimals: int) -> str:
    """格式化为固定小数位十进制字符串，绝不输出科学计数法。"""
    dec_val = d if isinstance(d, Decimal) else to_decimal(d)
    q = quantize_amount(dec_val, decimals)
    return f"{q:.{int(decimals)}f}"


def fmt_rate(d: Decimal | str | int, decimals: int = 4) -> str:
    """格式化汇率或比例字段。"""
    dec_val = d if isinstance(d, Decimal) else to_decimal(d)
    q = quantize_amount(dec_val, decimals)
    return f"{q:.{int(decimals)}f}"


def allocate_proportional(total: Decimal, weights: Iterable[Decimal], decimals: int) -> list[Decimal]:
    """按权重比例分配总额并保证分摊之和严格等于 total（零尾差轧差）。"""
    weight_list = list(weights)
    if not weight_list:
        return []
    total_q = quantize_amount(total, decimals)
    total_w = sum(weight_list, ZERO)
    n = len(weight_list)
    if total_q == ZERO:
        return [quantize_amount(ZERO, decimals)] * n

    if total_w <= ZERO:
        # 权重全为 0 时均分
        base = quantize_amount(total_q / Decimal(n), decimals)
        out = [base] * n
        diff = total_q - sum(out, ZERO)
        out[-1] = quantize_amount(out[-1] + diff, decimals)
        return out

    out: list[Decimal] = []
    max_idx = 0
    max_w = weight_list[0]
    for idx, w in enumerate(weight_list):
        if w > max_w:
            max_w = w
            max_idx = idx
        share = quantize_amount(total_q * w / total_w, decimals)
        out.append(share)

    residual = total_q - sum(out, ZERO)
    if residual != ZERO:
        out[max_idx] = quantize_amount(out[max_idx] + residual, decimals)
    return out
