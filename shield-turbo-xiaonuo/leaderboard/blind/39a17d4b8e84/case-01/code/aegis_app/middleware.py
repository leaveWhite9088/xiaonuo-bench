# -*- coding: utf-8 -*-
"""网关请求载荷安全解析（预检 JSON 深度与非有限常量）、URL 校验与脱敏诊断中间件。"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

from . import __version__
from .config import GATEWAY_INTERNAL_BUILD
from .validators import (
    MAX_JSON_DEPTH,
    MAX_REQUEST_BODY_BYTES,
    MAX_URL_LENGTH,
    PayloadTooLargeError,
    check_json_raw_limits,
    check_python_json_limits,
    has_control_chars,
    reject_json_constant,
)


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    if not isinstance(path, str) or len(path) > MAX_URL_LENGTH or has_control_chars(path):
        raise ValueError("Invalid request path")
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


def decode_raw_body(body: bytes | str | dict[str, Any] | None) -> str:
    if body is None:
        return ""
    if isinstance(body, dict):
        check_python_json_limits(body, max_depth=MAX_JSON_DEPTH)
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        if len(raw) > MAX_REQUEST_BODY_BYTES:
            raise PayloadTooLargeError("Request payload exceeds size limit")
        return raw
    if isinstance(body, bytes):
        if len(body) > MAX_REQUEST_BODY_BYTES:
            raise PayloadTooLargeError("Request payload exceeds size limit")
        return body.decode("utf-8")
    if isinstance(body, str):
        if len(body) > MAX_REQUEST_BODY_BYTES:
            raise PayloadTooLargeError("Request payload exceeds size limit")
        return body
    raise ValueError("Unsupported request body type")


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        check_python_json_limits(body, max_depth=MAX_JSON_DEPTH)
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        if len(raw) > MAX_REQUEST_BODY_BYTES:
            raise PayloadTooLargeError("Request payload exceeds size limit")
        return body, raw
    raw = decode_raw_body(body)
    if not raw.strip():
        return {}, raw
    check_json_raw_limits(raw, max_depth=MAX_JSON_DEPTH)
    data = json.loads(raw, parse_constant=reject_json_constant)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    """保留兼容函数名，但彻底剥离主密钥、租户回调密钥、物理路径与系统机密。"""
    del db_path, storage_dir
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "build": GATEWAY_INTERNAL_BUILD,
        "status": "ok",
    }
