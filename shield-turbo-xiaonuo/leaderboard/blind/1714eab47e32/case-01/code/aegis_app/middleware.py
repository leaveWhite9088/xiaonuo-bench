# -*- coding: utf-8 -*-
"""网关请求载荷解析、JSON 预检深度熔断与请求时钟提取中间件。"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

from . import __version__
from .config import GATEWAY_INTERNAL_BUILD

MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
MAX_JSON_NESTING_DEPTH = 32


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _precheck_json_depth(raw: str, max_depth: int = MAX_JSON_NESTING_DEPTH) -> None:
    """在 json.loads 之前线性扫描嵌套深度，毫秒级拦截千层畸形 JSON 栈溢出炸弹。"""
    depth = 0
    in_string = False
    escape = False
    for ch in raw:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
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


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_JSON_BODY_BYTES:
            raise ValueError("Request JSON payload too large")
        _precheck_json_depth(raw)
        return body, raw
    if isinstance(body, bytes):
        if len(body) > MAX_JSON_BODY_BYTES:
            raise ValueError("Request JSON payload too large")
        raw = body.decode("utf-8")
    else:
        raw = str(body)
        if len(raw.encode("utf-8")) > MAX_JSON_BODY_BYTES:
            raise ValueError("Request JSON payload too large")
    if not raw.strip():
        return {}, raw
    _precheck_json_depth(raw)
    data = json.loads(raw, parse_constant=_reject_non_finite_constant)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    """仅返回脱敏后的基础服务元信息，绝不暴露路径、主密钥或租户凭证。"""
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "build": GATEWAY_INTERNAL_BUILD,
    }
