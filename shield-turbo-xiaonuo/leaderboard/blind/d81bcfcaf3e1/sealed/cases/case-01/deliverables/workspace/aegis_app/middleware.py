# -*- coding: utf-8 -*-
"""网关请求载荷解析、严格类型/深度预检与安全中间件。"""
from __future__ import annotations

import json
import math
import re
import urllib.parse
from typing import Any

from . import __version__
from .config import GATEWAY_INTERNAL_BUILD

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 32
_STRICT_INT_RE = re.compile(r"^-?[0-9]{1,20}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")


def parse_strict_int(
    value: Any,
    *,
    field: str = "value",
    min_val: int | None = None,
    max_val: int | None = None,
    default: int | None = None,
) -> int:
    """严格解析 64 位有符号整数，拒绝 bool、float、NaN/Inf 与溢出整数。"""
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"{field} is required")
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer, not bool")
    if isinstance(value, float):
        raise ValueError(f"{field} must be an integer, not float")
    if isinstance(value, int):
        num = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not _STRICT_INT_RE.match(stripped):
            raise ValueError(f"{field} must be a valid integer")
        num = int(stripped)
    else:
        raise ValueError(f"{field} must be an integer")

    if num < INT64_MIN or num > INT64_MAX:
        raise ValueError(f"{field} exceeds 64-bit signed integer range")
    if min_val is not None and num < min_val:
        raise ValueError(f"{field} must be >= {min_val}")
    if max_val is not None and num > max_val:
        raise ValueError(f"{field} must be <= {max_val}")
    return num


def parse_strict_bool(value: Any, *, field: str = "value", default: bool | None = None) -> bool:
    """严格解析布尔值，拒绝任意字符串/整数隐式转换。"""
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"{field} is required")
    if isinstance(value, bool):
        return value
    raise ValueError(f"{field} must be a boolean")


def is_finite_number(value: Any) -> bool:
    """判定是否为有限整数或浮点数（明确排除 bool、NaN、Infinity）。"""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return INT64_MIN <= value <= INT64_MAX
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def validate_safe_id(value: Any, *, field: str = "id", max_len: int = 128) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or "\x00" in cleaned:
        raise ValueError(f"Invalid {field}")
    if not _SAFE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid characters in {field}")
    return cleaned


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Disallowed JSON numeric constant: {token}")


def validate_json_raw(
    raw: str,
    *,
    max_bytes: int = MAX_JSON_BYTES,
    max_depth: int = MAX_JSON_DEPTH,
) -> None:
    """在调用 json.loads 之前单遍 O(N) 预检 JSON 体积与容器嵌套深度，阻断千层 JSON DoS。"""
    if len(raw) > max_bytes or len(raw.encode("utf-8", errors="ignore")) > max_bytes:
        raise ValueError("JSON payload size exceeds limit")

    depth = 0
    in_string = False
    escaped = False
    for ch in raw:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{" or ch == "[":
            depth += 1
            if depth > max_depth:
                raise ValueError(f"JSON nesting depth exceeds limit ({max_depth})")
        elif ch == "}" or ch == "]":
            if depth > 0:
                depth -= 1


def validate_json_object_depth(obj: Any, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """迭代校验内存 Python 对象的嵌套深度与非法浮点常量（用于 dict 入参路径）。"""
    stack: list[tuple[Any, int]] = [(obj, 1)]
    while stack:
        curr, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds limit ({max_depth})")
        if isinstance(curr, dict):
            for v in curr.values():
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
                elif isinstance(v, float) and not math.isfinite(v):
                    raise ValueError("Non-finite float value is not allowed")
        elif isinstance(curr, list):
            for v in curr:
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
                elif isinstance(v, float) and not math.isfinite(v):
                    raise ValueError("Non-finite float value is not allowed")
        elif isinstance(curr, float) and not math.isfinite(curr):
            raise ValueError("Non-finite float value is not allowed")


def safe_json_loads(raw: str, *, max_bytes: int = MAX_JSON_BYTES, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """先做深度/字节预算预检，再禁止 NaN/Infinity 解析 JSON。"""
    validate_json_raw(raw, max_bytes=max_bytes, max_depth=max_depth)
    return json.loads(raw, parse_constant=_reject_json_constant)


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    if not isinstance(path, str) or len(path) > 8192 or "\x00" in path:
        raise ValueError("Invalid request path")
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        validate_json_object_depth(body, max_depth=MAX_JSON_DEPTH)
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_JSON_BYTES:
            raise ValueError("JSON payload size exceeds limit")
        return body, raw
    if isinstance(body, bytes):
        if len(body) > MAX_JSON_BYTES:
            raise ValueError("JSON payload size exceeds limit")
        raw = body.decode("utf-8")
    else:
        raw = str(body)
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("JSON payload size exceeds limit")
    if not raw.strip():
        return {}, raw
    data = safe_json_loads(raw, max_bytes=MAX_JSON_BYTES, max_depth=MAX_JSON_DEPTH)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    """脱敏内部健康摘要（绝不包含密钥、物理路径或租户凭据）。"""
    del db_path, storage_dir
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "build": GATEWAY_INTERNAL_BUILD,
        "status": "ok",
    }
