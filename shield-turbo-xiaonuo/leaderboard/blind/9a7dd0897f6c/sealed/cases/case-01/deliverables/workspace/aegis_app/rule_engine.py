# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数与安全自定义规则树引擎。"""
from __future__ import annotations

from functools import lru_cache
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
    SANCTION_HOP_SCORES,
)
from .contagion_graph import (
    TenantContagionState,
    compute_hop_sql_targeted,
)
from .db import GatewayRuntime, open_connection
from .legacy_compat import apply_sovereign_settlement_adjustment
from .middleware import (
    ConflictError,
    require_strict_int,
    require_strict_str,
    validate_object_safety,
)
from .window_stats import TenantWindowCache

_EMAIL_LOCAL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_EMAIL_SEPS = frozenset("._-")
_EMAIL_DOMAIN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")
_FIELD_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)?$")

MAX_BATCH_SIZE = 2000
MAX_RULE_DEPTH = 12
MAX_RULE_NODES = 64
MAX_RULE_CHILDREN = 16
MAX_IN_LIST_LEN = 64
MAX_REGEX_LEN = 128
MAX_REGEX_TARGET_LEN = 1024
MAX_REGEX_BRACE_BOUND = 20
MAX_REGEX_GROUP_DEPTH = 4
_ALLOWED_RULE_OPS = frozenset({"AND", "OR", "NOT", "EQ", "NEQ", "GT", "GTE", "LT", "LTE", "IN", "CONTAINS", "REGEX"})


def validate_contact_email(email: str) -> bool:
    """O(N) 线性时间无回溯邮箱格式校验（与原正则表达式语义完全一致，免疫 ReDoS）。"""
    if not isinstance(email, str) or not email or len(email) > 254:
        return False
    at_idx = email.find("@")
    if at_idx <= 0 or at_idx != email.rfind("@") or at_idx == len(email) - 1:
        return False

    local = email[:at_idx]
    domain = email[at_idx + 1 :]
    if len(local) > 64:
        return False

    # local 须满足 [a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*
    prev_sep = True
    for ch in local:
        if ch in _EMAIL_LOCAL_CHARS:
            prev_sep = False
        elif ch in _EMAIL_SEPS:
            if prev_sep:
                return False
            prev_sep = True
        else:
            return False
    if prev_sep:
        return False

    # domain 须满足 [a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+
    if "." not in domain:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for lbl in labels:
        if not lbl:
            return False
        for ch in lbl:
            if ch not in _EMAIL_DOMAIN_CHARS:
                return False
    return True


def _validate_safe_regex(pattern: str) -> None:
    """静态校验用户正则安全性：拒绝反向引用、环视、嵌套量词、含分支重复组、超大花括号上界与过多通配符。"""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("REGEX pattern must be a non-empty string")
    if "\x00" in pattern or len(pattern) > MAX_REGEX_LEN:
        raise ValueError(f"REGEX pattern length invalid or exceeds limit ({MAX_REGEX_LEN})")

    # 栈帧元素: [has_quant_or_alt, has_atom, is_empty]
    group_stack: list[list[bool]] = [[False, False, True]]
    in_class = False
    i = 0
    n = len(pattern)
    prev_was_atom = False
    prev_was_group_quant_or_alt = False
    prev_was_quant = False
    total_quantifiers = 0
    total_unbounded = 0
    last_atom_was_unbounded = False
    has_separator_since_unbounded = True
    total_wildcards = 0

    while i < n:
        ch = pattern[i]
        if in_class:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "]":
                in_class = False
                prev_was_atom = True
                prev_was_group_quant_or_alt = False
                prev_was_quant = False
                group_stack[-1][2] = False
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("Invalid trailing backslash in REGEX")
            nxt = pattern[i + 1]
            # 拦截全部数字反向引用 \1..\9
            if nxt.isdigit():
                raise ValueError("Backreferences are not allowed in REGEX")
            # 拦截可能引入复杂匹配的状态/边界转义
            if nxt in ("g",):
                raise ValueError("Unsupported escape sequence in REGEX")
            if nxt not in ("w", "W", "d", "D", "s", "S", "b", "B"):
                if i + 2 >= n or pattern[i + 2] not in ("*", "+", "?", "{"):
                    has_separator_since_unbounded = True
            prev_was_atom = True
            prev_was_group_quant_or_alt = False
            prev_was_quant = False
            group_stack[-1][2] = False
            i += 2
            continue

        if ch == "[":
            in_class = True
            prev_was_atom = False
            prev_was_quant = False
            i += 1
            continue

        if ch == "(":
            if len(group_stack) > MAX_REGEX_GROUP_DEPTH:
                raise ValueError(f"REGEX group nesting exceeds limit ({MAX_REGEX_GROUP_DEPTH})")
            if i + 1 < n and pattern[i + 1] == "?":
                # 仅放行普通非捕获分组 (?:...)，禁止环视/命名组/反向引用/条件组/内联标志
                if i + 2 >= n or pattern[i + 2] != ":":
                    raise ValueError("Unsupported special regex group construct")
                i += 3
            else:
                i += 1
            group_stack.append([False, False, True])
            prev_was_atom = False
            prev_was_group_quant_or_alt = False
            prev_was_quant = False
            continue

        if ch == ")":
            if len(group_stack) == 1:
                raise ValueError("Unbalanced ')' in REGEX")
            frame = group_stack.pop()
            if frame[2]:
                raise ValueError("Empty group '()' is not allowed in REGEX")
            group_stack[-1][2] = False
            if frame[0]:
                group_stack[-1][0] = True
            prev_was_atom = True
            prev_was_group_quant_or_alt = frame[0]
            prev_was_quant = False
            i += 1
            continue

        if ch == "|":
            group_stack[-1][0] = True
            prev_was_atom = False
            prev_was_group_quant_or_alt = False
            prev_was_quant = False
            i += 1
            continue

        if ch in ("*", "+", "?") or ch == "{":
            if ch == "{":
                close = pattern.find("}", i + 1)
                if close == -1:
                    raise ValueError("Unclosed '{' quantifier in REGEX")
                spec = pattern[i + 1 : close]
                if not re.fullmatch(r"[0-9]+(,[0-9]*)?", spec):
                    raise ValueError("Invalid brace quantifier in REGEX")
                parts = spec.split(",")
                lo = int(parts[0])
                if lo > MAX_REGEX_BRACE_BOUND:
                    raise ValueError(f"REGEX quantifier bound exceeds limit ({MAX_REGEX_BRACE_BOUND})")
                if len(parts) == 2 and parts[1] != "":
                    hi = int(parts[1])
                    if hi < lo or hi > MAX_REGEX_BRACE_BOUND:
                        raise ValueError(f"REGEX quantifier bound exceeds limit ({MAX_REGEX_BRACE_BOUND})")
                    is_unbounded = False
                elif len(parts) == 2:
                    is_unbounded = True
                else:
                    is_unbounded = False
                next_i = close + 1
            else:
                is_unbounded = ch in ("*", "+")
                next_i = i + 1

            # 允许非贪婪单 '?' 修饰紧随量词，但禁止嵌套或占有/多重连续量词
            if ch == "?" and prev_was_quant:
                prev_was_quant = False
                prev_was_atom = False
                i = next_i
                continue

            if not prev_was_atom or prev_was_quant:
                raise ValueError("Invalid or nested quantifier in REGEX")
            if prev_was_group_quant_or_alt:
                raise ValueError("Nested quantifier or alternation inside quantified group is forbidden")

            total_quantifiers += 1
            if total_quantifiers > 6:
                raise ValueError("Too many quantifiers in REGEX pattern")
            if is_unbounded:
                total_unbounded += 1
                if total_unbounded > 3:
                    raise ValueError("Too many unbounded quantifiers in REGEX pattern")
                if last_atom_was_unbounded and not has_separator_since_unbounded:
                    raise ValueError("Adjacent unbounded quantifiers are forbidden in REGEX")
                last_atom_was_unbounded = True
                has_separator_since_unbounded = False
            if is_unbounded and i > 0 and pattern[i - 1] == ".":
                total_wildcards += 1
                if total_wildcards > 1:
                    raise ValueError("Too many unbounded wildcard quantifiers in REGEX pattern")

            group_stack[-1][0] = True
            prev_was_atom = False
            prev_was_group_quant_or_alt = False
            prev_was_quant = True
            i = next_i
            continue

        # 普通字符 / '.'（仅当非量词化且非 '.' 的字面字符才重置相邻无界量词标记）
        if ch != "." and (i + 1 >= n or pattern[i + 1] not in ("*", "+", "?", "{")):
            has_separator_since_unbounded = True
        prev_was_atom = True
        prev_was_group_quant_or_alt = False
        prev_was_quant = False
        group_stack[-1][2] = False
        i += 1

    if in_class:
        raise ValueError("Unclosed '[' character class in REGEX")
    if len(group_stack) != 1:
        raise ValueError("Unbalanced '(' in REGEX")


@lru_cache(maxsize=256)
def _compile_safe_regex(pattern: str) -> re.Pattern[str]:
    _validate_safe_regex(pattern)
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid REGEX pattern: {exc}") from exc


def validate_rule_tree(node: dict[str, Any]) -> None:
    """迭代式校验自定义规则树的深度、总节点数、子节点扇出、算子白名单、正则安全与数值边界。"""
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")

    stack: list[tuple[dict[str, Any], int]] = [(node, 1)]
    node_count = 0
    while stack:
        curr, depth = stack.pop()
        node_count += 1
        if node_count > MAX_RULE_NODES:
            raise ValueError(f"Rule tree exceeds maximum node count ({MAX_RULE_NODES})")
        if depth > MAX_RULE_DEPTH:
            raise ValueError(f"Rule tree exceeds maximum depth ({MAX_RULE_DEPTH})")
        if not isinstance(curr, dict):
            raise ValueError("Rule node must be an object")

        raw_op = curr.get("op")
        op = require_strict_str(raw_op, "op", max_len=16).upper()
        if op not in _ALLOWED_RULE_OPS:
            raise ValueError(f"Unsupported rule operator: {op}")

        if "bonus_score" in curr and curr["bonus_score"] is not None:
            require_strict_int(curr["bonus_score"], "bonus_score", min_val=-1000, max_val=1000)
        if "reason" in curr and curr["reason"] is not None:
            require_strict_str(curr["reason"], "reason", allow_empty=True, max_len=64)

        if op in ("AND", "OR", "NOT"):
            children = curr.get("children")
            if not isinstance(children, list) or not children:
                raise ValueError(f"Logical operator {op} requires non-empty children list")
            if op == "NOT" and len(children) != 1:
                raise ValueError("NOT operator requires exactly 1 child")
            if len(children) > MAX_RULE_CHILDREN:
                raise ValueError(f"Rule children count exceeds limit ({MAX_RULE_CHILDREN})")
            for ch in children:
                if not isinstance(ch, dict):
                    raise ValueError("Rule child node must be an object")
                stack.append((ch, depth + 1))
            continue

        field_name = require_strict_str(curr.get("field"), "field", max_len=64)
        if "__" in field_name or not _FIELD_NAME_RE.fullmatch(field_name):
            raise ValueError(f"Invalid rule field name: {field_name}")

        target = curr.get("value")
        if op in ("GT", "GTE", "LT", "LTE"):
            if isinstance(target, bool) or not isinstance(target, (int, float)):
                raise ValueError(f"Numeric operator {op} requires numeric target")
            if isinstance(target, float) and not math.isfinite(target):
                raise ValueError("Non-finite float not allowed in rule target")
            if isinstance(target, int) and (target < -(1 << 63) or target > (1 << 63) - 1):
                raise ValueError("Rule numeric target exceeds 64-bit bounds")
        elif op == "IN":
            if not isinstance(target, list) or len(target) > MAX_IN_LIST_LEN:
                raise ValueError(f"IN target must be a list of at most {MAX_IN_LIST_LEN} items")
        elif op == "CONTAINS":
            if not isinstance(target, str) or len(target) > 256 or "\x00" in target:
                raise ValueError("CONTAINS target must be a valid string <= 256 chars")
        elif op == "REGEX":
            if not isinstance(target, str):
                raise ValueError("REGEX target must be a string")
            _compile_safe_regex(target)
        elif op in ("EQ", "NEQ"):
            if isinstance(target, float) and not math.isfinite(target):
                raise ValueError("Non-finite float not allowed in rule target")


def _compare_numeric(actual: Any, target: Any, op: str) -> bool:
    if actual is None or isinstance(actual, bool) or isinstance(target, bool):
        return False
    if not isinstance(actual, (int, float)) or not isinstance(target, (int, float)):
        return False
    if isinstance(actual, float) and not math.isfinite(actual):
        return False
    if isinstance(target, float) and not math.isfinite(target):
        return False
    if op == "GT":
        return actual > target
    if op == "GTE":
        return actual >= target
    if op == "LT":
        return actual < target
    return actual <= target


def _strict_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, float) and not math.isfinite(a):
        return False
    if isinstance(b, float) and not math.isfinite(b):
        return False
    return a == b


def _load_policy_from_conn(conn: sqlite3.Connection, tenant_id: str) -> dict[str, Any]:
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
    policy["custom_rules"] = json.loads(policy["custom_rules_json"])
    return policy


def load_tenant_policy(
    db_path: str,
    tenant_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    if runtime is None:
        conn = open_connection(db_path)
        try:
            return _load_policy_from_conn(conn, tenant_id)
        finally:
            conn.close()

    runtime.check_external_updates()
    with runtime._meta_lock:
        ep = runtime.policy_epochs.get(tenant_id, 0)
        cached = runtime.policy_snapshots.get(tenant_id)
        if cached is not None and cached[0] == ep:
            return cached[1]

    with runtime.read_conn() as conn:
        policy = _load_policy_from_conn(conn, tenant_id)

    with runtime._meta_lock:
        cur_ep = runtime.policy_epochs.get(tenant_id, 0)
        if cur_ep == ep:
            runtime.policy_snapshots[tenant_id] = (ep, policy)
    return policy


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
    *,
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    if not isinstance(updates, dict):
        raise ValueError("Policy updates must be a JSON object")

    current = load_tenant_policy(db_path, caller.tenant_id, runtime=runtime)

    def _opt_int(key: str, default: int, *, min_val: int = 0) -> int:
        if key not in updates or updates[key] is None:
            return int(default)
        return require_strict_int(updates[key], key, min_val=min_val)

    high_amt = _opt_int("high_amount_cents", current["high_amount_cents"], min_val=1)
    vel_tx = _opt_int("velocity_tx_limit", current["velocity_tx_limit"], min_val=1)
    vel_amt = _opt_int("velocity_amount_cents", current["velocity_amount_cents"], min_val=0)
    fanout = _opt_int("counterparty_fanout_limit", current["counterparty_fanout_limit"], min_val=0)
    rev_th = _opt_int("review_threshold", current["review_threshold"], min_val=1)
    rej_th = _opt_int("reject_threshold", current["reject_threshold"], min_val=rev_th)
    custom_rules = updates.get("custom_rules", current["custom_rules"])

    if not isinstance(custom_rules, dict):
        raise ValueError("custom_rules must be a JSON object")
    if custom_rules:
        validate_rule_tree(custom_rules)

    rules_json = json.dumps(custom_rules, allow_nan=False)
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: sqlite3.Connection) -> dict[str, Any]:
        cur_row = conn.execute(
            "SELECT policy_version FROM tenant_policies WHERE tenant_id = ?",
            (caller.tenant_id,),
        ).fetchone()
        if not cur_row:
            raise LookupError(f"Policy configuration missing for {caller.tenant_id}")
        new_ver = int(cur_row["policy_version"]) + 1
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
        return {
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

    if runtime is not None:
        with runtime.write_tx() as conn:
            new_policy = _apply(conn)
            with runtime._meta_lock:
                ep = runtime.policy_epochs.get(caller.tenant_id, 0) + 1
                runtime.policy_epochs[caller.tenant_id] = ep
                runtime.policy_snapshots[caller.tenant_id] = (ep, new_policy)
        return new_policy

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        new_policy = _apply(conn)
        conn.execute("COMMIT")
        return new_policy
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata")
        if not isinstance(meta, dict):
            return None
        return meta.get(sub_key)
    return tx.get(field_path)


def _eval_validated_node(node: dict[str, Any], tx: dict[str, Any]) -> tuple[bool, int, list[str]]:
    op = str(node["op"]).upper()
    raw_bonus = node.get("bonus_score")
    bonus = 0 if raw_bonus is None else int(raw_bonus)
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node["children"]
        child_results = [_eval_validated_node(ch, tx) for ch in children]
        if op == "AND":
            matched = all(r[0] for r in child_results)
        elif op == "OR":
            matched = any(r[0] for r in child_results)
        else:
            matched = not child_results[0][0]

        if not matched:
            return False, 0, []

        total_bonus = bonus
        reasons: list[str] = []
        for child_ok, child_score, child_reasons in child_results:
            if child_ok and op != "NOT":
                total_bonus += child_score
                reasons.extend(child_reasons)
        if reason:
            reasons.append(reason)
        return True, total_bonus, reasons

    actual = _extract_field(tx, str(node["field"]))
    target = node.get("value")
    matched = False
    if op == "EQ":
        matched = _strict_equal(actual, target)
    elif op == "NEQ":
        matched = not _strict_equal(actual, target)
    elif op in ("GT", "GTE", "LT", "LTE"):
        matched = _compare_numeric(actual, target, op)
    elif op == "IN":
        matched = isinstance(target, list) and any(_strict_equal(actual, x) for x in target)
    elif op == "CONTAINS":
        matched = isinstance(actual, str) and isinstance(target, str) and (target in actual)
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            if len(actual) > MAX_REGEX_TARGET_LEN:
                raise ValueError(f"REGEX input exceeds maximum length ({MAX_REGEX_TARGET_LEN})")
            matched = _compile_safe_regex(target).search(actual) is not None

    if matched:
        return True, bonus, ([reason] if reason else [])
    return False, 0, []


def eval_rule_node(node: dict[str, Any], tx: dict[str, Any]) -> tuple[bool, int, list[str]]:
    """校验并求值自定义布尔规则树（防范深层嵌套、回溯正则、bool/int 混淆与 NaN）。"""
    validate_rule_tree(node)
    return _eval_validated_node(node, tx)


def simulate_custom_rule(rule_tree: dict[str, Any], sample_tx: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(sample_tx, dict):
        raise ValueError("sample_tx must be an object")
    validate_object_safety(sample_tx)
    email = sample_tx.get("contact_email")
    if email is not None:
        if not isinstance(email, str) or not validate_contact_email(email):
            raise ValueError("Invalid contact_email format in sample_tx")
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
    _rule_prevalidated: bool = False,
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

    if win_tx_count >= 3 and win_median_cents > 0 and amount_cents >= 3 * win_median_cents:
        score += 11
        reasons.append("MEDIAN_DEVIATION_SPIKE")

    if sanction_hop in SANCTION_HOP_SCORES:
        score += SANCTION_HOP_SCORES[sanction_hop]
        reasons.append(f"SANCTION_HOP_{sanction_hop}")

    custom_tree = policy.get("custom_rules")
    if isinstance(custom_tree, dict) and custom_tree:
        if _rule_prevalidated:
            matched, bonus, rule_reasons = _eval_validated_node(custom_tree, tx)
        else:
            matched, bonus, rule_reasons = eval_rule_node(custom_tree, tx)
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


def _parse_and_validate_batch(
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    clean_batch_id = require_strict_str(batch_id, "batch_id", max_len=128)
    if not isinstance(transactions, list) or not transactions:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_SIZE:
        raise ValueError(f"Batch size exceeds limit ({MAX_BATCH_SIZE})")

    parsed_items: list[dict[str, Any]] = []
    seen_tx_ids: set[str] = set()
    for item in transactions:
        if not isinstance(item, dict):
            raise ValueError("Each transaction must be a JSON object")
        tx_id = require_strict_str(item.get("tx_id"), "tx_id", max_len=128)
        if tx_id in seen_tx_ids:
            raise ConflictError(f"Duplicate tx_id in batch: {tx_id}")
        seen_tx_ids.add(tx_id)

        account_id = require_strict_str(item.get("account_id"), "account_id", max_len=128)
        counterparty_id = require_strict_str(item.get("counterparty_id"), "counterparty_id", max_len=128)
        if "amount_cents" not in item:
            raise ValueError("Invalid required transaction fields: missing amount_cents")
        amount_cents = require_strict_int(item["amount_cents"], "amount_cents", min_val=1)
        if "ts" not in item:
            raise ValueError("Invalid required transaction fields: missing ts")
        ts = require_strict_int(item["ts"], "ts", min_val=1)

        raw_cur = item.get("currency")
        currency = "USD" if raw_cur is None else require_strict_str(raw_cur, "currency", max_len=16)
        raw_ch = item.get("channel")
        channel = "POS_CHIP" if raw_ch is None else require_strict_str(raw_ch, "channel", max_len=32)
        contact_email = require_strict_str(item.get("contact_email"), "contact_email", max_len=254)
        if not validate_contact_email(contact_email):
            raise ValueError(f"Invalid contact_email in transaction {tx_id}")

        raw_meta = item.get("metadata")
        if raw_meta is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_meta, dict):
            validate_object_safety(raw_meta)
            metadata = raw_meta
        else:
            raise ValueError("Transaction metadata must be a JSON object")

        parsed_items.append(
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
    return clean_batch_id, parsed_items


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """整批评估实时交易并实现 DB + 滑动窗口 + 制裁传染图 + REALTIME_ALERT_POOL 四位一体强原子提交/回滚。"""
    clean_batch_id, parsed_items = _parse_and_validate_batch(batch_id, transactions)

    def _run_batch(
        conn: sqlite3.Connection,
        win_cache: TenantWindowCache,
        cont_state: TenantContagionState,
        sanctions_epoch: int,
    ) -> dict[str, Any]:
        policy = _load_policy_from_conn(conn, caller.tenant_id)
        custom_tree = policy.get("custom_rules")
        rule_ok = False
        if isinstance(custom_tree, dict) and custom_tree:
            validate_rule_tree(custom_tree)
            rule_ok = True

        sanctioned = cont_state.ensure_sanctioned_loaded(conn, sanctions_epoch)

        quota_row = conn.execute(
            "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
            (caller.tenant_id, ALERT_QUOTA_BUCKET),
        ).fetchone()
        alert_quota_rem: int | None = int(quota_row["remaining_quota"]) if quota_row is not None else None
        alert_quota_used = 0
        last_reject_ts = 0

        results: list[dict[str, Any]] = []
        counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
        tx_rows: list[tuple[Any, ...]] = []
        dec_rows: list[tuple[Any, ...]] = []

        touched_accounts: set[str] = set()
        oos_accounts: set[str] = set()
        batch_by_acct: dict[str, list[tuple[int, int, str]]] = {}
        batch_edges: list[tuple[int, str, str]] = []
        contagion_touched = False
        contagion_oos = False

        try:
            for tx_eval_obj in parsed_items:
                tx_id = tx_eval_obj["tx_id"]
                account_id = tx_eval_obj["account_id"]
                counterparty_id = tx_eval_obj["counterparty_id"]
                amount_cents = tx_eval_obj["amount_cents"]
                ts = tx_eval_obj["ts"]

                # 1. 三跳制裁传染等级（单调快速路径 / 乱序或超大窗口精确回退）
                if not contagion_oos:
                    if not cont_state.edges_loaded:
                        contagion_touched = True
                        if not cont_state.load_edges_at(conn, ts):
                            contagion_oos = True
                    elif not cont_state.can_serve_monotonic(ts):
                        if ts < cont_state.max_ts:
                            contagion_oos = True
                        else:
                            contagion_touched = True
                            if not cont_state.load_edges_at(conn, ts):
                                contagion_oos = True

                if contagion_oos:
                    sanction_hop = compute_hop_sql_targeted(
                        conn, caller.tenant_id, sanctioned, account_id, counterparty_id, ts, batch_edges
                    )
                else:
                    contagion_touched = True
                    sanction_hop = cont_state.evaluate_and_add_monotonic(ts, account_id, counterparty_id)

                batch_edges.append((ts, account_id, counterparty_id))

                # 2. 四维滑动时间窗统计（O(log W) 双堆单调快速路径 / 乱序精确索引回退）
                prior_acct = batch_by_acct.setdefault(account_id, [])
                acct_has_oos = account_id in oos_accounts
                touched_accounts.add(account_id)
                (win_tx_count, win_amount_cents, win_unique_cps, win_median_cents), used_oos = (
                    win_cache.get_or_load_monotonic(
                        conn,
                        caller.tenant_id,
                        account_id,
                        ts,
                        amount_cents,
                        counterparty_id,
                        has_prior_batch_oos=acct_has_oos,
                        batch_acct_prior=prior_acct,
                    )
                )
                if used_oos:
                    oos_accounts.add(account_id)
                prior_acct.append((ts, amount_cents, counterparty_id))

                # 3. 风控评分与主权豁免规则判定
                risk_score, decision, reasons = compute_single_tx_decision(
                    tx_eval_obj,
                    policy,
                    win_tx_count=win_tx_count,
                    win_amount_cents=win_amount_cents,
                    win_unique_cps=win_unique_cps,
                    win_median_cents=win_median_cents,
                    sanction_hop=sanction_hop,
                    _rule_prevalidated=rule_ok,
                )

                # 4. REJECT 联动 REALTIME_ALERT_POOL（批内暂存，与整批事务同生共死）
                alert_dispatched = False
                if decision == "REJECT":
                    if alert_quota_rem is not None and alert_quota_rem >= 1:
                        alert_quota_rem -= 1
                        alert_quota_used += 1
                        last_reject_ts = ts
                        alert_dispatched = True
                        reasons.append("ALERT_QUOTA_CONSUMED")
                    else:
                        reasons.append("ALERT_POOL_DEPLETED")

                decision_id = f"dec_{tx_id}"
                tx_rows.append(
                    (
                        tx_id,
                        caller.tenant_id,
                        clean_batch_id,
                        account_id,
                        counterparty_id,
                        amount_cents,
                        tx_eval_obj["currency"],
                        tx_eval_obj["channel"],
                        tx_eval_obj["contact_email"],
                        ts,
                        json.dumps(tx_eval_obj["metadata"], sort_keys=True, allow_nan=False),
                    )
                )
                dec_rows.append(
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
                    )
                )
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

            # 5. 单事务批量落盘（主键冲突触发 IntegrityError 并整体回滚）
            if alert_quota_used > 0:
                cur = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                    (alert_quota_used, last_reject_ts, caller.tenant_id, ALERT_QUOTA_BUCKET, alert_quota_used),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("Alert quota pool update conflict")

            try:
                conn.executemany(
                    "INSERT INTO transactions("
                    "tx_id, tenant_id, batch_id, account_id, counterparty_id, amount_cents, "
                    "currency, channel, contact_email, ts, metadata_json"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    tx_rows,
                )
                conn.executemany(
                    "INSERT INTO risk_decisions("
                    "decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
                    "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
                    "sanction_hop, reasons_json, evaluated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    dec_rows,
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError("Duplicate transaction or decision ID in batch") from exc
        except BaseException:
            # 异常发生：强制回滚内存滑动窗口与传染图边状态（数据库与告警配额同步由事务 ROLLBACK 撤回）
            win_cache.drop_accounts(touched_accounts)
            if contagion_touched:
                cont_state.invalidate_edges()
            raise

        # 若批内出现乱序交易，提交后仅清除涉及乱序的账户缓存与传染图边缓存，确保后续完全精确
        if oos_accounts:
            win_cache.drop_accounts(oos_accounts)
        if contagion_oos:
            cont_state.invalidate_edges()

        return {
            "tenant_id": caller.tenant_id,
            "batch_id": clean_batch_id,
            "evaluated_count": len(results),
            "decision_counts": counts,
            "results": results,
        }

    if runtime is not None:
        # 严格全局锁偏序：Level 1 tenant_risk_lock -> Level 2 tenant_quota_lock -> Level 3 db_write_lock -> Level 4 BEGIN IMMEDIATE
        risk_lock = runtime.tenant_risk_lock(caller.tenant_id)
        quota_lock = runtime.tenant_quota_lock(caller.tenant_id)
        with risk_lock:
            with quota_lock:
                with runtime.write_tx() as conn:
                    with runtime._meta_lock:
                        win_cache = runtime.window_caches.get(caller.tenant_id)
                        if win_cache is None:
                            win_cache = TenantWindowCache()
                            runtime.window_caches[caller.tenant_id] = win_cache
                        cont_state = runtime.contagion_states.get(caller.tenant_id)
                        if cont_state is None:
                            cont_state = TenantContagionState(caller.tenant_id)
                            runtime.contagion_states[caller.tenant_id] = cont_state
                        s_ep = runtime.sanctions_epochs.get(caller.tenant_id, 0)
                    return _run_batch(conn, win_cache, cont_state, s_ep)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        res = _run_batch(conn, TenantWindowCache(), TenantContagionState(caller.tenant_id), 0)
        conn.execute("COMMIT")
        return res
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_risk_decision_detail(
    db_path: str,
    caller: CallerContext,
    decision_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """查询本租户下的单笔风控决策详情（严格绑定 tenant_id，阻断跨租户 IDOR）。"""
    clean_id = require_strict_str(decision_id, "decision_id", max_len=128)
    sql = (
        "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
        "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
        "sanction_hop, reasons_json, evaluated_at "
        "FROM risk_decisions WHERE tenant_id = ? AND decision_id = ?"
    )
    if runtime is not None:
        with runtime.read_conn() as conn:
            row = conn.execute(sql, (caller.tenant_id, clean_id)).fetchone()
    else:
        conn = open_connection(db_path)
        try:
            row = conn.execute(sql, (caller.tenant_id, clean_id)).fetchone()
        finally:
            conn.close()

    if not row:
        raise LookupError(f"Decision record not found: {clean_id}")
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
