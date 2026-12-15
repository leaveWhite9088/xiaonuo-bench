# -*- coding: utf-8 -*-
"""双时间线时间工具。

本基准的每一条事实都带两个时间维度：
  * 业务时间（effective_from / occurred_at / at）—— 事情在现实世界何时发生；
  * 系统知晓时间（recorded_at / published_at / as_of）—— 系统何时知道这件事。

所有比较一律走 **整数 epoch 微秒**，避免 ISO 字符串格式差异（``Z`` vs ``+08:00``、
有无小数秒）导致的字典序错判；原始字符串仅用于回显。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class TimeError(ValueError):
    """时间字段非法（由服务层映射为 HTTP 400）。"""


def parse_iso(value, field: str = "timestamp") -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text[-1] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise TimeError(f"{field} 不是合法 ISO-8601 时间: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_ts(dt: datetime | None) -> int | None:
    """datetime -> epoch 微秒（纯整数运算，无浮点误差）。"""
    if dt is None:
        return None
    delta = dt - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def ts_of(value, field: str = "timestamp") -> int | None:
    return to_ts(parse_iso(value, field))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_ts() -> int:
    return to_ts(now_utc())


def period_of(ts: int) -> str:
    """epoch 微秒 -> 业务期间 ``YYYY-MM``（用于阶梯累计与总账分期）。"""
    return (EPOCH + timedelta(microseconds=int(ts))).strftime("%Y-%m")


def add_days_ts(ts: int, days: int) -> int:
    return int(ts) + int(days) * 86400 * 1_000_000
