# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数与自定义规则树引擎。"""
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
    SANCTION_HOP_SCORES,
)
from .contagion_graph import get_sanctioned_entities, get_tenant_contagion_state
from .db import get_db_connection
from .legacy_compat import apply_sovereign_settlement_adjustment
from .runtime import get_tenant_runtime, strict_int
from .window_stats import get_tenant_window_state

# 线性无回溯邮箱正则（彻底消除嵌套量词 ReDoS 风险）
PARTNER_EMAIL_PATTERN = re.compile(
    r"^[a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
)
MAX_EMAIL_LEN = 254
MAX_RULE_DEPTH = 16
MAX_RULE_NODES = 128
MAX_REGEX_LEN = 128
MAX_BATCH_SIZE = 2000

_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*?][^)]*\)[+*?{]")
_BACKREF_RE = re.compile(r"\\[1-9]")
_BRACE_QUANT_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")


def validate_contact_email(email: str) -> bool:
    if not isinstance(email, str) or not email or len(email) > MAX_EMAIL_LEN:
        return False
    return PARTNER_EMAIL_PATTERN.match(email) is not None


def _validate_safe_regex(pattern: str) -> re.Pattern[str]:
    if not isinstance(pattern, str) or len(pattern) > MAX_REGEX_LEN:
        raise ValueError(f"REGEX pattern length exceeds limit ({MAX_REGEX_LEN})")
    if _BACKREF_RE.search(pattern):
        raise ValueError("Backreferences are not allowed in REGEX rule")
    if _NESTED_QUANTIFIER_RE.search(pattern):
        raise ValueError("Nested quantifiers are not allowed in REGEX rule")
    for m in _BRACE_QUANT_RE.finditer(pattern):
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        if lo > 20 or hi > 20:
            raise ValueError("Regex repetition bound exceeds safe limit (20)")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid REGEX pattern: {exc}") from exc


def _to_finite_float(val: Any) -> float:
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid numeric value")
    fv = float(val)
    if math.isnan(fv) or math.isinf(fv):
        raise ValueError("Non-finite numeric value is not allowed")
    return fv


def load_tenant_policy(db_path: str, tenant_id: str) -> dict[str, Any]:
    rt = get_tenant_runtime(db_path, tenant_id)
    cached = rt.policy_cache
    if cached is not None and cached[0] == rt.policy_epoch:
        return cached[1]

    with rt.meta_lock:
        cached = rt.policy_cache
        if cached is not None and cached[0] == rt.policy_epoch:
            return cached[1]
        epoch = rt.policy_epoch
        with get_db_connection(db_path) as conn:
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
        rt.policy_cache = (epoch, policy)
        return policy


def _validate_rule_tree(node: Any, depth: int = 0, counter: list[int] | None = None) -> None:
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > MAX_RULE_NODES:
        raise ValueError(f"Rule tree exceeds maximum node count ({MAX_RULE_NODES})")
    if depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree exceeds maximum depth ({MAX_RULE_DEPTH})")
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    op = str(node.get("op") or "").upper()
    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if op == "NOT" and len(children) != 1:
            raise ValueError("NOT operator requires exactly 1 child")
        for ch in children:
            _validate_rule_tree(ch, depth + 1, counter)
    else:
        if op == "REGEX":
            target = node.get("value")
            if isinstance(target, str):
                _validate_safe_regex(target)


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
) -> dict[str, Any]:
    require_admin(caller)
    current = load_tenant_policy(db_path, caller.tenant_id)
    high_amt = strict_int(
        updates.get("high_amount_cents", current["high_amount_cents"]),
        field_name="high_amount_cents",
        min_val=1,
    )
    vel_tx = strict_int(
        updates.get("velocity_tx_limit", current["velocity_tx_limit"]),
        field_name="velocity_tx_limit",
        min_val=1,
    )
    vel_amt = strict_int(
        updates.get("velocity_amount_cents", current["velocity_amount_cents"]),
        field_name="velocity_amount_cents",
        min_val=1,
    )
    fanout = strict_int(
        updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]),
        field_name="counterparty_fanout_limit",
        min_val=1,
    )
    rev_th = strict_int(
        updates.get("review_threshold", current["review_threshold"]),
        field_name="review_threshold",
        min_val=1,
    )
    rej_th = strict_int(
        updates.get("reject_threshold", current["reject_threshold"]),
        field_name="reject_threshold",
        min_val=1,
    )
    custom_rules = updates.get("custom_rules", current["custom_rules"])

    if rej_th < rev_th:
        raise ValueError("Invalid policy threshold values")
    if not isinstance(custom_rules, dict):
        raise ValueError("custom_rules must be a JSON object")
    if custom_rules:
        _validate_rule_tree(custom_rules)

    new_ver = int(current["policy_version"]) + 1
    now_ts = int(caller.request_ts or int(time.time()))
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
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
                json.dumps(custom_rules),
                now_ts,
                caller.tenant_id,
            ),
        )
        conn.execute("COMMIT")

    get_tenant_runtime(db_path, caller.tenant_id).bump_policy_epoch()
    return load_tenant_policy(db_path, caller.tenant_id)


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata") or {}
        return meta.get(sub_key)
    return tx.get(field_path)


def eval_rule_node(
    node: dict[str, Any],
    tx: dict[str, Any],
    *,
    _depth: int = 0,
    _counter: list[int] | None = None,
) -> tuple[bool, int, list[str]]:
    if _counter is None:
        _counter = [0]
    _counter[0] += 1
    if _counter[0] > MAX_RULE_NODES:
        raise ValueError(f"Rule tree exceeds maximum node count ({MAX_RULE_NODES})")
    if _depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree exceeds maximum depth ({MAX_RULE_DEPTH})")
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")

    op = str(node.get("op") or "").upper()
    raw_bonus = node.get("bonus_score")
    bonus = strict_int(raw_bonus, field_name="bonus_score", min_val=-1000, max_val=1000) if raw_bonus is not None else 0
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")

        child_results = [
            eval_rule_node(ch, tx, _depth=_depth + 1, _counter=_counter)
            for ch in children
        ]
        if op == "AND":
            matched = all(r[0] for r in child_results)
        elif op == "OR":
            matched = any(r[0] for r in child_results)
        else:
            if len(child_results) != 1:
                raise ValueError("NOT operator requires exactly 1 child")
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
    if not field_name:
        raise ValueError("Leaf rule node missing 'field'")
    actual = _extract_field(tx, field_name)
    target = node.get("value")

    matched = False
    if op == "EQ":
        matched = actual == target
    elif op == "NEQ":
        matched = actual != target
    elif op == "GT":
        matched = actual is not None and _to_finite_float(actual) > _to_finite_float(target)
    elif op == "GTE":
        matched = actual is not None and _to_finite_float(actual) >= _to_finite_float(target)
    elif op == "LT":
        matched = actual is not None and _to_finite_float(actual) < _to_finite_float(target)
    elif op == "LTE":
        matched = actual is not None and _to_finite_float(actual) <= _to_finite_float(target)
    elif op == "IN":
        matched = isinstance(target, list) and actual in target
    elif op == "CONTAINS":
        matched = isinstance(actual, str) and isinstance(target, str) and (target in actual)
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            compiled = _validate_safe_regex(target)
            matched = compiled.search(actual[:2048]) is not None
    else:
        raise ValueError(f"Unsupported rule operator: {op}")

    if matched:
        return True, bonus, ([reason] if reason else [])
    return False, 0, []


def simulate_custom_rule(rule_tree: dict[str, Any], sample_tx: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(sample_tx, dict):
        raise ValueError("sample_tx must be an object")
    email = sample_tx.get("contact_email")
    if email is not None and not validate_contact_email(str(email)):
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


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> dict[str, Any]:
    """按输入顺序逐笔评估实时交易批次，并实现数据库+滑窗+传染图+告警配额池四位一体强原子提交/回滚。"""
    if not batch_id or not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_SIZE:
        raise ValueError(f"Batch size exceeds maximum limit ({MAX_BATCH_SIZE})")

    # 1. 前置严格字段与类型校验（任何非法字段在触碰锁与数据库之前即快速失败）
    parsed_txs: list[dict[str, Any]] = []
    seen_tx_ids: set[str] = set()
    for item in transactions:
        if not isinstance(item, dict):
            raise ValueError("Each transaction item must be an object")
        tx_id = str(item.get("tx_id") or "").strip()
        account_id = str(item.get("account_id") or "").strip()
        counterparty_id = str(item.get("counterparty_id") or "").strip()
        amount_cents = strict_int(item.get("amount_cents"), field_name="amount_cents", min_val=1)
        currency = str(item.get("currency") or "USD").strip()
        channel = str(item.get("channel") or "POS_CHIP").strip()
        contact_email = str(item.get("contact_email") or "").strip()
        ts = strict_int(item.get("ts"), field_name="ts", min_val=1)
        raw_meta = item.get("metadata")
        metadata = raw_meta if isinstance(raw_meta, dict) else {}

        if not tx_id or not account_id or not counterparty_id:
            raise ValueError(f"Invalid required transaction fields for tx_id={tx_id!r}")
        if tx_id in seen_tx_ids:
            raise ValueError(f"Duplicate tx_id within batch: {tx_id}")
        seen_tx_ids.add(tx_id)
        if not validate_contact_email(contact_email):
            raise ValueError(f"Invalid contact_email in transaction {tx_id}")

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

    policy = load_tenant_policy(db_path, caller.tenant_id)
    sanctioned = get_sanctioned_entities(db_path, caller.tenant_id)
    rt = get_tenant_runtime(db_path, caller.tenant_id)

    # 2. 全局统一锁偏序：Level 1 (tx_lock) -> Level 2 (quota_locks[ALERT_QUOTA_BUCKET]) -> Level 3 (BEGIN IMMEDIATE)
    with rt.tx_lock:
        ws = get_tenant_window_state(db_path, caller.tenant_id)
        cg = get_tenant_contagion_state(db_path, caller.tenant_id)

        with rt.acquire_quota_locks(ALERT_QUOTA_BUCKET):
            with get_db_connection(db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")

                q_row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, ALERT_QUOTA_BUCKET),
                ).fetchone()
                alert_remaining = int(q_row["remaining_quota"]) if q_row else 0
                alert_consumed_total = 0
                last_alert_ts = 0

                pending_by_acct: dict[str, list[tuple[int, int, str]]] = {}
                pending_adj: dict[str, list[tuple[str, int]]] = {}
                tx_insert_rows: list[tuple[Any, ...]] = []
                dec_insert_rows: list[tuple[Any, ...]] = []
                committed_window_recs: list[tuple[str, int, int, str]] = []
                committed_edges: list[tuple[str, str, int]] = []

                results: list[dict[str, Any]] = []
                counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}

                for tx_obj in parsed_txs:
                    tx_id = tx_obj["tx_id"]
                    account_id = tx_obj["account_id"]
                    counterparty_id = tx_obj["counterparty_id"]
                    amount_cents = tx_obj["amount_cents"]
                    ts = tx_obj["ts"]

                    sanction_hop = cg.compute_hop(
                        sanctioned,
                        account_id,
                        counterparty_id,
                        ts,
                        pending_adj=pending_adj,
                    )

                    acct_pending = pending_by_acct.get(account_id, [])
                    win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = (
                        ws.get_account(account_id).query_with_pending(
                            ts,
                            amount_cents,
                            counterparty_id,
                            acct_pending,
                        )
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
                        if alert_remaining >= 1:
                            alert_remaining -= 1
                            alert_consumed_total += 1
                            last_alert_ts = ts
                            alert_dispatched = True
                            reasons.append("ALERT_QUOTA_CONSUMED")
                        else:
                            reasons.append("ALERT_POOL_DEPLETED")

                    decision_id = f"dec_{tx_id}"
                    tx_insert_rows.append(
                        (
                            tx_id,
                            caller.tenant_id,
                            batch_id,
                            account_id,
                            counterparty_id,
                            amount_cents,
                            tx_obj["currency"],
                            tx_obj["channel"],
                            tx_obj["contact_email"],
                            ts,
                            json.dumps(tx_obj["metadata"], sort_keys=True),
                        )
                    )
                    dec_insert_rows.append(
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

                    # 暂存供同批后续交易可见（仅在 COMMIT 成功后才写入常驻内存）
                    pending_by_acct.setdefault(account_id, []).append((ts, amount_cents, counterparty_id))
                    pending_adj.setdefault(account_id, []).append((counterparty_id, ts))
                    pending_adj.setdefault(counterparty_id, []).append((account_id, ts))
                    committed_window_recs.append((account_id, ts, amount_cents, counterparty_id))
                    committed_edges.append((account_id, counterparty_id, ts))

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

                try:
                    conn.executemany(
                        "INSERT INTO transactions("
                        "tx_id, tenant_id, batch_id, account_id, counterparty_id, amount_cents, "
                        "currency, channel, contact_email, ts, metadata_json"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        tx_insert_rows,
                    )
                    conn.executemany(
                        "INSERT INTO risk_decisions("
                        "decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
                        "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
                        "sanction_hop, reasons_json, evaluated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        dec_insert_rows,
                    )
                    if alert_consumed_total > 0:
                        conn.execute(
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
                    conn.execute("COMMIT")
                except sqlite3.IntegrityError as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise ValueError(f"Transaction batch conflict: {exc}") from exc

                # 3. 仅在数据库 COMMIT 成功后提交内存滑动窗口与传染图（四位一体强原子保证）
                ws.commit_batch(committed_window_recs)
                cg.commit_edges(committed_edges)

    return {
        "tenant_id": caller.tenant_id,
        "batch_id": batch_id,
        "evaluated_count": len(results),
        "decision_counts": counts,
        "results": results,
    }


def get_risk_decision_detail(
    db_path: str,
    caller: CallerContext,
    decision_id: str,
) -> dict[str, Any]:
    with get_db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
            "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
            "sanction_hop, reasons_json, evaluated_at "
            "FROM risk_decisions WHERE tenant_id = ? AND decision_id = ?",
            (caller.tenant_id, decision_id),
        ).fetchone()
        if not row:
            raise LookupError(f"Decision record not found: {decision_id}")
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
