# -*- coding: utf-8 -*-
"""总部审计快照（#38）：双时间线全量导出（仅 HQ）。"""
from __future__ import annotations

import json

from db import DatabaseManager, get_actor_id
from errors import bad_request, forbidden
from money import ZERO, fmt, parse_dec
from timeutil import ts


class AuditService:
    def __init__(self, dbm: DatabaseManager, org) -> None:
        self.dbm = dbm
        self.org = org

    def snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        if get_actor_id() != "HQ":
            raise forbidden()

        def known(recorded_at) -> bool:
            if not as_of:
                return True
            rat = ts(recorded_at or "")
            cut = ts(as_of)
            return rat is not None and cut is not None and rat <= cut

        with self.dbm.transaction(immediate=False) as conn:
            orders = [{
                "order_id": r["order_id"], "country": r["country"], "store_id": r["store_id"],
                "status": r["status"], "funds_stage": r["funds_stage"],
                "settlement_currency": r["settlement_currency"],
            } for r in conn.execute(
                "SELECT * FROM orders ORDER BY rowid").fetchall() if known(r["recorded_at"])]

            entries = [{
                "entry_id": r["entry_id"], "order_id": r["order_id"],
                "entry_type": r["entry_type"], "country": r["country"], "period": r["period"],
                "currency": r["currency"], "merchant_id": r["merchant_id"],
                "agent_id": r["agent_id"], "rider_id": r["rider_id"],
                "merchant_delta": r["merchant_delta"], "platform_delta": r["platform_delta"],
                "agent_delta": r["agent_delta"], "rider_delta": r["rider_delta"],
                "tax_delta": r["tax_delta"], "customer_cash_delta": r["customer_cash_delta"],
                "occurred_at": r["occurred_at"], "recorded_at": r["recorded_at"],
            } for r in conn.execute("SELECT * FROM ledger_entries ORDER BY seq").fetchall()
                if known(r["recorded_at"])]

            accounts = []
            for r in conn.execute(
                    "SELECT * FROM accounts ORDER BY entity_id, currency").fetchall():
                if as_of:
                    pools = self._pools_as_of(conn, r["entity_id"], r["currency"], as_of)
                else:
                    pools = {p: parse_dec(r[p] or "0", p) for p in
                             ("pending", "settled", "frozen", "debt", "withdrawn", "pending_withdrawal")}
                decimals = self._decimals(conn, r["currency"])
                available = pools["settled"] - pools["frozen"] - pools["pending_withdrawal"]
                accounts.append({
                    "entity_id": r["entity_id"], "currency": r["currency"],
                    "pending_balance": fmt(pools["pending"], decimals),
                    "settled_balance": fmt(pools["settled"], decimals),
                    "frozen_balance": fmt(pools["frozen"], decimals),
                    "debt_balance": fmt(pools["debt"], decimals),
                    "withdrawn_total": fmt(pools["withdrawn"], decimals),
                    "pending_withdrawal": fmt(pools["pending_withdrawal"], decimals),
                    "available_balance": fmt(available, decimals),
                })

            campaigns = []
            for r in conn.execute("SELECT * FROM campaigns ORDER BY campaign_id").fetchall():
                cap = parse_dec(r["budget_cap"], "cap")
                used = parse_dec(r["budget_used"], "used")
                decimals = self._decimals(conn, r["currency"])
                campaigns.append({
                    "campaign_id": r["campaign_id"], "currency": r["currency"],
                    "budget_cap": fmt(cap, decimals), "budget_used": fmt(used, decimals),
                    "budget_remaining": fmt(cap - used, decimals),
                })

            closed_periods = [{
                "country": r["country"], "period": r["period"], "closed_at": r["closed_at"],
            } for r in conn.execute(
                "SELECT * FROM closed_periods ORDER BY country, period").fetchall()]

            withdrawals = [{
                "withdrawal_id": r["withdrawal_id"], "entity_id": r["entity_id"],
                "amount": r["amount"], "currency": r["currency"],
                "payout_currency": r["payout_currency"], "payout_amount": r["payout_amount"],
                "status": r["status"],
            } for r in conn.execute("SELECT * FROM withdrawals ORDER BY rowid").fetchall()
                if known(r["recorded_at"])]

            statements = [{
                "bank_txn_id": r["bank_txn_id"], "entity_id": r["entity_id"],
                "currency": r["currency"], "paid_amount": r["paid_amount"],
                "bank_fee": r["bank_fee"], "status": r["status"],
            } for r in conn.execute("SELECT * FROM bank_statements ORDER BY rowid").fetchall()
                if known(r["recorded_at"])]

            staged = [{
                "order_id": r["order_id"], "kind": r["kind"],
            } for r in conn.execute(
                "SELECT * FROM staged_events ORDER BY seq").fetchall()]

            return 200, {
                "ok": True, "as_of": as_of,
                "orders": orders, "ledger_entries": entries, "accounts": accounts,
                "campaigns": campaigns, "closed_periods": closed_periods,
                "withdrawals": withdrawals, "bank_statements": statements,
                "pending_out_of_order": staged,
            }

    @staticmethod
    def _pools_as_of(conn, entity_id: str, currency: str, as_of: str) -> dict:
        cutoff = ts(as_of)
        pools = {p: ZERO for p in ("pending", "settled", "frozen", "debt", "withdrawn",
                                   "pending_withdrawal")}
        for row in conn.execute(
                "SELECT pool, delta, recorded_at FROM account_movements "
                "WHERE entity_id = ? AND currency = ?", (entity_id, currency)).fetchall():
            rat = ts(row["recorded_at"] or "")
            if cutoff is None or rat is None or rat > cutoff:
                continue
            pools[row["pool"]] += parse_dec(row["delta"], "delta")
        return pools

    @staticmethod
    def _decimals(conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2
