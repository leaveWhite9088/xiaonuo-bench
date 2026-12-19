# -*- coding: utf-8 -*-
"""时间与工具辅助模块（omnisync/utils.py）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from typing import Iterable


def parse_iso_utc(s: str | None) -> datetime:
    """解析 ISO-8601 字符串为 UTC aware datetime。"""
    if not s:
        return datetime.now(timezone.utc)
    txt = str(s).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        # 兼容 YYYY-MM-DD HH:MM:SS
        dt = datetime.strptime(txt[:19], "%Y-%m-%d %H:%M:%S")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def format_iso_utc(dt: datetime) -> str:
    """格式化为标准 ISO-8601 UTC 字符串（末尾带 Z，秒级或保留原微秒）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_now(mock_now_header: str | None) -> datetime:
    """根据 X-Mock-Now 请求头或系统当前 UTC 时间返回当前时钟。"""
    if mock_now_header and str(mock_now_header).strip():
        return parse_iso_utc(str(mock_now_header).strip())
    return datetime.now(timezone.utc)


def add_seconds(dt: datetime, sec: float) -> datetime:
    return dt + timedelta(seconds=float(sec))


def fingerprint_12(items: Iterable[str]) -> str:
    """生成稳定 12 位十六进制指纹。"""
    joined = "\n".join(sorted(str(x) for x in items))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


def env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or str(val).strip() == "":
        return default
    try:
        return int(str(val).strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or str(val).strip() == "":
        return default
    try:
        return float(str(val).strip())
    except ValueError:
        return default
