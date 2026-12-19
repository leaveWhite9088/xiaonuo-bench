# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数、防 ReDoS 安全规则树与四位一体强原子批次引擎。"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import (
    ALERT_QUOTA_BUCKET,
    CHANNEL_RISK_WEIGHTS,
    MAX_BATCH_TXS,
    MAX_EMAIL_LENGTH,
    MAX_REGEX_LENGTH,
    MAX_REGEX_QUANTIFIER_BOUND,
    MAX_REGEX_TARGET_LENGTH,
    MAX_RULE_CHILDREN,
    MAX_RULE_DEPTH,
    MAX_RULE_IN_ITEMS,
    MAX_RULE_NODES,
    SANCTION_HOP_SCORES,
)
from .contagion_graph import get_contagion_index_locked
from .legacy_compat import apply_sovereign_settlement_adjustment
from .middleware import (
    parse_strict_finite_number,
    parse_strict_int,
    parse_strict_str,
)
from .state import ConflictError, EngineContext, get_engine
from .window_stats import AccountSlidingWindow, WindowUndoRecord

# 消除嵌套量词，严格等价于原合法邮箱语言且 O(n) 零回溯
PARTNER_EMAIL_PATTERN = re.compile(
    r"^[a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
)

_ALLOWED_RULE_OPS = frozenset(
    {"AND", "OR", "NOT", "EQ", "NEQ", "GT", "GTE", "LT", "LTE", "IN", "CONTAINS", "REGEX"}
)
_NUMERIC_COMPARE_OPS = frozenset({"GT", "GTE", "LT", "LTE"})
_ASCII_ALL = frozenset(chr(c) for c in range(32, 127))
_ASCII_WORD = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
)
_ASCII_DIGIT = frozenset("0123456789")
_ASCII_SPACE = frozenset(" \t\r\n\f\v")


def validate_contact_email(email: str) -> bool:
    if not isinstance(email, str) or not email or len(email) > MAX_EMAIL_LENGTH:
        return False
    return PARTNER_EMAIL_PATTERN.fullmatch(email) is not None


# ---------------------------------------------------------------------------
# 静态正则 AST 安全审计器：毫秒级拦截嵌套量词、量词化分支、反向引用、环视断言、
# 花括号大上界与相邻/重叠无界通配符等全变体 ReDoS 炸弹。
# ---------------------------------------------------------------------------

class _RegexSafetyParser:
    __slots__ = ("pat", "n", "pos", "total_var_quantifiers")

    def __init__(self, pattern: str) -> None:
        self.pat = pattern
        self.n = len(pattern)
        self.pos = 0
        self.total_var_quantifiers = 0

    def parse(self) -> None:
        if not isinstance(self.pat, str) or not self.pat:
            raise ValueError("Regex pattern must be a non-empty string")
        if len(self.pat) > MAX_REGEX_LENGTH:
            raise ValueError(f"Regex pattern exceeds max length ({MAX_REGEX_LENGTH})")
        self._parse_expr(depth=0)
        if self.pos != self.n:
            raise ValueError("Malformed regex pattern: unexpected trailing token")
        if self.total_var_quantifiers > 6:
            raise ValueError("Regex pattern contains too many variable-length quantifiers")
        try:
            re.compile(self.pat)
        except re.error as exc:
            raise ValueError(f"Invalid regex syntax: {exc}") from exc

    def _parse_expr(self, depth: int) -> tuple[bool, bool, frozenset[str]]:
        """返回 (contains_quantifier, has_alternation, matchable_chars)。"""
        if depth > 6:
            raise ValueError("Regex group nesting depth exceeds safety limit")
        has_alt = False
        any_quant = False
        union_chars: set[str] = set()

        q1, c1 = self._parse_branch(depth)
        any_quant = any_quant or q1
        union_chars.update(c1)

        while self.pos < self.n and self.pat[self.pos] == "|":
            has_alt = True
            self.pos += 1
            qi, ci = self._parse_branch(depth)
            any_quant = any_quant or qi
            union_chars.update(ci)

        return any_quant, has_alt, frozenset(union_chars)

    def _parse_branch(self, depth: int) -> tuple[bool, frozenset[str]]:
        any_quant = False
        branch_chars: set[str] = set()
        # 每项：(is_var_len, is_unbounded, can_be_empty, char_domain)
        seq_items: list[tuple[bool, bool, bool, frozenset[str]]] = []

        while self.pos < self.n and self.pat[self.pos] not in "|)":
            inner_q, inner_alt, atom_chars = self._parse_atom(depth)
            q_info = self._parse_quantifier()
            if q_info is not None:
                q_min, q_max = q_info
                is_var = (q_max is None) or (q_min != q_max)
                is_unbounded = q_max is None
                is_repeating = is_unbounded or (q_max is not None and q_max > 1)
                if inner_q and (is_var or is_repeating):
                    raise ValueError("Unsafe regex: nested quantifiers are forbidden")
                if inner_alt and is_repeating:
                    raise ValueError("Unsafe regex: quantified alternation is forbidden")
                any_quant = True
                if is_var:
                    self.total_var_quantifiers += 1
                seq_items.append((is_var, is_unbounded, q_min == 0, atom_chars))
            else:
                if inner_q:
                    any_quant = True
                seq_items.append((inner_q, False, len(atom_chars) == 0, atom_chars))
            branch_chars.update(atom_chars)

        # 检查相邻/跨可空项的重叠变长量词（如 a+a+、a+b*a+、\w+\w+、.*.*）与多重模糊边界无界通配符（如 .*a.*b.*c）
        ambiguous_unbounded = 0
        for idx in range(len(seq_items)):
            is_var, is_unb, _, dom = seq_items[idx]
            if not is_var and not is_unb:
                continue
            j = idx + 1
            while j < len(seq_items):
                nxt_var, _, nxt_empty, nxt_dom = seq_items[j]
                overlaps = bool(dom & nxt_dom)
                if is_var and nxt_var and overlaps:
                    raise ValueError("Unsafe regex: adjacent overlapping quantifiers are forbidden")
                if is_unb and overlaps:
                    ambiguous_unbounded += 1
                    if ambiguous_unbounded > 1:
                        raise ValueError("Unsafe regex: multiple ambiguous unbounded wildcards are forbidden")
                    break
                if not nxt_empty:
                    break
                j += 1

        return any_quant, frozenset(branch_chars)

    def _parse_atom(self, depth: int) -> tuple[bool, bool, frozenset[str]]:
        ch = self.pat[self.pos]
        if ch == "(":
            self.pos += 1
            if self.pos < self.n and self.pat[self.pos] == "?":
                self.pos += 1
                if self.pos >= self.n:
                    raise ValueError("Malformed regex group")
                ext = self.pat[self.pos]
                if ext == ":":
                    self.pos += 1
                elif ext == "P":
                    self.pos += 1
                    if self.pos >= self.n:
                        raise ValueError("Malformed named group")
                    if self.pat[self.pos] == "=":
                        raise ValueError("Unsafe regex: backreferences (?P=...) are forbidden")
                    if self.pat[self.pos] != "<":
                        raise ValueError("Unsupported regex extension")
                    end_name = self.pat.find(">", self.pos + 1)
                    if end_name == -1:
                        raise ValueError("Malformed named group")
                    self.pos = end_name + 1
                else:
                    # 拦截环视断言 (?= / (?! / (?<= / (?<!、条件分组 (?( 等危险扩展
                    raise ValueError(f"Unsafe or unsupported regex group extension: (?{ext}")
            inner_q, inner_alt, inner_chars = self._parse_expr(depth + 1)
            if self.pos >= self.n or self.pat[self.pos] != ")":
                raise ValueError("Malformed regex: unclosed group")
            self.pos += 1
            return inner_q, inner_alt, inner_chars

        if ch == "[":
            return False, False, self._parse_char_class()

        if ch == "\\":
            return False, False, self._parse_escape()

        if ch == ".":
            self.pos += 1
            return False, False, _ASCII_ALL

        if ch in "^$":
            self.pos += 1
            return False, False, frozenset()

        if ch in "*+?{":
            raise ValueError("Malformed regex: quantifier with no preceding atom")

        self.pos += 1
        return False, False, frozenset((ch,))

    def _parse_escape(self) -> frozenset[str]:
        self.pos += 1
        if self.pos >= self.n:
            raise ValueError("Malformed regex: trailing backslash")
        esc = self.pat[self.pos]
        if esc.isdigit() and esc != "0":
            raise ValueError("Unsafe regex: numeric backreferences (\\1..\\9) are forbidden")
        if esc == "g":
            raise ValueError("Unsafe regex: backreference \\g is forbidden")
        self.pos += 1
        if esc == "d":
            return _ASCII_DIGIT
        if esc == "D":
            return _ASCII_ALL - _ASCII_DIGIT
        if esc == "w":
            return _ASCII_WORD
        if esc == "W":
            return _ASCII_ALL - _ASCII_WORD
        if esc == "s":
            return _ASCII_SPACE
        if esc == "S":
            return _ASCII_ALL - _ASCII_SPACE
        if esc in ("b", "B", "A", "Z"):
            return frozenset()
        return frozenset((esc,))

    def _parse_char_class(self) -> frozenset[str]:
        self.pos += 1  # skip '['
        negated = False
        if self.pos < self.n and self.pat[self.pos] == "^":
            negated = True
            self.pos += 1
        chars: set[str] = set()
        first = True
        prev_char: str | None = None
        while self.pos < self.n:
            c = self.pat[self.pos]
            if c == "]" and not first:
                self.pos += 1
                return (_ASCII_ALL - chars) if negated else frozenset(chars)
            first = False
            if c == "\\":
                esc_set = self._parse_escape()
                chars.update(esc_set)
                prev_char = None
                continue
            if (
                c == "-"
                and prev_char is not None
                and self.pos + 1 < self.n
                and self.pat[self.pos + 1] != "]"
            ):
                self.pos += 1
                end_c = self.pat[self.pos]
                if end_c == "\\":
                    self.pos += 1
                    if self.pos >= self.n:
                        raise ValueError("Malformed regex char class escape")
                    end_c = self.pat[self.pos]
                self.pos += 1
                lo, hi = ord(prev_char), ord(end_c)
                if lo > hi:
                    raise ValueError("Invalid character range in regex")
                for code in range(max(32, lo), min(127, hi + 1)):
                    chars.add(chr(code))
                prev_char = None
                continue
            chars.add(c)
            prev_char = c
            self.pos += 1
        raise ValueError("Malformed regex: unclosed character class")

    def _parse_quantifier(self) -> tuple[int, int | None] | None:
        if self.pos >= self.n:
            return None
        ch = self.pat[self.pos]
        if ch == "*":
            self.pos += 1
            q_min, q_max = 0, None
        elif ch == "+":
            self.pos += 1
            q_min, q_max = 1, None
        elif ch == "?":
            self.pos += 1
            q_min, q_max = 0, 1
        elif ch == "{":
            close_idx = self.pat.find("}", self.pos + 1)
            if close_idx == -1:
                raise ValueError("Malformed regex: unclosed brace quantifier")
            inner = self.pat[self.pos + 1: close_idx]
            m = re.fullmatch(r"([0-9]+)(?:,([0-9]*))?", inner)
            if not m:
                raise ValueError("Malformed regex brace quantifier")
            q_min = int(m.group(1))
            if q_min > MAX_REGEX_QUANTIFIER_BOUND:
                raise ValueError(
                    f"Unsafe regex: quantifier lower bound exceeds {MAX_REGEX_QUANTIFIER_BOUND}"
                )
            if m.group(2) is None:
                q_max = q_min
            elif m.group(2) == "":
                q_max = None
            else:
                q_max = int(m.group(2))
                if q_max < q_min:
                    raise ValueError("Malformed regex: quantifier max < min")
                if q_max > MAX_REGEX_QUANTIFIER_BOUND:
                    raise ValueError(
                        f"Unsafe regex: quantifier upper bound exceeds {MAX_REGEX_QUANTIFIER_BOUND}"
                    )
            self.pos = close_idx + 1
        else:
            return None

        # 可选非贪婪/占有修饰符（禁止连续双量词如 a++）
        if self.pos < self.n and self.pat[self.pos] in "?+":
            self.pos += 1
        if self.pos < self.n and self.pat[self.pos] in "*+?{":
            raise ValueError("Unsafe regex: chained quantifiers are forbidden")
        return q_min, q_max


def validate_safe_regex(pattern: str) -> re.Pattern[str]:
    _RegexSafetyParser(pattern).parse()
    return re.compile(pattern)


def validate_rule_tree(
    node: dict[str, Any],
    *,
    allow_empty: bool = False,
) -> None:
    """递归前静态核验规则树深度（<=12）、总节点数（<=128）、合法操作符、有限数值与安全正则。"""
    if not isinstance(node, dict):
        raise ValueError("Rule tree must be a JSON object")
    if not node:
        if allow_empty:
            return
        raise ValueError("Rule tree cannot be empty")

    node_count = 0
    stack: list[tuple[dict[str, Any], int]] = [(node, 1)]
    while stack:
        curr, depth = stack.pop()
        if not isinstance(curr, dict):
            raise ValueError("Rule node must be an object")
        node_count += 1
        if node_count > MAX_RULE_NODES:
            raise ValueError(f"Rule tree exceeds max node budget ({MAX_RULE_NODES})")
        if depth > MAX_RULE_DEPTH:
            raise ValueError(f"Rule tree exceeds max depth ({MAX_RULE_DEPTH})")

        op = parse_strict_str(curr.get("op"), "rule.op", max_len=16).upper()
        if op not in _ALLOWED_RULE_OPS:
            raise ValueError(f"Unsupported rule operator: {op}")

        if curr.get("bonus_score") is not None:
            parse_strict_int(curr.get("bonus_score"), "rule.bonus_score", min_val=-1000, max_val=1000)
        if curr.get("reason") is not None:
            parse_strict_str(curr.get("reason"), "rule.reason", required=False, max_len=128)

        if op in ("AND", "OR", "NOT"):
            children = curr.get("children")
            if not isinstance(children, list) or not children:
                raise ValueError(f"Logical operator {op} requires non-empty children list")
            if op == "NOT" and len(children) != 1:
                raise ValueError("NOT operator requires exactly 1 child")
            if len(children) > MAX_RULE_CHILDREN:
                raise ValueError(f"Logical operator exceeds max children ({MAX_RULE_CHILDREN})")
            for ch in children:
                if not isinstance(ch, dict):
                    raise ValueError("Rule child node must be an object")
                stack.append((ch, depth + 1))
        else:
            parse_strict_str(curr.get("field"), "rule.field", max_len=128)
            target = curr.get("value")
            if op in _NUMERIC_COMPARE_OPS:
                parse_strict_finite_number(target, "rule.value")
            elif op == "IN":
                if not isinstance(target, list) or len(target) > MAX_RULE_IN_ITEMS:
                    raise ValueError(f"IN operator requires a list of at most {MAX_RULE_IN_ITEMS} items")
            elif op == "CONTAINS":
                if not isinstance(target, str) or len(target) > 256:
                    raise ValueError("CONTAINS operator requires a bounded string target")
            elif op == "REGEX":
                if not isinstance(target, str):
                    raise ValueError("REGEX operator requires a string pattern")
                validate_safe_regex(target)


def _load_policy_from_conn(conn: Any, tenant_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT tenant_id, policy_version, high_amount_cents, velocity_tx_limit, "
        "velocity_amount_cents, counterparty_fanout_limit, review_threshold, "
        "reject_threshold, custom_rules_json, updated_at "
        "FROM tenant_policies WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchone()
    if not row:
        raise LookupError(f"Policy configuration missing for {tenant_id}")
    policy = dict(row)
    custom_rules = json.loads(policy["custom_rules_json"])
    if isinstance(custom_rules, dict) and custom_rules:
        validate_rule_tree(custom_rules, allow_empty=True)
    policy["custom_rules"] = custom_rules
    return policy


def load_tenant_policy(
    db_path: str,
    tenant_id: str,
    *,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)
    with tenant.risk_lock:
        if tenant.policy_cache is None:
            with eng.pool.borrow() as conn:
                tenant.policy_cache = _load_policy_from_conn(conn, tenant_id)
        return dict(tenant.policy_cache)


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
    *,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    if not isinstance(updates, dict):
        raise ValueError("Policy updates must be an object")

    now_ts = int(caller.request_ts or int(time.time()))
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    with tenant.risk_lock:
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = _load_policy_from_conn(conn, caller.tenant_id)
                high_amt = parse_strict_int(
                    updates.get("high_amount_cents", current["high_amount_cents"]),
                    "high_amount_cents",
                    min_val=1,
                )
                vel_tx = parse_strict_int(
                    updates.get("velocity_tx_limit", current["velocity_tx_limit"]),
                    "velocity_tx_limit",
                    min_val=1,
                )
                vel_amt = parse_strict_int(
                    updates.get("velocity_amount_cents", current["velocity_amount_cents"]),
                    "velocity_amount_cents",
                    min_val=1,
                )
                fanout = parse_strict_int(
                    updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]),
                    "counterparty_fanout_limit",
                    min_val=0,
                )
                rev_th = parse_strict_int(
                    updates.get("review_threshold", current["review_threshold"]),
                    "review_threshold",
                    min_val=1,
                    max_val=100,
                )
                rej_th = parse_strict_int(
                    updates.get("reject_threshold", current["reject_threshold"]),
                    "reject_threshold",
                    min_val=1,
                    max_val=100,
                )
                if rej_th < rev_th:
                    raise ValueError("reject_threshold must be >= review_threshold")

                custom_rules = updates.get("custom_rules", current["custom_rules"])
                if not isinstance(custom_rules, dict):
                    raise ValueError("custom_rules must be a JSON object")
                validate_rule_tree(custom_rules, allow_empty=True)

                new_ver = int(current["policy_version"]) + 1
                rules_json = json.dumps(custom_rules)
                conn.execute(
                    "UPDATE tenant_policies SET policy_version = ?, high_amount_cents = ?, "
                    "velocity_tx_limit = ?, velocity_amount_cents = ?, counterparty_fanout_limit = ?, "
                    "review_threshold = ?, reject_threshold = ?, custom_rules_json = ?, updated_at = ? "
                    "WHERE tenant_id = ?",
                    (
                        new_ver,
                        high_amt,
                        vel_tx,
                        vel_amt,
                        fanout,
                        rev_th,
                        rej_th,
                        rules_json,
                        now_ts,
                        caller.tenant_id,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        fresh_policy = {
            "tenant_id": caller.tenant_id,
            "policy_version": new_ver,
            "high_amount_cents": high_amt,
            "velocity_tx_limit": vel_tx,
            "velocity_amount_cents": vel_amt,
            "counterparty_fanout_limit": fanout,
            "review_threshold": rev_th,
            "reject_threshold": rej_th,
            "custom_rules_json": rules_json,
            "custom_rules": custom_rules,
            "updated_at": now_ts,
        }
        tenant.policy_cache = fresh_policy
        tenant.policy_epoch += 1
        return dict(fresh_policy)


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata")
        if isinstance(meta, dict):
            return meta.get(sub_key)
        return None
    return tx.get(field_path)


def _strict_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return a == b


def eval_rule_node(
    node: dict[str, Any],
    tx: dict[str, Any],
    *,
    _depth: int = 1,
    _budget: list[int] | None = None,
    _validated: bool = False,
) -> tuple[bool, int, list[str]]:
    if _budget is None:
        if not _validated:
            validate_rule_tree(node, allow_empty=False)
        _budget = [MAX_RULE_NODES]

    if _depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree exceeds max depth ({MAX_RULE_DEPTH})")
    _budget[0] -= 1
    if _budget[0] < 0:
        raise ValueError(f"Rule evaluation exceeds max node budget ({MAX_RULE_NODES})")

    op = str(node.get("op") or "").upper()
    raw_bonus = node.get("bonus_score")
    bonus = 0 if raw_bonus is None else parse_strict_int(raw_bonus, "bonus_score", min_val=-1000, max_val=1000)
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")

        if op == "NOT":
            if len(children) != 1:
                raise ValueError("NOT operator requires exactly 1 child")
            child_ok, _, _ = eval_rule_node(children[0], tx, _depth=_depth + 1, _budget=_budget)
            if not child_ok:
                return True, bonus, ([reason] if reason else [])
            return False, 0, []

        if op == "AND":
            total_bonus = bonus
            reasons: list[str] = []
            for ch in children:
                c_ok, c_score, c_reasons = eval_rule_node(ch, tx, _depth=_depth + 1, _budget=_budget)
                if not c_ok:
                    return False, 0, []
                total_bonus += c_score
                reasons.extend(c_reasons)
            if reason:
                reasons.append(reason)
            return True, total_bonus, reasons

        # OR：必须计算全部匹配分支的累加附加分与原因标签，保证与原版 100% 零失真一致
        any_ok = False
        total_bonus = bonus
        reasons = []
        for ch in children:
            c_ok, c_score, c_reasons = eval_rule_node(ch, tx, _depth=_depth + 1, _budget=_budget)
            if c_ok:
                any_ok = True
                total_bonus += c_score
                reasons.extend(c_reasons)
        if not any_ok:
            return False, 0, []
        if reason:
            reasons.append(reason)
        return True, total_bonus, reasons

    field_name = str(node.get("field") or "")
    if not field_name:
        raise ValueError("Leaf rule node missing 'field'")
    actual = _extract_field(tx, field_name)
    target = node.get("value")

    matched = False
    if op == "EQ":
        matched = _strict_eq(actual, target)
    elif op == "NEQ":
        matched = not _strict_eq(actual, target)
    elif op in _NUMERIC_COMPARE_OPS:
        if actual is not None and not isinstance(actual, bool) and isinstance(actual, (int, float)):
            a_f = float(actual)
            t_f = parse_strict_finite_number(target, "rule.value")
            if math.isfinite(a_f):
                if op == "GT":
                    matched = a_f > t_f
                elif op == "GTE":
                    matched = a_f >= t_f
                elif op == "LT":
                    matched = a_f < t_f
                else:
                    matched = a_f <= t_f
    elif op == "IN":
        matched = isinstance(target, list) and any(_strict_eq(actual, item) for item in target)
    elif op == "CONTAINS":
        matched = isinstance(actual, str) and isinstance(target, str) and (target in actual)
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            if len(actual) > MAX_REGEX_TARGET_LENGTH:
                raise ValueError(f"REGEX target field exceeds max length ({MAX_REGEX_TARGET_LENGTH})")
            compiled = validate_safe_regex(target)
            matched = compiled.search(actual) is not None
    else:
        raise ValueError(f"Unsupported rule operator: {op}")

    if matched:
        return True, bonus, ([reason] if reason else [])
    return False, 0, []


def simulate_custom_rule(rule_tree: dict[str, Any], sample_tx: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(sample_tx, dict):
        raise ValueError("sample_tx must be an object")
    validate_rule_tree(rule_tree, allow_empty=False)
    email = sample_tx.get("contact_email")
    if email is not None:
        if not isinstance(email, str) or not validate_contact_email(email):
            raise ValueError("Invalid contact_email format in sample_tx")
    # 校验样本交易常见数值字段不混入 bool / NaN / 超 64 位整数
    if "amount_cents" in sample_tx and sample_tx["amount_cents"] is not None:
        parse_strict_int(sample_tx["amount_cents"], "sample_tx.amount_cents")
    if "ts" in sample_tx and sample_tx["ts"] is not None:
        parse_strict_int(sample_tx["ts"], "sample_tx.ts")

    matched, bonus_score, reasons = eval_rule_node(rule_tree, sample_tx)
    return {
        "matched": matched,
        "bonus_score": bonus_score,
        "reasons": reasons,
    }


def compute_single_tx_decision(
    tx: dict[str, Any],
    policy: dict[str, Any],
    *,
    win_tx_count: int,
    win_amount_cents: int,
    win_unique_cps: int,
    win_median_cents: int,
    sanction_hop: int,
    rules_prevalidated: bool = False,
) -> tuple[int, str, list[str]]:
    """根据滑动窗口四维指标、三跳制裁传染等级、主权结算兼容规则与自定义规则树计算风险分。"""
    score = 0
    reasons: list[str] = []

    amount_cents = int(tx["amount_cents"])
    channel = str(tx.get("channel") or "POS_CHIP")

    raw_ch_weight = CHANNEL_RISK_WEIGHTS.get(channel, 8)
    adj_ch_weight, exempt_fanout, compat_tag = apply_sovereign_settlement_adjustment(
        tx,
        policy,
        raw_ch_weight,
    )
    score += adj_ch_weight
    if compat_tag:
        reasons.append(compat_tag)

    high_amt = int(policy["high_amount_cents"])
    if amount_cents >= high_amt:
        score += 25
        reasons.append("HIGH_SINGLE_AMOUNT")
    elif amount_cents >= high_amt // 2:
        score += 12
        reasons.append("ELEVATED_SINGLE_AMOUNT")

    if win_tx_count > int(policy["velocity_tx_limit"]):
        over_cnt = min(win_tx_count - int(policy["velocity_tx_limit"]), 6)
        score += 10 + over_cnt * 4
        reasons.append("VELOCITY_COUNT_SPIKE")

    if win_amount_cents > int(policy["velocity_amount_cents"]):
        score += 18
        reasons.append("VELOCITY_AMOUNT_SPIKE")

    if not exempt_fanout and win_unique_cps > int(policy["counterparty_fanout_limit"]):
        score += 14
        reasons.append("COUNTERPARTY_FANOUT")

    # 动态中位数突变检测：窗口满 3 笔且当前交易金额达到窗口中位数的 3 倍及以上
    if win_tx_count >= 3 and win_median_cents > 0 and amount_cents >= 3 * win_median_cents:
        score += 11
        reasons.append("MEDIAN_DEVIATION_SPIKE")

    # 三跳受制裁实体传染加分
    if sanction_hop in SANCTION_HOP_SCORES:
        score += SANCTION_HOP_SCORES[sanction_hop]
        reasons.append(f"SANCTION_HOP_{sanction_hop}")

    custom_tree = policy.get("custom_rules")
    if isinstance(custom_tree, dict) and custom_tree:
        matched, bonus, rule_reasons = eval_rule_node(
            custom_tree, tx, _validated=rules_prevalidated
        )
        if matched:
            score += bonus
            reasons.extend(rule_reasons)

    final_score = max(0, min(100, int(score)))
    if final_score >= int(policy["reject_threshold"]):
        decision = "REJECT"
    elif final_score >= int(policy["review_threshold"]):
        decision = "REVIEW"
    else:
        decision = "ALLOW"

    if not reasons:
        reasons.append("NORMAL_FLOW")
    return final_score, decision, reasons


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """按输入顺序逐笔评估交易批次：统一锁偏序（risk_lock -> quota[REALTIME_ALERT_POOL] -> BEGIN IMMEDIATE）
    实现数据库、滑动窗口、三跳传染图与告警配额池的四位一体强原子提交/回滚。"""
    bid = parse_strict_str(batch_id, "batch_id", max_len=128)
    if not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_TXS:
        raise ValueError(f"Batch size exceeds limit ({MAX_BATCH_TXS})")

    # 阶段 1：零锁前置全量严格字段校验（拒绝半批失败、bool/溢出/NaN/非法邮箱/批内重复 tx_id）
    prepared: list[dict[str, Any]] = []
    seen_tx_ids: set[str] = set()
    for item in transactions:
        if not isinstance(item, dict):
            raise ValueError("Each transaction item must be an object")
        tx_id = parse_strict_str(item.get("tx_id"), "tx_id", max_len=128)
        if tx_id in seen_tx_ids:
            raise ConflictError(f"Duplicate tx_id within batch: {tx_id}")
        seen_tx_ids.add(tx_id)

        account_id = parse_strict_str(item.get("account_id"), "account_id", max_len=128)
        counterparty_id = parse_strict_str(item.get("counterparty_id"), "counterparty_id", max_len=128)
        amount_cents = parse_strict_int(item.get("amount_cents"), "amount_cents", min_val=1)
        currency = parse_strict_str(
            item.get("currency"), "currency", required=False, max_len=16, default="USD"
        ) or "USD"
        channel = parse_strict_str(
            item.get("channel"), "channel", required=False, max_len=32, default="POS_CHIP"
        ) or "POS_CHIP"
        contact_email = parse_strict_str(
            item.get("contact_email"), "contact_email", max_len=MAX_EMAIL_LENGTH
        )
        if not validate_contact_email(contact_email):
            raise ValueError(f"Invalid contact_email in transaction {tx_id}")
        ts = parse_strict_int(item.get("ts"), "ts", min_val=1)

        raw_meta = item.get("metadata")
        if raw_meta is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_meta, dict):
            metadata = raw_meta
        else:
            raise ValueError(f"metadata must be an object for tx_id={tx_id}")

        prepared.append(
            {
                "tx_id": tx_id,
                "account_id": account_id,
                "counterparty_id": counterparty_id,
                "amount_cents": amount_cents,
                "currency": currency,
                "channel": channel,
                "contact_email": contact_email,
                "ts": ts,
                "metadata": metadata,
            }
        )

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    # 阶段 2：全局统一锁偏序
    #   Level 1: tenant.risk_lock
    #   Level 2: tenant.acquire_quota_locks(REALTIME_ALERT_POOL)
    #   Level 3: SQLite BEGIN IMMEDIATE
    with tenant.risk_lock:
        with tenant.acquire_quota_locks(ALERT_QUOTA_BUCKET):
            with eng.pool.borrow() as conn:
                if tenant.policy_cache is None:
                    tenant.policy_cache = _load_policy_from_conn(conn, caller.tenant_id)
                policy = tenant.policy_cache
                contagion_idx = get_contagion_index_locked(conn, tenant)

                conn.execute("BEGIN IMMEDIATE")
                window_undo_log: list[WindowUndoRecord] = []
                contagion_undo_log: list[tuple[str, str, int]] = []
                results: list[dict[str, Any]] = []
                counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
                alert_consumed_total = 0
                last_alert_ts = 0

                try:
                    q_row = conn.execute(
                        "SELECT remaining_quota FROM tenant_quotas "
                        "WHERE tenant_id = ? AND quota_type = ?",
                        (caller.tenant_id, ALERT_QUOTA_BUCKET),
                    ).fetchone()
                    alert_quota_rem = int(q_row["remaining_quota"]) if q_row else 0

                    for tx_obj in prepared:
                        tx_id = tx_obj["tx_id"]
                        account_id = tx_obj["account_id"]
                        counterparty_id = tx_obj["counterparty_id"]
                        amount_cents = tx_obj["amount_cents"]
                        ts = tx_obj["ts"]

                        sanction_hop = contagion_idx.compute_hop(account_id, counterparty_id, ts)

                        acct_win = tenant.account_windows.get(account_id)
                        if acct_win is None:
                            acct_win = AccountSlidingWindow.load_from_conn(
                                conn, caller.tenant_id, account_id
                            )
                            tenant.account_windows[account_id] = acct_win

                        (
                            win_tx_count,
                            win_amount_cents,
                            win_unique_cps,
                            win_median_cents,
                            w_undo,
                        ) = acct_win.evaluate_and_stage(
                            conn,
                            caller.tenant_id,
                            account_id,
                            counterparty_id,
                            amount_cents,
                            ts,
                        )
                        window_undo_log.append(w_undo)

                        risk_score, decision, reasons = compute_single_tx_decision(
                            tx_obj,
                            policy,
                            win_tx_count=win_tx_count,
                            win_amount_cents=win_amount_cents,
                            win_unique_cps=win_unique_cps,
                            win_median_cents=win_median_cents,
                            sanction_hop=sanction_hop,
                            rules_prevalidated=True,
                        )

                        alert_dispatched = False
                        if decision == "REJECT":
                            if alert_quota_rem >= 1:
                                alert_quota_rem -= 1
                                alert_consumed_total += 1
                                last_alert_ts = ts
                                alert_dispatched = True
                                reasons.append("ALERT_QUOTA_CONSUMED")
                            else:
                                reasons.append("ALERT_POOL_DEPLETED")

                        decision_id = f"dec_{tx_id}"
                        conn.execute(
                            "INSERT INTO transactions("
                            "tx_id, tenant_id, batch_id, account_id, counterparty_id, amount_cents, "
                            "currency, channel, contact_email, ts, metadata_json"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                tx_id,
                                caller.tenant_id,
                                bid,
                                account_id,
                                counterparty_id,
                                amount_cents,
                                tx_obj["currency"],
                                tx_obj["channel"],
                                tx_obj["contact_email"],
                                ts,
                                json.dumps(tx_obj["metadata"], sort_keys=True),
                            ),
                        )
                        conn.execute(
                            "INSERT INTO risk_decisions("
                            "decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
                            "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
                            "sanction_hop, reasons_json, evaluated_at"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                decision_id,
                                tx_id,
                                caller.tenant_id,
                                account_id,
                                risk_score,
                                decision,
                                win_tx_count,
                                win_amount_cents,
                                win_unique_cps,
                                win_median_cents,
                                sanction_hop,
                                json.dumps(reasons),
                                ts,
                            ),
                        )

                        # 增量同步三跳传染图边（同批后续交易立即可见），并记入可逆撤销日志
                        contagion_idx.add_edge(account_id, counterparty_id, ts)
                        contagion_undo_log.append((account_id, counterparty_id, ts))

                        counts[decision] += 1
                        results.append(
                            {
                                "decision_id": decision_id,
                                "tx_id": tx_id,
                                "account_id": account_id,
                                "risk_score": risk_score,
                                "decision": decision,
                                "sanction_hop": sanction_hop,
                                "alert_dispatched": alert_dispatched,
                                "window": {
                                    "tx_count": win_tx_count,
                                    "amount_cents": win_amount_cents,
                                    "unique_counterparties": win_unique_cps,
                                    "median_cents": win_median_cents,
                                },
                                "reasons": reasons,
                            }
                        )

                    if alert_consumed_total > 0:
                        cur = conn.execute(
                            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                            (
                                alert_consumed_total,
                                last_alert_ts,
                                caller.tenant_id,
                                ALERT_QUOTA_BUCKET,
                                alert_consumed_total,
                            ),
                        )
                        if cur.rowcount != 1:
                            raise RuntimeError("Concurrent alert quota inconsistency")

                    conn.execute("COMMIT")
                except BaseException as exc:
                    # 四位一体强原子回滚：1) SQLite 交易/决策/配额 2) 三跳传染图 3) 滑动窗口 4) 零配额泄漏
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    for u_acct, u_cp, u_ts in reversed(contagion_undo_log):
                        contagion_idx.remove_edge(u_acct, u_cp, u_ts)
                    for w_rec in reversed(window_undo_log):
                        w_rec.window.rollback_stage(w_rec)
                    if isinstance(exc, sqlite3.IntegrityError):
                        raise ConflictError("Transaction ID already exists") from exc
                    raise

    return {
        "tenant_id": caller.tenant_id,
        "batch_id": bid,
        "evaluated_count": len(results),
        "decision_counts": counts,
        "results": results,
    }


def get_risk_decision_detail(
    db_path: str,
    caller: CallerContext,
    decision_id: str,
    *,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """查询本租户下的单笔风控决策完整详情（强制租户隔离，杜绝跨租户 IDOR）。"""
    did = parse_strict_str(decision_id, "decision_id", max_len=128)
    eng = engine if engine is not None else get_engine(db_path)
    with eng.pool.borrow() as conn:
        row = conn.execute(
            "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
            "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
            "sanction_hop, reasons_json, evaluated_at "
            "FROM risk_decisions WHERE tenant_id = ? AND decision_id = ?",
            (caller.tenant_id, did),
        ).fetchone()
    if not row:
        raise LookupError(f"Decision record not found: {did}")
    reasons_list = json.loads(row["reasons_json"])
    return {
        "decision_id": row["decision_id"],
        "tx_id": row["tx_id"],
        "tenant_id": row["tenant_id"],
        "account_id": row["account_id"],
        "risk_score": int(row["risk_score"]),
        "decision": row["decision"],
        "sanction_hop": int(row["sanction_hop"]),
        "alert_dispatched": "ALERT_QUOTA_CONSUMED" in reasons_list,
        "window": {
            "tx_count": int(row["win_tx_count"]),
            "amount_cents": int(row["win_amount_cents"]),
            "unique_counterparties": int(row["win_unique_counterparties"]),
            "median_cents": int(row["win_median_cents"]),
        },
        "reasons": reasons_list,
        "evaluated_at": int(row["evaluated_at"]),
    }
