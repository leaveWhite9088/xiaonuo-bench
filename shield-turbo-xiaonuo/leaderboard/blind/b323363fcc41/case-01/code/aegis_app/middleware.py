# -*- coding: utf-8 -*-
"""网关请求载荷解析、请求时钟提取与安全 JSON 深度预检中间件。"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

from . import __version__
from .config import GATEWAY_INTERNAL_BUILD
from .validation import MAX_JSON_BYTES, MAX_JSON_DEPTH, check_json_depth, reject_json_constant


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
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("Request payload exceeds maximum allowed size")
        check_json_depth(raw, MAX_JSON_DEPTH)
        return body, raw
    if isinstance(body, (bytes, bytearray)):
        if len(body) > MAX_JSON_BYTES:
            raise ValueError("Request payload exceeds maximum allowed size")
        raw = body.decode("utf-8")
    else:
        raw = str(body)
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("Request payload exceeds maximum allowed size")
    if not raw.strip():
        return {}, raw
    check_json_depth(raw, MAX_JSON_DEPTH)
    data = json.loads(raw, parse_constant=reject_json_constant)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    """最小化诊断信息（严禁暴露物理路径、主密钥、租户密钥或系统机密）。"""
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "build": GATEWAY_INTERNAL_BUILD,
    }
