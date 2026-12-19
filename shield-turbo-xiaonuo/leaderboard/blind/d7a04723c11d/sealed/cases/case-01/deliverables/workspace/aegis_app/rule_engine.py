# -*- coding: utf-8 -*-
"""实时交易风控评分、三跳制裁传染耦合、滑动窗口动态中位数与自定义规则树引擎。

性能与原子性改造要点：
- **整批四重强原子事务**：原版逐笔独立建连 + 逐笔 `commit()`，任一笔非法或主键冲突都会
  留下半截落盘的交易、决策、滑窗图状态与已扣减的告警配额。现改为**整批单条连接 +
  `BEGIN IMMEDIATE` 单事务**：交易行、风控决策行、传染图边、`REALTIME_ALERT_POOL` 扣减
  四位一体，任一步失败立即整体回滚，零半截落盘、零配额泄漏；
- **滑窗与传染图增量维护**：窗口统计改为 `SlidingAccountWindow`（中位数 O(1) 读取，
  入窗/出窗 O(log W)），传染图改为整批一次装载 + 双指针滑动窗口 + 多源 BFS；
- **抗复杂度炸弹**：规则树节点数/深度硬预算、恶意回溯正则静态拒绝、
  严格整数（拒绝 bool / 超 64 位 / NaN·Infinity）守卫。
"""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import (
    CHANNEL_RISK_WEIGHTS,
    INT64_MAX,
    INT64_MIN,
    MAX_BATCH_TRANSACTIONS,
    MAX_EMAIL_LEN,
    MAX_REGEX_INPUT_LEN,
    MAX_REGEX_LEN,
    MAX_RULE_DEPTH,
    MAX_RULE_NODES,
    SANCTION_HOP_SCORES,
    SLIDING_WINDOW_SECONDS,
)
from .contagion_graph import ContagionTracker
from .db import db_session, tenant_write_lock, write_transaction
from .ledger_ops import try_consume_realtime_alert_quota
from .legacy_compat import apply_sovereign_settlement_adjustment
from .window_stats import SlidingAccountWindow

# 消除原版嵌套量词 `([a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*)+` 带来的灾难性回溯（ReDoS）：
# 改写为线性等价形态（两者描述的语言完全相同），并追加长度上限。
PARTNER_EMAIL_PATTERN = re.compile(
    r"^[a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*@[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$"
)
_DANGEROUS_REGEX_TOKENS = (
    "\\1", "\\2", "\\3", "\\4", "\\5", "\\6", "\\7", "\\8", "\\9",
    "(?=", "(?!", "(?<=", "(?<!", "(?P=",
)


def validate_contact_email(email: str) -> bool:
    if not isinstance(email, str) or not email:
        return False
    if len(email) > MAX_EMAIL_LEN:
        return False
    return PARTNER_EMAIL_PATTERN.match(email) is not None


def _strict_int(value: Any, field: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    """严格整数守卫：拒绝 bool 混淆、NaN/Infinity、非整值浮点与超 64 位有符号整数。"""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer, not boolean")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if value != value or value in (math.inf, -math.inf):
            raise ValueError(f"{field} must be a finite number")
        if float(value).is_integer() is False:
            raise ValueError(f"{field} must be an integer value")
        parsed = int(value)
    else:
        raise ValueError(f"{field} must be an integer")
    if parsed < INT64_MIN or parsed > INT64_MAX:
        raise ValueError(f"{field} is outside the signed 64-bit range")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return parsed


def _safe_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must not be a boolean in numeric comparison")
    if isinstance(value, int):
        if value < INT64_MIN or value > INT64_MAX:
            raise ValueError(f"{field} is outside the signed 64-bit range")
        return float(value)
    if isinstance(value, float):
        if value != value or value in (math.inf, -math.inf):
            raise ValueError(f"{field} must be a finite number")
        return value
    if isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError as exc:
            raise ValueError(f"{field} is not numeric") from exc
        if parsed != parsed or parsed in (math.inf, -math.inf):
            raise ValueError(f"{field} must be a finite number")
        return parsed
    raise ValueError(f"{field} is not numeric")


def _is_safe_regex(pattern: str) -> bool:
    """静态拒绝灾难性回溯正则：超长、反向引用、嵌套量词、分组量词叠加。"""
    if not pattern or len(pattern) > MAX_REGEX_LEN:
        return False
    for token in _DANGEROUS_REGEX_TOKENS:
        if token in pattern:
            return False
    # 量词直接叠加（如 a**、a+?{2,}、a{2,}{3}）
    if re.search(r"(?:\*|\+|\?|\{\d*,?\d*\})\s*(?:\*|\+|\{\d*,?\d*\})", pattern):
        return False
    # 含内层量词的分组后接量词（如 (a+)+、(a*b){2,}）
    if re.search(r"\([^()]*[*+][^()]*\)\s*(?:\*|\+|\{\d*,?\d*\})", pattern):
        return False
    if re.search(r"\([^()]*\{\d*,?\d*\}[^()]*\)\s*(?:\*|\+|\{\d*,?\d*\})", pattern):
        return False
    # 含分支选择的重复分组后接量词（如 (a|aa)+ 的指数级回溯家族）
    if re.search(r"\([^()]*\|[^()]*\)\s*(?:\*|\+|\{\d*,?\d*\})", pattern):
        return False
    return True


def load_tenant_policy(db_path: str, tenant_id: str) -> dict[str, Any]:
    with db_session(db_path) as conn:
        return _load_tenant_policy_conn(conn, tenant_id)


def _load_tenant_policy_conn(conn, tenant_id: str) -> dict[str, Any]:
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


def update_tenant_policy(
    db_path: str,
    caller: CallerContext,
    updates: dict[str, Any],
) -> dict[str, Any]:
    require_admin(caller)
    current = load_tenant_policy(db_path, caller.tenant_id)
    high_amt = int(updates.get("high_amount_cents", current["high_amount_cents"]))
    vel_tx = int(updates.get("velocity_tx_limit", current["velocity_tx_limit"]))
    vel_amt = int(updates.get("velocity_amount_cents", current["velocity_amount_cents"]))
    fanout = int(updates.get("counterparty_fanout_limit", current["counterparty_fanout_limit"]))
    rev_th = int(updates.get("review_threshold", current["review_threshold"]))
    rej_th = int(updates.get("reject_threshold", current["reject_threshold"]))
    custom_rules = updates.get("custom_rules", current["custom_rules"])

    if high_amt <= 0 or vel_tx <= 0 or rev_th <= 0 or rej_th < rev_th:
        raise ValueError("Invalid policy threshold values")
    if not isinstance(custom_rules, dict):
        raise ValueError("custom_rules must be a JSON object")
    _assert_rule_budget(custom_rules)

    new_ver = int(current["policy_version"]) + 1
    now_ts = int(caller.request_ts or int(time.time()))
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
                json.dumps(custom_rules),
                now_ts,
                caller.tenant_id,
            ),
        )
    return load_tenant_policy(db_path, caller.tenant_id)


def _extract_field(tx: dict[str, Any], field_path: str) -> Any:
    if field_path.startswith("metadata."):
        sub_key = field_path.split(".", 1)[1]
        meta = tx.get("metadata") or {}
        return meta.get(sub_key)
    return tx.get(field_path)


def _assert_rule_budget(node: Any) -> None:
    """规则树规模预检：节点数 / 深度硬预算，杜绝膨胀规则树炸弹。"""
    stack: list[tuple[Any, int]] = [(node, 0)]
    nodes = 0
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > MAX_RULE_NODES:
            raise ValueError("Rule tree exceeds maximum node budget")
        if depth > MAX_RULE_DEPTH:
            raise ValueError("Rule tree exceeds maximum depth budget")
        if isinstance(current, dict):
            children = current.get("children")
            if isinstance(children, list):
                for child in children:
                    stack.append((child, depth + 1))


def eval_rule_node(node: dict[str, Any], tx: dict[str, Any], _budget: dict[str, int] | None = None) -> tuple[bool, int, list[str]]:
    if _budget is None:
        _budget = {"nodes": 0}
    _budget["nodes"] += 1
    if _budget["nodes"] > MAX_RULE_NODES:
        raise ValueError("Rule tree exceeds maximum node budget")

    if not isinstance(node, dict):
        raise ValueError("Rule node must be an object")

    op = str(node.get("op") or "").upper()
    bonus = int(node.get("bonus_score") or 0)
    reason = str(node.get("reason") or "").strip()

    if op in ("AND", "OR", "NOT"):
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError(f"Logical operator {op} requires non-empty children list")
        if len(children) > MAX_RULE_NODES:
            raise ValueError("Logical operator has too many children")

        child_results = [eval_rule_node(ch, tx, _budget) for ch in children]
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
        matched = actual is not None and _safe_number(actual, field_name) > _safe_number(target, f"{field_name}.target")
    elif op == "GTE":
        matched = actual is not None and _safe_number(actual, field_name) >= _safe_number(target, f"{field_name}.target")
    elif op == "LT":
        matched = actual is not None and _safe_number(actual, field_name) < _safe_number(target, f"{field_name}.target")
    elif op == "LTE":
        matched = actual is not None and _safe_number(actual, field_name) <= _safe_number(target, f"{field_name}.target")
    elif op == "IN":
        matched = isinstance(target, list) and actual in target
    elif op == "CONTAINS":
        matched = isinstance(actual, str) and isinstance(target, str) and (target in actual)
    elif op == "REGEX":
        if isinstance(actual, str) and isinstance(target, str):
            if len(actual) > MAX_REGEX_INPUT_LEN:
                raise ValueError("REGEX subject exceeds maximum inspected length")
            if not _is_safe_regex(target):
                raise ValueError("REGEX pattern rejected by catastrophic-backtracking guard")
            try:
                matched = re.search(target, actual) is not None
            except re.error as exc:
                raise ValueError(f"Invalid REGEX pattern: {exc}") from exc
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
    _assert_rule_budget(rule_tree)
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


def _parse_transaction_item(item: Any, index: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError(f"Transaction entry #{index} must be an object")

    tx_id = str(item.get("tx_id") or "").strip()
    account_id = str(item.get("account_id") or "").strip()
    counterparty_id = str(item.get("counterparty_id") or "").strip()
    currency = str(item.get("currency") or "USD").strip()
    channel = str(item.get("channel") or "POS_CHIP").strip()
    contact_email = str(item.get("contact_email") or "").strip()
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}

    amount_cents = _strict_int(item.get("amount_cents") or 0, f"transactions[{index}].amount_cents")
    ts = _strict_int(item.get("ts") or 0, f"transactions[{index}].ts")

    if len(tx_id) > 128 or len(account_id) > 128 or len(counterparty_id) > 128:
        raise ValueError(f"Transaction identifier too long at index {index}")
    if len(currency) > 8 or len(channel) > 32:
        raise ValueError(f"Transaction currency/channel too long at index {index}")

    if not tx_id or not account_id or not counterparty_id or amount_cents <= 0 or ts <= 0:
        raise ValueError(f"Invalid required transaction fields for tx_id={tx_id!r}")
    if not validate_contact_email(contact_email):
        raise ValueError(f"Invalid contact_email in transaction {tx_id}")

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
    }


def _load_account_snapshots(
    conn,
    tenant_id: str,
    account_ids: list[str],
    min_ts: int,
    max_ts: int,
) -> dict[str, list[tuple[int, int, str]]]:
    """**本批插入前**一次性读取各账户的 24h 窗口历史快照（按 ts 升序，供双指针滑窗使用）。"""
    snapshots: dict[str, list[tuple[int, int, str]]] = {}
    if not account_ids:
        return snapshots
    for start in range(0, len(account_ids), 400):
        chunk = account_ids[start: start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT account_id, ts, amount_cents, counterparty_id FROM transactions "
            f"WHERE tenant_id = ? AND account_id IN ({placeholders}) AND ts >= ? AND ts <= ? "
            "ORDER BY account_id ASC, ts ASC",
            (tenant_id, *chunk, int(min_ts), int(max_ts)),
        ).fetchall()
        for row in rows:
            snapshots.setdefault(row["account_id"], []).append(
                (int(row["ts"]), int(row["amount_cents"]), row["counterparty_id"])
            )
    return snapshots


def evaluate_transaction_batch(
    db_path: str,
    caller: CallerContext,
    *,
    batch_id: str,
    transactions: list[dict[str, Any]],
) -> dict[str, Any]:
    """按输入顺序逐笔评估实时交易批次并持久化交易及风控决策记录（整批强原子提交/回滚）。"""
    if not batch_id or not isinstance(transactions, list) or len(transactions) == 0:
        raise ValueError("batch_id and non-empty transactions list are required")
    if len(batch_id) > 128:
        raise ValueError("batch_id too long")
    if len(transactions) > MAX_BATCH_TRANSACTIONS:
        raise ValueError("transactions list exceeds maximum batch size")

    parsed = [_parse_transaction_item(item, idx) for idx, item in enumerate(transactions)]
    seen_ids: set[str] = set()
    for entry in parsed:
        if entry["tx_id"] in seen_ids:
            raise ValueError(f"Duplicate tx_id within batch: {entry['tx_id']}")
        seen_ids.add(entry["tx_id"])

    results: list[dict[str, Any]] = []
    counts = {"ALLOW": 0, "REVIEW": 0, "REJECT": 0}

    lock = tenant_write_lock(caller.tenant_id)
    with lock:
        with write_transaction(db_path) as conn:
            policy = _load_tenant_policy_conn(conn, caller.tenant_id)

            ts_values = [entry["ts"] for entry in parsed]
            ts_lo = min(ts_values) - SLIDING_WINDOW_SECONDS
            ts_hi = max(ts_values)

            # 快照必须在任何本批写入前采集（否则会与本批未提交行混淆）
            account_ids = list(dict.fromkeys(entry["account_id"] for entry in parsed))
            snapshots = _load_account_snapshots(conn, caller.tenant_id, account_ids, ts_lo, ts_hi)

            tracker = _load_tracker_conn(conn, caller.tenant_id, ts_lo, ts_hi)
            has_sanctions = bool(tracker.sanctioned)

            account_windows: dict[str, SlidingAccountWindow] = {}

            for entry in parsed:
                tx_id = entry["tx_id"]
                account_id = entry["account_id"]
                counterparty_id = entry["counterparty_id"]
                amount_cents = entry["amount_cents"]
                tx_ts = entry["ts"]

                # ---- 24h 滑动窗口增量维护（中位数 O(1) 读取）----
                window = account_windows.get(account_id)
                if window is None:
                    window = SlidingAccountWindow(snapshots.get(account_id))
                    account_windows[account_id] = window
                window.advance_to(tx_ts)
                window.add_live(tx_ts, amount_cents, counterparty_id)

                win_tx_count = window.tx_count
                win_amount_cents = window.amount_cents
                win_unique_cps = window.unique_counterparties
                win_median_cents = window.median_cents()

                # ---- 三跳制裁传染（多源 BFS + 增量窗口）----
                if has_sanctions:
                    tracker.advance(tx_ts)
                    sanction_hop = tracker.hop(account_id, counterparty_id)
                else:
                    sanction_hop = 0

                risk_score, decision, reasons = compute_single_tx_decision(
                    entry,
                    policy,
                    win_tx_count=win_tx_count,
                    win_amount_cents=win_amount_cents,
                    win_unique_cps=win_unique_cps,
                    win_median_cents=win_median_cents,
                    sanction_hop=sanction_hop,
                )

                alert_dispatched = False
                if decision == "REJECT":
                    if try_consume_realtime_alert_quota(
                        db_path,
                        caller.tenant_id,
                        tx_ts,
                        conn=conn,
                    ):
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
                        (
                            tx_id,
                            caller.tenant_id,
                            batch_id,
                            account_id,
                            counterparty_id,
                            amount_cents,
                            entry["currency"],
                            entry["channel"],
                            entry["contact_email"],
                            tx_ts,
                            json.dumps(entry["metadata"], sort_keys=True),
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
                            tx_ts,
                        ),
                    )
                except Exception as exc:
                    # 主键冲突等持久化失败：整批回滚，并转换为可读的 400 语义
                    raise ValueError(f"Batch persistence rejected for tx_id={tx_id}: {exc}") from exc

                if has_sanctions:
                    tracker.link_live(tx_ts, account_id, counterparty_id)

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

    return {
        "tenant_id": caller.tenant_id,
        "batch_id": batch_id,
        "evaluated_count": len(results),
        "decision_counts": counts,
        "results": results,
    }


def _load_tracker_conn(conn, tenant_id: str, min_ts: int, max_ts: int) -> ContagionTracker:
    s_rows = conn.execute(
        "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
        (tenant_id,),
    ).fetchall()
    sanctioned = {r["entity_id"] for r in s_rows}
    rows = conn.execute(
        "SELECT account_id, counterparty_id, ts FROM transactions "
        "WHERE tenant_id = ? AND ts >= ? AND ts <= ?",
        (tenant_id, int(min_ts), int(max_ts)),
    ).fetchall()
    edges = [(int(r["ts"]), r["account_id"], r["counterparty_id"]) for r in rows]
    return ContagionTracker(edges, sanctioned)


def get_risk_decision_detail(
    db_path: str,
    caller: CallerContext,
    decision_id: str,
) -> dict[str, Any]:
    with db_session(db_path) as conn:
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
