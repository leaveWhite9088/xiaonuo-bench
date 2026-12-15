# -*- coding: utf-8 -*-
"""通用定点数算术、双时间线解析、会计期间步进与故障注入辅助工具。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from db import check_stage_fault, get_fault_stage

DEFAULT_CURRENCY_DECIMALS: dict[str, int] = {
    "EUR": 2,
    "USD": 2,
    "GBP": 2,
    "SGD": 2,
    "CHF": 2,
    "CAD": 2,
    "AUD": 2,
    "CNY": 2,
    "HKD": 2,
    "MYR": 2,
    "THB": 2,
    "AED": 2,
    "SAR": 2,
    "BRL": 2,
    "MXN": 2,
    "INR": 2,
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "IDR": 0,
    "CLP": 0,
    "KWD": 3,
    "BHD": 3,
    "OMR": 3,
}


def to_dec(val: Any, allow_none: bool = False) -> Decimal | None:
    if val is None:
        if allow_none:
            return None
        raise ValueError("金额字段不能为空")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError("非法非有限数值")
        return val
    if isinstance(val, bool):
        raise ValueError("布尔值不可作为金额")
    if isinstance(val, (int, str)):
        s = str(val).strip()
        if not s:
            if allow_none:
                return None
            raise ValueError("空字符串不可作为金额")
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise ValueError(f"非法十进制金额: {val}") from e
        if not d.is_finite():
            raise ValueError(f"非有限十进制金额: {val}")
        return d
    if isinstance(val, float):
        try:
            d = Decimal(str(val))
        except InvalidOperation as e:
            raise ValueError(f"非法浮点金额: {val}") from e
        if not d.is_finite():
            raise ValueError(f"非有限浮点金额: {val}")
        return d
    raise ValueError(f"不支持的金额类型: {type(val)}")


def quantize_amt(val: Decimal, decimals: int) -> Decimal:
    q = Decimal(10) ** (-int(decimals))
    res = val.quantize(q, rounding=ROUND_HALF_UP)
    if res == Decimal(0):
        res = Decimal(0).quantize(q)
    return res


def fmt_amt(val: Decimal | str | int, decimals: int) -> str:
    d = to_dec(val)
    assert d is not None
    q = quantize_amt(d, decimals)
    return f"{q:.{int(decimals)}f}"


def fmt_rate(val: Decimal | str | int, decimals: int = 4) -> str:
    d = to_dec(val)
    assert d is not None
    q = quantize_amt(d, decimals)
    return f"{q:.{int(decimals)}f}"


def parse_iso_dt(ts: str) -> datetime:
    s = (ts or "").strip()
    if not s:
        raise ValueError("时间戳不能为空")
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = s + "T00:00:00+00:00"
    elif s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def add_days_iso(ts: str, days: int) -> str:
    dt = parse_iso_dt(ts) + timedelta(days=int(days))
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_le(ts1: str, ts2: str) -> bool:
    return parse_iso_dt(ts1) <= parse_iso_dt(ts2)


def iso_lt(ts1: str, ts2: str) -> bool:
    return parse_iso_dt(ts1) < parse_iso_dt(ts2)


def extract_period(ts: str) -> str:
    dt = parse_iso_dt(ts)
    return dt.strftime("%Y-%m")


def extract_year(ts: str) -> str:
    dt = parse_iso_dt(ts)
    return dt.strftime("%Y")


def next_month_period(period: str) -> str:
    parts = period.strip().split("-")
    year = int(parts[0])
    month = int(parts[1])
    if month >= 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{month + 1:02d}"


def maybe_trigger_named_fault(stage_hint: str | None = None) -> None:
    """在多步写事务中途检查是否注入了命名故障头 X-Fault-Inject。"""
    active = (get_fault_stage() or "").strip()
    if not active:
        return
    if active.upper() in ("NONE", "FALSE", "0", "OFF"):
        return
    if stage_hint:
        check_stage_fault(stage_hint)
    check_stage_fault(active)
