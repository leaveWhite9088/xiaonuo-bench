# -*- coding: utf-8 -*-
"""虚拟时钟与 ISO-8601 UTC 时间工具（omnisync/time_utils.py）。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from typing import Iterable


def parse_iso(ts: str | None) -> datetime:
    """将任意常见 ISO-8601 时间字符串解析为带 UTC 时区的 datetime。"""
    if not ts:
        return datetime.now(timezone.utc)
    s = ts.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    elif " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def format_iso(dt: datetime) -> str:
    """格式化为标准 ISO-8601 UTC 字符串（末尾 Z）。"""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    if utc_dt.microsecond:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_now_iso(mock_now_header: str | None) -> str:
    """根据 X-Mock-Now 请求头或系统当前 UTC 时间生成统一当前时间戳。"""
    if mock_now_header and mock_now_header.strip():
        return format_iso(parse_iso(mock_now_header.strip()))
    return format_iso(datetime.now(timezone.utc))


def fingerprint12(items: Iterable[str]) -> str:
    """对字符串集合生成确定性 12 位十六进制 SHA-256 指纹。"""
    normalized = ",".join(sorted({str(x).strip() for x in items if str(x).strip()}))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
