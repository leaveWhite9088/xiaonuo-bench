# -*- coding: utf-8 -*-
"""定点金额工具：全程 Decimal，统一四舍五入（ROUND_HALF_UP），按币种小数位量化与输出。

契约约定所有金额/税率/比例都是十进制字符串；本模块是唯一允许把外部输入转成 Decimal 的入口，
任何科学计数法、NaN、负金额（未显式允许时）都在这里被拒绝并转成 400。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from core.errors import bad_request

ZERO = Decimal("0")
ONE = Decimal("1")
_PATTERN = re.compile(r"^-?\d+(?:\.\d+)?$")


def _to_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        raise ValueError(value)
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        text = repr(value)  # JSON number：取最短往返表示，避免二进制尾数
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError(value)
    if not _PATTERN.match(text):
        raise ValueError(value)
    return Decimal(text)


def parse_amount(value: object, field: str, *, allow_negative: bool = False) -> Decimal:
    """解析金额；非法输入统一抛 400 INVALID_AMOUNT。"""
    try:
        dec = _to_decimal(value)
    except (ValueError, InvalidOperation):
        raise bad_request("INVALID_AMOUNT", f"{field} 必须是十进制数字符串") from None
    if not allow_negative and dec < 0:
        raise bad_request("INVALID_AMOUNT", f"{field} 不能为负数")
    return dec


def parse_positive(value: object, field: str) -> Decimal:
    dec = parse_amount(value, field)
    if dec <= 0:
        raise bad_request("INVALID_AMOUNT", f"{field} 必须大于 0")
    return dec


def parse_rate(value: object, field: str) -> Decimal:
    """解析比例（税率/费率/汇率以外的比率）：必须落在 [0, 1]。"""
    dec = parse_amount(value, field)
    if dec > 1:
        raise bad_request("INVALID_AMOUNT", f"{field} 不能大于 1")
    return dec


def parse_ratio(value: object, field: str) -> Decimal:
    """解析无上限比例（如 ext_config 里的覆盖率）。"""
    return parse_amount(value, field)


def unit(decimals: int) -> Decimal:
    """币种最小单位，如 2 位小数 → 0.01。"""
    return ONE.scaleb(-decimals)


def quantize(amount: Decimal, decimals: int) -> Decimal:
    """按币种小数位四舍五入；负零归一为正零，避免输出 "-0.00"。"""
    result = amount.quantize(unit(decimals), rounding=ROUND_HALF_UP)
    return abs(result) if result.is_zero() else result


def fmt_money(amount: Decimal, decimals: int) -> str:
    return str(quantize(amount, decimals))


def fmt_rate(rate: Decimal) -> str:
    """比率输出：至少 4 位小数，更高精度原样保留，绝不出现科学计数法。"""
    scaled = rate.quantize(unit(4))
    return str(scaled) if scaled == rate else format(rate.normalize(), "f")
