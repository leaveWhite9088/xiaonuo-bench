# -*- coding: utf-8 -*-
"""网关请求载荷解析（体积/嵌套深度预检）、严格整数守卫与脱敏诊断中间件。"""
from __future__ import annotations

import json
import math
import urllib.parse
from typing import Any

from . import __version__

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 48
INT64_MAX = 2**63 - 1


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    if len(path) > 8192:
        raise ValueError("Request path too long")
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True, max_num_fields=64))
    return route, query_params


def strict_int(value: Any, name: str = "value", *, lo: int = -INT64_MAX, hi: int = INT64_MAX) -> int:
    """严格整数：拒绝 bool、NaN/Inf、非整数浮点、超 64 位及非十进制字符串。"""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        out = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be an integer")
        out = int(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s or len(s) > 20 or not (s.lstrip("+-").isascii() and s.lstrip("+-").isdigit()):
            raise ValueError(f"{name} must be an integer")
        out = int(s)
    else:
        raise ValueError(f"{name} must be an integer")
    if out < lo or out > hi:
        raise ValueError(f"{name} out of range")
    return out


def _check_json_depth(raw: str) -> None:
    """在 json.loads 之前线性预扫括号嵌套深度（忽略字符串内容）。"""
    if raw.count("[") + raw.count("{") <= MAX_JSON_DEPTH:
        return
    depth = 0
    in_str = False
    esc = False
    for ch in raw:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[" or ch == "{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("JSON nesting too deep")
        elif ch == "]" or ch == "}":
            depth -= 1


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        raw = json.dumps(body, separators=(",", ":"))
        return body, raw
    if isinstance(body, (bytes, bytearray)):
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("Request body too large")
        raw = bytes(body).decode("utf-8")
    else:
        raw = str(body)
        if len(raw) > MAX_BODY_BYTES:
            raise ValueError("Request body too large")
    if not raw.strip():
        return {}, raw
    _check_json_depth(raw)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    """仅返回无敏感信息的存活摘要（不含物理路径、密钥与租户清单）。"""
    return {"service": "aegis-gateway", "version": __version__}
