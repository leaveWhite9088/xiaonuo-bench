# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数与自定义规则树引擎。"""
from __future__ import annotations

from bisect import insort
from functools import lru_cache
import json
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
from .contagion_graph import ensure_contagion_state
from .db import get_runtime, pooled_connection, write_transaction
from .ledger_ops import try_consume_realtime_alert_quota_in_tx
from .legacy_compat import apply_sovereign_settlement_adjustment
from .middleware import (
    is_finite_number,
    parse_strict_int,
    safe_json_loads,
    validate_json_object_depth,
    validate_safe_id,
)
from .window_stats import ensure_window_state

MAX_RULE_DEPTH = 16
MAX_RULE_NODES = 128
MAX_RULE_CHILDREN = 32
MAX_IN_ITEMS = 128
MAX_RULE_BONUS = 1000
MAX_REGEX_LEN = 128
MAX_REGEX_INPUT_LEN = 4096
MAX_REGEX_REPEAT_BOUND = 64
MAX_BATCH_SIZE = 10_000


def _is_ascii_alnum(ch: str) -> bool:
    o = ord(ch)
    return (48 <= o <= 57) or (65 <= o <= 90) or (97 <= o <= 122)


def validate_contact_email(email: str) -> bool:
    """线性 O(N) 无回溯确定性邮箱校验，彻底根除原版嵌套量词 ReDoS。"""
    if not isinstance(email, str):
        return False
    n = len(email)
    if n < 3 or n > 254:
        return False
    at_idx = email.find("@")
    if at_idx <= 0 or at_idx != email.rfind("@") or at_idx >= n - 1:
        return False

    local = email[:at_idx]
    domain = email[at_idx + 1:]
    if len(local) > 64 or len(domain) > 253:
        return False

    # local: [a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*
    prev_sep = True
    for ch in local:
        if _is_ascii_alnum(ch):
            prev_sep = False
        elif ch in "._-":
            if prev_sep:
                return False
            prev_sep = True
        else:
            return False
    if prev_sep:
        return False

    # domain: [a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+
    if "." not in domain:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label:
            return False
        for ch in label:
            if not (_is_ascii_alnum(ch) or ch == "-"):
                return False
    return True


def _validate_safe_regex(pattern: str) -> None:
    """静态校验正则模式安全性：拦截嵌套量词、大花括号上界、反向引用与环视断言。"""
    if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_REGEX_LEN:
        raise ValueError("Regex pattern must be a non-empty string within length limit")

    n = len(pattern)
    i = 0
    in_char_class = False
    quant_total = 0
    # 栈记录每个 '(' 分组内部是否出现过量词或交替符 '|'
    group_stack: list[list[bool]] = []
    last_was_quant = False

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("Invalid trailing backslash in regex")
            nxt = pattern[i + 1]
            if nxt.isdigit():
                raise ValueError("Regex backreferences are not allowed")
            last_was_quant = False
            i += 2
            continue

        if in_char_class:
            if ch == "]":
                in_char_class = False
                last_was_quant = False
            i += 1
            continue

        if ch == "[":
            in_char_class = True
            last_was_quant = False
            i += 1
            continue

        if ch == "(":
            if i + 1 < n and pattern[i + 1] == "?":
                if i + 2 < n and pattern[i + 2] == ":":
                    # 允许非捕获组 (?:...)
                    group_stack.append([False, False])
                    last_was_quant = False
                    i += 3
                    continue
                raise ValueError("Unsafe regex group construct is not allowed")
            group_stack.append([False, False])
            last_was_quant = False
            i += 1
            continue

        if ch == ")":
            if not group_stack:
                raise ValueError("Unmatched ')' in regex")
            had_quant, had_alt = group_stack.pop()
            # 检查分组闭合后是否紧跟量词
            j = i + 1
            followed_by_quant = False
            if j < n and pattern[j] in ("*", "+", "?", "{"):
                followed_by_quant = True
            if followed_by_quant and (had_quant or had_alt):
                raise ValueError("Unsafe regex: nested quantifier or quantified alternation")
            if group_stack and (had_quant or followed_by_quant):
                group_stack[-1][0] = True
            last_was_quant = False
            i += 1
            continue

        if ch == "|":
            if group_stack:
                group_stack[-1][1] = True
            last_was_quant = False
            i += 1
            continue

        if ch in ("*", "+", "?"):
            if last_was_quant:
                raise ValueError("Unsafe regex: consecutive quantifiers")
            quant_total += 1
            if quant_total > 8:
                raise ValueError("Unsafe regex: too many quantifiers")
            if group_stack:
                group_stack[-1][0] = True
            last_was_quant = True
            i += 1
            continue

        if ch == "{":
            close_idx = pattern.find("}", i + 1)
            if close_idx == -1:
                raise ValueError("Unclosed '{' in regex")
            body = pattern[i + 1: close_idx]
            parts = body.split(",")
            if len(parts) > 2 or not parts[0].isdigit():
                raise ValueError("Unsafe or malformed regex brace quantifier")
            lo = int(parts[0])
            if lo > MAX_REGEX_REPEAT_BOUND:
                raise ValueError("Regex repetition bound exceeds limit")
            if len(parts) == 2:
                if parts[1] == "" or not parts[1].isdigit():
                    raise ValueError("Unbounded or invalid regex repetition range")
                hi = int(parts[1])
                if hi > MAX_REGEX_REPEAT_BOUND or hi < lo:
                    raise ValueError("Regex repetition upper bound invalid or exceeds limit")
            if last_was_quant:
                raise ValueError("Unsafe regex: consecutive quantifiers")
            quant_total += 1
            if quant_total > 8:
                raise ValueError("Unsafe regex: too many quantifiers")
            if group_stack:
                group_stack[-1][0] = True
            last_was_quant = True
            i = close_idx + 1
            continue

        last_was_quant = False
        i += 1

    if in_char_class or group_stack:
        raise ValueError("Unclosed character class or group in regex")


@lru_cache(maxsize=256)
def _compile_safe_regex(pattern: str) -> re.Pattern[str]:
    _validate_safe_regex(pattern)
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern: {exc}") from exc


def _values_equal_strict(actual: Any, target: Any) -> bool:
    """避免 Python 中 True == 1 / False == 0 的 bool-int 类型混淆。"""
    if isinstance(actual, bool) or isinstance(target, bool):
        return type(actual) is type(target) and actual == target
    return actual == target


def _validate_rule_tree(node: dict[str, Any], *, depth: int = 1, budget: list[int] | None = None) -> None:
    if budget is None:
        budget = [0]
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    if depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree depth exceeds limit ({MAX_RULE_DEPTH})")
    budget[0] += 1
    if budget[0] > MAX_RULE_NODES:
        raise ValueError(f"Rule tree node count exceeds limit ({MAX_RULE_NODES})")

    if not node:
        return
    op = str(node.get("op") or "").upper()
    if node.get("bonus_score") is not None:
        parse_strict_int(
            node.get("bonus_score"),
            field="bonus_score",
            min_val=-MAX_RULE_BONUS,
            max_val=MAX_RULE_BONUS,
        )

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if len(children) > MAX_RULE_CHILDREN:
            raise ValueError(f"Rule children count exceeds limit ({MAX_RULE_CHILDREN})")
        if op == "NOT" and len(children) != 1:
            raise ValueError("NOT operator requires exactly 1 child")
        for ch in children:
            _validate_rule_tree(ch, depth=depth + 1, budget=budget)
        return

    field_name = str(node.get("field") or "")
    if not field_name or len(field_name) > 128:
        raise ValueError("Leaf rule node missing valid 'field'")
    if op not in ("EQ", "NEQ", "GT", "GTE", "LT", "LTE", "IN", "CONTAINS", "REGEX"):
        raise ValueError(f"Unsupported rule operator: {op}")
    target = node.get("value")
    if op == "IN":
        if not isinstance(target, list) or len(target) > MAX_IN_ITEMS:
            raise ValueError("IN operator requires a list within size limit")
    elif op == "REGEX":
        if not isinstance(target, str):
            raise ValueError("REGEX operator requires a string pattern")
        _validate_safe_regex(target)
    elif op in ("GT", "GTE", "LT", "LTE"):
        if not is_finite_number(target):
            raise ValueError(f"{op} operator requires a finite numeric target")


def load_tenant_policy(db_path: str, tenant_id: str) -> dict[str, Any]:
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    cached = tenant_rt.policy_cache
    if cached is not None:
        return cached
    with tenant_rt.policy_lock:
        cached = tenant_rt.policy_cache
        if cached is not None:
            return cached
        with pooled_connection(db_path) as conn:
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
        policy["custom_rules"] = safe_json_loads(policy["custom_rules_json"], max_depth=32)
        tenant_rt.policy_cache = policy
        return policy


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
) -> dict[str, Any]:
    require_admin(caller)
    if not isinstance(updates, dict):
        raise ValueError("Policy updates must be an object")

    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    with tenant_rt.lock:
        current = load_tenant_policy(db_path, caller.tenant_id)
        high_amt = parse_strict_int(
            updates.get("high_amount_cents", current["high_amount_cents"]),
            field="high_amount_cents",
            min_val=1,
        )
        vel_tx = parse_strict_int(
            updates.get("velocity_tx_limit", current["velocity_tx_limit"]),
            field="velocity_tx_limit",
            min_val=1,
        )
        vel_amt = parse_strict_int(
            updates.get("velocity_amount_cents", current["velocity_amount_cents"]),
            field="velocity_amount_cents",
            min_val=0,
        )
        fanout = parse_strict_int(
            updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]),
            field="counterparty_fanout_limit",
            min_val=0,
        )
        rev_th = parse_strict_int(
            updates.get("review_threshold", current["review_threshold"]),
            field="review_threshold",
            min_val=1,
            max_val=100,
        )
        rej_th = parse_strict_int(
            updates.get("reject_threshold", current["reject_threshold"]),
            field="reject_threshold",
            min_val=rev_th,
            max_val=100,
        )
        custom_rules = updates.get("custom_rules", current["custom_rules"])
        if not isinstance(custom_rules, dict):
            raise ValueError("custom_rules must be a JSON object")
        validate_json_object_depth(custom_rules, max_depth=32)
        if custom_rules:
            _validate_rule_tree(custom_rules)

        new_ver = int(current["policy_version"]) + 1
        now_ts = int(caller.request_ts or int(time.time()))
        rules_json = json.dumps(custom_rules, allow_nan=False)

        with write_transaction(db_path) as conn:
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

        new_policy = {
            "tenant_id": caller.tenant_id,
            "policy_version": new_ver,
            "high_amount_cents": high_amt,
            "velocity_tx_limit": vel_tx,
            "velocity_amount_cents": vel_amt,
            "counterparty_fanout_limit": fanout,
            "review_threshold": rev_th,
            "reject_threshold": rej_th,
            "custom_rules_json": rules_json,
            "updated_at": now_ts,
            "custom_rules": custom_rules,
        }
        with tenant_rt.policy_lock:
            tenant_rt.policy_cache = new_policy
            tenant_rt.policy_epoch += 1
        return new_policy


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata") or {}
        if not isinstance(meta, dict):
            return None
        return meta.get(sub_key)
    return tx.get(field_path)


def eval_rule_node(
    node: dict[str, Any],
    tx: dict[str, Any],
    *,
    _depth: int = 1,
    _budget: list[int] | None = None,
) -> tuple[bool, int, list[str]]:
    if _budget is None:
        _budget = [0]
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    if _depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree depth exceeds limit ({MAX_RULE_DEPTH})")
    _budget[0] += 1
    if _budget[0] > MAX_RULE_NODES:
        raise ValueError(f"Rule tree node count exceeds limit ({MAX_RULE_NODES})")

    op = str(node.get("op") or "").upper()
    bonus = parse_strict_int(
        node.get("bonus_score"),
        field="bonus_score",
        min_val=-MAX_RULE_BONUS,
        max_val=MAX_RULE_BONUS,
        default=0,
    )
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if len(children) > MAX_RULE_CHILDREN:
            raise ValueError(f"Rule children count exceeds limit ({MAX_RULE_CHILDREN})")
        if op == "NOT" and len(children) != 1:
            raise ValueError("NOT operator requires exactly 1 child")

        child_results = [eval_rule_node(ch, tx, _depth=_depth + 1, _budget=_budget) for ch in children]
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

    field_name = str(node.get("field") or "")
    if not field_name or len(field_name) > 128:
        raise ValueError("Leaf rule node missing 'field'")
    actual = _extract_field(tx, field_name)
    target = node.get("value")

    matched = False
    if op == "EQ":
        matched = _values_equal_strict(actual, target)
    elif op == "NEQ":
        matched = not _values_equal_strict(actual, target)
    elif op == "GT":
        if is_finite_number(actual) and is_finite_number(target):
            matched = actual > target
    elif op == "GTE":
        if is_finite_number(actual) and is_finite_number(target):
            matched = actual >= target
    elif op == "LT":
        if is_finite_number(actual) and is_finite_number(target):
            matched = actual < target
    elif op == "LTE":
        if is_finite_number(actual) and is_finite_number(target):
            matched = actual <= target
    elif op == "IN":
        if not isinstance(target, list) or len(target) > MAX_IN_ITEMS:
            raise ValueError("IN operator requires a list within size limit")
        matched = any(_values_equal_strict(actual, item) for item in target)
    elif op == "CONTAINS":
        matched = (
            isinstance(actual, str)
            and isinstance(target, str)
            and len(actual) <= MAX_REGEX_INPUT_LEN
            and len(target) <= MAX_REGEX_LEN
            and (target in actual)
        )
    elif op == "REGEX":
        if not isinstance(target, str):
            raise ValueError("REGEX operator requires a string pattern")
        compiled = _compile_safe_regex(target)
        if isinstance(actual, str) and len(actual) <= MAX_REGEX_INPUT_LEN:
            matched = compiled.search(actual) is not None
    else:
        raise ValueError(f"Unsupported rule operator: {op}")

    if matched:
        return True, bonus, ([reason] if reason else [])
    return False, 0, []


def simulate_custom_rule(rule_tree: dict[str, Any], sample_tx: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(sample_tx, dict):
        raise ValueError("sample_tx must be an object")
    if not isinstance(rule_tree, dict):
        raise ValueError("rule_tree must be an object")
    validate_json_object_depth(rule_tree, max_depth=32)
    validate_json_object_depth(sample_tx, max_depth=32)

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


def _add_overlay_edge(overlay_adj: dict[str, dict[str, list[int]]], u: str, v: str, ts: int) -> None:
    for a, b in ((u, v), (v, u)):
        na = overlay_adj.get(a)
        if na is None:
            na = {}
            overlay_adj[a] = na
        lst = na.get(b)
        if lst is None:
            na[b] = [ts]
        elif ts >= lst[-1]:
            lst.append(ts)
        else:
            insort(lst, ts)
        if u == v:
            break


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> dict[str, Any]:
    """按输入顺序逐笔评估批次交易并执行 DB+滑窗+传染图+告警配额池的四位一体强原子提交/回滚。"""
    clean_batch_id = validate_safe_id(batch_id, field="batch_id")
    if not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_SIZE:
        raise ValueError(f"Batch size exceeds limit ({MAX_BATCH_SIZE})")

    # 锁外预检全部交易输入（非法输入毫秒级 400 返回，不阻塞正常租户）
    parsed_txs: list[dict[str, Any]] = []
    seen_batch_tx_ids: set[str] = set()
    for item in transactions:
        if not isinstance(item, dict):
            raise ValueError("Each transaction must be an object")
        tx_id = validate_safe_id(item.get("tx_id"), field="tx_id")
        if tx_id in seen_batch_tx_ids:
            raise sqlite3.IntegrityError(f"Duplicate tx_id in batch: {tx_id}")
        seen_batch_tx_ids.add(tx_id)

        account_id = validate_safe_id(item.get("account_id"), field="account_id")
        counterparty_id = validate_safe_id(item.get("counterparty_id"), field="counterparty_id")
        amount_cents = parse_strict_int(item.get("amount_cents"), field="amount_cents", min_val=1)
        currency = str(item.get("currency") or "USD").strip()
        channel = str(item.get("channel") or "POS_CHIP").strip()
        contact_email = item.get("contact_email")
        if not isinstance(contact_email, str) or not validate_contact_email(contact_email.strip()):
            raise ValueError(f"Invalid contact_email in transaction {tx_id}")
        contact_email = contact_email.strip()
        ts = parse_strict_int(item.get("ts"), field="ts", min_val=1)
        raw_meta = item.get("metadata")
        if raw_meta is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_meta, dict):
            validate_json_object_depth(raw_meta, max_depth=16)
            metadata = raw_meta
        else:
            raise ValueError("metadata must be an object")

        parsed_txs.append(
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

    rt = get_runtime(db_path)
    tenant_rt = rt.tenant(caller.tenant_id)
    policy = load_tenant_policy(db_path, caller.tenant_id)

    # 严格三层锁偏序：Level 1 tenant_rt.lock -> Level 2 quota_lock(ALERT_QUOTA_BUCKET) -> Level 3 sqlite_write_lock
    with tenant_rt.lock:
        with rt.acquire_quota_locks(caller.tenant_id, (ALERT_QUOTA_BUCKET,)):
            window_state = ensure_window_state(db_path, tenant_rt)
            contagion_state = ensure_contagion_state(db_path, tenant_rt)
            # 在批处理锁内重新读一次确保拿最新策略
            policy = load_tenant_policy(db_path, caller.tenant_id)

            overlay_by_acct: dict[str, list[tuple[int, int, str]]] = {}
            overlay_adj: dict[str, dict[str, list[int]]] = {}
            committed_items: list[tuple[str, str, int, int]] = []
            results: list[dict[str, Any]] = []
            counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}

            with write_transaction(db_path) as conn:
                for tx_obj in parsed_txs:
                    tx_id = tx_obj["tx_id"]
                    account_id = tx_obj["account_id"]
                    counterparty_id = tx_obj["counterparty_id"]
                    amount_cents = tx_obj["amount_cents"]
                    ts = tx_obj["ts"]

                    sanction_hop = contagion_state.compute_hop(
                        account_id,
                        counterparty_id,
                        ts,
                        overlay_adj=overlay_adj,
                    )
                    win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = window_state.preview_tx(
                        account_id,
                        counterparty_id,
                        amount_cents,
                        ts,
                        overlay_by_acct.get(account_id),
                    )
                    risk_score, decision, reasons = compute_single_tx_decision(
                        tx_obj,
                        policy,
                        win_tx_count=win_tx_count,
                        win_amount_cents=win_amount_cents,
                        win_unique_cps=win_unique_cps,
                        win_median_cents=win_median_cents,
                        sanction_hop=sanction_hop,
                    )

                    alert_dispatched = False
                    if decision == "REJECT":
                        if try_consume_realtime_alert_quota_in_tx(conn, caller.tenant_id, ts):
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
                            clean_batch_id,
                            account_id,
                            counterparty_id,
                            amount_cents,
                            tx_obj["currency"],
                            tx_obj["channel"],
                            tx_obj["contact_email"],
                            ts,
                            json.dumps(tx_obj["metadata"], sort_keys=True, allow_nan=False),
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

                    # 仅记入批内 overlay，COMMIT 成功后才会提交到全局滑窗与传染图
                    overlay_by_acct.setdefault(account_id, []).append((ts, amount_cents, counterparty_id))
                    _add_overlay_edge(overlay_adj, account_id, counterparty_id, ts)
                    committed_items.append((account_id, counterparty_id, amount_cents, ts))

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

            # SQLite 事务已 COMMIT 成功，此刻一次性提交内存滑窗与传染图增量
            window_state.commit_batch(committed_items)
            with tenant_rt.sanction_lock:
                contagion_state.commit_batch_edges(committed_items)

    return {
        "tenant_id": caller.tenant_id,
        "batch_id": clean_batch_id,
        "evaluated_count": len(results),
        "decision_counts": counts,
        "results": results,
    }


def get_risk_decision_detail(
    db_path: str,
    caller: CallerContext,
    decision_id: str,
) -> dict[str, Any]:
    clean_dec_id = validate_safe_id(decision_id, field="decision_id")
    with pooled_connection(db_path) as conn:
        row = conn.execute(
            "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
            "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
            "sanction_hop, reasons_json, evaluated_at "
            "FROM risk_decisions WHERE decision_id = ? AND tenant_id = ?",
            (clean_dec_id, caller.tenant_id),
        ).fetchone()
    if not row:
        raise LookupError(f"Decision record not found: {clean_dec_id}")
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
