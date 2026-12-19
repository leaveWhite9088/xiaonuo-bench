# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、双堆滑窗中位数、四重强原子回滚与安全规则树引擎。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import (
    CHANNEL_RISK_WEIGHTS,
    SANCTION_HOP_SCORES,
    SLIDING_WINDOW_SECONDS,
)
from .contagion_graph import commit_graph_edges, compute_sanction_contagion_hop
from .db import borrow_connection
from .ledger_ops import try_consume_realtime_alert_quota_conn
from .legacy_compat import apply_sovereign_settlement_adjustment
from .state import get_tenant_state
from .validation import (
    MAX_BATCH_EVAL_TX,
    MAX_REGEX_INPUT_LEN,
    MAX_RULE_CHILDREN,
    MAX_RULE_DEPTH,
    MAX_RULE_NODES,
    parse_strict_int,
    parse_strict_number,
    validate_contact_email_linear,
    validate_safe_regex,
)
from .window_stats import AccountWindowState, compute_exact_median_cents


def validate_contact_email(email: str) -> bool:
    return validate_contact_email_linear(email)


def _validate_rule_tree(node: Any, depth: int = 1, counter: list[int] | None = None) -> None:
    if counter is None:
        counter = [0]
    if depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree depth exceeds limit of {MAX_RULE_DEPTH}")
    counter[0] += 1
    if counter[0] > MAX_RULE_NODES:
        raise ValueError(f"Rule tree node count exceeds limit of {MAX_RULE_NODES}")
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")

    op = str(node.get("op") or "").upper()
    if "bonus_score" in node and node["bonus_score"] is not None:
        parse_strict_int(node["bonus_score"], "bonus_score", min_val=-1000, max_val=1000)

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if op == "NOT" and len(children) != 1:
            raise ValueError("NOT operator requires exactly 1 child")
        if len(children) > MAX_RULE_CHILDREN:
            raise ValueError(f"Logical operator children count exceeds {MAX_RULE_CHILDREN}")
        for ch in children:
            _validate_rule_tree(ch, depth + 1, counter)
        return

    field_name = str(node.get("field") or "")
    if not field_name or len(field_name) > 64:
        raise ValueError("Leaf rule node missing valid 'field'")
    if op not in ("EQ", "NEQ", "GT", "GTE", "LT", "LTE", "IN", "CONTAINS", "REGEX"):
        raise ValueError(f"Unsupported rule operator: {op}")
    target = node.get("value")
    if op in ("GT", "GTE", "LT", "LTE"):
        parse_strict_number(target, "rule value")
    elif op == "IN":
        if not isinstance(target, list) or len(target) > 128:
            raise ValueError("IN operator requires a list of at most 128 items")
    elif op == "REGEX":
        validate_safe_regex(target)


def load_tenant_policy(db_path: str, tenant_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    ts = get_tenant_state(db_path, tenant_id)
    with ts.policy_lock:
        cached = ts.policy_cache
        if cached is not None and cached[0] == ts.policy_epoch:
            return cached[1]

        if conn is not None:
            row = conn.execute(
                "SELECT tenant_id, policy_version, high_amount_cents, velocity_tx_limit, "
                "velocity_amount_cents, counterparty_fanout_limit, review_threshold, "
                "reject_threshold, custom_rules_json, updated_at "
                "FROM tenant_policies WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
        else:
            with borrow_connection(db_path) as c:
                row = c.execute(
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
        ts.policy_cache = (ts.policy_epoch, policy)
        return policy


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
) -> dict[str, Any]:
    require_admin(caller)
    current = load_tenant_policy(db_path, caller.tenant_id)
    high_amt = parse_strict_int(updates.get("high_amount_cents", current["high_amount_cents"]), "high_amount_cents", min_val=1)
    vel_tx = parse_strict_int(updates.get("velocity_tx_limit", current["velocity_tx_limit"]), "velocity_tx_limit", min_val=1)
    vel_amt = parse_strict_int(updates.get("velocity_amount_cents", current["velocity_amount_cents"]), "velocity_amount_cents", min_val=1)
    fanout = parse_strict_int(updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]), "counterparty_fanout_limit", min_val=1)
    rev_th = parse_strict_int(updates.get("review_threshold", current["review_threshold"]), "review_threshold", min_val=1, max_val=1000)
    rej_th = parse_strict_int(updates.get("reject_threshold", current["reject_threshold"]), "reject_threshold", min_val=rev_th, max_val=1000)
    custom_rules = updates.get("custom_rules", current["custom_rules"])

    if not isinstance(custom_rules, dict):
        raise ValueError("custom_rules must be a JSON object")
    if custom_rules:
        _validate_rule_tree(custom_rules)

    now_ts = int(caller.request_ts or int(time.time()))
    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur_row = conn.execute(
            "SELECT policy_version FROM tenant_policies WHERE tenant_id = ?",
            (caller.tenant_id,),
        ).fetchone()
        if not cur_row:
            conn.execute("ROLLBACK")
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
                json.dumps(custom_rules),
                now_ts,
                caller.tenant_id,
            ),
        )
        conn.execute("COMMIT")

    ts = get_tenant_state(db_path, caller.tenant_id)
    with ts.policy_lock:
        ts.policy_epoch += 1
        ts.policy_cache = None
    return load_tenant_policy(db_path, caller.tenant_id)


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata")
        if isinstance(meta, dict):
            return meta.get(sub_key)
        return None
    return tx.get(field_path)


def eval_rule_node(
    node: dict[str, Any],
    tx: dict[str, Any],
    _depth: int = 1,
    _counter: list[int] | None = None,
) -> tuple[bool, int, list[str]]:
    if _counter is None:
        _counter = [0]
    if _depth > MAX_RULE_DEPTH:
        raise ValueError(f"Rule tree depth exceeds limit of {MAX_RULE_DEPTH}")
    _counter[0] += 1
    if _counter[0] > MAX_RULE_NODES:
        raise ValueError(f"Rule tree node count exceeds limit of {MAX_RULE_NODES}")
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")

    op = str(node.get("op") or "").upper()
    raw_bonus = node.get("bonus_score")
    bonus = parse_strict_int(raw_bonus, "bonus_score", min_val=-1000, max_val=1000) if raw_bonus is not None else 0
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if len(children) > MAX_RULE_CHILDREN:
            raise ValueError(f"Logical operator children count exceeds {MAX_RULE_CHILDREN}")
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
        matched = (type(actual) is type(target) or (not isinstance(actual, bool) and not isinstance(target, bool))) and actual == target
    elif op == "NEQ":
        matched = actual != target
    elif op == "GT":
        if actual is not None:
            matched = float(parse_strict_number(actual, field_name)) > float(parse_strict_number(target, "rule value"))
    elif op == "GTE":
        if actual is not None:
            matched = float(parse_strict_number(actual, field_name)) >= float(parse_strict_number(target, "rule value"))
    elif op == "LT":
        if actual is not None:
            matched = float(parse_strict_number(actual, field_name)) < float(parse_strict_number(target, "rule value"))
    elif op == "LTE":
        if actual is not None:
            matched = float(parse_strict_number(actual, field_name)) <= float(parse_strict_number(target, "rule value"))
    elif op == "IN":
        matched = isinstance(target, list) and len(target) <= 128 and actual in target
    elif op == "CONTAINS":
        matched = isinstance(actual, str) and isinstance(target, str) and (target in actual)
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            if len(actual) > MAX_REGEX_INPUT_LEN:
                raise ValueError(f"Regex input exceeds limit of {MAX_REGEX_INPUT_LEN} characters")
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
    if not isinstance(rule_tree, dict) or not rule_tree:
        raise ValueError("rule_tree must be a non-empty object")
    email = sample_tx.get("contact_email")
    if email is not None and not validate_contact_email(str(email)):
        raise ValueError("Invalid contact_email format in sample_tx")
    _validate_rule_tree(rule_tree)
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


def _load_account_window_from_db(
    conn: sqlite3.Connection,
    tenant_id: str,
    account_id: str,
) -> AccountWindowState:
    rows = conn.execute(
        "SELECT counterparty_id, amount_cents, ts FROM transactions "
        "WHERE tenant_id = ? AND account_id = ? ORDER BY ts ASC",
        (tenant_id, account_id),
    ).fetchall()
    win = AccountWindowState()
    if not rows:
        return win
    latest_ts = int(rows[-1]["ts"])
    cutoff = latest_ts - SLIDING_WINDOW_SECONDS
    for r in rows:
        r_ts = int(r["ts"])
        if r_ts >= cutoff:
            win.push_monotonic(r_ts, str(r["counterparty_id"]), int(r["amount_cents"]), SLIDING_WINDOW_SECONDS)
    win.max_ts = latest_ts
    return win


def _query_window_exact_fallback(
    conn: sqlite3.Connection,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    amount_cents: int,
    ts: int,
    staged_for_acct: list[tuple[int, str, int]],
) -> tuple[int, int, int, int]:
    """乱序时间戳精确回退：通过 (tenant_id, account_id, ts) 索引查精确区间并合并本批先序交易。"""
    win_start = ts - SLIDING_WINDOW_SECONDS
    rows = conn.execute(
        "SELECT counterparty_id, amount_cents FROM transactions "
        "WHERE tenant_id = ? AND account_id = ? AND ts >= ? AND ts <= ?",
        (tenant_id, account_id, win_start, ts),
    ).fetchall()

    amounts: list[int] = [amount_cents]
    cps: set[str] = {counterparty_id}
    total_amt = amount_cents

    for r in rows:
        amt = int(r["amount_cents"])
        amounts.append(amt)
        total_amt += amt
        cps.add(str(r["counterparty_id"]))

    for s_ts, s_cp, s_amt in staged_for_acct:
        if win_start <= s_ts <= ts:
            amounts.append(s_amt)
            total_amt += s_amt
            cps.add(s_cp)

    return (len(amounts), total_amt, len(cps), compute_exact_median_cents(amounts))


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> dict[str, Any]:
    """四位一体强原子批次评估（DB + 滑窗 + 传染图 + REALTIME_ALERT_POOL 统一提交或整体回滚）。"""
    clean_batch_id = str(batch_id or "").strip()
    if not clean_batch_id or not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_EVAL_TX:
        raise ValueError(f"transactions batch exceeds maximum of {MAX_BATCH_EVAL_TX}")

    # 1. 事务外纯内存前置校验（零 DB/锁占用）
    parsed_items: list[dict[str, Any]] = []
    seen_tx_ids: set[str] = set()
    for item in transactions:
        if not isinstance(item, dict):
            raise ValueError("Each transaction must be an object")
        tx_id = str(item.get("tx_id") or "").strip()
        account_id = str(item.get("account_id") or "").strip()
        counterparty_id = str(item.get("counterparty_id") or "").strip()
        amount_cents = parse_strict_int(item.get("amount_cents"), f"amount_cents({tx_id})", min_val=1)
        currency = str(item.get("currency") or "USD").strip()
        channel = str(item.get("channel") or "POS_CHIP").strip()
        contact_email = str(item.get("contact_email") or "").strip()
        ts = parse_strict_int(item.get("ts"), f"ts({tx_id})", min_val=1)
        raw_meta = item.get("metadata")
        if raw_meta is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_meta, dict):
            metadata = raw_meta
        else:
            raise ValueError(f"metadata must be an object for tx_id={tx_id!r}")

        if not tx_id or not account_id or not counterparty_id:
            raise ValueError(f"Invalid required transaction fields for tx_id={tx_id!r}")
        if tx_id in seen_tx_ids:
            raise ValueError(f"Duplicate tx_id in batch: {tx_id}")
        seen_tx_ids.add(tx_id)
        if not validate_contact_email(contact_email):
            raise ValueError(f"Invalid contact_email in transaction {tx_id}")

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

    tenant_state = get_tenant_state(db_path, caller.tenant_id)
    # 2. 按租户细粒度锁序列化同租户滑窗/传染图批次（跨租户完全并发）
    with tenant_state.risk_lock:
        if tenant_state.risk_runtime is None:
            tenant_state.risk_runtime = {}
        shared_wins: dict[str, AccountWindowState] = tenant_state.risk_runtime

        working_wins: dict[str, AccountWindowState] = {}
        dirty_monotonic_accounts: set[str] = set()
        out_of_order_accounts: set[str] = set()
        staged_by_acct: dict[str, list[tuple[int, str, int]]] = {}
        staged_edges: list[tuple[str, str, int]] = []

        results: list[dict[str, Any]] = []
        counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
        tx_insert_rows: list[tuple[Any, ...]] = []
        dec_insert_rows: list[tuple[Any, ...]] = []

        # 3. 单个 BEGIN IMMEDIATE 事务覆盖：策略读取 + 告警配额原子扣减 + 交易落盘 + 决策落盘
        with borrow_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            policy = load_tenant_policy(db_path, caller.tenant_id, conn=conn)

            for tx_obj in parsed_items:
                tx_id = tx_obj["tx_id"]
                account_id = tx_obj["account_id"]
                counterparty_id = tx_obj["counterparty_id"]
                amount_cents = tx_obj["amount_cents"]
                ts = tx_obj["ts"]
                metadata = tx_obj["metadata"]

                sanction_hop = compute_sanction_contagion_hop(
                    db_path,
                    caller.tenant_id,
                    account_id,
                    counterparty_id,
                    ts,
                    extra_edges=staged_edges,
                    conn=conn,
                )

                win = working_wins.get(account_id)
                if win is None:
                    base_win = shared_wins.get(account_id)
                    if base_win is None:
                        base_win = _load_account_window_from_db(conn, caller.tenant_id, account_id)
                        shared_wins[account_id] = base_win
                    win = base_win.clone()
                    working_wins[account_id] = win

                staged_acct = staged_by_acct.setdefault(account_id, [])
                if ts >= win.max_ts and account_id not in out_of_order_accounts:
                    win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = win.push_monotonic(
                        ts,
                        counterparty_id,
                        amount_cents,
                        SLIDING_WINDOW_SECONDS,
                    )
                    dirty_monotonic_accounts.add(account_id)
                else:
                    out_of_order_accounts.add(account_id)
                    win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = _query_window_exact_fallback(
                        conn,
                        caller.tenant_id,
                        account_id,
                        counterparty_id,
                        amount_cents,
                        ts,
                        staged_acct,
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
                    if try_consume_realtime_alert_quota_conn(conn, caller.tenant_id, ts):
                        alert_dispatched = True
                        reasons.append("ALERT_QUOTA_CONSUMED")
                    else:
                        reasons.append("ALERT_POOL_DEPLETED")

                decision_id = f"dec_{tx_id}"
                tx_insert_rows.append(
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
                        json.dumps(metadata, sort_keys=True),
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

                staged_acct.append((ts, counterparty_id, amount_cents))
                staged_edges.append((account_id, counterparty_id, ts))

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

        # 4. 仅在 COMMIT 成功后提交内存滑窗与传染图，保证失败批次 0 内存污染
        for acct_id in dirty_monotonic_accounts:
            if acct_id in out_of_order_accounts:
                shared_wins.pop(acct_id, None)
            else:
                shared_wins[acct_id] = working_wins[acct_id]
        for acct_id in out_of_order_accounts:
            shared_wins.pop(acct_id, None)
        commit_graph_edges(db_path, caller.tenant_id, staged_edges)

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
    with borrow_connection(db_path) as conn:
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
