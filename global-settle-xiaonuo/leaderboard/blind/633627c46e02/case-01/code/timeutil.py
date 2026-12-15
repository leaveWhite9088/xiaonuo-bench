# -*- coding: utf-8 -*-
"""ISO-8601 时间解析与比较工具（双时间线：effective_from 业务生效 / recorded_at 系统知晓）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

# 时间线排序兜底下限：effective/recorded 缺失的事件视为最早生效
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def ts(value) -> datetime | None:
    """把 ISO 字符串解析为带时区 datetime；Z 后缀兼容；无法解析返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def month_of(value) -> str | None:
    dt = ts(value)
    return dt.strftime("%Y-%m") if dt else None


def plus_days(value: datetime, days: int) -> datetime:
    return value + timedelta(days=days)


def le(a, b) -> bool:
    """a <= b 的空安全比较（任一为 None 视为不可比较，返回 False 由调用方兜底）。"""
    ta, tb = ts(a), ts(b)
    if ta is None or tb is None:
        return False
    return ta <= tb
