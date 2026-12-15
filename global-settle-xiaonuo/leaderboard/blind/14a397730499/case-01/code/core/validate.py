# -*- coding: utf-8 -*-
"""请求体/查询参数的字段校验：缺失、类型不符、枚举越界一律 400 INVALID_REQUEST。"""
from __future__ import annotations

import datetime as dt
from typing import Iterable

from core import timeutil as tu
from core.errors import bad_request


def _fail(field: str, expectation: str) -> None:
    raise bad_request("INVALID_REQUEST", f"{field} {expectation}")


def require_str(payload: dict, field: str, *, max_len: int = 128) -> str:
    value = optional_str(payload, field, max_len=max_len)
    if value is None:
        _fail(field, "必须是非空字符串")
    return value


def optional_str(payload: dict, field: str, *, max_len: int = 128) -> str | None:
    value = payload.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        _fail(field, "必须是字符串或 null")
    value = value.strip()
    if len(value) > max_len:
        _fail(field, f"长度不能超过 {max_len}")
    return value


def optional_code(payload: dict, field: str, *, required: bool = True) -> str | None:
    """国家码 / 币种码：大写归一。"""
    value = optional_str(payload, field, max_len=8)
    if value is not None:
        value = value.upper()
    elif required:
        _fail(field, "必须是非空字符串")
    return value


def require_enum(payload: dict, field: str, allowed: Iterable[str]) -> str:
    value = require_str(payload, field)
    options = tuple(allowed)
    if value not in options:
        _fail(field, f"必须是 {options} 之一")
    return value


def require_int(payload: dict, field: str, *, min_value: int | None = None, max_value: int | None = None) -> int:
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(field, "必须是整数")
    assert isinstance(value, int)
    if (min_value is not None and value < min_value) or (max_value is not None and value > max_value):
        _fail(field, f"必须落在 [{min_value}, {max_value}]")
    return value


def optional_int(
    payload: dict, field: str, *, default: int, min_value: int | None = None, max_value: int | None = None,
) -> int:
    if payload.get(field) is None:
        return default
    return require_int(payload, field, min_value=min_value, max_value=max_value)


def optional_dict(payload: dict, field: str) -> dict:
    value = payload.get(field)
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail(field, "必须是 JSON 对象")
    return value


def optional_list(payload: dict, field: str) -> list:
    value = payload.get(field)
    if value is None:
        return []
    if not isinstance(value, list):
        _fail(field, "必须是 JSON 数组")
    return value


def require_time(payload: dict, field: str) -> dt.datetime:
    return tu.parse(payload.get(field), field)


def optional_time(payload: dict, field: str) -> dt.datetime | None:
    value = payload.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return tu.parse(value, field)
