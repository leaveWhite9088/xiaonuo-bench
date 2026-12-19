# -*- coding: utf-8 -*-
"""ISO-8601 时间工具：统一按 UTC 比较，输出保留 `Z` 后缀。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def parse_iso(value, field: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是 ISO-8601 字符串")
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} 不是合法 ISO-8601 时间: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso_optional(value, field: str = "timestamp") -> datetime | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return parse_iso(value, field)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return to_iso(datetime.now(timezone.utc))


def add_days(dt: datetime, days: int) -> datetime:
    return dt + timedelta(days=int(days))


def period_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m")
