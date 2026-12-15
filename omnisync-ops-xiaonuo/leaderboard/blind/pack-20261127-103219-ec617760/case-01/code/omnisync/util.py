# -*- coding: utf-8 -*-
"""通用工具：虚拟时钟、ISO 时间、指纹、限流锁。"""
from __future__ import annotations

import hashlib
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

_local = threading.local()


# --------------------------------------------------------------------------
# 虚拟时钟（X-Mock-Now）
# --------------------------------------------------------------------------
def set_now(dt: datetime | None) -> None:
    _local.now = dt


def get_now() -> datetime:
    dt = getattr(_local, "now", None)
    if dt is None:
        return datetime.now(timezone.utc)
    return dt


def now_iso() -> str:
    return iso(get_now())


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def day_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# 环境参数
# --------------------------------------------------------------------------
def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return int(default)


# --------------------------------------------------------------------------
# 指纹
# --------------------------------------------------------------------------
def fingerprint(items: Iterable[str], length: int = 12) -> str:
    payload = "\n".join(sorted({str(i) for i in items}))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return digest[:length]


def fingerprint_of(payload: Any, length: int = 12) -> str:
    import json

    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return digest[:length]


def new_id(prefix: str) -> str:
    import uuid

    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default
