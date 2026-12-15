# -*- coding: utf-8 -*-
"""HQ 全量双时间线审计快照。"""
from __future__ import annotations

from common import ApiError
from db import DatabaseManager, get_actor_id
from money import ZERO, dec, fmt, quant


class AuditService:
    def __init__(self, db: DatabaseManager, accounts) -> None:
        self.db = db
        self.accounts = accounts

    def snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        if actor != "HQ":
            raise ApiError(403, "FORBIDDEN")
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            def after_as_of(value):
                return bool(as_of and value and str(value) > str(as_of))

            orders = []
            for o in conn.execute("SELECT * FROM orders ORDER BY created_seq, order_id").fetchall():
                if after_as_of(o["recorded_at"]):
                    continue
                orders.append({
                    "order_id": o["order_id"], "country": o["country"], "store_id": o["store_id"],
                    "status": o["status"], "funds_stage": o["funds_stage"],
                    "settlement_currency": o["settlement_currency"],
                })
            ledger = []
            for le in conn.execute("SELECT * FROM ledger_entries ORDER BY seq").fetchall():
                if after_as_of(le["recorded_at"]):
                    continue
                ledger.append({
                    "entry_id": le["entry_id"], "order_id": le["order_id"],
                    "entry_type": le["entry_type"], "country": le["country"],
                    "period": le["period"], "currency": le["currency"],
                    "merchant_id": le["merchant_id"], "agent_id": le["agent_id"],
                    "rider_id": le["rider_id"],
                    **{k: le[k] for k in ("merchant_delta", "platform_delta", "agent_delta",
                                          "rider_delta", "tax_delta", "customer_cash_delta")},
                    "occurred_at": le["occurred_at"], "recorded_at": le["recorded_at"],
                })
            accounts = []
            if as_of:
                pairs = conn.execute(
                    "SELECT DISTINCT entity_id, currency FROM account_movements"
                ).fetchall()
                for pair in pairs:
                    vals = self.accounts._balance_values(conn, pair["entity_id"], pair["currency"], as_of)
                    decimals = self._decimals(conn, pair["currency"])
                    available = vals["settled_balance"] - vals["frozen_balance"] - \
                        vals["pending_withdrawal"] - vals["debt_balance"]
                    if available < 0:
                        available = ZERO
                    accounts.append({
                        "entity_id": pair["entity_id"], "currency": pair["currency"],
                        "pending_balance": fmt(vals["pending_balance"], decimals),
                        "settled_balance": fmt(vals["settled_balance"], decimals),
                        "frozen_balance": fmt(vals["frozen_balance"], decimals),
                        "debt_balance": fmt(vals["debt_balance"], decimals),
                        "withdrawn_total": fmt(vals["withdrawn_total"], decimals),
                        "pending_withdrawal": fmt(vals["pending_withdrawal"], decimals),
                        "available_balance": fmt(available, decimals),
                    })
            else:
                for row in conn.execute("SELECT * FROM accounts ORDER BY entity_id, currency").fetchall():
                    values = {k: dec(row[k] or "0") for k in
                              ("pending_balance", "settled_balance", "frozen_balance", "debt_balance",
                               "withdrawn_total", "pending_withdrawal")}
                    available = values["settled_balance"] - values["frozen_balance"] - \
                        values["pending_withdrawal"] - values["debt_balance"]
                    if available < 0:
                        available = ZERO
                    decimals = self._decimals(conn, row["currency"])
                    accounts.append({
                        "entity_id": row["entity_id"], "currency": row["currency"],
                        **{k: fmt(v, decimals) for k, v in values.items()},
                        "available_balance": fmt(available, decimals),
                    })
            campaigns = []
            for camp in conn.execute("SELECT * FROM campaigns ORDER BY campaign_id").fetchall():
                usages = conn.execute(
                    "SELECT * FROM campaign_usages WHERE campaign_id=? ORDER BY id", (camp["campaign_id"],)
                ).fetchall()
                used = ZERO
                for u in usages:
                    if after_as_of(u["created_at"]):
                        continue
                    if int(u["refunded"]) and not as_of:
                        continue
                    if int(u["refunded"]) and as_of and u["refunded_at"] and str(u["refunded_at"]) <= str(as_of):
                        continue
                    used += dec(u["used_amount"])
                cap = dec(camp["budget_cap"])
                campaigns.append({
                    "campaign_id": camp["campaign_id"], "currency": camp["currency"],
                    "budget_cap": fmt(cap, 2), "budget_used": fmt(used, 2),
                    "budget_remaining": fmt(cap - used, 2),
                })
            closed = []
            for row in conn.execute("SELECT * FROM closed_periods ORDER BY country, period").fetchall():
                if after_as_of(row["closed_at"]):
                    continue
                closed.append({"country": row["country"], "period": row["period"],
                               "closed_at": row["closed_at"]})
            withdrawals = []
            for w in conn.execute("SELECT * FROM withdrawals ORDER BY created_at, withdrawal_id").fetchall():
                if after_as_of(w["recorded_at"]):
                    continue
                withdrawals.append({
                    "withdrawal_id": w["withdrawal_id"], "entity_id": w["entity_id"],
                    "amount": w["amount"], "currency": w["currency"],
                    "payout_currency": w["payout_currency"] or w["currency"],
                    "payout_amount": w["payout_amount"] or w["amount"], "status": w["status"],
                })
            statements = []
            for st in conn.execute("SELECT * FROM bank_statements ORDER BY id").fetchall():
                if after_as_of(st["recorded_at"]):
                    continue
                statements.append({
                    "bank_txn_id": st["bank_txn_id"], "entity_id": st["entity_id"],
                    "currency": st["currency"], "paid_amount": st["paid_amount"],
                    "bank_fee": st["bank_fee"], "status": st["status"],
                })
            pending = []
            for ev in conn.execute(
                    "SELECT event_id, order_id, event_type, status, created_at FROM order_events "
                    "WHERE status='PENDING' ORDER BY created_at").fetchall():
                if after_as_of(ev["created_at"]):
                    continue
                pending.append({"type": "ORDER_EVENT", "event_id": ev["event_id"],
                                "order_id": ev["order_id"], "event_type": ev["event_type"],
                                "status": ev["status"], "created_at": ev["created_at"]})
            for r in conn.execute(
                    "SELECT refund_id, order_id, status, created_at FROM refunds "
                    "WHERE status='PENDING_ORDER' ORDER BY created_at").fetchall():
                if after_as_of(r["created_at"]):
                    continue
                pending.append({"type": "REFUND", "refund_id": r["refund_id"],
                                "order_id": r["order_id"], "status": r["status"],
                                "created_at": r["created_at"]})
            for st in conn.execute(
                    "SELECT bank_txn_id, entity_id, status, created_at FROM bank_statements "
                    "WHERE status='UNMATCHED' ORDER BY id").fetchall():
                if after_as_of(st["created_at"]):
                    continue
                pending.append({"type": "BANK_STATEMENT", "bank_txn_id": st["bank_txn_id"],
                                "entity_id": st["entity_id"], "status": st["status"],
                                "created_at": st["created_at"]})
        return 200, {"ok": True, "as_of": as_of, "orders": orders, "ledger_entries": ledger,
                     "accounts": accounts, "campaigns": campaigns, "closed_periods": closed,
                     "withdrawals": withdrawals, "bank_statements": statements,
                     "pending_out_of_order": pending}

    def _decimals(self, conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency=? "
            "ORDER BY effective_from DESC, published_at DESC LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2
