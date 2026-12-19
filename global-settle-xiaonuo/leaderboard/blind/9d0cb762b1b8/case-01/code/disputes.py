# -*- coding: utf-8 -*-
"""投诉争议仲裁闭环：立案冻结 → 结案解冻并全量进总账。"""
from __future__ import annotations

import sqlite3

import permissions
import transfers
from ledger import POOL_FROZEN, POOL_SETTLED, adjust_pool, insert_ledger_entry, post_delta
from money import AmountError, fmt_minor, parse_decimal, to_minor
from pricing import assert_conserved

VERDICTS = ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY")


class _Zero:
    merchant_net = 0
    platform_net = 0
    agent_net = 0
    rider_net = 0
    tax_amount = 0
    customer_paid = 0


class _VerdictDelta:
    __slots__ = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")

    def __init__(self, m, p, a):
        self.merchant_net = m
        self.platform_net = p
        self.agent_net = a
        self.rider_net = 0
        self.tax_amount = 0
        self.customer_paid = m + p + a


def open_dispute(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    dispute_id = payload.get("dispute_id")
    merchant_id = payload.get("merchant_id")
    if not dispute_id or not merchant_id:
        return 400, {"ok": False, "error": "INVALID_DISPUTE"}
    if permissions.fetch_node(conn, merchant_id) is None:
        return 404, {"ok": False, "error": "MERCHANT_NOT_FOUND", "merchant_id": merchant_id}
    existing = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing is not None:
        decimals = int(existing["decimals"])
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": str(existing["status"]),
            "frozen_amount": fmt_minor(int(existing["frozen_minor"]), decimals),
        }
    currency = payload.get("currency") or "EUR"
    from rules_engine import resolve_rule

    rule = resolve_rule(conn, payload.get("country") or "DE", payload.get("opened_at"))
    decimals = int(rule["currency_decimals"]) if rule else 2
    try:
        freeze = to_minor(parse_decimal(payload.get("freeze_amount", "0"), "freeze_amount"), decimals)
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    if freeze < 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}

    conn.execute(
        "INSERT INTO disputes(dispute_id, order_id, merchant_id, currency, decimals, freeze_minor, "
        "frozen_minor, penalty_minor, status, verdict, reason, opened_at, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,0,'OPEN',NULL,?,?,?)",
        (
            dispute_id, payload.get("order_id"), merchant_id, currency, decimals, freeze, freeze,
            payload.get("reason"), payload.get("opened_at"), payload.get("recorded_at"),
        ),
    )
    if freeze:
        # 冻结：从已结算池搬入冻结池；不足部分转穿仓欠款，保证 available 不为负
        adjust_pool(conn, merchant_id, currency, decimals, POOL_FROZEN, freeze,
                    entity_type="MERCHANT", order_id=payload.get("order_id"), entry_type="DISPUTE_FREEZE",
                    occurred_at=payload.get("opened_at"), recorded_at=payload.get("recorded_at"))
        post_delta(conn, merchant_id, "MERCHANT", currency, decimals, -freeze,
                   order_id=payload.get("order_id"), entry_type="DISPUTE_FREEZE",
                   occurred_at=payload.get("opened_at"), recorded_at=payload.get("recorded_at"),
                   funds_stage="RELEASED")
    return 200, {"ok": True, "dispute_id": dispute_id, "status": "OPEN",
                 "frozen_amount": fmt_minor(freeze, decimals)}


def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND", "dispute_id": dispute_id}
    verdict = payload.get("verdict")
    if verdict not in VERDICTS:
        return 400, {"ok": False, "error": "INVALID_VERDICT", "verdict": verdict}
    if str(row["status"]) == "RESOLVED":
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": row["verdict"]}

    decimals = int(row["decimals"])
    currency = str(row["currency"])
    merchant_id = str(row["merchant_id"])
    frozen = int(row["frozen_minor"])
    try:
        penalty = to_minor(parse_decimal(payload.get("penalty_total", "0"), "penalty_total"), decimals)
        ratio = parse_decimal(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    if penalty < 0 or ratio < 0 or ratio > 1:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}
    occurred_at = payload.get("occurred_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    # 承债式过户后针对老订单的争议扣罚改由新商家/新代理承担
    dispute_order = conn.execute(
        "SELECT store_id, country FROM orders WHERE order_id = ?", (row["order_id"],)
    ).fetchone()
    assumed = None
    if dispute_order is not None and dispute_order["store_id"]:
        assumed = transfers.assume_owner(conn, str(dispute_order["store_id"]), occurred_at)
    if assumed:
        merchant_id = assumed[0]

    merchant_delta = platform_delta = agent_delta = 0
    if verdict == "MERCHANT_PENALTY":
        merchant_delta = -penalty
        platform_delta = penalty
    elif verdict == "SPLIT_LIABILITY":
        merchant_part = int((penalty * ratio).to_integral_value(rounding="ROUND_HALF_UP"))
        agent_part = penalty - merchant_part
        merchant_delta = -merchant_part
        agent_delta = -agent_part
        platform_delta = penalty

    delta = _VerdictDelta(merchant_delta, platform_delta, agent_delta)
    assert_conserved(delta)

    # 解冻：冻结池搬回已结算池
    if frozen:
        adjust_pool(conn, merchant_id, currency, decimals, POOL_FROZEN, -frozen,
                    entity_type="MERCHANT", entry_type="DISPUTE_RELEASE", occurred_at=occurred_at,
                    recorded_at=recorded_at)
        adjust_pool(conn, merchant_id, currency, decimals, POOL_SETTLED, frozen,
                    entity_type="MERCHANT", entry_type="DISPUTE_RELEASE", occurred_at=occurred_at,
                    recorded_at=recorded_at)

    insert_ledger_entry(
        conn,
        order_id=str(row["order_id"] or dispute_id),
        entry_type="DISPUTE_PENALTY" if penalty else "DISPUTE_RELEASE",
        period=(occurred_at or "")[:7],
        currency=currency,
        merchant_id=merchant_id,
        agent_id=(assumed[1] if assumed else _agent_of(conn, merchant_id)),
        rider_id=None,
        splits=delta,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Dispute arbitration ({verdict})",
        country=(str(dispute_order["country"]) if dispute_order is not None else None),
    )
    if merchant_delta:
        post_delta(conn, merchant_id, "MERCHANT", currency, decimals, merchant_delta,
                   order_id=row["order_id"], entry_type="DISPUTE_PENALTY", occurred_at=occurred_at,
                   recorded_at=recorded_at, funds_stage="RELEASED")
    if platform_delta:
        post_delta(conn, "PLATFORM", "PLATFORM", currency, decimals, platform_delta,
                   order_id=row["order_id"], entry_type="DISPUTE_PENALTY", occurred_at=occurred_at,
                   recorded_at=recorded_at, funds_stage="RELEASED")
    if agent_delta:
        agent_id = assumed[1] if assumed else _agent_of(conn, merchant_id)
        if agent_id:
            post_delta(conn, agent_id, "AGENT", currency, decimals, agent_delta,
                       order_id=row["order_id"], entry_type="DISPUTE_PENALTY", occurred_at=occurred_at,
                       recorded_at=recorded_at, funds_stage="RELEASED")

    conn.execute(
        "UPDATE disputes SET status='RESOLVED', verdict=?, frozen_minor=0, penalty_minor=?, "
        "resolved_at=? WHERE dispute_id=?",
        (verdict, penalty, occurred_at, dispute_id),
    )
    return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}


def _agent_of(conn: sqlite3.Connection, merchant_id: str) -> str | None:
    chain = permissions.lineage(conn, merchant_id)
    return chain[1] if len(chain) >= 2 else None


def get_dispute(conn: sqlite3.Connection, dispute_id: str, query: dict, actor: str | None) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND", "dispute_id": dispute_id}
    if not permissions.can_view(conn, actor, str(row["merchant_id"])):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    decimals = int(row["decimals"])
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": row["order_id"],
        "merchant_id": row["merchant_id"],
        "currency": row["currency"],
        "status": str(row["status"]),
        "verdict": row["verdict"],
        "frozen_amount": fmt_minor(int(row["frozen_minor"]), decimals),
        "penalty_total": fmt_minor(int(row["penalty_minor"]), decimals),
    }
