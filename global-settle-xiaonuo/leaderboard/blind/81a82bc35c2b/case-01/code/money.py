# -*- coding: utf-8 -*-
"""Exact Decimal arithmetic, ISO timestamp handling, and JSON helpers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from typing import Any


ZERO = Decimal("0")
ONE = Decimal("1")


def parse_decimal(value: Any, default: Decimal | None = None) -> Decimal | None:
    if value is None:
        return default
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ValueError(f"Boolean is not a valid decimal: {value!r}")
    if isinstance(value, int):
        return Decimal(value)
    s = str(value).strip()
    if not s:
        return default
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal value: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite decimal value: {value!r}")
    return d


def quantize_money(value: Decimal | int | str, decimals: int = 2) -> Decimal:
    d = value if isinstance(value, Decimal) else parse_decimal(value, ZERO)
    assert d is not None
    if decimals <= 0:
        res = d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    else:
        res = d.quantize(Decimal("1").scaleb(-decimals), rounding=ROUND_HALF_UP)
    if res == ZERO:
        return Decimal("0").scaleb(-max(decimals, 0)) if decimals > 0 else Decimal("0")
    return res


def fmt_money(value: Decimal | int | str, decimals: int = 2) -> str:
    q = quantize_money(value, decimals)
    if q == ZERO:
        return f"0.{'0' * decimals}" if decimals > 0 else "0"
    return f"{q:.{max(decimals, 0)}f}"


def fmt_rate(value: Decimal | int | str, decimals: int = 4) -> str:
    d = value if isinstance(value, Decimal) else parse_decimal(value, ZERO)
    assert d is not None
    q = d.quantize(Decimal("1").scaleb(-decimals), rounding=ROUND_HALF_UP)
    if q == ZERO:
        return f"0.{'0' * decimals}" if decimals > 0 else "0"
    return f"{q:.{decimals}f}"


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = str(ts).strip()
    if not s:
        return None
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
        raise ValueError(f"Invalid ISO timestamp: {ts!r}")
    return fmt_iso(dt + timedelta(days=int(days)))


def normalize_iso(ts: str | None) -> str | None:
    dt = parse_iso(ts)
    return fmt_iso(dt) if dt is not None else None


def period_of(ts: str) -> str:
    dt = parse_iso(ts)
    if dt is None:
        return ts[:7]
    return dt.strftime("%Y-%m")


def json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def json_loads(raw: str | None, default: Any = None) -> Any:
    if not raw:
        return default
    return json.loads(raw)
