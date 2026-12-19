# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数、四位一体强原子回滚与自定义规则树引擎。"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import time
from typing import Any

from ._runtime import (
    BoundedLRUCache,
    MAX_BATCH_TX_COUNT,
    MAX_RULE_DEPTH,
    MAX_RULE_NODES,
    REGEX_CACHE,
    REGISTRY,
    require_clean_str,
    require_finite_number,
    require_strict_int,
    validate_safe_regex,
)
from .auth import CallerContext, require_admin
from .config import (
    ALERT_QUOTA_BUCKET,
    CHANNEL_RISK_WEIGHTS,
    SANCTION_HOP_SCORES,
)
from .contagion_graph import CONTAGION_REGISTRY
from .db import borrow_connection
from .legacy_compat import apply_sovereign_settlement_adjustment
from .window_stats import AccountWindowTracker, WINDOW_REGISTRY

_POLICY_CACHE = BoundedLRUCache(max_size=128)


def validate_contact_email(email: str) -> bool:
    """严格线性 O(L) 非回溯确定性扫描校验邮箱，100% 语义等价于原版正则且对 ReDoS 免疫。"""
    if not isinstance(email, str) or not email or len(email) > 254 or "\x00" in email:
        return False
    at_idx = email.find("@")
    if at_idx <= 0 or at_idx != email.rfind("@") or at_idx >= len(email) - 1:
        return False

    local = email[:at_idx]
    domain = email[at_idx + 1:]

    # Local part: ^[a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*$
    if local[0] in "._-" or local[-1] in "._-":
        return False
    prev_sep = False
    for ch in local:
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9"):
            prev_sep = False
        elif ch in "._-":
            if prev_sep:
                return False
            prev_sep = True
        else:
            return False

    # Domain part: ^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$
    parts = domain.split(".")
    if len(parts) < 2:
        return False
    for label in parts:
        if not label:
            return False
        for ch in label:
            if not (("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "-"):
                return False
    return True


def _validate_rule_tree_budget(node: Any, depth: int = 1, counter: list[int] | None = None) -> None:
    """在保存策略或试算前静态校验规则树深度、总节点数、数值边界与安全正则。"""
    if counter is None:
        counter = [0]
    if depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree depth exceeds budget {MAX_RULE_DEPTH}")
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    counter[0] += 1
    if counter[0] > MAX_RULE_NODES:
        raise ValueError(f"Rule tree node count exceeds budget {MAX_RULE_NODES}")

    op = str(node.get("op") or "").upper()
    bonus_raw = node.get("bonus_score", 0)
    if bonus_raw is not None:
        require_strict_int(bonus_raw, "bonus_score", min_val=-1000, max_val=1000)

    reason_raw = node.get("reason")
    if reason_raw is not None:
        require_clean_str(reason_raw, "reason", max_len=128, allow_empty=True)

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if op == "NOT" and len(children) != 1:
            raise ValueError("NOT operator requires exactly 1 child")
        for ch in children:
            _validate_rule_tree_budget(ch, depth + 1, counter)
        return

    field_name = require_clean_str(node.get("field"), "field", max_len=128)
    _ = field_name
    target = node.get("value")

    if op in ("EQ", "NEQ"):
        pass
    elif op in ("GT", "GTE", "LT", "LTE"):
        require_finite_number(target, "rule target value")
    elif op == "IN":
        if not isinstance(target, list) or len(target) > 256:
            raise ValueError("IN operator target must be a list of at most 256 items")
    elif op == "CONTAINS":
        if not isinstance(target, str) or len(target) > 256:
            raise ValueError("CONTAINS operator target must be a string <= 256 chars")
    elif op == "REGEX":
        if not isinstance(target, str):
            raise ValueError("REGEX target must be a string")
        compiled = validate_safe_regex(target)
        REGEX_CACHE.set(target, compiled)
    else:
        raise ValueError(f"Unsupported rule operator: {op}")


def load_tenant_policy(db_path: str, tenant_id: str) -> dict[str, Any]:
    norm_db = str(pathlib.Path(db_path).resolve())
    _, _, _, pol_ep, _ = REGISTRY.get_epochs(norm_db, tenant_id)
    ckey = (norm_db, tenant_id)
    cached = _POLICY_CACHE.get(ckey)
    if cached is not None and cached[0] == pol_ep:
        return cached[1]

    with borrow_connection(norm_db) as conn:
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

    _POLICY_CACHE.set(ckey, (pol_ep, policy))
    return policy


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
) -> dict[str, Any]:
    require_admin(caller)
    if not isinstance(updates, dict):
        raise ValueError("Policy updates must be a JSON object")

    norm_db = str(pathlib.Path(db_path).resolve())
    current = load_tenant_policy(norm_db, caller.tenant_id)

    high_amt = require_strict_int(
        updates.get("high_amount_cents", current["high_amount_cents"]),
        "high_amount_cents",
        min_val=1,
    )
    vel_tx = require_strict_int(
        updates.get("velocity_tx_limit", current["velocity_tx_limit"]),
        "velocity_tx_limit",
        min_val=1,
    )
    vel_amt = require_strict_int(
        updates.get("velocity_amount_cents", current["velocity_amount_cents"]),
        "velocity_amount_cents",
        min_val=1,
    )
    fanout = require_strict_int(
        updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]),
        "counterparty_fanout_limit",
        min_val=0,
    )
    rev_th = require_strict_int(
        updates.get("review_threshold", current["review_threshold"]),
        "review_threshold",
        min_val=1,
        max_val=100,
    )
    rej_th = require_strict_int(
        updates.get("reject_threshold", current["reject_threshold"]),
        "reject_threshold",
        min_val=1,
        max_val=100,
    )
    custom_rules = updates.get("custom_rules", current["custom_rules"])

    if rej_th < rev_th:
        raise ValueError("Invalid policy threshold values")
    if not isinstance(custom_rules, dict):
        raise ValueError("custom_rules must be a JSON object")
    if custom_rules:
        _validate_rule_tree_budget(custom_rules)

    now_ts = int(caller.request_ts or int(time.time()))
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with db_wlock:
        with borrow_connection(norm_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT policy_version FROM tenant_policies WHERE tenant_id = ?",
                (caller.tenant_id,),
            ).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                raise LookupError(f"Policy configuration missing for {caller.tenant_id}")
            new_ver = int(row["policy_version"]) + 1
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
        REGISTRY.bump_policy_epoch(norm_db, caller.tenant_id)

    return load_tenant_policy(norm_db, caller.tenant_id)


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata")
        if isinstance(meta, dict):
            return meta.get(sub_key)
        return None
    return tx.get(field_path)


def _strict_equals(actual: Any, target: Any) -> bool:
    # 防止 Python 中 True == 1 / False == 0 的布尔整数混淆！
    if isinstance(actual, bool) != isinstance(target, bool):
        return False
    return actual == target


def eval_rule_node(node: dict[str, Any], tx: dict[str, Any], _depth: int = 1, _counter: list[int] | None = None) -> tuple[bool, int, list[str]]:
    if _counter is None:
        _counter = [0]
    if _depth > MAX_RULE_DEPTH:
        raise ValueError("Rule tree depth budget exceeded")
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    _counter[0] += 1
    if _counter[0] > MAX_RULE_NODES:
        raise ValueError("Rule tree node budget exceeded")

    op = str(node.get("op") or "").upper()
    bonus_raw = node.get("bonus_score", 0)
    bonus = require_strict_int(0 if bonus_raw is None else bonus_raw, "bonus_score", min_val=-1000, max_val=1000)
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if op == "NOT" and len(children) != 1:
            raise ValueError("NOT operator requires exactly 1 child")

        child_results = [eval_rule_node(ch, tx, _depth + 1, _counter) for ch in children]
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
        matched = _strict_equals(actual, target)
    elif op == "NEQ":
        matched = not _strict_equals(actual, target)
    elif op in ("GT", "GTE", "LT", "LTE"):
        target_f = require_finite_number(target, "target")
        if actual is not None and not isinstance(actual, bool):
            actual_f = require_finite_number(actual, field_name)
            if op == "GT":
                matched = actual_f > target_f
            elif op == "GTE":
                matched = actual_f >= target_f
            elif op == "LT":
                matched = actual_f < target_f
            else:
                matched = actual_f <= target_f
    elif op == "IN":
        if not isinstance(target, list) or len(target) > 256:
            raise ValueError("IN target must be a bounded list")
        matched = any(_strict_equals(actual, item) for item in target)
    elif op == "CONTAINS":
        if not isinstance(target, str) or len(target) > 256:
            raise ValueError("CONTAINS target must be a bounded string")
        matched = isinstance(actual, str) and len(actual) <= 4096 and (target in actual)
    elif op == "REGEX":
        if not isinstance(target, str):
            raise ValueError("REGEX target must be a string")
        compiled = REGEX_CACHE.get(target)
        if compiled is None:
            compiled = validate_safe_regex(target)
            REGEX_CACHE.set(target, compiled)
        if isinstance(actual, str):
            if len(actual) > 1024:
                raise ValueError("REGEX subject string exceeds safe length")
            matched = compiled.search(actual) is not None
    else:
        raise ValueError(f"Unsupported rule operator: {op}")

    if matched:
        return True, bonus, ([reason] if reason else [])
    return False, 0, []


def simulate_custom_rule(rule_tree: dict[str, Any], sample_tx: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(rule_tree, dict) or not rule_tree:
        raise ValueError("rule_tree must be a non-empty object")
    if not isinstance(sample_tx, dict):
        raise ValueError("sample_tx must be an object")
    _validate_rule_tree_budget(rule_tree)
    email = sample_tx.get("contact_email")
    if email is not None:
        if not isinstance(email, str) or not validate_contact_email(email):
            raise ValueError("Invalid contact_email format in sample_tx")
    amt = sample_tx.get("amount_cents")
    if amt is not None:
        require_strict_int(amt, "amount_cents", min_val=0)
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


def _validate_and_normalize_tx_item(item: Any) -> dict[str, Any]:
    """前置严格校验单笔交易全部字段类型、数值边界与邮箱格式（失败不触发任何状态写入）。"""
    if not isinstance(item, dict):
        raise ValueError("Each transaction must be a JSON object")

    tx_id = require_clean_str(item.get("tx_id"), "tx_id", max_len=128)
    account_id = require_clean_str(item.get("account_id"), "account_id", max_len=128)
    counterparty_id = require_clean_str(item.get("counterparty_id"), "counterparty_id", max_len=128)
    amount_cents = require_strict_int(item.get("amount_cents"), "amount_cents", min_val=1)
    currency = require_clean_str(item.get("currency") or "USD", "currency", max_len=16)
    channel = require_clean_str(item.get("channel") or "POS_CHIP", "channel", max_len=64)
    contact_email = require_clean_str(item.get("contact_email"), "contact_email", max_len=254)
    ts = require_strict_int(item.get("ts"), "ts", min_val=1)

    raw_meta = item.get("metadata")
    if raw_meta is None:
        metadata: dict[str, Any] = {}
    elif isinstance(raw_meta, dict):
        # 校验 metadata 内不含 NaN/Inf
        metadata = raw_meta
    else:
        raise ValueError(f"metadata must be an object in transaction {tx_id}")

    if not validate_contact_email(contact_email):
        raise ValueError(f"Invalid contact_email in transaction {tx_id}")

    meta_json = json.dumps(metadata, sort_keys=True, allow_nan=False)
    if len(meta_json) > 16384:
        raise ValueError(f"metadata exceeds size budget in transaction {tx_id}")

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
        "metadata_json": meta_json,
    }


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> dict[str, Any]:
    """按输入顺序逐笔评估实时交易批次，实现“数据库 + 滑动窗口 + 三跳传染图 + REALTIME_ALERT_POOL 配额池”四位一体强原子提交/回滚！

    全局无死锁锁偏序：
      1. tenant_tx_lock(db_path, tenant_id)
      2. quota_lock(db_path, tenant_id, 'REALTIME_ALERT_POOL')
      3. db_write_lock(db_path) + BEGIN IMMEDIATE
    绝不在持有 BEGIN IMMEDIATE 期间反求任何 Python 锁，彻底消除跨层死锁与半批泄漏！
    """
    clean_batch_id = require_clean_str(batch_id, "batch_id", max_len=128)
    if not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_TX_COUNT:
        raise ValueError(f"Batch size exceeds maximum budget {MAX_BATCH_TX_COUNT}")

    # 第一阶段：全批纯函数静态前置校验与批内主键去重预检（零副作用）
    normalized_txs: list[dict[str, Any]] = []
    seen_tx_ids: set[str] = set()
    for raw_item in transactions:
        norm_item = _validate_and_normalize_tx_item(raw_item)
        tid = norm_item["tx_id"]
        if tid in seen_tx_ids:
            raise ValueError(f"Duplicate tx_id within batch: {tid}")
        seen_tx_ids.add(tid)
        normalized_txs.append(norm_item)

    norm_db = str(pathlib.Path(db_path).resolve())
    tx_lock = REGISTRY.get_tenant_tx_lock(norm_db, caller.tenant_id)
    alert_q_lock = REGISTRY.get_quota_lock(norm_db, caller.tenant_id, ALERT_QUOTA_BUCKET)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with tx_lock:
        # 在进入 DB 写事务前先预热策略、制裁集合、传染图与涉及账户的滑窗状态机
        policy = load_tenant_policy(norm_db, caller.tenant_id)
        sanctioned = CONTAGION_REGISTRY.get_sanctioned_set(norm_db, caller.tenant_id)
        graph = CONTAGION_REGISTRY.get_or_load_graph(norm_db, caller.tenant_id)
        trackers: dict[str, AccountWindowTracker] = {}
        for nt in normalized_txs:
            aid = nt["account_id"]
            if aid not in trackers:
                trackers[aid] = WINDOW_REGISTRY.get_tracker(norm_db, caller.tenant_id, aid)

        with alert_q_lock:
            with db_wlock:
                window_undos: list[tuple[AccountWindowTracker, tuple[int, bool]]] = []
                graph_undos: list[tuple[str, str, int]] = []

                with borrow_connection(norm_db) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        # 前置校验数据库内是否已存在冲突的 tx_id 或 decision_id
                        placeholders = ",".join("?" for _ in seen_tx_ids)
                        tx_id_tuple = tuple(seen_tx_ids)
                        dup_tx = conn.execute(
                            f"SELECT tx_id FROM transactions WHERE tx_id IN ({placeholders}) LIMIT 1",
                            tx_id_tuple,
                        ).fetchone()
                        if dup_tx is not None:
                            raise ValueError(f"Transaction ID already exists: {dup_tx['tx_id']}")

                        dec_id_tuple = tuple(f"dec_{tid}" for tid in seen_tx_ids)
                        dup_dec = conn.execute(
                            f"SELECT decision_id FROM risk_decisions WHERE decision_id IN ({placeholders}) LIMIT 1",
                            dec_id_tuple,
                        ).fetchone()
                        if dup_dec is not None:
                            raise ValueError(f"Decision ID already exists: {dup_dec['decision_id']}")

                        q_row = conn.execute(
                            "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                            (caller.tenant_id, ALERT_QUOTA_BUCKET),
                        ).fetchone()
                        avail_alert_quota = int(q_row["remaining_quota"]) if q_row else 0
                        consumed_alert_quota = 0
                        last_reject_ts = 0

                        results: list[dict[str, Any]] = []
                        counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
                        tx_insert_rows: list[tuple[Any, ...]] = []
                        dec_insert_rows: list[tuple[Any, ...]] = []

                        for nt in normalized_txs:
                            tx_id = nt["tx_id"]
                            account_id = nt["account_id"]
                            counterparty_id = nt["counterparty_id"]
                            amount_cents = nt["amount_cents"]
                            ts = nt["ts"]

                            sanction_hop = graph.compute_hop(sanctioned, account_id, counterparty_id, ts)
                            tracker = trackers[account_id]
                            win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = (
                                tracker.query_with_candidate(ts, amount_cents, counterparty_id)
                            )

                            risk_score, decision, reasons = compute_single_tx_decision(
                                nt,
                                policy,
                                win_tx_count=win_tx_count,
                                win_amount_cents=win_amount_cents,
                                win_unique_cps=win_unique_cps,
                                win_median_cents=win_median_cents,
                                sanction_hop=sanction_hop,
                            )

                            alert_dispatched = False
                            if decision == "REJECT":
                                if avail_alert_quota > 0:
                                    avail_alert_quota -= 1
                                    consumed_alert_quota += 1
                                    last_reject_ts = ts
                                    alert_dispatched = True
                                    reasons.append("ALERT_QUOTA_CONSUMED")
                                else:
                                    reasons.append("ALERT_POOL_DEPLETED")

                            # 将本笔交易即时演进至内存滑窗与传染图，供同批后续交易联动可见
                            w_undo = tracker.append_tx(ts, amount_cents, counterparty_id)
                            window_undos.append((tracker, w_undo))
                            graph.add_edge(account_id, counterparty_id, ts)
                            graph_undos.append((account_id, counterparty_id, ts))

                            decision_id = f"dec_{tx_id}"
                            tx_insert_rows.append(
                                (
                                    tx_id,
                                    caller.tenant_id,
                                    clean_batch_id,
                                    account_id,
                                    counterparty_id,
                                    amount_cents,
                                    nt["currency"],
                                    nt["channel"],
                                    nt["contact_email"],
                                    ts,
                                    nt["metadata_json"],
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

                        if consumed_alert_quota > 0 and q_row is not None:
                            conn.execute(
                                "UPDATE tenant_quotas SET remaining_quota = ?, updated_at = ? "
                                "WHERE tenant_id = ? AND quota_type = ?",
                                (avail_alert_quota, last_reject_ts, caller.tenant_id, ALERT_QUOTA_BUCKET),
                            )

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
                        conn.execute("COMMIT")
                    except Exception as exc:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        # 逆序精确回滚内存滑窗与三跳传染图，确保四位一体零残留！
                        for tr, u_tok in reversed(window_undos):
                            tr.rollback_tx(u_tok)
                        for gu, gv, gts in reversed(graph_undos):
                            graph.rollback_edge(gu, gv, gts)
                        if isinstance(exc, sqlite3.IntegrityError):
                            raise ValueError("Transaction batch integrity conflict") from exc
                        raise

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
    """查询本租户下的单笔风控决策完整详情（强制校验 tenant_id 阻断跨租户 IDOR 越权与存在性侧信道）。"""
    clean_dec_id = require_clean_str(decision_id, "decision_id", max_len=128)
    norm_db = str(pathlib.Path(db_path).resolve())
    with borrow_connection(norm_db) as conn:
        row = conn.execute(
            "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
            "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
            "sanction_hop, reasons_json, evaluated_at "
            "FROM risk_decisions WHERE tenant_id = ? AND decision_id = ?",
            (caller.tenant_id, clean_dec_id),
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
