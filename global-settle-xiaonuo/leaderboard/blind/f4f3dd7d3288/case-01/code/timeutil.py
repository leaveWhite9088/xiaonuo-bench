# -*- coding: utf-8 -*-
"""时间工具：ISO-8601 解析统一归一到 UTC，比较一律基于 datetime，存储保留原串。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def parse_ts(value: str | None) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days(dt: datetime, days: int) -> datetime:
    return dt + timedelta(days=days)


def period_of(dt: datetime) -> str:
    """账期（自然月），如 2026-01。"""
    return f"{dt.year:04d}-{dt.month:02d}"
