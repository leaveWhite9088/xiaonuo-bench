# -*- coding: utf-8 -*-
"""ISO-8601 时间规范化。

所有时间统一转为 UTC 并落成定宽字符串（YYYY-MM-DDTHH:MM:SSZ），
这样双时间线（生效时间 effective_from / 知晓时间 recorded_at）过滤
可以直接用 SQL 字符串比较，既可索引又无时区歧义。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any


class TimeError(ValueError):
    """时间字段非法（由服务层映射为 400 INVALID_PAYLOAD）。"""


def parse_iso(value: Any, field: str = "timestamp") -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise TimeError(f"{field} 不是合法 ISO-8601 时间: {value!r}") from exc
    else:
        raise TimeError(f"{field} 缺失或类型非法")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def canon(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canon_str(value: Any, field: str = "timestamp") -> str:
    return canon(parse_iso(value, field))


def optional_canon(value: Any, field: str = "timestamp", default: str | None = None) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    return canon_str(value, field)


def add_days(iso: str, days: int) -> str:
    return canon(parse_iso(iso) + timedelta(days=int(days)))


def period_of(iso: str) -> str:
    """账期：按 UTC 业务发生时间取 YYYY-MM。"""
    return iso[:7]


def now_iso() -> str:
    return canon(datetime.now(timezone.utc))
