# -*- coding: utf-8 -*-
"""通用工具：API 异常、时间解析、JSON 读写、ID 分配。"""
from __future__ import annotations

from datetime import datetime, timezone
import json


class ApiError(Exception):
    """业务校验失败：由 HTTP 层统一转换为标准 JSON 错误响应。"""

    def __init__(self, status: int, error: str, detail: str | None = None, extra: dict | None = None):
        super().__init__(error)
        self.status = status
        self.error = error
        self.detail = detail
        self.extra = extra or {}

    def payload(self) -> dict:
        body = {"ok": False, "error": self.error}
        if self.detail:
            body["detail"] = self.detail
        body.update(self.extra)
        return body


def parse_time(value: str | None, field: str = "time") -> datetime:
    """解析 ISO-8601 时间；缺省视为当前 UTC。"""
    if value is None or str(value).strip() == "":
        return datetime.now(timezone.utc)
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        raise ApiError(400, "INVALID_TIME", f"{field} 不是合法 ISO 时间: {value}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def try_parse_time(value: str | None) -> datetime | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return parse_time(value)
    except ApiError:
        return None


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def loads(raw, default=None):
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def month_of(iso: str | None) -> str | None:
    """业务时间所属会计期间 YYYY-MM。"""
    if not iso:
        return None
    try:
        dt = parse_time(iso)
        return dt.strftime("%Y-%m")
    except ApiError:
        return None


def add_months(period: str, delta: int) -> str:
    """YYYY-MM 加减月份。"""
    year, month = (int(x) for x in period.split("-"))
    total = year * 12 + (month - 1) + delta
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def max_period(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    return max(str(a), str(b))


def next_ledger_entry_id(conn) -> str:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM ledger_entries").fetchone()
    return f"LE_{int(row['n']):06d}"
