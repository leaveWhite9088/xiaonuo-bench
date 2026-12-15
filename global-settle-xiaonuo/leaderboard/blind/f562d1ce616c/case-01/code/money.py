# -*- coding: utf-8 -*-
"""定点数金额计算与时间解析工具模块（严禁使用浮点数进行财务计算）。"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


ZERO = Decimal("0")
ONE = Decimal("1")


def parse_decimal(val: Any, field_name: str = "amount") -> Decimal:
    """将字符串或数字安全解析为 Decimal，禁止 NaN/Inf。"""
    if val is None or isinstance(val, bool):
        raise ValueError(f"Invalid decimal for {field_name}: {val!r}")
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid decimal for {field_name}: {val!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite decimal for {field_name}: {val!r}")
    return d


def quantize_amount(val: Decimal, decimals: int = 2) -> Decimal:
    """按指定币种小数位做四舍五入（ROUND_HALF_UP）。"""
    exp = Decimal(1) if decimals <= 0 else Decimal("1." + "0" * decimals).normalize()
    if decimals > 0:
        exp = Decimal("0." + "0" * (decimals - 1) + "1")
    else:
        exp = Decimal("1")
    return val.quantize(exp, rounding=ROUND_HALF_UP)


def fmt_amount(val: Decimal, decimals: int = 2) -> str:
    """格式化为固定小数位十进制字符串，避免 -0.00 与科学计数法。"""
    q = quantize_amount(val, decimals)
    if q == ZERO:
        q = quantize_amount(ZERO, decimals)
    return f"{q:f}"


def fmt_rate(val: Decimal, decimals: int = 4) -> str:
    """格式化汇率/比例字符串。"""
    q = quantize_amount(val, decimals)
    if q == ZERO:
        q = quantize_amount(ZERO, decimals)
    return f"{q:f}"


def parse_ts(ts_str: str | None) -> datetime | None:
    """解析 ISO-8601 时间戳为 UTC aware datetime。"""
    if not ts_str:
        return None
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ts_le(a: str | None, b: str | None) -> bool:
    """判断时间戳 a <= b。"""
    if a is None or b is None:
        return False
    da = parse_ts(a)
    db = parse_ts(b)
    assert da is not None and db is not None
    return da <= db


def ts_lt(a: str | None, b: str | None) -> bool:
    """判断时间戳 a < b。"""
    if a is None or b is None:
        return False
    da = parse_ts(a)
    db = parse_ts(b)
    assert da is not None and db is not None
    return da < db
