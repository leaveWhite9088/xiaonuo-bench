# -*- coding: utf-8 -*-
"""总部全量双时间线审计快照导出（#38）。

仅允许 ``HQ`` 调用（非 HQ 一律 403）。支持 ``?as_of=`` 导出指定知晓时点的
订单、总账、账户、营销活动、关账期间、提现、银行水单及乱序暂存池全貌。
"""
from __future__ import annotations

import json
import sqlite3

import ledger
import orgs
import rules
import timeutil
from money import ZERO, fmt, to_decimal


class AuditError(Exception):
    """审计快照业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def snapshot(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    """#38 总部全量双时间线审计快照导出。"""
    actor = str(query.get("__actor__") or orgs.HQ_ID)
    if actor != orgs.HQ_ID:
        raise AuditError(403, "FORBIDDEN", "仅总部（HQ）可导出审计快照")
    as_of = query.get("as_of")
    as_of_ts = timeutil.sort_key(as_of, "as_of") if as_of else None

    def _filter(sql: str, params: list, column: str = "recorded_ts") -> tuple:
        if as_of_ts:
            sql += f" AND {column}<=?"
            params = list(params) + [as_of_ts]
        return tuple(conn.execute(sql, params).fetchall())

    # 订单
    orders = []
    for row in _filter(
        "SELECT o.* FROM orders o WHERE 1=1" + (" AND o.recorded_ts<=?" if as_of_ts else ""),
        [as_of_ts] if as_of_ts else [],
    ):
        stage = "NOT_SETTLED"
        settlement = conn.execute(
            "SELECT stage FROM ledger_entries WHERE order_id=? AND entry_type='SETTLEMENT' ORDER BY seq DESC LIMIT 1",
            (row["order_id"],),
        ).fetchone()
        if settlement is not None:
            stage = "RELEASED" if settlement["stage"] == ledger.STAGE_RELEASED else "PENDING"
        orders.append(
            {
                "order_id": row["order_id"],
                "country": row["country"],
                "store_id": row["store_id"],
                "status": row["status"],
                "funds_stage": stage,
                "settlement_currency": row["settlement_currency"],
            }
        )

    # 总账
    entries = []
    for row in _filter(
        "SELECT * FROM ledger_entries WHERE 1=1" + (" AND recorded_ts<=?" if as_of_ts else ""),
        [as_of_ts] if as_of_ts else [],
    ):
        entries.append(
            {
                "entry_id": row["entry_id"],
                "order_id": row["order_id"],
                "entry_type": row["entry_type"],
                "country": row["country"],
                "period": row["period"],
                "currency": row["currency"],
                "merchant_id": row["merchant_id"],
                "agent_id": row["agent_id"],
                "rider_id": row["rider_id"],
                "merchant_delta": row["merchant_delta"],
                "platform_delta": row["platform_delta"],
                "agent_delta": row["agent_delta"],
                "rider_delta": row["rider_delta"],
                "tax_delta": row["tax_delta"],
                "customer_cash_delta": row["customer_cash_delta"],
                "occurred_at": row["occurred_at"],
                "recorded_at": row["recorded_at"],
            }
        )

    # 账户（按资金池聚合）
    accounts = []
    bucket_rows = conn.execute(
        "SELECT entity_id, currency, bucket, amount_scaled, decimals FROM balance_buckets"
    ).fetchall()
    grouped: dict = {}
    for row in bucket_rows:
        key = (row["entity_id"], row["currency"])
        grouped.setdefault(key, {})
        grouped[key][row["bucket"]] = (int(row["amount_scaled"]), int(row["decimals"]))
    for (entity_id, currency), buckets in sorted(grouped.items()):
        def _val(name: str):
            item = buckets.get(name)
            if item is None:
                return ZERO
            from money import from_scaled_int

            return from_scaled_int(item[0], item[1])

        pending = _val(ledger.BUCKET_PENDING)
        settled = _val(ledger.BUCKET_SETTLED)
        frozen = _val(ledger.BUCKET_FROZEN)
        debt = _val(ledger.BUCKET_DEBT)
        withdrawn = _val(ledger.BUCKET_WITHDRAWN)
        pending_withdrawal = _val(ledger.BUCKET_PENDING_WITHDRAWAL)
        available = settled - frozen - debt
        if available < ZERO:
            available = ZERO
        decimals = rules.decimals_for_currency(conn, currency)
        accounts.append(
            {
                "entity_id": entity_id,
                "currency": currency,
                "pending_balance": fmt(pending, decimals),
                "settled_balance": fmt(settled, decimals),
                "frozen_balance": fmt(frozen, decimals),
                "debt_balance": fmt(debt, decimals),
                "withdrawn_total": fmt(withdrawn, decimals),
                "pending_withdrawal": fmt(pending_withdrawal, decimals),
                "available_balance": fmt(available, decimals),
            }
        )

    # 营销活动
    campaigns = []
    for row in _filter(
        "SELECT * FROM campaigns WHERE 1=1" + (" AND recorded_ts<=?" if as_of_ts else ""),
        [as_of_ts] if as_of_ts else [],
    ):
        cap = to_decimal(row["budget_cap"], "budget_cap")
        used = to_decimal(row["budget_used"], "budget_used")
        campaigns.append(
            {
                "campaign_id": row["campaign_id"],
                "currency": row["currency"],
                "budget_cap": fmt(cap, 2),
                "budget_used": fmt(used, 2),
                "budget_remaining": fmt(cap - used, 2),
            }
        )

    # 已关账期间
    closed = []
    for row in _filter(
        "SELECT * FROM closed_periods WHERE 1=1" + (" AND recorded_ts<=?" if as_of_ts else ""),
        [as_of_ts] if as_of_ts else [],
    ):
        closed.append({"country": row["country"], "period": row["period"], "closed_at": row["closed_at"]})

    # 提现
    withdrawals = []
    for row in _filter(
        "SELECT * FROM withdrawals WHERE 1=1" + (" AND recorded_ts<=?" if as_of_ts else ""),
        [as_of_ts] if as_of_ts else [],
    ):
        withdrawals.append(
            {
                "withdrawal_id": row["withdrawal_id"],
                "entity_id": row["entity_id"],
                "amount": row["amount"],
                "currency": row["currency"],
                "payout_currency": row["payout_currency"],
                "payout_amount": row["payout_amount"],
                "status": row["status"],
            }
        )

    # 银行水单
    statements = []
    for row in _filter(
        "SELECT * FROM bank_statements WHERE 1=1" + (" AND recorded_ts<=?" if as_of_ts else ""),
        [as_of_ts] if as_of_ts else [],
    ):
        statements.append(
            {
                "bank_txn_id": row["bank_txn_id"],
                "entity_id": row["entity_id"],
                "currency": row["currency"],
                "paid_amount": row["paid_amount"],
                "bank_fee": row["bank_fee"],
                "status": row["status"],
            }
        )

    # 乱序暂存池
    pending_events = []
    for row in _filter(
        "SELECT * FROM staged_events WHERE 1=1" + (" AND received_ts<=?" if as_of_ts else ""),
        [as_of_ts] if as_of_ts else [],
    ):
        pending_events.append(
            {
                "order_id": row["order_id"],
                "event_type": row["event_type"],
                "event_id": row["event_id"],
                "received_at": row["received_at"],
            }
        )

    return 200, {
        "ok": True,
        "as_of": timeutil.display(as_of),
        "orders": orders,
        "ledger_entries": entries,
        "accounts": accounts,
        "campaigns": campaigns,
        "closed_periods": closed,
        "withdrawals": withdrawals,
        "bank_statements": statements,
        "pending_out_of_order": pending_events,
    }
