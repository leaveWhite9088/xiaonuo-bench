# -*- coding: utf-8 -*-
"""总部全量双时间线审计快照（#38）。

仅限 X-Actor-Id: HQ。as_of 是“知晓时间”切片：订单、分录、账户、活动、关账期间、提现、银行水单与乱序暂存池
都只呈现 recorded_at <= as_of 时点已知晓的状态（状态类字段按当时的知晓时间还原，而不是直接读当前值）。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections import defaultdict

from core.errors import forbidden
from core import timeutil as tu
from db import get_actor_id
from domain.org import HQ_ID
from domain.order import EVENT_STATUS, STATUS_CREATED
from services.accounts import AccountService
from services.campaigns import CampaignService
from services.ledger import STAGE_PENDING, STAGE_RELEASED
from services.ledger_view import entry_json
from services.orgs import OrgService
from services.riders import RiderService
from services.rules import RuleService
from services.withdrawals import (
    MATCHED, MISMATCH, STATUS_PENDING, STATUS_RECONCILED, STATUS_RETURNED, UNMATCHED,
)

STAGE_UNSETTLED = "UNSETTLED"


class AuditService:
    def __init__(
        self, orgs: OrgService, riders: RiderService, rules: RuleService, accounts: AccountService,
        campaigns: CampaignService,
    ) -> None:
        self.orgs = orgs
        self.riders = riders
        self.rules = rules
        self.accounts = accounts
        self.campaigns = campaigns

    def snapshot(self, conn: sqlite3.Connection, as_of: dt.datetime | None) -> dict:
        if get_actor_id() != HQ_ID:
            raise forbidden("审计快照仅限 HQ")
        as_of_key = None if as_of is None else tu.key(as_of)
        known = "" if as_of_key is None else " AND recorded_at<=?"

        # ---- 订单：状态按当时已知晓的事件还原 ----
        status_by_order: dict[str, str] = defaultdict(lambda: STATUS_CREATED)
        for event in conn.execute(
            "SELECT order_id, event_type FROM order_events WHERE event_type IN ('COMPLETE', 'CANCEL') AND response IS NOT NULL"
            + known + " ORDER BY seq", [as_of_key] if as_of_key else []
        ):
            status_by_order[event["order_id"]] = EVENT_STATUS[event["event_type"]]
        entries_by_order: dict[str, list] = defaultdict(list)
        for row in conn.execute("SELECT order_id, released_at, funds_stage FROM ledger_entries WHERE 1=1" + known,
                                [as_of_key] if as_of_key else []):
            entries_by_order[row["order_id"]].append(row)
        orders = [{
            "order_id": row["order_id"], "country": row["country"], "store_id": row["store_id"],
            "status": status_by_order[row["order_id"]],
            "funds_stage": self._funds_stage(entries_by_order[row["order_id"]], as_of_key),
            "settlement_currency": row["currency"],
        } for row in conn.execute(
            "SELECT order_id, country, store_id, currency FROM orders WHERE 1=1" + known + " ORDER BY recorded_at, order_id",
            [as_of_key] if as_of_key else []
        )]

        # ---- 总账分录 ----
        ledger_entries = [entry_json(row, as_of_key) for row in conn.execute(
            "SELECT * FROM ledger_entries WHERE 1=1" + known + " ORDER BY seq", [as_of_key] if as_of_key else []
        )]

        # ---- 账户：按知晓时间回放后的余额 ----
        if as_of is None:
            pairs = conn.execute("SELECT entity_id, currency FROM accounts ORDER BY entity_id, currency").fetchall()
        else:
            pairs = conn.execute(
                "SELECT DISTINCT entity_id, currency FROM pool_movements WHERE recorded_at<=? ORDER BY entity_id, currency",
                (as_of_key,),
            ).fetchall()
        accounts = []
        for pair in pairs:
            if as_of is not None:
                balances = self.accounts.as_of(conn, pair["entity_id"], pair["currency"], as_of)
            else:
                balances = self.accounts.current(conn, pair["entity_id"], pair["currency"])
            accounts.append({"entity_id": pair["entity_id"], "currency": pair["currency"],
                             **balances.to_json(self.rules.decimals_for(conn, pair["currency"]))})

        # ---- 营销活动 ----
        campaigns = []
        for row in conn.execute("SELECT * FROM campaigns WHERE 1=1" + known + " ORDER BY campaign_id",
                                [as_of_key] if as_of_key else []):
            state = self.campaigns.get(conn, row["campaign_id"], as_of=as_of)
            campaigns.append({key: state[key] for key in ("campaign_id", "currency", "budget_cap", "budget_used",
                                                          "budget_remaining", "orders_count")})

        # ---- 关账期间 ----
        closed_periods = [{
            "country": row["country"], "period": row["period"], "closed_at": tu.fmt_key(row["closed_at"]),
        } for row in conn.execute(
            "SELECT country, period, closed_at FROM closed_periods WHERE 1=1"
            + ("" if as_of_key is None else " AND closed_at<=?") + " ORDER BY country, period",
            [as_of_key] if as_of_key else []
        )]

        # ---- 提现 ----
        withdrawals = [{
            "withdrawal_id": row["withdrawal_id"], "entity_id": row["entity_id"], "amount": row["amount"],
            "currency": row["currency"], "payout_currency": row["payout_currency"],
            "payout_amount": row["payout_amount"], "status": self._withdrawal_status(row, as_of_key),
        } for row in conn.execute("SELECT * FROM withdrawals WHERE 1=1" + known + " ORDER BY requested_at, withdrawal_id",
                                  [as_of_key] if as_of_key else [])]

        # ---- 银行水单 ----
        statements = conn.execute("SELECT * FROM bank_statements WHERE 1=1" + known + " ORDER BY recorded_at, bank_txn_id",
                                  [as_of_key] if as_of_key else []).fetchall()
        bank_statements = [{
            "bank_txn_id": row["bank_txn_id"], "entity_id": row["entity_id"], "currency": row["currency"],
            "paid_amount": row["paid_amount"], "bank_fee": row["bank_fee"], "status": self._statement_status(row, as_of_key),
        } for row in statements]

        # ---- 乱序待补偿池 ----
        pending = []
        for event in conn.execute(
            "SELECT order_id, event_id, event_type, recorded_at FROM order_events"
            " WHERE event_type IN ('COMPLETE', 'CANCEL') AND response IS NULL" + known + " ORDER BY seq",
            [as_of_key] if as_of_key else []
        ):
            pending.append({"kind": "TERMINAL_EVENT", "order_id": event["order_id"], "event_id": event["event_id"],
                            "event_type": event["event_type"], "recorded_at": tu.fmt_key(event["recorded_at"])})
        for refund in conn.execute(
            "SELECT order_id, refund_id, reason, recorded_at FROM refunds WHERE status='PENDING_ORDER'" + known
            + " ORDER BY seq", [as_of_key] if as_of_key else []
        ):
            pending.append({"kind": "REFUND", "order_id": refund["order_id"], "refund_id": refund["refund_id"],
                            "reason": refund["reason"], "recorded_at": tu.fmt_key(refund["recorded_at"])})
        for row in statements:
            if self._statement_status(row, as_of_key) == UNMATCHED:
                pending.append({"kind": "BANK_STATEMENT", "bank_txn_id": row["bank_txn_id"], "entity_id": row["entity_id"],
                                "currency": row["currency"], "paid_amount": row["paid_amount"], "bank_fee": row["bank_fee"],
                                "withdrawal_ids": None if row["withdrawal_ids"] is None else json.loads(row["withdrawal_ids"]),
                                "recorded_at": tu.fmt_key(row["recorded_at"])})

        return {
            "ok": True, "as_of": None if as_of is None else tu.fmt(as_of),
            "orders": orders, "ledger_entries": ledger_entries, "accounts": accounts, "campaigns": campaigns,
            "closed_periods": closed_periods, "withdrawals": withdrawals, "bank_statements": bank_statements,
            "pending_out_of_order": pending,
        }

    @staticmethod
    def _funds_stage(entries: list, as_of_key: str | None) -> str:
        if not entries:
            return STAGE_UNSETTLED
        released = all(row["released_at"] is not None and (as_of_key is None or row["released_at"] <= as_of_key)
                       for row in entries)
        return STAGE_RELEASED if released else STAGE_PENDING

    @staticmethod
    def _withdrawal_status(row: sqlite3.Row, as_of_key: str | None) -> str:
        for stamp_column, status in (("returned_at", STATUS_RETURNED), ("reconciled_at", STATUS_RECONCILED)):
            stamp = row[stamp_column]
            if stamp is not None and (as_of_key is None or stamp <= as_of_key):
                return status
        return STATUS_PENDING

    @staticmethod
    def _statement_status(row: sqlite3.Row, as_of_key: str | None) -> str:
        matched_at = row["matched_at"]
        if matched_at is not None and (as_of_key is None or matched_at <= as_of_key):
            return MATCHED
        return MISMATCH if row["status"] == MISMATCH else UNMATCHED
