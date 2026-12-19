# -*- coding: utf-8 -*-
"""严格类型守卫、整数边界校验、JSON 嵌套深度预检与安全正则验证工具模块。"""
from __future__ import annotations

import math
import re
from typing import Any

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_RULE_DEPTH = 16
MAX_RULE_NODES = 128
MAX_RULE_CHILDREN = 64
MAX_REGEX_LEN = 128
MAX_REGEX_INPUT_LEN = 1024
MAX_REGEX_QUANTIFIER = 64
MAX_CITATIONS_PER_DOC = 500
MAX_CITATION_REF_LEN = 128
MAX_BATCH_GET_DOCS = 200
MAX_BATCH_EVAL_TX = 5000

_QUANTIFIER_BOUND_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")
_BACKREF_OR_LOOKAROUND_RE = re.compile(r"\\[1-9]|\(\?(?:=|!|<=|<!)")
_NESTED_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d+,?\d*\})(?:[^()\\]|\\.)*\)(?:[+*]|\{\d+,?\d*\})")
_ALT_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*\|(?:[^()\\]|\\.)*\)(?:[+*]|\{\d+,?\d*\})")

_EMAIL_LOCAL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_EMAIL_DOMAIN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")


def parse_strict_int(value: Any, name: str = "value", *, min_val: int | None = None, max_val: int | None = None) -> int:
    """严格解析 64 位有符号整数，拒绝 bool、浮点、NaN、Inf 与越界大整数。"""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not bool")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} must be a valid integer")
        if s[0] in ("+", "-"):
            digits = s[1:]
        else:
            digits = s
        if not digits.isascii() or not digits.isdigit():
            raise ValueError(f"{name} must be a valid integer")
        if len(digits) > 20:
            raise ValueError(f"{name} exceeds 64-bit integer range")
        result = int(s)
    else:
        raise ValueError(f"{name} must be an integer")

    if result < INT64_MIN or result > INT64_MAX:
        raise ValueError(f"{name} exceeds 64-bit integer range")
    if min_val is not None and result < min_val:
        raise ValueError(f"{name} must be >= {min_val}")
    if max_val is not None and result > max_val:
        raise ValueError(f"{name} must be <= {max_val}")
    return result


def parse_strict_number(value: Any, name: str = "value") -> float | int:
    """严格解析有限数值，拒绝 bool、NaN、Inf 与超大整数。"""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, not bool")
    if isinstance(value, int):
        if value < INT64_MIN or value > INT64_MAX:
            raise ValueError(f"{name} exceeds 64-bit integer range")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s or len(s) > 64:
            raise ValueError(f"{name} must be a valid number")
        try:
            num = float(s)
        except ValueError as exc:
            raise ValueError(f"{name} must be a valid number") from exc
        if not math.isfinite(num):
            raise ValueError(f"{name} must be finite")
        return num
    raise ValueError(f"{name} must be a number")


def check_json_depth(raw: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """在 json.loads 之前线性预检原始 JSON 嵌套深度，防止千层嵌套栈溢出。"""
    depth = 0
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
            if depth > max_depth:
                raise ValueError(f"JSON nesting depth exceeds maximum of {max_depth}")
        elif ch == "}" or ch == "]":
            if depth > 0:
                depth -= 1


def reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {token}")


def validate_contact_email_linear(email: str) -> bool:
    """线性时间 O(n) 校验合作方联系邮箱格式，彻底消除 ReDoS 回溯风险。"""
    if not isinstance(email, str):
        return False
    n = len(email)
    if n < 5 or n > 254:
        return False
    at_idx = email.find("@")
    if at_idx <= 0 or at_idx != email.rfind("@"):
        return False
    local = email[:at_idx]
    domain = email[at_idx + 1:]
    if len(local) > 64 or not domain or len(domain) > 253:
        return False

    # local: [alnum]+([._-][alnum]+)*
    if not local[0].isascii() or not local[0].isalnum():
        return False
    if not local[-1].isascii() or not local[-1].isalnum():
        return False
    prev_sep = False
    for ch in local:
        if ch not in _EMAIL_LOCAL_CHARS:
            return False
        if ch in "._-":
            if prev_sep:
                return False
            prev_sep = True
        else:
            prev_sep = False

    # domain: label(.label)+
    if "." not in domain or domain[0] == "." or domain[-1] == ".":
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for lbl in labels:
        if not lbl or len(lbl) > 63:
            return False
        for ch in lbl:
            if ch not in _EMAIL_DOMAIN_CHARS:
                return False
    return True


def validate_safe_regex(pattern: str) -> re.Pattern[str]:
    """校验用户自定义正则表达式，阻断嵌套量词、大花括号上界、反向引用与环视炸弹。"""
    if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_REGEX_LEN:
        raise ValueError(f"Regex pattern must be 1..{MAX_REGEX_LEN} characters")
    if _BACKREF_OR_LOOKAROUND_RE.search(pattern):
        raise ValueError("Regex backreferences and lookarounds are not permitted")
    for m in _QUANTIFIER_BOUND_RE.finditer(pattern):
        low_s, high_s = m.group(1), m.group(2)
        if len(low_s) > 4 or (high_s and len(high_s) > 4):
            raise ValueError("Regex quantifier bound exceeds limit")
        low = int(low_s)
        if low > MAX_REGEX_QUANTIFIER:
            raise ValueError(f"Regex quantifier bound exceeds {MAX_REGEX_QUANTIFIER}")
        if high_s:
            high = int(high_s)
            if high > MAX_REGEX_QUANTIFIER or high < low:
                raise ValueError(f"Regex quantifier bound exceeds {MAX_REGEX_QUANTIFIER}")
    if _NESTED_QUANTIFIER_RE.search(pattern) or _ALT_QUANTIFIER_RE.search(pattern):
        raise ValueError("Potentially unsafe nested or alternating quantifier in regex")
    # 检测连续量词如 a++ / a** / a+?+
    if re.search(r"(?:[+*]|\{\d+,?\d*\})\s*[+*?]", pattern):
        # 允许非贪婪修饰符 *? +?，但拒绝 ++ ** *+ +*
        if re.search(r"(?:[+*]|\{\d+,?\d*\})[+*]", pattern):
            raise ValueError("Consecutive quantifiers are not permitted in regex")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern: {exc}") from exc
