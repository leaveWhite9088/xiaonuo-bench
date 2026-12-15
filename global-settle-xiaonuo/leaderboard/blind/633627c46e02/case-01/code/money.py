# -*- coding: utf-8 -*-
"""定点十进制货币工具：全链路严禁浮点参与金额运算。

所有金额/税率/汇率在业务层一律以 decimal.Decimal 承载；
入库为规范字符串，出库按币种小数位（currency_decimals）四舍五入（ROUND_HALF_UP）格式化。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

ZERO = Decimal("0")


def parse_dec(value, field: str = "amount") -> Decimal:
    """把 JSON 标量安全解析为 Decimal；拒绝无法解释的输入（由上层转 400）。"""
    if isinstance(value, bool):
        raise ValueError(f"field {field}: bool is not a decimal")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        # 仅做入口兼容（JSON 数值），立即经 str 转 Decimal，绝不参与后续运算
        d = Decimal(str(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"field {field}: empty decimal string")
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise ValueError(f"field {field}: invalid decimal {value!r}") from e
    else:
        raise ValueError(f"field {field}: unsupported type {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"field {field}: non-finite decimal")
    return d


def q(value: Decimal, decimals: int) -> Decimal:
    """按币种小数位四舍五入（银行家舍入会让五方守恒出现尾差，统一 HALF_UP）。"""
    return value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def fmt(value: Decimal, decimals: int) -> str:
    """输出契约要求的定点字符串：2 位 -> "87.36"，0 位 -> "0"。"""
    return f"{q(value, decimals):.{decimals}f}"


def fmt_optional(value, decimals: int) -> str:
    return fmt(parse_dec(value), decimals)


def dec_str(value: Decimal) -> str:
    """入库规范字符串（保留 Decimal 原始精度，展示阶段才按币种定长格式化）。"""
    return str(value)
