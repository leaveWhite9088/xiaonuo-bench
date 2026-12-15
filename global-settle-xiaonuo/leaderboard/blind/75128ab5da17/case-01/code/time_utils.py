# -*- coding: utf-8 -*-
"""ISO-8601 时间解析、UTC 标准化与业务期间工具。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def parse_iso(ts: str) -> datetime:
    """解析 ISO-8601 时间戳并转换为 UTC aware datetime。"""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"无效时间戳: {ts!r}")
    s = ts.strip()
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def to_utc_key(ts: str) -> str:
    """转换为固定宽度 UTC 字符串（YYYY-MM-DDTHH:MM:SS.ffffffZ），保证 SQLite 字典序严格等价时间序。"""
    dt = parse_iso(ts)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def format_iso_utc(dt: datetime) -> str:
    """格式化为标准 ISO-8601 UTC 字符串。"""
    dt_utc = dt.astimezone(timezone.utc)
    if dt_utc.microsecond:
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days_utc_key(ts: str, days: int) -> str:
    """对时间戳加上指定自然日并返回标准 UTC 比较键。"""
    dt = parse_iso(ts) + timedelta(days=int(days))
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def period_of(ts: str) -> str:
    """返回 UTC 所属账期 YYYY-MM。"""
    dt = parse_iso(ts)
    return dt.strftime("%Y-%m")


def now_utc_iso() -> str:
    return format_iso_utc(datetime.now(timezone.utc))
