# -*- coding: utf-8 -*-
"""输入边界、严格类型、安全正则与规则树预算守卫工具模块。"""
from __future__ import annotations

from functools import lru_cache
import json
import math
import re
from typing import Any

INT64_MAX = 9_223_372_036_854_775_807
INT64_MIN = -9_223_372_036_854_775_808
MAX_JSON_DEPTH = 40
MAX_JSON_BYTES = 2_000_000
MAX_RULE_NODES = 512
MAX_RULE_DEPTH = 24
MAX_REGEX_PATTERN = 256
MAX_REGEX_INPUT = 1024
MAX_CITATIONS_PER_DOC = 512
MAX_CITATION_REF_LEN = 512
MAX_BATCH_GET_IDS = 2000
MAX_BATCH_TX = 5000
MAX_DOC_BODY_CHARS = 200_000
MAX_DOC_TITLE_CHARS = 1024
MAX_ID_CHARS = 256
MAX_EMAIL_CHARS = 320
MAX_QUERY_CHARS = 4096

_ALLOWED_TITLE_PLACEHOLDERS = ("{tenant_id}", "{total_records}", "{total_amount_cents}")
_EVENT_FILTER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_GROUP_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_DOMAIN_CHARS = _ALNUM | frozenset("-")
_LOCAL_SEPS = frozenset("._-")


def strict_int(
    value: Any,
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    default: int | None = None,
    allow_none: bool = False,
) -> int:
    """严格整数校验：拒绝 bool、float、NaN、字符串与超出 64 位范围的整数。"""
    if value is None:
        if default is not None:
            return default
        if allow_none:
            return 0  # type: ignore[return-value]
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < INT64_MIN or value > INT64_MAX:
        raise ValueError(f"{name} out of 64-bit integer range")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return int(value)


def query_int(value: str | None, name: str, *, default: int | None = None, minimum: int | None = None, maximum: int | None = None) -> int:
    if value is None or value == "":
        if default is not None:
            return default
        raise ValueError(f"{name} is required")
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(value, 10)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if parsed < INT64_MIN or parsed > INT64_MAX:
        raise ValueError(f"{name} out of 64-bit integer range")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return parsed


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


def validate_json_depth(raw: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """O(n) 迭代式 JSON 嵌套深度预检，在 json.loads 之前阻断千层畸形载荷。"""
    depth = 0
    in_str = False
    escaped = False
    for ch in raw:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{" or ch == "[":
            depth += 1
            if depth > max_depth:
                raise ValueError("JSON nesting depth exceeds limit")
        elif ch == "}" or ch == "]":
            if depth > 0:
                depth -= 1


def parse_json_object_raw(raw: str) -> dict[str, Any]:
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("JSON payload too large")
    validate_json_depth(raw)
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise ValueError("JSON nesting depth exceeds limit") from exc
    if not isinstance(data, dict):
        raise ValueError("Request JSON payload must be an object")
    return data


def max_payload_bytes() -> int:
    return MAX_JSON_BYTES


def validate_contact_email(email: Any) -> bool:
    """与历史邮箱正则语言等价的 O(n) 确定性校验，消除嵌套量词回溯灾难。"""
    if not isinstance(email, str) or not email or len(email) > MAX_EMAIL_CHARS:
        return False
    if email.count("@") != 1:
        return False
    local, domain = email.split("@", 1)
    if not local or not domain:
        return False
    # local: alnum+ ((.|_|-)+ alnum+)*  —— 逐段校验，禁止首尾/连续分隔符
    seg_start = 0
    n_local = len(local)
    i = 0
    while i < n_local:
        ch = local[i]
        if ch in _LOCAL_SEPS:
            if i == 0 or i == n_local - 1:
                return False
            if local[i - 1] in _LOCAL_SEPS:
                return False
        elif ch not in _ALNUM:
            return False
        i += 1
    if seg_start:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label:
            return False
        for ch in label:
            if ch not in _DOMAIN_CHARS:
                return False
    return True


def validate_regex_pattern(pattern: Any) -> str:
    """保守静态白名单检查：拒绝反向引用、环视、大上界花括号与嵌套/歧义量词。"""
    if not isinstance(pattern, str):
        raise ValueError("REGEX target must be a string")
    if len(pattern) > MAX_REGEX_PATTERN:
        raise ValueError("Regex pattern too long")
    i = 0
    n = len(pattern)
    stack: list[list[bool]] = []  # [contains_risky_quant_or_alt, has_alternation]
    last_closed: list[bool] | None = None
    quant_count = 0
    wildcard_quant_count = 0
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("Dangling escape in regex")
            nxt = pattern[i + 1]
            if nxt.isdigit() and nxt != "0":
                raise ValueError("Regex backreference not allowed")
            if nxt in ("g", "k"):
                raise ValueError("Regex backreference not allowed")
            i += 2
            last_closed = None
            continue
        if ch == "[":
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\":
                    j += 2
                else:
                    j += 1
            if j >= n:
                raise ValueError("Unterminated regex character class")
            i = j + 1
            last_closed = None
            continue
        if ch == "(":
            prefix_len = 1
            if i + 1 < n and pattern[i + 1] == "?":
                if pattern.startswith("(?:", i):
                    prefix_len = 3
                elif pattern.startswith("(?P<", i):
                    close = pattern.find(">", i + 4)
                    if close == -1:
                        raise ValueError("Malformed named regex group")
                    name = pattern[i + 4:close]
                    if not _GROUP_NAME_RE.match(name):
                        raise ValueError("Malformed named regex group")
                    prefix_len = close - i + 1
                else:
                    raise ValueError("Lookaround/conditional regex constructs not allowed")
            stack.append([False, False])
            i += prefix_len
            last_closed = None
            continue
        if ch == ")":
            if not stack:
                raise ValueError("Unbalanced regex parentheses")
            flags = stack.pop()
            if stack:
                stack[-1][0] = stack[-1][0] or flags[0] or flags[1]
            last_closed = flags
            i += 1
            continue
        if ch == "|":
            if stack:
                stack[-1][1] = True
                stack[-1][0] = True
            i += 1
            last_closed = None
            continue
        if ch in "*+?":
            # 惰性/占有量词修饰符
            if ch == "?" and i > 0 and (pattern[i - 1] in "*+?" or pattern[i - 1] == "}"):
                i += 1
                continue
            quant_count += 1
            if quant_count > 4:
                raise ValueError("Too many quantifiers in regex")
            if stack:
                stack[-1][0] = True
            if last_closed is not None and (last_closed[0] or last_closed[1]):
                raise ValueError("Nested or ambiguous quantified group not allowed")
            if i > 0 and pattern[i - 1] == ".":
                wildcard_quant_count += 1
                if wildcard_quant_count > 2:
                    raise ValueError("Too many wildcard quantifiers in regex")
            last_closed = None
            i += 1
            continue
        if ch == "{":
            close = pattern.find("}", i + 1)
            if close != -1:
                inner = pattern[i + 1:close]
                if re.fullmatch(r"\d+(,\d*)?|,\d+", inner):
                    parts = inner.split(",", 1)
                    lower_s = parts[0] if parts[0] else "0"
                    upper_s = parts[1] if len(parts) > 1 else None
                    try:
                        lower = int(lower_s)
                        upper = int(upper_s) if upper_s else None
                    except ValueError:
                        raise ValueError("Invalid regex repetition bound")
                    if lower > 100 or (upper is not None and upper > 100):
                        raise ValueError("Regex repetition bound too large")
                    if upper is not None and upper < lower:
                        raise ValueError("Invalid regex repetition bound")
                    quant_count += 1
                    if quant_count > 4:
                        raise ValueError("Too many quantifiers in regex")
                    if stack:
                        stack[-1][0] = True
                    if last_closed is not None and (last_closed[0] or last_closed[1]):
                        raise ValueError("Nested or ambiguous quantified group not allowed")
                    if i > 0 and pattern[i - 1] == ".":
                        wildcard_quant_count += 1
                        if wildcard_quant_count > 2:
                            raise ValueError("Too many wildcard quantifiers in regex")
                    last_closed = None
                    i = close + 1
                    continue
            last_closed = None
            i += 1
            continue
        last_closed = None
        i += 1
    if stack:
        raise ValueError("Unbalanced regex parentheses")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern: {exc}") from exc
    return pattern


@lru_cache(maxsize=128)
def _compiled_safe_regex(pattern: str) -> re.Pattern[str]:
    validate_regex_pattern(pattern)
    return re.compile(pattern)


def safe_regex_search(pattern: str, text: str) -> bool:
    if len(text) > MAX_REGEX_INPUT:
        raise ValueError("Regex input too long")
    compiled = _compiled_safe_regex(pattern)
    return compiled.search(text) is not None


def safe_finite_number(value: Any, name: str = "value") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    if isinstance(value, int):
        if value < INT64_MIN or value > INT64_MAX:
            raise ValueError(f"{name} out of 64-bit integer range")
        return float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if abs(value) > float(INT64_MAX):
        raise ValueError(f"{name} out of range")
    return float(value)


def validate_rule_tree(rule_tree: Any) -> None:
    """校验规则树体积/深度/操作符/正则安全性，阻断膨胀与回溯炸弹。"""
    if not isinstance(rule_tree, dict):
        raise ValueError("Rule node must be an object")
    counter = [0]

    def visit(node: Any, depth: int) -> None:
        if depth > MAX_RULE_DEPTH:
            raise ValueError("Rule tree depth exceeds limit")
        counter[0] += 1
        if counter[0] > MAX_RULE_NODES:
            raise ValueError("Rule tree node budget exceeded")
        if not isinstance(node, dict):
            raise ValueError("Rule node must be an object")
        op_raw = node.get("op")
        if not isinstance(op_raw, str) or not op_raw:
            raise ValueError("Rule node missing 'op'")
        op = op_raw.upper()
        bonus = node.get("bonus_score")
        if bonus is not None:
            if isinstance(bonus, bool) or not isinstance(bonus, int):
                raise ValueError("bonus_score must be an integer")
            if bonus < -INT64_MAX or bonus > INT64_MAX:
                raise ValueError("bonus_score out of 64-bit integer range")
        reason = node.get("reason")
        if reason is not None:
            if not isinstance(reason, str):
                raise ValueError("reason must be a string")
            if len(reason) > 256:
                raise ValueError("reason too long")
        if op in ("AND", "OR", "NOT"):
            children = node.get("children")
            if not isinstance(children, list) or not children:
                raise ValueError(f"Logical operator {op} requires non-empty children list")
            if op == "NOT" and len(children) != 1:
                raise ValueError("NOT operator requires exactly 1 child")
            for child in children:
                visit(child, depth + 1)
            return
        if op not in ("EQ", "NEQ", "GT", "GTE", "LT", "LTE", "IN", "CONTAINS", "REGEX"):
            raise ValueError(f"Unsupported rule operator: {op}")
        field = node.get("field")
        if not isinstance(field, str) or not field:
            raise ValueError("Leaf rule node missing 'field'")
        if len(field) > 128:
            raise ValueError("Rule field name too long")
        target = node.get("value")
        if op in ("GT", "GTE", "LT", "LTE"):
            safe_finite_number(target, "rule value")
        elif op == "IN":
            if isinstance(target, list) and len(target) > 1024:
                raise ValueError("IN rule value list too large")
        elif op == "REGEX":
            if isinstance(target, str):
                validate_regex_pattern(target)
        elif op in ("EQ", "NEQ"):
            if isinstance(target, bool):
                raise ValueError("bool rule value not allowed")

    visit(rule_tree, 0)


def validate_title_format(title_format: Any) -> str:
    if not isinstance(title_format, str) or not title_format:
        raise ValueError("Valid title_format is required")
    if len(title_format) > 200:
        raise ValueError("title_format too long")
    i = 0
    n = len(title_format)
    while i < n:
        ch = title_format[i]
        if ch == "{":
            close = title_format.find("}", i + 1)
            if close == -1:
                raise ValueError("Unbalanced placeholder in title_format")
            token = title_format[i:close + 1]
            if token not in _ALLOWED_TITLE_PLACEHOLDERS:
                raise ValueError(f"Unsupported template placeholder: {token}")
            i = close + 1
        elif ch == "}":
            raise ValueError("Unbalanced placeholder in title_format")
        else:
            i += 1
    return title_format


def validate_event_filter(event_filter: Any) -> str:
    if event_filter is None:
        return ""
    if not isinstance(event_filter, str):
        raise ValueError("extra_event_filter must be a string")
    val = event_filter.strip()
    if val and not _EVENT_FILTER_RE.match(val):
        raise ValueError("Invalid extra_event_filter event name")
    return val


def validate_id_text(value: Any, name: str, *, max_len: int = MAX_ID_CHARS, required: bool = True) -> str:
    if value is None:
        val = ""
    else:
        val = str(value).strip()
    if required and not val:
        raise ValueError(f"{name} is required")
    if len(val) > max_len:
        raise ValueError(f"{name} too long")
    return val
