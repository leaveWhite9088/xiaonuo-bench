# -*- coding: utf-8 -*-
"""严格输入类型校验、抗 ReDoS 静态正则分析、JSON 深度预检与安全文件名守卫。"""
from __future__ import annotations

from collections import OrderedDict
import math
import re
import threading
from typing import Any
import urllib.parse

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1

MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
MAX_JSON_DEPTH = 24
MAX_URL_LENGTH = 8192

MAX_RULE_DEPTH = 10
MAX_RULE_NODES = 128
MAX_RULE_CHILDREN = 16
MAX_RULE_IN_LIST = 64
MAX_RULE_REGEX_LEN = 64
MAX_RULE_REGEX_INPUT_LEN = 256
MAX_RULE_CONTAINS_LEN = 256
MAX_RULE_CONTAINS_INPUT_LEN = 4096
MAX_RULE_NUMBER_ABS = 10**18
MAX_RULE_BONUS = 200

MAX_DOC_BODY_LEN = 500_000
MAX_DOC_TITLE_LEN = 512
MAX_CITATIONS_PER_UPSERT = 200
MAX_TOTAL_CITATIONS_PER_DOC = 5000
MAX_CITATION_LEN = 128

MAX_BATCH_SIZE = 2000
MAX_BATCH_GET_IDS = 200
MAX_SEARCH_QUERY_LEN = 1024
MAX_SEARCH_QUERY_TERMS = 64
MAX_SEARCH_LIMIT = 5000
MAX_SEARCH_OFFSET = 1_000_000

MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024

ALLOWED_RULE_OPS = frozenset(
    {"AND", "OR", "NOT", "EQ", "NEQ", "GT", "GTE", "LT", "LTE", "IN", "CONTAINS", "REGEX"}
)
ALLOWED_TX_FIELDS = frozenset(
    {"tx_id", "account_id", "counterparty_id", "amount_cents", "currency", "channel", "contact_email", "ts"}
)
ALLOWED_TITLE_PLACEHOLDERS = ("{tenant_id}", "{total_records}", "{total_amount_cents}")

_JSON_STRUCT_RE = re.compile(r'\\.|["{}\[\]]')
_SAFE_META_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_SNAPSHOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.json$")
_SAFE_EVENT_FILTER_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_SAFE_TEMPLATE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DECIMAL_INT_RE = re.compile(r"^-?[0-9]{1,20}$")
_BRACE_QUANT_RE = re.compile(r"^\{([0-9]+)(?:,([0-9]*))?\}")
_TITLE_PLACEHOLDER_RE = re.compile(r"\{(?:tenant_id|total_records|total_amount_cents)\}")

_EMAIL_LOCAL_SEPS = frozenset("._-")

_REGEX_CACHE_MAX = 128
_regex_cache_lock = threading.Lock()
_regex_cache: OrderedDict[str, re.Pattern[str]] = OrderedDict()


class ConflictError(Exception):
    """业务状态冲突异常（映射到 HTTP 409）。"""


class PayloadTooLargeError(Exception):
    """请求体超限异常（映射到 HTTP 413）。"""


def has_control_chars(value: str, *, allow_whitespace: bool = False) -> bool:
    for ch in value:
        code = ord(ch)
        if code == 0:
            return True
        if code < 32 or code == 127:
            if allow_whitespace and ch in ("\t", "\n", "\r"):
                continue
            return True
    return False


def parse_strict_int(
    value: Any,
    field: str,
    *,
    default: int | None = None,
    min_val: int = INT64_MIN,
    max_val: int = INT64_MAX,
) -> int:
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"{field} must be an integer")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be a strict integer")
    if value < INT64_MIN or value > INT64_MAX or value < min_val or value > max_val:
        raise ValueError(f"{field} is out of allowed integer range")
    return int(value)


def parse_query_int(
    raw: str | None,
    field: str,
    *,
    default: int | None = None,
    min_val: int = INT64_MIN,
    max_val: int = INT64_MAX,
) -> int | None:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str) or not _DECIMAL_INT_RE.match(raw):
        raise ValueError(f"Query parameter {field} must be a valid integer")
    val = int(raw, 10)
    if val < INT64_MIN or val > INT64_MAX or val < min_val or val > max_val:
        raise ValueError(f"Query parameter {field} is out of allowed integer range")
    return val


def parse_strict_bool(value: Any, field: str, *, default: bool | None = None) -> bool:
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"{field} must be a boolean")
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return value


def parse_strict_str(
    value: Any,
    field: str,
    *,
    default: str | None = None,
    allow_empty: bool = False,
    strip: bool = True,
    max_len: int = 128,
    allow_whitespace: bool = False,
) -> str:
    if value is None:
        if default is not None:
            return default
        if allow_empty:
            return ""
        raise ValueError(f"{field} must be a string")
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    res = value.strip() if strip else value
    if not allow_empty and not res:
        raise ValueError(f"{field} is required")
    if len(res) > max_len:
        raise ValueError(f"{field} exceeds maximum length")
    if has_control_chars(res, allow_whitespace=allow_whitespace):
        raise ValueError(f"{field} contains forbidden control characters")
    return res


def validate_tenant_id_format(tenant_id: str) -> bool:
    return bool(isinstance(tenant_id, str) and _SAFE_TENANT_ID_RE.match(tenant_id))


def reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


def check_json_raw_limits(raw: str, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    if len(raw) > MAX_REQUEST_BODY_BYTES:
        raise PayloadTooLargeError("Request payload exceeds size limit")
    in_str = False
    depth = 0
    for match in _JSON_STRUCT_RE.finditer(raw):
        tok = match.group(0)
        if in_str:
            if tok == '"':
                in_str = False
        else:
            if tok == '"':
                in_str = True
            elif tok == "{" or tok == "[":
                depth += 1
                if depth > max_depth:
                    raise ValueError("JSON nesting depth exceeds maximum limit")
            elif tok == "}" or tok == "]":
                depth -= 1
                if depth < 0:
                    raise ValueError("Malformed JSON structure")


def check_python_json_limits(obj: Any, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """对直接传入的 Python dict/list 对象执行非递归深度、环路与 NaN/Inf/超大整数校验。"""
    stack: list[tuple[Any, int, frozenset[int]]] = [(obj, 0, frozenset())]
    visited_nodes = 0
    max_nodes = 50_000
    while stack:
        cur, depth, ancestors = stack.pop()
        visited_nodes += 1
        if visited_nodes > max_nodes:
            raise ValueError("Payload exceeds maximum node budget")
        if isinstance(cur, bool) or cur is None or isinstance(cur, str):
            continue
        if isinstance(cur, int):
            if cur < INT64_MIN or cur > INT64_MAX:
                raise ValueError("Integer value exceeds 64-bit signed range")
            continue
        if isinstance(cur, float):
            if not math.isfinite(cur):
                raise ValueError("Non-finite float values (NaN/Infinity) are not allowed")
            continue
        if isinstance(cur, (dict, list, tuple)):
            next_depth = depth + 1
            if next_depth > max_depth:
                raise ValueError("Payload nesting depth exceeds maximum limit")
            oid = id(cur)
            if oid in ancestors:
                raise ValueError("Cyclic payload structure is not allowed")
            next_anc = ancestors | {oid}
            if isinstance(cur, dict):
                for k, v in cur.items():
                    if not isinstance(k, str):
                        raise ValueError("JSON object keys must be strings")
                    stack.append((v, next_depth, next_anc))
            else:
                for item in cur:
                    stack.append((item, next_depth, next_anc))
        else:
            raise ValueError("Unsupported value type in payload")


def is_valid_contact_email(email: Any) -> bool:
    """无正则回溯的线性时间 O(n) 邮箱校验器，严格等价于原合法格式契约。"""
    if not isinstance(email, str):
        return False
    n = len(email)
    if n < 5 or n > 254:
        return False
    at_idx = email.find("@")
    if at_idx <= 0 or at_idx != email.rfind("@") or at_idx > 64:
        return False
    local = email[:at_idx]
    domain = email[at_idx + 1 :]
    if not domain or len(domain) > 253:
        return False

    prev_sep = True
    for ch in local:
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9"):
            prev_sep = False
        elif ch in _EMAIL_LOCAL_SEPS:
            if prev_sep:
                return False
            prev_sep = True
        else:
            return False
    if prev_sep:
        return False

    if "." not in domain:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for lbl in labels:
        if not lbl:
            return False
        for ch in lbl:
            if not (("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "-"):
                return False
    return True


def compile_safe_regex(pattern: str) -> re.Pattern[str]:
    """静态校验并编译安全正则表达式，阻断嵌套量词、量化分支、回溯引用、环视与大上界爆炸。"""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("REGEX pattern must be a non-empty string")
    if len(pattern) > MAX_RULE_REGEX_LEN:
        raise ValueError("REGEX pattern exceeds maximum length")
    if "\x00" in pattern:
        raise ValueError("REGEX pattern contains NUL byte")

    with _regex_cache_lock:
        cached = _regex_cache.get(pattern)
        if cached is not None:
            _regex_cache.move_to_end(pattern)
            return cached

    n = len(pattern)
    i = 0
    in_char_class = False
    group_stack: list[dict[str, bool]] = [{"has_quant": False, "has_alt": False}]
    last_group_frame: dict[str, bool] | None = None
    prev_was_quantifiable = False
    last_atom_was_quant = False
    unbounded_quants = 0
    dot_unbounded_quants = 0
    prev_atom_was_dot = False
    literal_since_last_unbounded = True

    while i < n:
        ch = pattern[i]
        if in_char_class:
            if ch == "\\":
                i += 1
                if i >= n:
                    raise ValueError("Trailing backslash in regex character class")
                nxt = pattern[i]
                if "1" <= nxt <= "9":
                    raise ValueError("Backreference not allowed in regex")
                i += 1
                continue
            if ch == "]":
                in_char_class = False
                prev_was_quantifiable = True
                last_atom_was_quant = False
                last_group_frame = None
                prev_atom_was_dot = False
            i += 1
            continue

        if ch == "\\":
            i += 1
            if i >= n:
                raise ValueError("Trailing backslash in regex")
            nxt = pattern[i]
            if "1" <= nxt <= "9":
                raise ValueError("Backreferences are forbidden in rule regex")
            if nxt in ("g", "k"):
                raise ValueError("Named backreferences are forbidden in rule regex")
            prev_was_quantifiable = True
            last_atom_was_quant = False
            last_group_frame = None
            prev_atom_was_dot = False
            if nxt not in ("d", "w", "s", "D", "W", "S"):
                nxt_after = pattern[i + 1 : i + 2]
                if nxt_after not in ("*", "+", "?", "{"):
                    literal_since_last_unbounded = True
            i += 1
            continue

        if ch == "[":
            in_char_class = True
            if i + 1 < n and pattern[i + 1] == "]":
                raise ValueError("Empty or ambiguous character class in regex")
            prev_was_quantifiable = False
            last_atom_was_quant = False
            last_group_frame = None
            prev_atom_was_dot = False
            i += 1
            continue

        if ch == "(":
            if i + 1 < n and pattern[i + 1] == "?":
                if pattern[i + 1 : i + 3] == "?:":
                    i += 2
                else:
                    raise ValueError("Lookarounds, inline flags, and named groups are forbidden in rule regex")
            if len(group_stack) >= 4:
                raise ValueError("Regex group nesting exceeds limit")
            group_stack.append({"has_quant": False, "has_alt": False})
            prev_was_quantifiable = False
            last_atom_was_quant = False
            last_group_frame = None
            prev_atom_was_dot = False
            i += 1
            continue

        if ch == ")":
            if len(group_stack) <= 1:
                raise ValueError("Unmatched closing parenthesis in regex")
            frame = group_stack.pop()
            if frame["has_quant"]:
                group_stack[-1]["has_quant"] = True
            last_group_frame = frame
            prev_was_quantifiable = True
            last_atom_was_quant = False
            prev_atom_was_dot = False
            i += 1
            continue

        if ch == "|":
            group_stack[-1]["has_alt"] = True
            prev_was_quantifiable = False
            last_atom_was_quant = False
            last_group_frame = None
            prev_atom_was_dot = False
            literal_since_last_unbounded = True
            i += 1
            continue

        if ch in ("*", "+", "?"):
            if not prev_was_quantifiable or last_atom_was_quant:
                raise ValueError("Stacked or dangling quantifier is forbidden in rule regex")
            if last_group_frame is not None and (last_group_frame["has_quant"] or last_group_frame["has_alt"]):
                raise ValueError("Nested quantifier or quantified alternation is forbidden in rule regex")
            is_unbounded = ch in ("*", "+")
            if is_unbounded:
                if unbounded_quants >= 1 and not literal_since_last_unbounded:
                    raise ValueError("Adjacent unbounded quantifiers are forbidden in rule regex")
                unbounded_quants += 1
                if unbounded_quants > 3:
                    raise ValueError("Too many unbounded quantifiers in rule regex")
                if prev_atom_was_dot:
                    dot_unbounded_quants += 1
                    if dot_unbounded_quants > 1:
                        raise ValueError("Multiple wildcard quantifiers are forbidden in rule regex")
                literal_since_last_unbounded = False
            for frame in group_stack:
                frame["has_quant"] = True
            last_atom_was_quant = True
            prev_was_quantifiable = False
            last_group_frame = None
            prev_atom_was_dot = False
            i += 1
            continue

        if ch == "{":
            m_brace = _BRACE_QUANT_RE.match(pattern[i:])
            if m_brace:
                if not prev_was_quantifiable or last_atom_was_quant:
                    raise ValueError("Stacked or dangling brace quantifier is forbidden in rule regex")
                if last_group_frame is not None and (last_group_frame["has_quant"] or last_group_frame["has_alt"]):
                    raise ValueError("Nested quantifier or quantified alternation is forbidden in rule regex")
                low_bound = int(m_brace.group(1))
                high_str = m_brace.group(2)
                is_unbounded = False
                if low_bound > 16:
                    raise ValueError("Brace quantifier lower bound exceeds limit")
                if high_str is None:
                    pass
                elif high_str == "":
                    is_unbounded = True
                else:
                    high_bound = int(high_str)
                    if high_bound > 16 or high_bound < low_bound:
                        raise ValueError("Brace quantifier upper bound exceeds limit")
                if is_unbounded:
                    if unbounded_quants >= 1 and not literal_since_last_unbounded:
                        raise ValueError("Adjacent unbounded quantifiers are forbidden in rule regex")
                    unbounded_quants += 1
                    if unbounded_quants > 3:
                        raise ValueError("Too many unbounded quantifiers in rule regex")
                    if prev_atom_was_dot:
                        dot_unbounded_quants += 1
                        if dot_unbounded_quants > 1:
                            raise ValueError("Multiple wildcard quantifiers are forbidden in rule regex")
                    literal_since_last_unbounded = False
                for frame in group_stack:
                    frame["has_quant"] = True
                last_atom_was_quant = True
                prev_was_quantifiable = False
                last_group_frame = None
                prev_atom_was_dot = False
                i += len(m_brace.group(0))
                continue

        if ch in ("^", "$"):
            prev_was_quantifiable = False
            last_atom_was_quant = False
            last_group_frame = None
            prev_atom_was_dot = False
            i += 1
            continue

        if ch == ".":
            prev_was_quantifiable = True
            last_atom_was_quant = False
            last_group_frame = None
            prev_atom_was_dot = True
            i += 1
            continue

        prev_was_quantifiable = True
        last_atom_was_quant = False
        last_group_frame = None
        prev_atom_was_dot = False
        nxt_after = pattern[i + 1 : i + 2]
        if nxt_after not in ("*", "+", "?", "{"):
            literal_since_last_unbounded = True
        i += 1

    if in_char_class or len(group_stack) != 1:
        raise ValueError("Malformed regex syntax")

    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ValueError("Invalid regular expression syntax") from exc

    with _regex_cache_lock:
        _regex_cache[pattern] = compiled
        _regex_cache.move_to_end(pattern)
        while len(_regex_cache) > _REGEX_CACHE_MAX:
            _regex_cache.popitem(last=False)
    return compiled


def validate_field_path(field_name: str) -> str:
    if not isinstance(field_name, str) or not field_name:
        raise ValueError("Leaf rule node missing valid 'field'")
    if field_name in ALLOWED_TX_FIELDS:
        return field_name
    if field_name.startswith("metadata."):
        sub_key = field_name[9:]
        if _SAFE_META_KEY_RE.match(sub_key):
            return field_name
    raise ValueError(f"Unsupported rule field: {field_name}")


def _validate_rule_scalar(val: Any) -> None:
    if val is None or isinstance(val, bool):
        return
    if isinstance(val, int):
        if val < -MAX_RULE_NUMBER_ABS or val > MAX_RULE_NUMBER_ABS:
            raise ValueError("Rule numeric value out of range")
        return
    if isinstance(val, float):
        if not math.isfinite(val) or abs(val) > MAX_RULE_NUMBER_ABS:
            raise ValueError("Rule float value must be finite and within range")
        return
    if isinstance(val, str):
        if len(val) > MAX_RULE_CONTAINS_LEN or "\x00" in val:
            raise ValueError("Rule string value exceeds limit")
        return
    raise ValueError("Unsupported rule value type")


def validate_rule_tree(node: dict[str, Any], *, allow_empty: bool = False) -> None:
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    if not node:
        if allow_empty:
            return
        raise ValueError("Rule tree cannot be empty")

    node_count = 0

    def _walk(cur: Any, depth: int) -> None:
        nonlocal node_count
        if depth > MAX_RULE_DEPTH:
            raise ValueError("Rule tree nesting depth exceeds limit")
        if not isinstance(cur, dict):
            raise ValueError("Rule node must be an object")
        node_count += 1
        if node_count > MAX_RULE_NODES:
            raise ValueError("Rule tree exceeds maximum node budget")

        raw_op = cur.get("op")
        if not isinstance(raw_op, str):
            raise ValueError("Rule operator must be a string")
        op = raw_op.upper()
        if op not in ALLOWED_RULE_OPS:
            raise ValueError(f"Unsupported rule operator: {op}")

        if "bonus_score" in cur and cur["bonus_score"] is not None:
            parse_strict_int(cur["bonus_score"], "bonus_score", min_val=-MAX_RULE_BONUS, max_val=MAX_RULE_BONUS)
        if "reason" in cur and cur["reason"] is not None:
            parse_strict_str(cur["reason"], "reason", allow_empty=True, max_len=128)

        if op in ("AND", "OR", "NOT"):
            children = cur.get("children")
            if not isinstance(children, list) or not children:
                raise ValueError(f"Logical operator {op} requires non-empty children list")
            if len(children) > MAX_RULE_CHILDREN:
                raise ValueError(f"Logical operator {op} exceeds maximum children count")
            if op == "NOT" and len(children) != 1:
                raise ValueError("NOT operator requires exactly 1 child")
            for ch in children:
                _walk(ch, depth + 1)
            return

        validate_field_path(cur.get("field"))
        target = cur.get("value")
        if op in ("GT", "GTE", "LT", "LTE"):
            if isinstance(target, bool) or not isinstance(target, (int, float)):
                raise ValueError(f"Operator {op} requires a finite numeric value")
            fval = float(target)
            if not math.isfinite(fval) or abs(fval) > MAX_RULE_NUMBER_ABS:
                raise ValueError(f"Operator {op} value out of allowed range")
        elif op == "IN":
            if not isinstance(target, list) or len(target) > MAX_RULE_IN_LIST:
                raise ValueError("Operator IN requires a bounded list value")
            for item in target:
                _validate_rule_scalar(item)
        elif op == "CONTAINS":
            if not isinstance(target, str) or len(target) > MAX_RULE_CONTAINS_LEN or "\x00" in target:
                raise ValueError("Operator CONTAINS requires a bounded string value")
        elif op == "REGEX":
            if not isinstance(target, str):
                raise ValueError("Operator REGEX requires a string pattern")
            compile_safe_regex(target)
        else:
            _validate_rule_scalar(target)

    _walk(node, 1)


def validate_title_format(title_format: Any) -> str:
    t_fmt = parse_strict_str(title_format, "title_format", max_len=200)
    remainder = t_fmt
    for ph in ALLOWED_TITLE_PLACEHOLDERS:
        remainder = remainder.replace(ph, "")
    if "{" in remainder or "}" in remainder:
        raise ValueError("title_format may only contain literal text and {tenant_id}, {total_records}, {total_amount_cents}")
    return t_fmt


def render_safe_title(title_format: str, tenant_id: str, total_records: int, total_amount_cents: int) -> str:
    safe_fmt = validate_title_format(title_format)
    mapping = {
        "{tenant_id}": str(tenant_id),
        "{total_records}": str(int(total_records)),
        "{total_amount_cents}": str(int(total_amount_cents)),
    }
    return _TITLE_PLACEHOLDER_RE.sub(lambda m: mapping[m.group(0)], safe_fmt)


def validate_event_filter(event_filter: Any) -> str:
    if event_filter is None:
        return ""
    val = parse_strict_str(event_filter, "extra_event_filter", allow_empty=True, max_len=64)
    if val and not _SAFE_EVENT_FILTER_RE.match(val):
        raise ValueError("extra_event_filter must contain only uppercase letters, digits, and underscores")
    return val


def validate_template_id(template_id: Any) -> str:
    val = parse_strict_str(template_id, "template_id", max_len=128)
    if not _SAFE_TEMPLATE_ID_RE.match(val):
        raise ValueError("Invalid template_id format")
    return val


def validate_snapshot_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str) or not raw_name or len(raw_name) > 256:
        raise PermissionError("Invalid snapshot name")
    if "\x00" in raw_name or has_control_chars(raw_name):
        raise PermissionError("Invalid snapshot name")

    cur = raw_name
    for _ in range(4):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    else:
        if urllib.parse.unquote(cur) != cur:
            raise PermissionError("Excessive URL encoding in snapshot name")

    for candidate in (raw_name, cur):
        if "\x00" in candidate or has_control_chars(candidate):
            raise PermissionError("Invalid snapshot name")
        if ".." in candidate or "/" in candidate or "\\" in candidate or ":" in candidate:
            raise PermissionError("Path traversal detected in snapshot name")

    if not _SAFE_SNAPSHOT_RE.match(cur):
        raise PermissionError("Invalid snapshot filename")
    return cur
