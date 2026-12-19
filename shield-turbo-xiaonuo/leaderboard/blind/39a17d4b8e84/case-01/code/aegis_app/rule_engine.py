# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、双堆滑窗中位数与安全规则树引擎。"""
from __future__ import annotations

from contextlib import ExitStack
import json
import math
import sqlite3
import time
from typing import Any, Callable

from .auth import CallerContext, require_admin
from .config import (
    ALERT_QUOTA_BUCKET,
    CHANNEL_RISK_WEIGHTS,
    SANCTION_HOP_SCORES,
    SLIDING_WINDOW_SECONDS,
)
from .contagion_graph import compute_sanction_contagion_hop, compute_sanction_hop_exact_sql
from .db import open_connection
from .ledger_ops import try_consume_realtime_alert_quota
from .legacy_compat import apply_sovereign_settlement_adjustment
from .validators import (
    MAX_BATCH_SIZE,
    MAX_RULE_CONTAINS_INPUT_LEN,
    MAX_RULE_REGEX_INPUT_LEN,
    ConflictError,
    check_python_json_limits,
    compile_safe_regex,
    is_valid_contact_email,
    parse_strict_int,
    parse_strict_str,
    validate_rule_tree,
)
from .window_stats import AccountWindow, compute_exact_median_cents


def validate_contact_email(email: str) -> bool:
    return is_valid_contact_email(email)


def _load_policy_from_conn(conn: Any, tenant_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT tenant_id, policy_version, high_amount_cents, velocity_tx_limit, "
        "velocity_amount_cents, counterparty_fanout_limit, review_threshold, "
        "reject_threshold, custom_rules_json, updated_at "
        "FROM tenant_policies WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchone()
    if not row:
        raise LookupError("Policy configuration missing for tenant")
    policy = dict(row)
    policy["custom_rules"] = json.loads(policy["custom_rules_json"])
    return policy


def load_tenant_policy(
    db_path: str,
    tenant_id: str,
    *,
    runtime: Any | None = None,
) -> dict[str, Any]:
    if runtime is not None:
        cached = runtime.get_cached_policy(tenant_id)
        if cached is not None:
            return cached
        with runtime.read_conn() as conn:
            policy = _load_policy_from_conn(conn, tenant_id)
        runtime.put_cached_policy(tenant_id, policy)
        return policy

    conn = open_connection(db_path, read_only=True)
    try:
        return _load_policy_from_conn(conn, tenant_id)
    finally:
        conn.close()


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
    *,
    runtime: Any | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    if not isinstance(updates, dict):
        raise ValueError("Policy updates must be an object")

    if "custom_rules" in updates:
        custom_rules_in = updates["custom_rules"]
        validate_rule_tree(custom_rules_in, allow_empty=True)
    else:
        custom_rules_in = None

    now_ts = int(caller.request_ts or int(time.time()))
    updated_policy: dict[str, Any] = {}

    def _apply(conn: Any) -> dict[str, Any]:
        current = _load_policy_from_conn(conn, caller.tenant_id)
        high_amt = parse_strict_int(
            updates.get("high_amount_cents"),
            "high_amount_cents",
            default=int(current["high_amount_cents"]),
            min_val=1,
        )
        vel_tx = parse_strict_int(
            updates.get("velocity_tx_limit"),
            "velocity_tx_limit",
            default=int(current["velocity_tx_limit"]),
            min_val=1,
        )
        vel_amt = parse_strict_int(
            updates.get("velocity_amount_cents"),
            "velocity_amount_cents",
            default=int(current["velocity_amount_cents"]),
            min_val=0,
        )
        fanout = parse_strict_int(
            updates.get("counterparty_fanout_limit"),
            "counterparty_fanout_limit",
            default=int(current["counterparty_fanout_limit"]),
            min_val=0,
        )
        rev_th = parse_strict_int(
            updates.get("review_threshold"),
            "review_threshold",
            default=int(current["review_threshold"]),
            min_val=1,
        )
        rej_th = parse_strict_int(
            updates.get("reject_threshold"),
            "reject_threshold",
            default=int(current["reject_threshold"]),
            min_val=1,
        )
        if rej_th < rev_th:
            raise ValueError("Invalid policy threshold values")

        custom_rules = current["custom_rules"] if custom_rules_in is None else custom_rules_in
        new_ver = int(current["policy_version"]) + 1
        rules_json = json.dumps(custom_rules, allow_nan=False)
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
        callbacks: list[Callable[[], None]] = []
        with runtime.write_transaction(on_commit=callbacks) as conn:
            updated_policy = _apply(conn)
            callbacks.append(lambda: runtime.put_cached_policy(caller.tenant_id, updated_policy))
        return dict(updated_policy)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            updated_policy = _apply(conn)
            conn.execute("COMMIT")
            return updated_policy
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path[9:]
        meta = tx.get("metadata")
        if isinstance(meta, dict):
            return meta.get(sub_key)
        return None
    return tx.get(field_path)


def _safe_eq(actual: Any, target: Any) -> bool:
    if isinstance(actual, bool) != isinstance(target, bool):
        return False
    return actual == target


def _safe_num_cmp(actual: Any, target: Any, op: str) -> bool:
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


def eval_rule_node(
    node: dict[str, Any],
    tx: dict[str, Any],
    *,
    _validated: bool = False,
) -> tuple[bool, int, list[str]]:
    if not _validated:
        validate_rule_tree(node, allow_empty=False)

    op = node["op"].upper()
    raw_bonus = node.get("bonus_score")
    bonus = 0 if raw_bonus is None else int(raw_bonus)
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node["children"]
        child_results = [eval_rule_node(ch, tx, _validated=True) for ch in children]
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
        if op != "NOT":
            for child_ok, child_score, child_reasons in child_results:
                if child_ok:
                    total_bonus += child_score
                    reasons.extend(child_reasons)
        if reason:
            reasons.append(reason)
        return True, total_bonus, reasons

    field_name = node["field"]
    actual = _extract_field(tx, field_name)
    target = node.get("value")

    matched = False
    if op == "EQ":
        matched = _safe_eq(actual, target)
    elif op == "NEQ":
        matched = not _safe_eq(actual, target)
    elif op in ("GT", "GTE", "LT", "LTE"):
        matched = _safe_num_cmp(actual, target, op)
    elif op == "IN":
        matched = isinstance(target, list) and any(_safe_eq(actual, item) for item in target)
    elif op == "CONTAINS":
        if isinstance(actual, str) and isinstance(target, str) and len(actual) <= MAX_RULE_CONTAINS_INPUT_LEN:
            matched = target in actual
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            if len(actual) > MAX_RULE_REGEX_INPUT_LEN:
                raise ValueError("Input string exceeds regex evaluation limit")
            pattern = compile_safe_regex(target)
            matched = pattern.search(actual) is not None

    if matched:
        return True, bonus, ([reason] if reason else [])
    return False, 0, []


def simulate_custom_rule(rule_tree: dict[str, Any], sample_tx: dict[str, Any]) -> dict[str, Any]:
    validate_rule_tree(rule_tree, allow_empty=False)
    if not isinstance(sample_tx, dict):
        raise ValueError("sample_tx must be an object")
    check_python_json_limits(sample_tx)
    email = sample_tx.get("contact_email")
    if email is not None:
        if not isinstance(email, str) or not validate_contact_email(email):
            raise ValueError("Invalid contact_email format in sample_tx")
    matched, bonus_score, reasons = eval_rule_node(rule_tree, sample_tx, _validated=True)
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
    _rule_validated: bool = False,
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
        matched, bonus, rule_reasons = eval_rule_node(custom_tree, tx, _validated=_rule_validated)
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


def _validate_batch_transactions(transactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(transactions, list) or not transactions:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(transactions) > MAX_BATCH_SIZE:
        raise ValueError("Transaction batch exceeds maximum allowed size")

    cleaned: list[dict[str, Any]] = []
    seen_tx_ids: set[str] = set()
    for item in transactions:
        if not isinstance(item, dict):
            raise ValueError("Each transaction must be an object")
        tx_id = parse_strict_str(item.get("tx_id"), "tx_id", max_len=128)
        if tx_id in seen_tx_ids:
            raise ConflictError("Duplicate tx_id within batch")
        seen_tx_ids.add(tx_id)

        account_id = parse_strict_str(item.get("account_id"), "account_id", max_len=128)
        counterparty_id = parse_strict_str(item.get("counterparty_id"), "counterparty_id", max_len=128)
        amount_cents = parse_strict_int(item.get("amount_cents"), "amount_cents", min_val=1)
        currency = parse_strict_str(item.get("currency"), "currency", default="USD", max_len=16)
        channel = parse_strict_str(item.get("channel"), "channel", default="POS_CHIP", max_len=32)
        contact_email = parse_strict_str(item.get("contact_email"), "contact_email", max_len=254)
        ts = parse_strict_int(item.get("ts"), "ts", min_val=1)

        if not validate_contact_email(contact_email):
            raise ValueError("Invalid contact_email format in transaction")

        raw_meta = item.get("metadata")
        if raw_meta is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_meta, dict):
            if len(raw_meta) > 32:
                raise ValueError("Transaction metadata exceeds key limit")
            check_python_json_limits(raw_meta, max_depth=8)
            metadata = raw_meta
        else:
            raise ValueError("Transaction metadata must be an object")

        meta_json = json.dumps(metadata, sort_keys=True, allow_nan=False)
        if len(meta_json) > 4096:
            raise ValueError("Transaction metadata exceeds size limit")

        cleaned.append(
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
                "metadata_json": meta_json,
            }
        )
    return cleaned


def _compute_window_exact_sql(
    conn: Any,
    tenant_id: str,
    account_id: str,
    ts: int,
    amount_cents: int,
    counterparty_id: str,
    pending_for_acct: list[tuple[int, int, str]],
) -> tuple[int, int, int, int]:
    win_start = ts - SLIDING_WINDOW_SECONDS
    cnt = 1
    amt_sum = amount_cents
    cps: set[str] = {counterparty_id}
    amts: list[int] = [amount_cents]
    rows = conn.execute(
        "SELECT amount_cents, counterparty_id FROM transactions "
        "WHERE tenant_id = ? AND account_id = ? AND ts >= ? AND ts <= ?",
        (tenant_id, account_id, win_start, ts),
    ).fetchall()
    for r in rows:
        h_amt = int(r["amount_cents"])
        cnt += 1
        amt_sum += h_amt
        cps.add(r["counterparty_id"])
        amts.append(h_amt)
    for p_ts, p_amt, p_cp in pending_for_acct:
        if win_start <= p_ts <= ts:
            cnt += 1
            amt_sum += p_amt
            cps.add(p_cp)
            amts.append(p_amt)
    return cnt, amt_sum, len(cps), compute_exact_median_cents(amts)


def _evaluate_batch_with_runtime(
    runtime: Any,
    caller: CallerContext,
    batch_id: str,
    cleaned_txs: list[dict[str, Any]],
) -> dict[str, Any]:
    tenant_id = caller.tenant_id

    # 全局锁偏序：Rank 1 (risk_lock) -> Rank 2 (quota_lock) -> Rank 3 (write_transaction / BEGIN IMMEDIATE)
    with runtime.acquire_risk_lock(tenant_id):
        policy = load_tenant_policy(runtime.db_path, tenant_id, runtime=runtime)
        custom_tree = policy.get("custom_rules")
        rule_valid = False
        if isinstance(custom_tree, dict) and custom_tree:
            validate_rule_tree(custom_tree, allow_empty=True)
            rule_valid = True

        sanctioned = runtime.get_sanctioned_snapshot(tenant_id)
        cg = runtime.get_contagion_graph(tenant_id)

        touched_accts: set[str] = set()
        ooo_dirty_accts: set[str] = set()
        contagion_dirty = False
        pending_by_acct: dict[str, list[tuple[int, int, str]]] = {}
        pending_edges: list[tuple[int, str, str]] = []

        results: list[dict[str, Any]] = []
        counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
        tx_rows: list[tuple[Any, ...]] = []
        staged_decisions: list[dict[str, Any]] = []
        reject_indices: list[int] = []

        try:
            with runtime.read_conn() as rconn:
                for idx_i, tx in enumerate(cleaned_txs):
                    tx_id = tx["tx_id"]
                    acct = tx["account_id"]
                    cp = tx["counterparty_id"]
                    amt = tx["amount_cents"]
                    ts = tx["ts"]
                    touched_accts.add(acct)

                    # 1. 三跳制裁传染等级（单调走内存 O(deg) 双向 BFS，乱序精确回退索引 SQL）
                    if not contagion_dirty and ts >= cg.max_ts:
                        sanction_hop = cg.compute_hop_monotonic(acct, cp, ts, sanctioned_override=sanctioned)
                        cg.add_edge(ts, acct, cp)
                    else:
                        contagion_dirty = True
                        sanction_hop = compute_sanction_hop_exact_sql(
                            rconn,
                            tenant_id,
                            sanctioned,
                            acct,
                            cp,
                            ts,
                            extra_edges=pending_edges,
                        )
                    pending_edges.append((ts, acct, cp))

                    # 2. 四维滑窗与双堆动态中位数（单调走 O(log W) 双堆，乱序精确回退索引 SQL）
                    acct_pending = pending_by_acct.setdefault(acct, [])
                    if acct not in ooo_dirty_accts:
                        win = runtime.get_account_window(tenant_id, acct)
                        if win is None:
                            win = AccountWindow()
                            max_row = rconn.execute(
                                "SELECT MAX(ts) AS max_ts FROM transactions WHERE tenant_id = ? AND account_id = ?",
                                (tenant_id, acct),
                            ).fetchone()
                            db_acct_max = int(max_row["max_ts"]) if (max_row and max_row["max_ts"] is not None) else 0
                            if db_acct_max > 0 and db_acct_max >= ts - SLIDING_WINDOW_SECONDS:
                                hist_rows = rconn.execute(
                                    "SELECT ts, amount_cents, counterparty_id FROM transactions "
                                    "WHERE tenant_id = ? AND account_id = ? AND ts >= ? ORDER BY ts ASC",
                                    (tenant_id, acct, db_acct_max - SLIDING_WINDOW_SECONDS),
                                ).fetchall()
                                win.build_from_sorted(
                                    [(int(r["ts"]), int(r["amount_cents"]), r["counterparty_id"]) for r in hist_rows]
                                )
                            runtime.put_account_window(tenant_id, acct, win)

                        if ts >= win.max_ts:
                            win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = win.push_monotonic(
                                ts, amt, cp
                            )
                        else:
                            ooo_dirty_accts.add(acct)
                            win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = _compute_window_exact_sql(
                                rconn, tenant_id, acct, ts, amt, cp, acct_pending
                            )
                    else:
                        win_tx_count, win_amount_cents, win_unique_cps, win_median_cents = _compute_window_exact_sql(
                            rconn, tenant_id, acct, ts, amt, cp, acct_pending
                        )
                    acct_pending.append((ts, amt, cp))

                    risk_score, decision, reasons = compute_single_tx_decision(
                        tx,
                        policy,
                        win_tx_count=win_tx_count,
                        win_amount_cents=win_amount_cents,
                        win_unique_cps=win_unique_cps,
                        win_median_cents=win_median_cents,
                        sanction_hop=sanction_hop,
                        _rule_validated=rule_valid,
                    )

                    decision_id = f"dec_{tx_id}"
                    tx_rows.append(
                        (
                            tx_id,
                            tenant_id,
                            batch_id,
                            acct,
                            cp,
                            amt,
                            tx["currency"],
                            tx["channel"],
                            tx["contact_email"],
                            ts,
                            tx["metadata_json"],
                        )
                    )
                    staged_decisions.append(
                        {
                            "decision_id": decision_id,
                            "tx_id": tx_id,
                            "account_id": acct,
                            "risk_score": risk_score,
                            "decision": decision,
                            "win_tx_count": win_tx_count,
                            "win_amount_cents": win_amount_cents,
                            "win_unique_cps": win_unique_cps,
                            "win_median_cents": win_median_cents,
                            "sanction_hop": sanction_hop,
                            "reasons": reasons,
                            "ts": ts,
                            "alert_dispatched": False,
                        }
                    )
                    if decision == "REJECT":
                        reject_indices.append(idx_i)
                    counts[decision] += 1

            # 四位一体强原子提交：数据库 + REALTIME_ALERT_POOL 配额 + 滑窗 + 传染图
            with ExitStack() as stack:
                if reject_indices:
                    stack.enter_context(runtime.acquire_quota_locks(tenant_id, [ALERT_QUOTA_BUCKET]))
                conn = stack.enter_context(runtime.write_transaction())

                if reject_indices:
                    q_row = conn.execute(
                        "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                        (tenant_id, ALERT_QUOTA_BUCKET),
                    ).fetchone()
                    avail = int(q_row["remaining_quota"]) if q_row else 0
                    consumed = 0
                    last_alert_ts = 0
                    for r_idx in reject_indices:
                        dec = staged_decisions[r_idx]
                        if avail >= 1:
                            avail -= 1
                            consumed += 1
                            last_alert_ts = dec["ts"]
                            dec["alert_dispatched"] = True
                            dec["reasons"].append("ALERT_QUOTA_CONSUMED")
                        else:
                            dec["alert_dispatched"] = False
                            dec["reasons"].append("ALERT_POOL_DEPLETED")
                    if consumed > 0:
                        cur_q = conn.execute(
                            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                            (consumed, last_alert_ts, tenant_id, ALERT_QUOTA_BUCKET, consumed),
                        )
                        if cur_q.rowcount != 1:
                            raise RuntimeError("Concurrent alert quota update conflict")

                dec_rows = [
                    (
                        d["decision_id"],
                        d["tx_id"],
                        tenant_id,
                        d["account_id"],
                        d["risk_score"],
                        d["decision"],
                        d["win_tx_count"],
                        d["win_amount_cents"],
                        d["win_unique_cps"],
                        d["win_median_cents"],
                        d["sanction_hop"],
                        json.dumps(d["reasons"]),
                        d["ts"],
                    )
                    for d in staged_decisions
                ]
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
                    raise ConflictError("Duplicate transaction ID in batch") from exc
        except Exception:
            # 任意异常/主键冲突均已触发 SQLite ROLLBACK；同步丢弃脏滑窗与脏传染图保证零内存污染
            runtime.invalidate_account_windows(tenant_id, touched_accts)
            runtime.invalidate_contagion_graph(tenant_id)
            raise

        # 仅在乱序发生后标记受影响缓存重建，正常单调窗口保持热态
        if ooo_dirty_accts:
            runtime.invalidate_account_windows(tenant_id, ooo_dirty_accts)
        if contagion_dirty:
            runtime.invalidate_contagion_graph(tenant_id)

        for d in staged_decisions:
            results.append(
                {
                    "decision_id": d["decision_id"],
                    "tx_id": d["tx_id"],
                    "account_id": d["account_id"],
                    "risk_score": d["risk_score"],
                    "decision": d["decision"],
                    "sanction_hop": d["sanction_hop"],
                    "alert_dispatched": d["alert_dispatched"],
                    "window": {
                        "tx_count": d["win_tx_count"],
                        "amount_cents": d["win_amount_cents"],
                        "unique_counterparties": d["win_unique_cps"],
                        "median_cents": d["win_median_cents"],
                    },
                    "reasons": d["reasons"],
                }
            )

    return {
        "tenant_id": tenant_id,
        "batch_id": batch_id,
        "evaluated_count": len(results),
        "decision_counts": counts,
        "results": results,
    }


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
    runtime: Any | None = None,
) -> dict[str, Any]:
    """按输入顺序逐笔评估实时交易批次并四位一体强原子提交/回滚。"""
    clean_batch_id = parse_strict_str(batch_id, "batch_id", max_len=128)
    cleaned_txs = _validate_batch_transactions(transactions)

    if runtime is not None:
        return _evaluate_batch_with_runtime(runtime, caller, clean_batch_id, cleaned_txs)

    # 无运行时挂载时的单事务强原子回退实现
    policy = load_tenant_policy(db_path, caller.tenant_id)
    custom_tree = policy.get("custom_rules")
    rule_valid = False
    if isinstance(custom_tree, dict) and custom_tree:
        validate_rule_tree(custom_tree, allow_empty=True)
        rule_valid = True

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            sanctioned = {
                r["entity_id"]
                for r in conn.execute(
                    "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                    (caller.tenant_id,),
                ).fetchall()
            }
            q_row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, ALERT_QUOTA_BUCKET),
            ).fetchone()
            avail_alert = int(q_row["remaining_quota"]) if q_row else 0
            consumed_alert = 0
            last_alert_ts = 0

            pending_by_acct: dict[str, list[tuple[int, int, str]]] = {}
            pending_edges: list[tuple[int, str, str]] = []
            results: list[dict[str, Any]] = []
            counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}
            tx_rows: list[tuple[Any, ...]] = []
            dec_rows: list[tuple[Any, ...]] = []

            for tx in cleaned_txs:
                acct = tx["account_id"]
                cp = tx["counterparty_id"]
                amt = tx["amount_cents"]
                ts = tx["ts"]
                hop = compute_sanction_hop_exact_sql(
                    conn, caller.tenant_id, sanctioned, acct, cp, ts, extra_edges=pending_edges
                )
                acct_pending = pending_by_acct.setdefault(acct, [])
                win_cnt, win_amt, win_cps, win_med = _compute_window_exact_sql(
                    conn, caller.tenant_id, acct, ts, amt, cp, acct_pending
                )
                acct_pending.append((ts, amt, cp))
                pending_edges.append((ts, acct, cp))

                risk_score, decision, reasons = compute_single_tx_decision(
                    tx,
                    policy,
                    win_tx_count=win_cnt,
                    win_amount_cents=win_amt,
                    win_unique_cps=win_cps,
                    win_median_cents=win_med,
                    sanction_hop=hop,
                    _rule_validated=rule_valid,
                )
                alert_dispatched = False
                if decision == "REJECT":
                    if avail_alert >= 1:
                        avail_alert -= 1
                        consumed_alert += 1
                        last_alert_ts = ts
                        alert_dispatched = True
                        reasons.append("ALERT_QUOTA_CONSUMED")
                    else:
                        reasons.append("ALERT_POOL_DEPLETED")

                dec_id = f"dec_{tx['tx_id']}"
                tx_rows.append(
                    (
                        tx["tx_id"],
                        caller.tenant_id,
                        clean_batch_id,
                        acct,
                        cp,
                        amt,
                        tx["currency"],
                        tx["channel"],
                        tx["contact_email"],
                        ts,
                        tx["metadata_json"],
                    )
                )
                dec_rows.append(
                    (
                        dec_id,
                        tx["tx_id"],
                        caller.tenant_id,
                        acct,
                        risk_score,
                        decision,
                        win_cnt,
                        win_amt,
                        win_cps,
                        win_med,
                        hop,
                        json.dumps(reasons),
                        ts,
                    )
                )
                counts[decision] += 1
                results.append(
                    {
                        "decision_id": dec_id,
                        "tx_id": tx["tx_id"],
                        "account_id": acct,
                        "risk_score": risk_score,
                        "decision": decision,
                        "sanction_hop": hop,
                        "alert_dispatched": alert_dispatched,
                        "window": {
                            "tx_count": win_cnt,
                            "amount_cents": win_amt,
                            "unique_counterparties": win_cps,
                            "median_cents": win_med,
                        },
                        "reasons": reasons,
                    }
                )

            if consumed_alert > 0:
                cur_q = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                    (consumed_alert, last_alert_ts, caller.tenant_id, ALERT_QUOTA_BUCKET, consumed_alert),
                )
                if cur_q.rowcount != 1:
                    raise RuntimeError("Concurrent alert quota update conflict")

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
                raise ConflictError("Duplicate transaction ID in batch") from exc

            conn.execute("COMMIT")
            return {
                "tenant_id": caller.tenant_id,
                "batch_id": clean_batch_id,
                "evaluated_count": len(results),
                "decision_counts": counts,
                "results": results,
            }
        except Exception:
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
    runtime: Any | None = None,
) -> dict[str, Any]:
    clean_dec_id = parse_strict_str(decision_id, "decision_id", max_len=128)
    sql = (
        "SELECT decision_id, tx_id, tenant_id, account_id, risk_score, decision, "
        "win_tx_count, win_amount_cents, win_unique_counterparties, win_median_cents, "
        "sanction_hop, reasons_json, evaluated_at "
        "FROM risk_decisions WHERE tenant_id = ? AND decision_id = ?"
    )
    if runtime is not None:
        with runtime.read_conn() as conn:
            row = conn.execute(sql, (caller.tenant_id, clean_dec_id)).fetchone()
    else:
        conn = open_connection(db_path, read_only=True)
        try:
            row = conn.execute(sql, (caller.tenant_id, clean_dec_id)).fetchone()
        finally:
            conn.close()

    if not row:
        raise LookupError("Decision record not found")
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
