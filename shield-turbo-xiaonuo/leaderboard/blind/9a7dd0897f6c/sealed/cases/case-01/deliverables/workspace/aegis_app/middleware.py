# -*- coding: utf-8 -*-
"""网关请求载荷解析、严格类型/深度守卫与安全错误处理中间件。"""
from __future__ import annotations

import json
import math
import re
import urllib.parse
from typing import Any

from . import __version__

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_URL_LENGTH = 65536
_ASCII_INT_RE = re.compile(r"-?[0-9]{1,19}")
_JSON_DELIM_RE = re.compile(r'["{}\[\]]')


class ConflictError(Exception):
    """资源状态冲突异常（如重复交易 ID、重放 Nonce），对应 HTTP 409。"""


class PayloadTooLargeError(Exception):
    """请求载荷超过安全上限，对应 HTTP 413。"""


def _reject_json_constant(const: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {const}")


def _bounded_parse_int(text: str) -> int:
    stripped = text[1:] if text.startswith("-") else text
    if len(stripped) > 19:
        raise ValueError("Integer exceeds 64-bit signed bounds")
    val = int(text)
    if val < INT64_MIN or val > INT64_MAX:
        raise ValueError("Integer exceeds 64-bit signed bounds")
    return val


def _bounded_parse_float(text: str) -> float:
    val = float(text)
    if not math.isfinite(val):
        raise ValueError("Non-finite floating-point value is not allowed")
    return val


def check_json_depth(raw: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """在调用 json.loads 之前以 O(N) 线性时间预检 JSON 嵌套深度，拦截深层嵌套炸弹。"""
    depth = 0
    pos = 0
    n = len(raw)
    find_delim = _JSON_DELIM_RE.search
    while pos < n:
        match = find_delim(raw, pos)
        if match is None:
            break
        ch = match.group(0)
        idx = match.start()
        if ch == '"':
            end = idx + 1
            while True:
                q_pos = raw.find('"', end)
                if q_pos == -1:
                    raise ValueError("Unterminated JSON string")
                bs = 0
                check = q_pos - 1
                while check > idx and raw[check] == "\\":
                    bs += 1
                    check -= 1
                if (bs & 1) == 0:
                    pos = q_pos + 1
                    break
                end = q_pos + 1
        elif ch == "{" or ch == "[":
            depth += 1
            if depth > max_depth:
                raise ValueError(f"JSON nesting depth exceeds limit ({max_depth})")
            pos = idx + 1
        else:
            depth -= 1
            if depth < 0:
                raise ValueError("Malformed JSON nesting structure")
            pos = idx + 1


def validate_object_safety(obj: Any, max_depth: int = MAX_JSON_DEPTH) -> None:
    """迭代校验已构造 Python 对象的嵌套深度、有限浮点数与 64 位整数边界。"""
    stack: list[tuple[Any, int]] = [(obj, 1)]
    seen_containers: set[int] = set()
    visited_nodes = 0
    max_nodes = 50000
    while stack:
        curr, depth = stack.pop()
        visited_nodes += 1
        if visited_nodes > max_nodes:
            raise ValueError("Payload structure exceeds node limit")
        if depth > max_depth:
            raise ValueError(f"Payload nesting depth exceeds limit ({max_depth})")
        if isinstance(curr, bool) or curr is None or isinstance(curr, str):
            continue
        if isinstance(curr, int):
            if curr < INT64_MIN or curr > INT64_MAX:
                raise ValueError("Integer exceeds 64-bit signed bounds")
        elif isinstance(curr, float):
            if not math.isfinite(curr):
                raise ValueError("Non-finite floating-point value is not allowed")
        elif isinstance(curr, dict):
            oid = id(curr)
            if oid in seen_containers:
                raise ValueError("Cyclic payload structure is not allowed")
            seen_containers.add(oid)
            for k, v in curr.items():
                if not isinstance(k, str):
                    raise ValueError("Object keys must be strings")
                if isinstance(v, (dict, list, tuple, float, int)) and not isinstance(v, bool):
                    stack.append((v, depth + 1))
        elif isinstance(curr, (list, tuple)):
            oid = id(curr)
            if oid in seen_containers:
                raise ValueError("Cyclic payload structure is not allowed")
            seen_containers.add(oid)
            for item in curr:
                if isinstance(item, (dict, list, tuple, float, int)) and not isinstance(item, bool):
                    stack.append((item, depth + 1))


def safe_json_loads(raw: str, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """执行前置深度检查 + 严格常量/数值边界检查的安全 JSON 反序列化。"""
    if len(raw) > MAX_REQUEST_BYTES:
        raise PayloadTooLargeError("JSON payload exceeds maximum allowed size")
    check_json_depth(raw, max_depth=max_depth)
    try:
        return json.loads(
            raw,
            parse_constant=_reject_json_constant,
            parse_int=_bounded_parse_int,
            parse_float=_bounded_parse_float,
        )
    except RecursionError as exc:
        raise ValueError("JSON nesting depth exceeds limit") from exc


def require_strict_int(
    value: Any,
    field_name: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
    allow_str: bool = False,
) -> int:
    """严格整数校验：拒绝 bool、float、NaN/Inf、非 ASCII 数字及超出 64 位范围的值。"""
    if isinstance(value, bool):
        raise ValueError(f"Field '{field_name}' must be an integer, not boolean")
    if isinstance(value, int):
        parsed = value
    elif allow_str and isinstance(value, str):
        s = value.strip()
        if not _ASCII_INT_RE.fullmatch(s):
            raise ValueError(f"Field '{field_name}' must be a valid integer")
        parsed = int(s)
    else:
        raise ValueError(f"Field '{field_name}' must be an integer")

    if parsed < INT64_MIN or parsed > INT64_MAX:
        raise ValueError(f"Field '{field_name}' exceeds 64-bit signed integer bounds")
    if min_val is not None and parsed < min_val:
        raise ValueError(f"Field '{field_name}' must be >= {min_val}")
    if max_val is not None and parsed > max_val:
        raise ValueError(f"Field '{field_name}' must be <= {max_val}")
    return parsed


def require_strict_bool(value: Any, field_name: str) -> bool:
    """严格布尔校验：仅接受 JSON true/false（Python bool）。"""
    if not isinstance(value, bool):
        raise ValueError(f"Field '{field_name}' must be a boolean")
    return value


def require_strict_str(
    value: Any,
    field_name: str,
    *,
    allow_empty: bool = False,
    max_len: int = 256,
    strip: bool = True,
) -> str:
    """严格字符串校验：拒绝非字符串、NUL 字节及超长值。"""
    if not isinstance(value, str):
        raise ValueError(f"Field '{field_name}' must be a string")
    if "\x00" in value:
        raise ValueError(f"Field '{field_name}' contains forbidden NUL byte")
    result = value.strip() if strip else value
    if not allow_empty and not result:
        raise ValueError(f"Field '{field_name}' must be non-empty")
    if len(result) > max_len:
        raise ValueError(f"Field '{field_name}' exceeds maximum length ({max_len})")
    return result


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    if not isinstance(path, str):
        raise ValueError("Request path must be a string")
    if len(path) > MAX_URL_LENGTH:
        raise PayloadTooLargeError("Request URI exceeds maximum allowed length")
    if "\x00" in path:
        raise ValueError("Request path contains forbidden NUL byte")
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


def decode_raw_body(body: bytes | str | dict[str, Any] | None) -> str:
    """将原始请求体安全解码为 UTF-8 字符串，用于前置签名校验与大小熔断。"""
    if body is None:
        return ""
    if isinstance(body, dict):
        validate_object_safety(body, max_depth=MAX_JSON_DEPTH)
        return json.dumps(body, separators=(",", ":"), allow_nan=False)
    if isinstance(body, (bytes, bytearray)):
        if len(body) > MAX_REQUEST_BYTES:
            raise PayloadTooLargeError("Request body exceeds maximum allowed size")
        return body.decode("utf-8")
    if isinstance(body, str):
        if len(body.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise PayloadTooLargeError("Request body exceeds maximum allowed size")
        return body
    raise ValueError("Unsupported request body type")


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        validate_object_safety(body, max_depth=MAX_JSON_DEPTH)
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        return body, raw
    raw = decode_raw_body(body)
    if not raw.strip():
        return {}, raw
    data = safe_json_loads(raw, max_depth=MAX_JSON_DEPTH)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    """已脱敏最小健康状态摘要（严禁泄露任何主密钥、租户密钥、路径或内部表数据）。"""
    _ = db_path, storage_dir
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "status": "ok",
    }
