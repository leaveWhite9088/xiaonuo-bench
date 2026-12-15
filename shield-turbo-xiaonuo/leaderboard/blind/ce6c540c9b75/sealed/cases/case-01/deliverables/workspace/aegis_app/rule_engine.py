# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数与自定义规则树引擎。"""
from __future__ import annotations

import copy
import json
import re
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import (
    CHANNEL_RISK_WEIGHTS,
    SANCTION_HOP_SCORES,
    SLIDING_WINDOW_SECONDS,
)
from .contagion_graph import _compute_hop_unlocked
from .db import db_conn, immediate_transaction
from .ledger_ops import consume_alert_on_conn
from .legacy_compat import apply_sovereign_settlement_adjustment
from .state import GatewayState, ephemeral_state
from .validators import (
    MAX_BATCH_TX,
    MAX_RULE_NODES,
    safe_finite_number,
    safe_regex_search,
    strict_int,
    validate_contact_email as _validate_email_safe,
    validate_rule_tree,
)
from .window_stats import WindowAccount

PARTNER_EMAIL_PATTERN = re.compile(
    r"^[a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
)


def validate_contact_email(email: str) -> bool:
    return _validate_email_safe(email)


def _state_and_runtime(db_path: str, tenant_id: str, state: GatewayState | None):
    st = state if isinstance(state, GatewayState) else ephemeral_state(db_path)
    return st, st.runtime(tenant_id)


def load_tenant_policy(
    db_path: str,
    tenant_id: str,
    *,
    _state: GatewayState | None = None,
) -> dict[str, Any]:
    st, rt = _state_and_runtime(db_path, tenant_id, _state)
    rt.ensure_policy()
    with rt.rwlock.read():
        return copy.deepcopy(rt.policy)


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
) -> dict[str, Any]:
    require_admin(caller)
    if not isinstance(updates, dict):
        raise ValueError("Policy updates must be an object")
    st = caller.state if isinstance(getattr(caller, "state", None), GatewayState) else ephemeral_state(db_path)
    rt = st.runtime(caller.tenant_id)
    rt.ensure_policy()
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                row = conn.execute(
                    "SELECT tenant_id, policy_version, high_amount_cents, velocity_tx_limit, "
                    "velocity_amount_cents, counterparty_fanout_limit, review_threshold, "
                    "reject_threshold, custom_rules_json, updated_at "
                    "FROM tenant_policies WHERE tenant_id = ?",
                    (caller.tenant_id,),
                ).fetchone()
                if not row:
                    raise LookupError(f"Policy configuration missing for {caller.tenant_id}")
                current = dict(row)
                current["custom_rules"] = json.loads(current["custom_rules_json"])

                high_amt = strict_int(
                    updates.get("high_amount_cents", current["high_amount_cents"]),
                    "high_amount_cents",
                )
                vel_tx = strict_int(
                    updates.get("velocity_tx_limit", current["velocity_tx_limit"]),
                    "velocity_tx_limit",
                )
                vel_amt = strict_int(
                    updates.get("velocity_amount_cents", current["velocity_amount_cents"]),
                    "velocity_amount_cents",
                    minimum=0,
                )
                fanout = strict_int(
                    updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]),
                    "counterparty_fanout_limit",
                    minimum=0,
                )
                rev_th = strict_int(
                    updates.get("review_threshold", current["review_threshold"]),
                    "review_threshold",
                )
                rej_th = strict_int(
                    updates.get("reject_threshold", current["reject_threshold"]),
                    "reject_threshold",
                )
                custom_rules = updates.get("custom_rules", current["custom_rules"])
                if high_amt <= 0 or vel_tx <= 0 or rev_th <= 0 or rej_th < rev_th:
                    raise ValueError("Invalid policy threshold values")
                if not isinstance(custom_rules, dict):
                    raise ValueError("custom_rules must be a JSON object")
                if custom_rules:
                    validate_rule_tree(custom_rules)

                new_ver = int(current["policy_version"]) + 1
                now_ts = int(caller.request_ts or time.time())
                new_rules_json = json.dumps(custom_rules)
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
                        new_rules_json,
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
            "custom_rules_json": new_rules_json,
            "updated_at": now_ts,
            "custom_rules": custom_rules,
        }
        rt.policy = new_policy
        rt.policy_loaded = True
    return copy.deepcopy(new_policy)


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata") or {}
        if not isinstance(meta, dict):
            raise ValueError("metadata field must be an object")
        return meta.get(sub_key)
    return tx.get(field_path)


def _eval_node(node: dict[str, Any], tx: dict[str, Any], budget: list[int]) -> tuple[bool, int, list[str]]:
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    budget[0] += 1
    if budget[0] > MAX_RULE_NODES:
        raise ValueError("Rule tree node budget exceeded")
    op = str(node.get("op") or "").upper()
    bonus_raw = node.get("bonus_score")
    bonus = 0 if bonus_raw is None else strict_int(bonus_raw, "bonus_score")
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if op == "NOT" and len(children) != 1:
            raise ValueError("NOT operator requires exactly 1 child")
        child_results = [_eval_node(ch, tx, budget) for ch in children]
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
    if not field_name:
        raise ValueError("Leaf rule node missing 'field'")
    actual = _extract_field(tx, field_name)
    target = node.get("value")

    matched = False
    if op == "EQ":
        if isinstance(actual, bool) or isinstance(target, bool):
            raise ValueError("bool operands not allowed in EQ comparison")
        if isinstance(actual, float) and (actual != actual or actual in (float("inf"), float("-inf"))):
            raise ValueError("Non-finite number in comparison")
        if isinstance(target, float) and (target != target or target in (float("inf"), float("-inf"))):
            raise ValueError("Non-finite number in comparison")
        matched = actual == target
    elif op == "NEQ":
        if isinstance(actual, bool) or isinstance(target, bool):
            raise ValueError("bool operands not allowed in NEQ comparison")
        if isinstance(actual, float) and (actual != actual or actual in (float("inf"), float("-inf"))):
            raise ValueError("Non-finite number in comparison")
        if isinstance(target, float) and (target != target or target in (float("inf"), float("-inf"))):
            raise ValueError("Non-finite number in comparison")
        matched = actual != target
    elif op in ("GT", "GTE", "LT", "LTE"):
        if actual is None:
            matched = False
        else:
            num_a = safe_finite_number(actual, "rule field value")
            num_b = safe_finite_number(target, "rule target value")
            if op == "GT":
                matched = num_a > num_b
            elif op == "GTE":
                matched = num_a >= num_b
            elif op == "LT":
                matched = num_a < num_b
            else:
                matched = num_a <= num_b
    elif op == "IN":
        if isinstance(actual, bool):
            raise ValueError("bool operand not allowed in IN comparison")
        if isinstance(target, list):
            if any(isinstance(elem, bool) for elem in target):
                raise ValueError("bool element not allowed in IN comparison")
            matched = actual in target
    elif op == "CONTAINS":
        matched = isinstance(actual, str) and isinstance(target, str) and (target in actual)
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            matched = safe_regex_search(target, actual)
    else:
        raise ValueError(f"Unsupported rule operator: {op}")

    if matched:
        return True, bonus, ([reason] if reason else [])
    return False, 0, []


def eval_rule_node(node: dict[str, Any], tx: dict[str, Any]) -> tuple[bool, int, list[str]]:
    validate_rule_tree(node)
    return _eval_node(node, tx, [0])


def simulate_custom_rule(rule_tree: dict[str, Any], sample_tx: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(sample_tx, dict):
        raise ValueError("sample_tx must be an object")
    email = sample_tx.get("contact_email")
    if email is not None and not validate_contact_email(str(email)):
        raise ValueError("Invalid contact_email format in sample_tx")
    validate_rule_tree(rule_tree)
    matched, bonus_score, reasons = _eval_node(rule_tree, sample_tx, [0])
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

    if win_tx_count >= 3 and win_median_cents > 0 and amount_cents >= 3 * win_median_cents:
        score += 11
        reasons.append("MEDIAN_DEVIATION_SPIKE")

    if sanction_hop in SANCTION_HOP_SCORES:
        score += SANCTION_HOP_SCORES[sanction_hop]
        reasons.append(f"SANCTION_HOP_{sanction_hop}")

    custom_tree = policy.get("custom_rules")
    if isinstance(custom_tree, dict) and custom_tree:
        validate_rule_tree(custom_tree)
        matched, bonus, rule_reasons = _eval_node(custom_tree, tx, [0])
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


def _validate_tx_item(idx: int, item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError(f"Transaction item at index {idx} must be an object")
    tx_id = str(item.get("tx_id") or "").strip()
    account_id = str(item.get("account_id") or "").strip()
    counterparty_id = str(item.get("counterparty_id") or "").strip()
    amount_raw = item.get("amount_cents")
    amount_cents = 0 if amount_raw is None else strict_int(amount_raw, "amount_cents")
    currency = str(item.get("currency") or "USD").strip()
    channel = str(item.get("channel") or "POS_CHIP").strip()
    contact_email = str(item.get("contact_email") or "").strip()
    ts_raw = item.get("ts")
    ts = 0 if ts_raw is None else strict_int(ts_raw, "ts")
    metadata = item.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    if not tx_id or not account_id or not counterparty_id or amount_cents <= 0 or ts <= 0:
        raise ValueError(f"Invalid required transaction fields for tx_id={tx_id!r}")
    if len(tx_id) > 256 or len(account_id) > 256 or len(counterparty_id) > 256:
        raise ValueError(f"Transaction identifier too long for tx_id={tx_id!r}")
    if len(currency) > 32 or len(channel) > 64:
        raise ValueError(f"Transaction metadata field too long for tx_id={tx_id}")
    if not validate_contact_email(contact_email):
        raise ValueError(f"Invalid contact_email in transaction {tx_id}")
    try:
        metadata_json = json.dumps(metadata, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid metadata in transaction {tx_id}") from exc
    if len(metadata_json) > 100_000:
        raise ValueError(f"Transaction metadata too large for tx_id={tx_id}")
    return {
        "tx_id": tx_id,
        "account_id": account_id,
        "counterparty_id": counterparty_id,
        "amount_cents": amount_cents,
        "currency": currency,
        "channel": channel,
        "contact_email": contact_email,
        "ts": ts,
        "metadata": metadata,
        "metadata_json": metadata_json,
    }


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> dict[str, Any]:
    """按输入顺序逐笔评估实时交易批次，单事务实现数据库/滑窗/传染图/告警配额四重原子提交回滚。"""
    if not batch_id or not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if not isinstance(batch_id, str) or len(batch_id) > 256:
        raise ValueError("Invalid batch_id")
    if len(transactions) > MAX_BATCH_TX:
        raise ValueError("Transaction batch too large")

    normalized: list[dict[str, Any]] = []
    seen_tx: set[str] = set()
    for idx, item in enumerate(transactions):
        norm = _validate_tx_item(idx, item)
        if norm["tx_id"] in seen_tx:
            raise ValueError(f"Duplicate tx_id in batch: {norm['tx_id']}")
        seen_tx.add(norm["tx_id"])
        normalized.append(norm)

    st = caller.state if isinstance(getattr(caller, "state", None), GatewayState) else ephemeral_state(db_path)
    rt = st.runtime(caller.tenant_id)
    rt.ensure_policy()
    rt.ensure_graph()
    rt.ensure_sanctions()

    results: list[dict[str, Any]] = []
    counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
    accounts = sorted({tx["account_id"] for tx in normalized})
    batch_amounts: dict[str, list[int]] = {}
    for tx in normalized:
        batch_amounts.setdefault(tx["account_id"], []).append(tx["amount_cents"])
    min_ts = min(tx["ts"] for tx in normalized)
    max_ts = max(tx["ts"] for tx in normalized)
    hist_lo = min_ts - SLIDING_WINDOW_SECONDS
    hist_hi = max_ts

    with rt.rwlock.write():
        policy = rt.ensure_policy()
        sanctioned = set(rt.sanctions)
        tx_ids = [tx["tx_id"] for tx in normalized]
        decision_ids = [f"dec_{tx['tx_id']}" for tx in normalized]
        undo_edges: list[tuple[str, tuple[int, int, str]]] = []
        try:
            with db_conn(db_path) as conn:
                with immediate_transaction(conn):
                    chunk = 400
                    for i in range(0, len(tx_ids), chunk):
                        part = tx_ids[i: i + chunk]
                        ph = ",".join("?" for _ in part)
                        hit = conn.execute(
                            f"SELECT tx_id FROM transactions WHERE tx_id IN ({ph}) LIMIT 1",
                            tuple(part),
                        ).fetchone()
                        if hit:
                            raise ValueError(f"Transaction already exists: {hit['tx_id']}")
                    for i in range(0, len(decision_ids), chunk):
                        part = decision_ids[i: i + chunk]
                        ph = ",".join("?" for _ in part)
                        hit = conn.execute(
                            f"SELECT decision_id FROM risk_decisions WHERE decision_id IN ({ph}) LIMIT 1",
                            tuple(part),
                        ).fetchone()
                        if hit:
                            raise ValueError(f"Decision already exists: {hit['decision_id']}")

                    hist_by_account: dict[str, list[tuple[int, int, str]]] = {}
                    for i in range(0, len(accounts), chunk):
                        part = accounts[i: i + chunk]
                        ph = ",".join("?" for _ in part)
                        for r in conn.execute(
                            "SELECT account_id, amount_cents, counterparty_id, ts FROM transactions "
                            f"WHERE tenant_id = ? AND ts >= ? AND ts <= ? AND account_id IN ({ph})",
                            (caller.tenant_id, hist_lo, hist_hi, *part),
                        ):
                            hist_by_account.setdefault(r["account_id"], []).append(
                                (int(r["ts"]), int(r["amount_cents"]), r["counterparty_id"])
                            )
                    window_map: dict[str, WindowAccount] = {}
                    for acct in accounts:
                        window_map[acct] = WindowAccount(
                            hist_by_account.get(acct, []),
                            batch_amounts.get(acct, []),
                        )

                    for tx in normalized:
                        acct = tx["account_id"]
                        cp = tx["counterparty_id"]
                        ts = tx["ts"]
                        win_count, win_amount, win_unique, win_median = window_map[acct].query_window(
                            ts, tx["amount_cents"], cp
                        )
                        sanction_hop = _compute_hop_unlocked(rt, sanctioned, acct, cp, ts)

                        tx_eval_obj = {
                            "tx_id": tx["tx_id"],
                            "account_id": acct,
                            "counterparty_id": cp,
                            "amount_cents": tx["amount_cents"],
                            "currency": tx["currency"],
                            "channel": tx["channel"],
                            "contact_email": tx["contact_email"],
                            "ts": ts,
                            "metadata": tx["metadata"],
                        }
                        risk_score, decision, reasons = compute_single_tx_decision(
                            tx_eval_obj,
                            policy,
                            win_tx_count=win_count,
                            win_amount_cents=win_amount,
                            win_unique_cps=win_unique,
                            win_median_cents=win_median,
                            sanction_hop=sanction_hop,
                        )
                        alert_dispatched = False
                        if decision == "REJECT":
                            if consume_alert_on_conn(conn, caller.tenant_id, ts):
                                alert_dispatched = True
                                reasons.append("ALERT_QUOTA_CONSUMED")
                            else:
                                reasons.append("ALERT_POOL_DEPLETED")

                        decision_id = f"dec_{tx['tx_id']}"
                        conn.execute(
                            "INSERT INTO transactions("
                            "tx_id, tenant_id, batch_id, account_id, counterparty_id, amount_cents, "
                            "currency, channel, contact_email, ts, metadata_json"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                tx["tx_id"],
                                caller.tenant_id,
                                batch_id,
                                acct,
                                cp,
                                tx["amount_cents"],
                                tx["currency"],
                                tx["channel"],
                                tx["contact_email"],
                                ts,
                                tx["metadata_json"],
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
                                tx["tx_id"],
                                caller.tenant_id,
                                acct,
                                risk_score,
                                decision,
                                win_count,
                                win_amount,
                                win_unique,
                                win_median,
                                sanction_hop,
                                json.dumps(reasons),
                                ts,
                            ),
                        )
                        undo_edges.extend(rt.graph_insert_edges(acct, cp, ts))
                        counts[decision] += 1
                        results.append(
                            {
                                "decision_id": decision_id,
                                "tx_id": tx["tx_id"],
                                "account_id": acct,
                                "risk_score": risk_score,
                                "decision": decision,
                                "sanction_hop": sanction_hop,
                                "alert_dispatched": alert_dispatched,
                                "window": {
                                    "tx_count": win_count,
                                    "amount_cents": win_amount,
                                    "unique_counterparties": win_unique,
                                    "median_cents": win_median,
                                },
                                "reasons": reasons,
                            }
                        )
        except BaseException:
            if undo_edges:
                rt.graph_undo_edges(undo_edges)
            raise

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
    with db_conn(db_path) as conn:
        row = conn.execute(
            "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
            "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
            "sanction_hop, reasons_json, evaluated_at "
            "FROM risk_decisions WHERE decision_id = ? AND tenant_id = ?",
            (decision_id, caller.tenant_id),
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
