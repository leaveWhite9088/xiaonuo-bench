# -*- coding: utf-8 -*-
"""通用工具函数：UTC 时间解析、环境变量读取、确定性指纹等。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
import uuid


def utc_now(mock_now: str | None = None) -> datetime:
    """返回当前 UTC 时间（若传入 X-Mock-Now 则优先解析）。"""
    if mock_now:
        return parse_iso_utc(mock_now)
    return datetime.now(timezone.utc)


def parse_iso_utc(value: str) -> datetime:
    """解析 ISO-8601 时间字符串为 timezone-aware UTC datetime。"""
    s = (value or "").strip()
    if not s:
        return datetime.now(timezone.utc)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    """格式化为标准 ISO-8601 UTC 字符串（精确到秒，带 Z 后缀）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def get_env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def short_fingerprint(parts: list[str] | str) -> str:
    """计算 12 位确定性 SHA-256 指纹。"""
    if isinstance(parts, str):
        raw = parts
    else:
        raw = "\n".join(sorted(str(p) for p in parts))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def new_task_id(prefix: str = "T") -> str:
    return f"{prefix}{uuid.uuid4().hex[:12].upper()}"


def normalize_wh(warehouse_code: str | None) -> str | None:
    if warehouse_code is None:
        return None
    s = str(warehouse_code).strip()
    return s if s else None


def store_target_code(platform: str, store_code: str, warehouse_code: str | None) -> str:
    """计算门店写入/轮询目标码：百川优先使用 warehouse_code，其余使用 store_code。"""
    if platform == "riverb":
        wh = normalize_wh(warehouse_code)
        return wh if wh else store_code
    return store_code
