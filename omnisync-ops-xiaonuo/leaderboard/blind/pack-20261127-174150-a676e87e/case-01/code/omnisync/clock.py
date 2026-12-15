# -*- coding: utf-8 -*-
"""虚拟时钟与 ISO-8601 UTC 时间工具（omnisync/clock.py）。"""
from __future__ import annotations

from datetime import datetime, timezone


def parse_iso_utc(raw: str | None) -> datetime:
    """解析任意 ISO-8601 字符串并转换为 UTC aware datetime。"""
    if not raw or not str(raw).strip():
        return datetime.now(timezone.utc)
    s = str(raw).strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    # 兼容常见空格分隔日期时间格式
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    """格式化为标准 ISO-8601 UTC 字符串（YYYY-MM-DDTHH:MM:SSZ）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_now(mock_now_header: str | None = None) -> datetime:
    """若请求携带 X-Mock-Now 则以其作为当前虚拟时钟，否则取系统 UTC 时间。"""
    if mock_now_header and str(mock_now_header).strip():
        try:
            return parse_iso_utc(mock_now_header)
        except Exception as exc:
            raise ValueError(f"Invalid X-Mock-Now timestamp: {mock_now_header}") from exc
    return datetime.now(timezone.utc)
