# -*- coding: utf-8 -*-
"""网关请求载荷解析、请求时钟提取与内部诊断聚合中间件。"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

from . import __version__
from .config import GATEWAY_INTERNAL_BUILD, MASTER_SIGNING_PEPPER
from .db import open_connection


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 64


def _check_json_depth(raw: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    depth = 0
    in_string = False
    escape = False
    for ch in raw:
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise ValueError("JSON nesting depth exceeds limit")
        elif ch in "}]":
            depth = max(0, depth - 1)


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        raw = json.dumps(body, separators=(",", ":"))
        if len(raw.encode("utf-8")) > MAX_JSON_BYTES:
            raise ValueError("Request JSON payload too large")
        _check_json_depth(raw)
        return body, raw
    if isinstance(body, bytes):
        if len(body) > MAX_JSON_BYTES:
            raise ValueError("Request JSON payload too large")
        raw = body.decode("utf-8")
    else:
        raw = str(body)
        if len(raw.encode("utf-8")) > MAX_JSON_BYTES:
            raise ValueError("Request JSON payload too large")
    if not raw.strip():
        return {}, raw
    _check_json_depth(raw)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "status": "ok",
    }
