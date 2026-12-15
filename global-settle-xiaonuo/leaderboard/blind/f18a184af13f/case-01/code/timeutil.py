# -*- coding: utf-8 -*-
"""双时间线（生效时间 effective_from / 系统知晓时间 recorded_at）时间工具。

数据库里对每个时间戳保存两份表示：

* ``<col>``      —— 原样保留客户端提交的字符串，用于接口回显（避免把
  ``2026-01-05T12:35:00Z`` 改写成带微秒的形态导致严格比对失败）；
* ``<col>_ts``   —— 定宽可排序字符串 ``YYYY-MM-DDTHH:MM:SS.ffffffZ``，
  固定宽度保证字典序即时间序，可直接用于 SQL 区间比较。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

SORT_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
DAY_SECONDS = 86_400


class TimeError(ValueError):
    """时间戳解析失败（对外统一映射为 HTTP 400）。"""


def parse_ts(value: object, field: str = "timestamp") -> datetime:
    """解析 ISO-8601 时间串，缺省时区按 UTC 处理。"""
    if isinstance(value, datetime):
        dt = value
    else:
        if value is None:
            raise TimeError(f"{field} 不能为空")
        text = str(value).strip()
        if not text:
            raise TimeError(f"{field} 不能为空")
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise TimeError(f"{field} 不是合法 ISO-8601 时间: {value}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sort_key(value: object, field: str = "timestamp") -> str:
    """生成定宽可排序时间键。"""
    return parse_ts(value, field).strftime(SORT_FORMAT)


def display(value: object) -> str | None:
    """保留客户端原始时间串用于回显（仅去掉首尾空白）。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def now() -> datetime:
    return datetime.now(timezone.utc)


def now_sort() -> str:
    return now().strftime(SORT_FORMAT)


def now_display() -> str:
    return now().strftime("%Y-%m-%dT%H:%M:%SZ")


def plus_days(sort_ts: str, days: int) -> str:
    """在可排序时间键上加天数（用于计算担保期满时刻）。"""
    base = datetime.strptime(sort_ts, SORT_FORMAT).replace(tzinfo=timezone.utc)
    return (base + timedelta(days=int(days))).strftime(SORT_FORMAT)


def period_of(sort_ts: str) -> str:
    """账期（YYYY-MM），按 UTC 自然月切分。"""
    base = datetime.strptime(sort_ts, SORT_FORMAT).replace(tzinfo=timezone.utc)
    return f"{base.year:04d}-{base.month:02d}"
