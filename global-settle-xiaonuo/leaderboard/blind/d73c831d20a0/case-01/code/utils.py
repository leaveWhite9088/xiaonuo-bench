# -*- coding: utf-8 -*-
"""通用定点数工具、ISO8601 时间解析与会计期间推进辅助。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from typing import Any


def to_dec(val: Any, default: str = "0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    if isinstance(val, Decimal):
        return val
    if isinstance(val, (int, str)):
        try:
            return Decimal(str(val).strip())
        except InvalidOperation as e:
            raise ValueError(f"非法数值: {val}") from e
    if isinstance(val, float):
        return Decimal(str(val))
    raise ValueError(f"无法转换为 Decimal: {val}")


def quantize_amt(val: Any, decimals: int = 2) -> Decimal:
    d = to_dec(val)
    if decimals <= 0:
        q = Decimal("1")
    else:
        q = Decimal("1." + ("0" * decimals))
    return d.quantize(q, rounding=ROUND_HALF_UP)


def fmt_amt(val: Any, decimals: int = 2) -> str:
    return str(quantize_amt(val, decimals))


def fmt_rate(val: Any, decimals: int = 4) -> str:
    d = to_dec(val, "1")
    q = Decimal("1." + ("0" * decimals)) if decimals > 0 else Decimal("1")
    return str(d.quantize(q, rounding=ROUND_HALF_UP))


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days_iso(ts: str, days: int) -> str:
    dt = parse_iso(ts)
    if dt is None:
        raise ValueError(f"无效时间戳: {ts}")
    return to_iso(dt + timedelta(days=int(days)))


def period_of(ts: str | None) -> str:
    if not ts:
        return "2026-01"
    s = ts.strip()
    if len(s) >= 7 and s[4] == "-":
        return s[:7]
    dt = parse_iso(s)
    if dt is None:
        return s[:7]
    return dt.strftime("%Y-%m")


def year_of(ts: str) -> str:
    dt = parse_iso(ts)
    if dt is None:
        return ts[:4]
    return dt.strftime("%Y")


def next_period(period: str) -> str:
    """将 YYYY-MM 推进到下一个自然月。"""
    parts = period.strip().split("-")
    y = int(parts[0])
    m = int(parts[1])
    if m >= 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"
