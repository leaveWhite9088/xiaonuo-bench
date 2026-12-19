# -*- coding: utf-8 -*-
"""Decimal fixed-point arithmetic and ISO-8601 timestamp helpers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


def D(val: str | int | Decimal | None, default: str = "0") -> Decimal:
    if val is None:
        return Decimal(default)
    if isinstance(val, Decimal):
        return val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        raise ValueError("Float is forbidden for monetary values; use string or Decimal")
    s = str(val).strip()
    if not s:
        return Decimal(default)
    try:
        return Decimal(s)
    except InvalidOperation as e:
        raise ValueError(f"Invalid decimal value: {val!r}") from e


def q_amount(val: Decimal | str | int, decimals: int = 2) -> Decimal:
    d = D(val)
    if decimals <= 0:
        return d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    quant = Decimal("1." + "0" * decimals)
    return d.quantize(quant, rounding=ROUND_HALF_UP)


def fmt_amount(val: Decimal | str | int, decimals: int = 2) -> str:
    q = q_amount(val, decimals)
    if q == 0:
        q = q_amount(Decimal("0"), decimals)
    return f"{q:.{decimals}f}" if decimals > 0 else f"{q:.0f}"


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


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days_iso(ts: str, days: int) -> str:
    dt = parse_iso(ts)
    if dt is None:
        raise ValueError(f"Invalid timestamp: {ts!r}")
    return fmt_iso(dt + timedelta(days=days))


def period_of(ts: str) -> str:
    dt = parse_iso(ts)
    if dt is None:
        return ts[:7]
    return dt.strftime("%Y-%m")


def iso_le(a: str, b: str) -> bool:
    da, db = parse_iso(a), parse_iso(b)
    if da is None or db is None:
        return (a or "") <= (b or "")
    return da <= db


def iso_lt(a: str, b: str) -> bool:
    da, db = parse_iso(a), parse_iso(b)
    if da is None or db is None:
        return (a or "") < (b or "")
    return da < db
