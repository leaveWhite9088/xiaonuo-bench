# -*- coding: utf-8 -*-
"""定点数金额运算与 UTC ISO-8601 时间规范化工具（严禁使用 float 参与任何账务计算）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")

_DEFAULT_DECIMALS_BY_CCY = {
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "EUR": 2,
    "USD": 2,
    "SGD": 2,
    "GBP": 2,
    "CNY": 2,
    "AUD": 2,
    "CAD": 2,
    "CHF": 2,
    "HKD": 2,
}


def to_decimal(val: Any, *, field_name: str = "value", allow_none: bool = False) -> Decimal | None:
    """将字符串或整数严格转换为有限 Decimal，拒绝布尔值、NaN、Inf。"""
    if val is None:
        if allow_none:
            return None
        raise ValueError(f"{field_name} cannot be null")
    if isinstance(val, bool):
        raise ValueError(f"{field_name} cannot be boolean")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"{field_name} cannot be empty")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal for {field_name}: {val!r}") from exc
    elif isinstance(val, float):
        # 仅在外部 JSON 意外传入数字时通过 str 兜底转换，内部运算严禁使用 float
        try:
            d = Decimal(str(val))
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal for {field_name}: {val!r}") from exc
    else:
        raise ValueError(f"unsupported numeric type for {field_name}: {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"{field_name} must be finite")
    return d


def quantize(val: Decimal, decimals: int = 2) -> Decimal:
    """按 ROUND_HALF_UP 舍入至指定小数位，并消除 -0.00。"""
    exp = Decimal("1") if decimals <= 0 else Decimal(f"1e-{decimals}")
    q = val.quantize(exp, rounding=ROUND_HALF_UP)
    if q == ZERO:
        return ZERO.quantize(exp)
    return q


def fmt_money(val: Decimal | str | int, decimals: int = 2) -> str:
    """格式化为固定小数位十进制字符串，杜绝科学计数法与负零。"""
    d = val if isinstance(val, Decimal) else to_decimal(val)
    assert d is not None
    q = quantize(d, decimals)
    if decimals <= 0:
        return f"{q:.0f}"
    return f"{q:.{decimals}f}"


def fmt_rate(val: Decimal | str | int, min_decimals: int = 4) -> str:
    """格式化汇率字符串（至少保留 min_decimals 位小数）。"""
    d = val if isinstance(val, Decimal) else to_decimal(val)
    assert d is not None
    norm = d.normalize()
    sign, digits, exp = norm.as_tuple()
    cur_dec = -exp if isinstance(exp, int) and exp < 0 else 0
    dec = max(min_decimals, cur_dec)
    return fmt_money(d, dec)


def default_decimals_for_currency(currency: str) -> int:
    return _DEFAULT_DECIMALS_BY_CCY.get((currency or "").upper(), 2)


def parse_ts(ts: str) -> datetime:
    """解析 ISO-8601 时间戳并转换为 UTC aware datetime。"""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"invalid timestamp: {ts!r}")
    s = ts.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def norm_ts(ts: str | None) -> str | None:
    """规范化为可字典序比较的 UTC ISO-8601 字符串（YYYY-MM-DDTHH:MM:SSZ）。"""
    if ts is None:
        return None
    dt = parse_ts(ts)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days(ts: str, days: int) -> str:
    dt = parse_ts(ts) + timedelta(days=int(days))
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def month_period(ts: str) -> str:
    dt = parse_ts(ts)
    return dt.strftime("%Y-%m")


def next_month(period: str) -> str:
    """将 YYYY-MM 会计月顺延一个月（跨年自动进位）。"""
    y, m = int(period[:4]), int(period[5:7])
    if m >= 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"

