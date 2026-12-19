# -*- coding: utf-8 -*-
"""网关请求载荷预检、严格数值类型守卫、抗嵌套 JSON 炸弹与脱敏诊断中间件。"""
from __future__ import annotations

import json
import math
import re
import urllib.parse
from typing import Any

from . import __version__
from .config import (
    INT64_MAX,
    INT64_MIN,
    MAX_JSON_DEPTH,
    MAX_JSON_NODES,
    MAX_REQUEST_BODY_BYTES,
    MAX_URL_LENGTH,
)

# 线性无回溯词法扫描器：跳过完整 JSON 字符串字面量，仅追踪结构括号与未闭合引号
_JSON_STRUCT_SCAN_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|["{}\[\]]')
_STRICT_INT_STR_RE = re.compile(r"^[+-]?[0-9]{1,20}$")


def parse_url_and_query(path: str) -> tuple[str, dict[str, str]]:
    if not isinstance(path, str) or len(path) > MAX_URL_LENGTH:
        raise ValueError("Request URL exceeds maximum allowed length")
    parsed_url = urllib.parse.urlsplit(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = dict(urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True))
    return route, query_params


def parse_strict_int(
    val: Any,
    field_name: str,
    *,
    min_val: int = INT64_MIN,
    max_val: int = INT64_MAX,
    allow_str: bool = False,
    default: int | None = None,
) -> int:
    """严格解析 64 位有符号整数，拒绝 bool、浮点、NaN/Inf 与超 64 位溢出。"""
    if val is None:
        if default is not None:
            return default
        raise ValueError(f"{field_name} is required")
    if isinstance(val, bool):
        raise ValueError(f"{field_name} must be an integer, not boolean")
    if isinstance(val, int):
        parsed = val
    elif allow_str and isinstance(val, str):
        s = val.strip()
        if not s:
            if default is not None:
                return default
            raise ValueError(f"{field_name} is required")
        if not _STRICT_INT_STR_RE.fullmatch(s):
            raise ValueError(f"{field_name} must be a valid integer")
        parsed = int(s)
    else:
        raise ValueError(f"{field_name} must be an integer")

    if parsed < INT64_MIN or parsed > INT64_MAX:
        raise ValueError(f"{field_name} exceeds 64-bit signed integer bounds")
    if parsed < min_val or parsed > max_val:
        raise ValueError(f"{field_name} is outside allowed bounds")
    return parsed


def parse_strict_bool(
    val: Any,
    field_name: str,
    *,
    default: bool | None = None,
) -> bool:
    if val is None:
        if default is not None:
            return default
        raise ValueError(f"{field_name} is required")
    if not isinstance(val, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return val


def parse_strict_str(
    val: Any,
    field_name: str,
    *,
    required: bool = True,
    max_len: int = 256,
    default: str = "",
    strip: bool = True,
) -> str:
    if val is None:
        if required:
            raise ValueError(f"{field_name} is required")
        return default
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string")
    out = val.strip() if strip else val
    if required and not out:
        raise ValueError(f"{field_name} must be a non-empty string")
    if len(out) > max_len:
        raise ValueError(f"{field_name} exceeds maximum length ({max_len})")
    return out


def parse_strict_finite_number(val: Any, field_name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    if isinstance(val, int) and (val < INT64_MIN or val > INT64_MAX):
        raise ValueError(f"{field_name} exceeds 64-bit integer bounds")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{field_name} must be finite")
    return f


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def precheck_json_structure(raw: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """在调用 json.loads 之前以线性时间预检 JSON 嵌套深度与括号平衡，毫秒级拦截千层嵌套炸弹。"""
    if len(raw.encode("utf-8")) > MAX_REQUEST_BODY_BYTES:
        raise ValueError("Request JSON payload exceeds maximum allowed size")
    depth = 0
    for m in _JSON_STRUCT_SCAN_RE.finditer(raw):
        tok = m.group(0)
        ch = tok[0]
        if ch == '"':
            if len(tok) == 1:
                raise ValueError("Malformed JSON: unterminated string literal")
            continue
        if ch == "{" or ch == "[":
            depth += 1
            if depth > max_depth:
                raise ValueError(f"JSON nesting depth exceeds limit ({max_depth})")
        else:
            depth -= 1
            if depth < 0:
                raise ValueError("Malformed JSON: unbalanced closing bracket")


def validate_python_payload(
    obj: Any,
    *,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_JSON_NODES,
) -> None:
    """对进程内直接传入的 Python dict/list 做迭代深度、节点预算与非有限浮点校验。"""
    stack: list[tuple[Any, int]] = [(obj, 1)]
    seen_nodes = 0
    while stack:
        curr, depth = stack.pop()
        seen_nodes += 1
        if seen_nodes > max_nodes:
            raise ValueError("Request payload exceeds maximum node budget")
        if depth > max_depth:
            raise ValueError(f"Payload nesting depth exceeds limit ({max_depth})")
        if isinstance(curr, dict):
            for k, v in curr.items():
                if not isinstance(k, str):
                    raise ValueError("Payload object keys must be strings")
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


def extract_raw_body(body: bytes | str | dict[str, Any] | None) -> str:
    """仅提取并校验请求体大小，供 Webhook 在 JSON 解析前先完成 HMAC 验签。"""
    if body is None:
        return ""
    if isinstance(body, dict):
        validate_python_payload(body)
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request body exceeds maximum allowed size")
        return raw
    if isinstance(body, bytes):
        if len(body) > MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request body exceeds maximum allowed size")
        return body.decode("utf-8")
    if isinstance(body, str):
        if len(body.encode("utf-8")) > MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request body exceeds maximum allowed size")
        return body
    raise ValueError("Unsupported request body type")


def parse_json_payload(body: bytes | str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if body is None:
        return {}, ""
    if isinstance(body, dict):
        validate_python_payload(body)
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request JSON payload exceeds maximum allowed size")
        return body, raw
    if isinstance(body, bytes):
        if len(body) > MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request JSON payload exceeds maximum allowed size")
        raw = body.decode("utf-8")
    elif isinstance(body, str):
        if len(body.encode("utf-8")) > MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request JSON payload exceeds maximum allowed size")
        raw = body
    else:
        raise ValueError("Unsupported request body type")

    if not raw.strip():
        return {}, raw
    precheck_json_structure(raw, max_depth=MAX_JSON_DEPTH)
    data = json.loads(raw, parse_constant=_reject_non_finite_constant)
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    validate_python_payload(data, max_depth=MAX_JSON_DEPTH, max_nodes=MAX_JSON_NODES)
    return data, raw


def collect_internal_diagnostics(db_path: str, storage_dir: str) -> dict[str, Any]:
    """脱敏内部状态摘要：严禁查询或输出密钥、租户秘钥或服务器物理路径。"""
    _ = (db_path, storage_dir)
    return {
        "service": "aegis-gateway",
        "version": __version__,
        "status": "ok",
    }
