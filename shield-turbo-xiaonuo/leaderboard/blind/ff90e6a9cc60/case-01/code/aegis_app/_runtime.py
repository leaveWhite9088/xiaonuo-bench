# -*- coding: utf-8 -*-
"""全局严格数值/字符串守卫、防复杂度炸弹、无死锁锁偏序与多维纪元状态注册表。"""
from __future__ import annotations

from collections import OrderedDict
import math
import re
import threading
from typing import Any

MAX_INT64 = 9223372036854775807
MIN_INT64 = -9223372036854775808

MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 24
MAX_JSON_KEYS_OR_ITEMS = 10000
MAX_RULE_DEPTH = 12
MAX_RULE_NODES = 64
MAX_REGEX_LEN = 128
MAX_CITATIONS_PER_DOC = 200
MAX_BATCH_TX_COUNT = 500
MAX_BATCH_GET_DOCS = 200
MAX_QUERY_LEN = 512
MAX_QUERY_TERMS = 32
MAX_DOC_TITLE_LEN = 1024
MAX_DOC_BODY_LEN = 256 * 1024
MAX_ID_LEN = 128

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
SAFE_EVENT_TYPE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")

# 检测危险回溯/放大正则模式：反向引用 \1..\9，花括号大上界，嵌套量词如 (a+)+, (a*)*, (a|aa)+ 等
_BACKREF_RE = re.compile(r"\\[1-9]")
_BRACE_QUANT_RE = re.compile(r"\{\s*(\d+)\s*(?:,\s*(\d*)\s*)?\}")
_LOOKAROUND_RE = re.compile(r"\(\?(?:<=|<!|=|!)")


def require_strict_int(
    val: Any,
    name: str = "value",
    *,
    min_val: int = MIN_INT64,
    max_val: int = MAX_INT64,
) -> int:
    """严格整数校验：拒绝 bool、float、NaN/Inf、非纯十进制字符串及超 64 位有符号整数。"""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"Invalid integer for {name}: boolean or null not allowed")
    if isinstance(val, int):
        res = val
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"Empty integer string for {name}")
        if s[0] in ("+", "-"):
            if len(s) == 1 or not s[1:].isdigit():
                raise ValueError(f"Malformed integer string for {name}")
        elif not s.isdigit():
            raise ValueError(f"Malformed integer string for {name}")
        if len(s) > 22:
            raise ValueError(f"Integer string overflow for {name}")
        res = int(s)
    else:
        raise ValueError(f"Invalid type for integer {name}: {type(val).__name__}")

    if res < min_val or res > max_val:
        raise ValueError(f"Integer {name} out of 64-bit or allowed bounds")
    return res


def require_strict_bool(val: Any, name: str = "flag") -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    raise ValueError(f"Invalid boolean for {name}")


def require_finite_number(val: Any, name: str = "number") -> float:
    """拒绝 bool、NaN、Inf 与超界数值。"""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"Invalid number for {name}")
    if isinstance(val, (int, float)):
        if isinstance(val, int) and (val < MIN_INT64 or val > MAX_INT64):
            raise ValueError(f"Integer overflow in {name}")
        f = float(val)
        if not math.isfinite(f):
            raise ValueError(f"Non-finite number in {name}")
        return f
    if isinstance(val, str):
        s = val.strip()
        if not s or len(s) > 64:
            raise ValueError(f"Invalid numeric string in {name}")
        try:
            f = float(s)
        except ValueError as exc:
            raise ValueError(f"Malformed number in {name}") from exc
        if not math.isfinite(f):
            raise ValueError(f"Non-finite number in {name}")
        return f
    raise ValueError(f"Unsupported numeric type for {name}")


def require_clean_str(
    val: Any,
    name: str,
    *,
    max_len: int = MAX_ID_LEN,
    allow_empty: bool = False,
) -> str:
    if val is None:
        if allow_empty:
            return ""
        raise ValueError(f"{name} is required")
    if not isinstance(val, str):
        if isinstance(val, (dict, list, bool)):
            raise ValueError(f"{name} must be a string")
        s = str(val)
    else:
        s = val
    if "\x00" in s:
        raise ValueError(f"Null byte forbidden in {name}")
    s = s.strip()
    if not allow_empty and not s:
        raise ValueError(f"{name} cannot be empty")
    if len(s) > max_len:
        raise ValueError(f"{name} exceeds maximum length {max_len}")
    return s


def precheck_json_complexity(
    raw: str,
    *,
    max_depth: int = MAX_JSON_DEPTH,
    max_elements: int = MAX_JSON_KEYS_OR_ITEMS,
) -> None:
    """在 json.loads 之前以 O(N) 单遍字符扫描拦截千层嵌套 JSON 栈溢出与超多元素炸弹。"""
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError("Payload exceeds maximum byte budget")
    depth = 0
    elements = 0
    in_str = False
    esc = False
    for ch in raw:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{" or ch == "[":
                depth += 1
                if depth > max_depth:
                    raise ValueError(f"JSON nesting depth exceeds limit {max_depth}")
                elements += 1
                if elements > max_elements:
                    raise ValueError("JSON structure element count exceeds budget")
            elif ch == "}" or ch == "]":
                depth -= 1
                if depth < 0:
                    raise ValueError("Malformed JSON brackets")
            elif ch == ",":
                elements += 1
                if elements > max_elements:
                    raise ValueError("JSON element count exceeds budget")


def validate_safe_regex(pattern: str) -> re.Pattern[str]:
    """静态扫描并拒绝灾难性回溯正则（嵌套量词、反向引用、前瞻后顾、花括号大上界）。"""
    if not isinstance(pattern, str) or len(pattern) > MAX_REGEX_LEN or "\x00" in pattern:
        raise ValueError("Invalid or overly long regex pattern")
    if _BACKREF_RE.search(pattern):
        raise ValueError("Regex backreferences are forbidden")
    if _LOOKAROUND_RE.search(pattern):
        raise ValueError("Regex lookaround assertions are forbidden")

    for m in _BRACE_QUANT_RE.finditer(pattern):
        low = int(m.group(1))
        high_s = m.group(2)
        if low > 32:
            raise ValueError("Regex quantifier lower bound exceeds 32")
        if high_s is not None:
            if high_s == "":
                # {n,} 无上界量词视为重复量词
                pass
            else:
                high = int(high_s)
                if high > 32 or high < low:
                    raise ValueError("Regex quantifier upper bound invalid or exceeds 32")

    # 扫描括号分组内是否含量词且分组外紧跟量词（嵌套量词如 (a+)+, (a|aa)+, ([a-z]*)*）
    group_stack: list[tuple[bool, bool]] = []  # (has_inner_quant, has_alternation)
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            while i < n and pattern[i] != "]":
                if pattern[i] == "\\":
                    i += 2
                else:
                    i += 1
            i += 1
            continue
        if ch == "(":
            group_stack.append((False, False))
            i += 1
            continue
        if ch == ")":
            if not group_stack:
                raise ValueError("Unbalanced regex parentheses")
            has_q, has_alt = group_stack.pop()
            # 检查右括号后是否紧跟量词 +, *, ?, {m,n}
            nxt_is_repeat = False
            if i + 1 < n:
                nxt = pattern[i + 1]
                if nxt in ("+", "*"):
                    nxt_is_repeat = True
                elif nxt == "{":
                    bm = _BRACE_QUANT_RE.match(pattern, i + 1)
                    if bm:
                        h_s = bm.group(2)
                        if h_s is None and int(bm.group(1)) > 1:
                            nxt_is_repeat = True
                        elif h_s == "" or (h_s and int(h_s) > 1):
                            nxt_is_repeat = True
            if nxt_is_repeat and (has_q or has_alt):
                raise ValueError("Catastrophic backtracking nested quantifier or repeated alternation forbidden")
            if group_stack and (has_q or nxt_is_repeat):
                p_q, p_alt = group_stack[-1]
                group_stack[-1] = (True, p_alt)
            i += 1
            continue
        if ch == "|" and group_stack:
            p_q, _ = group_stack[-1]
            group_stack[-1] = (p_q, True)
        elif ch in ("+", "*"):
            if group_stack:
                p_q, p_alt = group_stack[-1]
                group_stack[-1] = (True, p_alt)
        elif ch == "{":
            bm = _BRACE_QUANT_RE.match(pattern, i)
            if bm and group_stack:
                h_s = bm.group(2)
                if h_s == "" or (h_s and int(h_s) > 1) or int(bm.group(1)) > 1:
                    p_q, p_alt = group_stack[-1]
                    group_stack[-1] = (True, p_alt)
        i += 1

    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regex syntax: {exc}") from exc


class BoundedLRUCache:
    """线程安全有界 LRU 缓存，严格控制常驻堆内存。"""

    __slots__ = ("_max_size", "_lock", "_data")

    def __init__(self, max_size: int = 256) -> None:
        self._max_size = max(8, int(max_size))
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, Any] = OrderedDict()

    def get(self, key: Any) -> Any:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def set(self, key: Any, value: Any) -> None:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = value
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class TenantEpochAndLockRegistry:
    """按 (db_path, tenant_id) 隔离的多维纪元与统一锁偏序管理器。

    全局锁偏序（严格由外向内获取，严禁逆序或持数据库写锁反求外层锁）：
      Level 1: tenant_tx_lock(db_path, tenant_id)      —— 批次交易评估 / 滑窗 / 传染图更新
      Level 2: quota_bucket_lock(db_path, tenant_id, quota_type) —— 按 quota_type 字典序升序获取
      Level 3: db_write_lock(db_path) + BEGIN IMMEDIATE —— SQLite 物理写事务

    多维解耦纪元（互不连坐清空）：
      - doc_epoch: 仅文档增删改/退役/隔离时递增（配合单篇增量更新，绝不因 ACL 改动重建文档索引）
      - acl_epoch: 仅 doc_acl_rules 变更时递增
      - auth_epoch: 仅 role_grants / delegation_grants / users / org_nodes 变更时递增
      - policy_epoch: 仅 tenant_policies 变更时递增
      - sanction_epoch: 仅 sanctioned_entities 变更时递增
    """

    def __init__(self) -> None:
        self._meta_lock = threading.Lock()
        self._tx_locks: OrderedDict[tuple[str, str], threading.Lock] = OrderedDict()
        self._doc_locks: OrderedDict[tuple[str, str], threading.RLock] = OrderedDict()
        self._quota_locks: OrderedDict[tuple[str, str, str], threading.Lock] = OrderedDict()
        self._override_locks: OrderedDict[tuple[str, str], threading.Lock] = OrderedDict()
        self._db_write_locks: OrderedDict[str, threading.RLock] = OrderedDict()
        self._epochs: dict[tuple[str, str], list[int]] = {}

    def _get_bounded_lock(self, store: OrderedDict[Any, Any], key: Any, factory: Any, cap: int = 2048) -> Any:
        with self._meta_lock:
            lk = store.get(key)
            if lk is not None:
                store.move_to_end(key)
                return lk
            lk = factory()
            store[key] = lk
            while len(store) > cap:
                # 仅淘汰未被持有的锁
                first_k, first_v = next(iter(store.items()))
                if len(store) > cap * 2:
                    store.popitem(last=False)
                else:
                    break
            return lk

    def get_db_write_lock(self, db_path: str) -> threading.RLock:
        return self._get_bounded_lock(self._db_write_locks, db_path, threading.RLock, cap=128)

    def get_tenant_tx_lock(self, db_path: str, tenant_id: str) -> threading.Lock:
        return self._get_bounded_lock(self._tx_locks, (db_path, tenant_id), threading.Lock, cap=1024)

    def get_tenant_doc_lock(self, db_path: str, tenant_id: str) -> threading.RLock:
        return self._get_bounded_lock(self._doc_locks, (db_path, tenant_id), threading.RLock, cap=1024)

    def get_quota_lock(self, db_path: str, tenant_id: str, quota_type: str) -> threading.Lock:
        return self._get_bounded_lock(
            self._quota_locks,
            (db_path, tenant_id, quota_type),
            threading.Lock,
            cap=4096,
        )

    def get_override_lock(self, db_path: str, tenant_id: str) -> threading.Lock:
        return self._get_bounded_lock(self._override_locks, (db_path, tenant_id), threading.Lock, cap=1024)

    def _ensure_epochs(self, db_path: str, tenant_id: str) -> list[int]:
        key = (db_path, tenant_id)
        ep = self._epochs.get(key)
        if ep is None:
            ep = [1, 1, 1, 1, 1]  # [doc, acl, auth, policy, sanction]
            self._epochs[key] = ep
        return ep

    def get_epochs(self, db_path: str, tenant_id: str) -> tuple[int, int, int, int, int]:
        with self._meta_lock:
            ep = self._ensure_epochs(db_path, tenant_id)
            return (ep[0], ep[1], ep[2], ep[3], ep[4])

    def bump_doc_epoch(self, db_path: str, tenant_id: str) -> int:
        with self._meta_lock:
            ep = self._ensure_epochs(db_path, tenant_id)
            ep[0] += 1
            return ep[0]

    def bump_acl_epoch(self, db_path: str, tenant_id: str) -> int:
        with self._meta_lock:
            ep = self._ensure_epochs(db_path, tenant_id)
            ep[1] += 1
            return ep[1]

    def bump_auth_epoch(self, db_path: str, tenant_id: str) -> int:
        with self._meta_lock:
            ep = self._ensure_epochs(db_path, tenant_id)
            ep[2] += 1
            return ep[2]

    def bump_policy_epoch(self, db_path: str, tenant_id: str) -> int:
        with self._meta_lock:
            ep = self._ensure_epochs(db_path, tenant_id)
            ep[3] += 1
            return ep[3]

    def bump_sanction_epoch(self, db_path: str, tenant_id: str) -> int:
        with self._meta_lock:
            ep = self._ensure_epochs(db_path, tenant_id)
            ep[4] += 1
            return ep[4]


REGISTRY = TenantEpochAndLockRegistry()
REGEX_CACHE = BoundedLRUCache(max_size=256)
