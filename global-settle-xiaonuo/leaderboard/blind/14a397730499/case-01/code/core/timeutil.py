# -*- coding: utf-8 -*-
"""双时间线时间工具：所有时间统一归一化为 UTC，并用定宽字符串键落库。

定宽键（YYYY-MM-DDTHH:MM:SS.ffffffZ）保证 SQLite 里按字典序比较即等价于时间先后比较，
因此生效时间 / 知晓时间 / 到期时间都可以直接用 SQL 范围条件过滤。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.errors import bad_request

UTC = timezone.utc


def parse(value: object, field: str = "timestamp") -> datetime:
    """解析 ISO-8601（支持 Z / 时区偏移 / 小数秒）；无时区视为 UTC。"""
    if not isinstance(value, str) or not value.strip():
        raise bad_request("INVALID_REQUEST", f"{field} 必须是 ISO-8601 时间字符串")
    text = value.strip()
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise bad_request("INVALID_REQUEST", f"{field} 不是合法的 ISO-8601 时间: {value!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)


def key(moment: datetime) -> str:
    """定宽排序键。"""
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}.{moment.microsecond:06d}Z"
    )


def unkey(text: str) -> datetime:
    return datetime(
        int(text[0:4]), int(text[5:7]), int(text[8:10]),
        int(text[11:13]), int(text[14:16]), int(text[17:19]), int(text[20:26]),
        tzinfo=UTC,
    )


def fmt(moment: datetime) -> str:
    """对外输出：整秒不带小数位，否则保留非零小数位。"""
    base = (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
    )
    fraction = f"{moment.microsecond:06d}".rstrip("0") if moment.microsecond else ""
    return f"{base}.{fraction}Z" if fraction else f"{base}Z"


def fmt_key(text: str | None) -> str | None:
    return None if text is None else fmt(unkey(text))


def period(moment: datetime) -> str:
    """会计期间（UTC 自然月）。"""
    return f"{moment.year:04d}-{moment.month:02d}"


def add_days(moment: datetime, days: int) -> datetime:
    return moment + timedelta(days=days)
