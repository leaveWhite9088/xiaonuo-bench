# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数与自定义规则树引擎。"""
from __future__ import annotations

import bisect
import functools
import json
import math
import re
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import (
    CHANNEL_RISK_WEIGHTS,
    SANCTION_HOP_SCORES,
    SLIDING_WINDOW_SECONDS,
)
from .contagion_graph import compute_sanction_contagion_hop, load_sanctioned
from .db import open_connection, write_txn
from .ledger_ops import try_consume_realtime_alert_quota
from .legacy_compat import apply_sovereign_settlement_adjustment
from .middleware import strict_int
from .window_stats import compute_exact_median_cents
PARTNER_EMAIL_PATTERN = re.compile(
    r"[a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+"
)
MAX_EMAIL_LEN = 254
MAX_RULE_NODES = 256
MAX_RULE_DEPTH = 16
MAX_REGEX_LEN = 100
MAX_REGEX_SUBJECT = 1024
MAX_IN_LIST = 1000
MAX_BATCH_TX = 5000


def validate_contact_email(email: str) -> bool:
    """线性无回溯邮箱校验（等价于原 `(x+(sep x+)*)+@...`，去掉冗余外层量词）。"""
    if not isinstance(email, str) or not email or len(email) > MAX_EMAIL_LEN:
        return False
    return PARTNER_EMAIL_PATTERN.fullmatch(email) is not None


_NESTED_QUANT = re.compile(r"\((?:[^()\\]|\\.)*[*+?{](?:[^()\\]|\\.)*\)\s*[*+{]")
_ALT_QUANT = re.compile(r"\((?:[^()\\]|\\.)*\|(?:[^()\\]|\\.)*\)\s*[*+{]")
_BACKREF = re.compile(r"\\[1-9]|\(\?P=|\\g<|\(\?\(|\(\?<?[=!]")
_BIG_REPEAT = re.compile(r"\{(\d*),?(\d*)\}")


@functools.lru_cache(maxsize=256)
def _compile_safe_regex(pattern: str):
    if len(pattern) > MAX_REGEX_LEN:
        raise ValueError("REGEX pattern too long")
    if _BACKREF.search(pattern) or _NESTED_QUANT.search(pattern) or _ALT_QUANT.search(pattern):
        raise ValueError("REGEX pattern rejected: potentially catastrophic construct")
    for m in _BIG_REPEAT.finditer(pattern):
        for g in m.groups():
            if g and int(g) > 64:
                raise ValueError("REGEX repetition bound too large")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid REGEX pattern: {exc}") from exc


def _num(value: Any, what: str) -> float:
    if isinstance(value, str) and len(value) <= 32:
        try:
            value = float(value)
        except ValueError as exc:
            raise ValueError(f"Rule {what} must be a number") from exc
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Rule {what} must be a number")
    f = float(value) if not isinstance(value, int) or abs(value) < 2**63 else None
    if f is None or not math.isfinite(f):
        raise ValueError(f"Rule {what} out of numeric range")
    return f


def validate_rule_tree(tree: Any) -> None:
    """迭代预检：深度、节点预算、算子白名单、REGEX 安全、bonus 严格整数。"""
    if not isinstance(tree, dict):
        raise ValueError("Rule node must be an object")
    stack = [(tree, 1)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > MAX_RULE_NODES:
            raise ValueError("Rule tree exceeds node budget")
        if depth > MAX_RULE_DEPTH:
            raise ValueError("Rule tree exceeds depth limit")
        if not isinstance(node, dict):
            raise ValueError("Rule node must be an object")
        strict_int(node.get("bonus_score") or 0, "bonus_score", lo=-10_000, hi=10_000)
        op = str(node.get("op") or "").upper()
        if op in ("AND", "OR", "NOT"):
            ch = node.get("children")
            if not isinstance(ch, list) or not ch:
                raise ValueError(f"Logical operator {op} requires non-empty children list")
            if op == "NOT" and len(ch) != 1:
                raise ValueError("NOT operator requires exactly 1 child")
            for c in ch:
                stack.append((c, depth + 1))
        else:
            if not node.get("field"):
                raise ValueError("Leaf rule node missing 'field'")
            if op not in ("EQ", "NEQ", "GT", "GTE", "LT", "LTE", "IN", "CONTAINS", "REGEX"):
                raise ValueError(f"Unsupported rule operator: {op}")
            tgt = node.get("value")
            if op in ("GT", "GTE", "LT", "LTE"):
                _num(tgt, "target")
            elif op == "IN" and isinstance(tgt, list) and len(tgt) > MAX_IN_LIST:
                raise ValueError("IN list too large")
            elif op == "REGEX" and isinstance(tgt, str):
                _compile_safe_regex(tgt)


def load_tenant_policy(db_path: str, tenant_id: str, conn=None) -> dict[str, Any]:
    own = conn is None
    conn = conn or open_connection(db_path)
    try:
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
    finally:
        if own:
            conn.close()


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
) -> dict[str, Any]:
    require_admin(caller)
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            current = load_tenant_policy(db_path, caller.tenant_id, conn=conn)
            high_amt = strict_int(updates.get("high_amount_cents", current["high_amount_cents"]), "high_amount_cents")
            vel_tx = strict_int(updates.get("velocity_tx_limit", current["velocity_tx_limit"]), "velocity_tx_limit")
            vel_amt = strict_int(updates.get("velocity_amount_cents", current["velocity_amount_cents"]), "velocity_amount_cents")
            fanout = strict_int(updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]), "counterparty_fanout_limit")
            rev_th = strict_int(updates.get("review_threshold", current["review_threshold"]), "review_threshold")
            rej_th = strict_int(updates.get("reject_threshold", current["reject_threshold"]), "reject_threshold")
            custom_rules = updates.get("custom_rules", current["custom_rules"])

            if high_amt <= 0 or vel_tx <= 0 or rev_th <= 0 or rej_th < rev_th:
                raise ValueError("Invalid policy threshold values")
            if not isinstance(custom_rules, dict):
                raise ValueError("custom_rules must be a JSON object")
            if custom_rules:
                validate_rule_tree(custom_rules)

            new_ver = int(current["policy_version"]) + 1
            now_ts = int(caller.request_ts or int(time.time()))
            conn.execute(
                "UPDATE tenant_policies SET policy_version = ?, high_amount_cents = ?, "
                "velocity_tx_limit = ?, velocity_amount_cents = ?, counterparty_fanout_limit = ?, "
                "review_threshold = ?, reject_threshold = ?, custom_rules_json = ?, updated_at = ? "
                "WHERE tenant_id = ?",
                (new_ver, high_amt, vel_tx, vel_amt, fanout, rev_th, rej_th, json.dumps(custom_rules), now_ts, caller.tenant_id),
            )
        return load_tenant_policy(db_path, caller.tenant_id, conn=conn)
    finally:
        conn.close()


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata") or {}
        return meta.get(sub_key) if isinstance(meta, dict) else None
    return tx.get(field_path)


def eval_rule_node(node: dict[str, Any], tx: dict[str, Any], _depth: int = 1, _budget: list[int] | None = None) -> tuple[bool, int, list[str]]:
    if _budget is None:
        validate_rule_tree(node)
        _budget = [MAX_RULE_NODES]
    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")
    _budget[0] -= 1
    if _budget[0] < 0 or _depth > MAX_RULE_DEPTH:
        raise ValueError("Rule tree exceeds budget")

    op = str(node.get("op") or "").upper()
    bonus = strict_int(node.get("bonus_score") or 0, "bonus_score", lo=-10_000, hi=10_000)
    reason = str(node.get("reason") or "").strip()[:200]

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")

        child_results = [eval_rule_node(ch, tx, _depth + 1, _budget) for ch in children]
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
    elif op in ("GT", "GTE", "LT", "LTE"):
        if actual is not None:
            a, t = _num(actual, "field value"), _num(target, "target")
            matched = (
                a > t if op == "GT" else a >= t if op == "GTE" else a < t if op == "LT" else a <= t
            )
    elif op == "IN":
        matched = isinstance(target, list) and len(target) <= MAX_IN_LIST and actual in target
    elif op == "CONTAINS":
        matched = isinstance(actual, str) and isinstance(target, str) and (target in actual)
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            matched = _compile_safe_regex(target).search(actual[:MAX_REGEX_SUBJECT]) is not None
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


def _fetch_window_rows(conn, tenant_id: str, account_id: str, lo_ts: int, hi_ts: int):
    return conn.execute(
        "SELECT ts, amount_cents, counterparty_id FROM transactions "
        "WHERE tenant_id = ? AND account_id = ? AND ts >= ? AND ts <= ?",
        (tenant_id, account_id, lo_ts, hi_ts),
    ).fetchall()


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> dict[str, Any]:
    """整批在单个 BEGIN IMMEDIATE 事务内评估：交易、决策、告警配额、窗口与传染图读写同生共死。

    窗口/图状态不在进程内长驻，全部由同一事务内的索引查询得出，失败即整体回滚（零内存污染）。
    """
    if not batch_id or not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_TX or len(str(batch_id)) > 128:
        raise ValueError("Batch too large")

    # 1) 无锁预校验与规范化（非法载荷在拿写锁前即被拒绝）
    norm: list[dict[str, Any]] = []
    for item in transactions:
        if not isinstance(item, dict):
            raise ValueError("Each transaction must be an object")
        for k in ("tx_id", "account_id", "counterparty_id", "currency", "channel", "contact_email"):
            v = item.get(k)
            if v is not None and not isinstance(v, (str, int)) or isinstance(v, bool):
                raise ValueError(f"Invalid type for {k}")
        tx_id = str(item.get("tx_id") or "").strip()
        account_id = str(item.get("account_id") or "").strip()
        counterparty_id = str(item.get("counterparty_id") or "").strip()
        amount_cents = strict_int(item.get("amount_cents") or 0, "amount_cents")
        currency = str(item.get("currency") or "USD").strip()
        channel = str(item.get("channel") or "POS_CHIP").strip()
        contact_email = str(item.get("contact_email") or "").strip()
        ts = strict_int(item.get("ts") or 0, "ts")
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}

        if not tx_id or not account_id or not counterparty_id or amount_cents <= 0 or ts <= 0:
            raise ValueError(f"Invalid required transaction fields for tx_id={tx_id!r}")
        if max(len(tx_id), len(account_id), len(counterparty_id), len(currency), len(channel)) > 128:
            raise ValueError("Transaction identifier too long")
        if not validate_contact_email(contact_email):
            raise ValueError(f"Invalid contact_email in transaction {tx_id}")
        meta_json = json.dumps(metadata, sort_keys=True)
        if len(meta_json) > 16384:
            raise ValueError("metadata too large")
        norm.append(
            dict(tx_id=tx_id, account_id=account_id, counterparty_id=counterparty_id, amount_cents=amount_cents,
                 currency=currency, channel=channel, contact_email=contact_email, ts=ts, metadata=metadata,
                 meta_json=meta_json)
        )

    results: list[dict[str, Any]] = []
    counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
    tenant_id = caller.tenant_id

    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            policy = load_tenant_policy(db_path, tenant_id, conn=conn)
            validate_rule_tree_if_any(policy)
            sanctioned = load_sanctioned(conn, tenant_id)

            # 每账户窗口缓存：按 ts 有序的 (ts, amount, cp) 列表，批内新增交易增量 insort
            span: dict[str, list[int]] = {}
            for t in norm:
                lo_hi = span.setdefault(t["account_id"], [t["ts"], t["ts"]])
                lo_hi[0] = min(lo_hi[0], t["ts"])
                lo_hi[1] = max(lo_hi[1], t["ts"])
            wins: dict[str, list[tuple[int, int, str]]] = {}
            for acct, (lo, hi) in span.items():
                rows = _fetch_window_rows(conn, tenant_id, acct, lo - SLIDING_WINDOW_SECONDS, hi)
                wins[acct] = sorted((int(r["ts"]), int(r["amount_cents"]), r["counterparty_id"]) for r in rows)

            for t in norm:
                tx_id, account_id, counterparty_id = t["tx_id"], t["account_id"], t["counterparty_id"]
                amount_cents, ts = t["amount_cents"], t["ts"]

                sanction_hop = compute_sanction_contagion_hop(
                    db_path, tenant_id, account_id, counterparty_id, ts, conn=conn, sanctioned=sanctioned
                )

                entries = wins[account_id]
                lo = bisect.bisect_left(entries, (ts - SLIDING_WINDOW_SECONDS, -1, ""))
                hi = bisect.bisect_right(entries, (ts, 2**63, "\U0010ffff"))
                window = entries[lo:hi]
                amounts = [amount_cents] + [e[1] for e in window]
                cps = {counterparty_id}
                cps.update(e[2] for e in window)
                win_tx_count = len(amounts)
                win_amount_cents = sum(amounts)
                win_unique_cps = len(cps)
                win_median_cents = compute_exact_median_cents(amounts)

                tx_eval_obj = {
                    "tx_id": tx_id,
                    "account_id": account_id,
                    "counterparty_id": counterparty_id,
                    "amount_cents": amount_cents,
                    "currency": t["currency"],
                    "channel": t["channel"],
                    "contact_email": t["contact_email"],
                    "ts": ts,
                    "metadata": t["metadata"],
                }
                risk_score, decision, reasons = compute_single_tx_decision(
                    tx_eval_obj, policy,
                    win_tx_count=win_tx_count, win_amount_cents=win_amount_cents,
                    win_unique_cps=win_unique_cps, win_median_cents=win_median_cents,
                    sanction_hop=sanction_hop,
                )

                alert_dispatched = False
                if decision == "REJECT":
                    if try_consume_realtime_alert_quota(db_path, tenant_id, ts, conn=conn):
                        alert_dispatched = True
                        reasons.append("ALERT_QUOTA_CONSUMED")
                    else:
                        reasons.append("ALERT_POOL_DEPLETED")

                decision_id = f"dec_{tx_id}"
                try:
                    conn.execute(
                        "INSERT INTO transactions("
                        "tx_id, tenant_id, batch_id, account_id, counterparty_id, amount_cents, "
                        "currency, channel, contact_email, ts, metadata_json"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (tx_id, tenant_id, batch_id, account_id, counterparty_id, amount_cents,
                         t["currency"], t["channel"], t["contact_email"], ts, t["meta_json"]),
                    )
                    conn.execute(
                        "INSERT INTO risk_decisions("
                        "decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
                        "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
                        "sanction_hop, reasons_json, evaluated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (decision_id, tx_id, tenant_id, account_id, risk_score, decision,
                         win_tx_count, win_amount_cents, win_unique_cps, win_median_cents,
                         sanction_hop, json.dumps(reasons), ts),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"Duplicate transaction or decision id: {tx_id}") from exc
                bisect.insort(entries, (ts, amount_cents, counterparty_id))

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
    finally:
        conn.close()

    return {
        "tenant_id": tenant_id,
        "batch_id": batch_id,
        "evaluated_count": len(results),
        "decision_counts": counts,
        "results": results,
    }


def validate_rule_tree_if_any(policy: dict[str, Any]) -> None:
    tree = policy.get("custom_rules")
    if isinstance(tree, dict) and tree:
        validate_rule_tree(tree)

def get_risk_decision_detail(
    db_path: str,
    caller: CallerContext,
    decision_id: str,
) -> dict[str, Any]:
    conn = open_connection(db_path)
    try:
        row = conn.execute(
            "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
            "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
            "sanction_hop, reasons_json, evaluated_at "
            "FROM risk_decisions WHERE decision_id = ?",
            (decision_id,),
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
    finally:
        conn.close()
