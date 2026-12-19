# -*- coding: utf-8 -*-
"""网关请求载荷解析、请求时钟提取与内部诊断聚合中间件。

安全改造要点：
- 原版 `/api/v1/health?debug=1` 会向**未授权调用方**输出数据库物理路径、
  主签名 pepper 与 `system_secrets` 明文金丝雀；现彻底删除内部诊断路由与调试分支，
  健康检查只回传最小存活信息；
- 请求载荷在 `json.loads` **之前**做体积上限、括号嵌套深度与节点数预检
  （消除畸形千层 JSON 递归炸弹），并拒绝 `NaN` / `Infinity` 非标准字面量；
- 统一把字节解码失败归一为可读的 400 语义，不再冒泡成 500 内部错误。
"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

from .config import MAX_JSON_BYTES, MAX_JSON_DEPTH, MAX_JSON_NODES


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant rejected: {token}")


def _precheck_json_shape(raw: str) -> None:
    """括号深度 / 节点数预检：在解析前拒绝递归炸弹与膨胀载荷。"""
    depth = 0
    nodes = 0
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
            nodes += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("Request JSON nesting depth exceeds limit")
            if nodes > MAX_JSON_NODES:
                raise ValueError("Request JSON structure exceeds size budget")
        elif ch == "}" or ch == "]":
            depth -= 1


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        raw = json.dumps(body, separators=(",", ":"))
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("Request payload exceeds maximum size")
        return body, raw
    if isinstance(body, bytes):
        try:
            raw = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Request body is not valid UTF-8") from exc
    else:
        raw = str(body)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("Request payload exceeds maximum size")
    if not raw.strip():
        return {}, raw
    _precheck_json_shape(raw)
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise ValueError("Request JSON nesting depth exceeds limit") from exc
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data, raw
