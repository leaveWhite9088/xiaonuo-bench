# -*- coding: utf-8 -*-
"""网关请求载荷解析（含前置 JSON 深度/元素预算扫描与禁用 NaN/Infinity）、请求时钟提取与脱敏诊断中间件。"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

from . import __version__
from ._runtime import (
    MAX_BODY_BYTES,
    MAX_JSON_DEPTH,
    MAX_JSON_KEYS_OR_ITEMS,
    precheck_json_complexity,
)


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    if not isinstance(path, str) or len(path) > 4096 or "\x00" in path:
        raise ValueError("Invalid or overly long request URI")
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


def _check_dict_depth_and_nan(obj: Any, depth: int = 1, counter: list[int] | None = None) -> None:
    if counter is None:
        counter = [0]
    if depth > MAX_JSON_DEPTH:
        raise ValueError(f"Object nesting depth exceeds limit {MAX_JSON_DEPTH}")
    if isinstance(obj, dict):
        counter[0] += len(obj)
        if counter[0] > MAX_JSON_KEYS_OR_ITEMS:
            raise ValueError("Object element count exceeds budget")
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("JSON object keys must be strings")
            _check_dict_depth_and_nan(v, depth + 1, counter)
    elif isinstance(obj, list):
        counter[0] += len(obj)
        if counter[0] > MAX_JSON_KEYS_OR_ITEMS:
            raise ValueError("Array element count exceeds budget")
        for item in obj:
            _check_dict_depth_and_nan(item, depth + 1, counter)
    elif isinstance(obj, float):
        if obj != obj or obj == float("inf") or obj == float("-inf"):
            raise ValueError("NaN or Infinity is forbidden in JSON payload")


def _reject_nan_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant {token!r} is forbidden")


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        _check_dict_depth_and_nan(body)
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        if len(raw) > MAX_BODY_BYTES:
            raise ValueError("Payload exceeds maximum byte budget")
        return body, raw
    if isinstance(body, bytes):
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("Payload exceeds maximum byte budget")
        try:
            raw = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Request body must be valid UTF-8") from exc
    elif isinstance(body, str):
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("Payload exceeds maximum byte budget")
        raw = body
    else:
        raise ValueError("Unsupported request body type")

    if not raw.strip():
        return {}, raw

    # 在调用 json.loads 前先执行单遍 O(N) 字符深度与元素数预检，免疫千层嵌套 RecursionError！
    precheck_json_complexity(raw)
    try:
        data = json.loads(raw, parse_constant=_reject_nan_constant)
    except RecursionError as exc:
        raise ValueError("JSON nesting depth exceeded") from exc
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(_db_path: str, _storage_dir: str) -> dict[str, Any]:
    """安全脱敏版状态摘要：严禁读取或返回物理路径、主签名密钥、Webhook 密钥或 system_secrets！"""
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "status": "ok",
    }
