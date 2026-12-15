# -*- coding: utf-8 -*-
"""Round 3 总部全量双时间线审计快照导出（仅 HQ 可用）。"""
from __future__ import annotations

from decimal import Decimal
import json

import accounting as acct
from db import DatabaseManager
from money import ApiError, fmt_money, parse_decimal, quantize
from org_service import OrgService, norm_ts
from promo_service import decimals_for_currency


class AuditService:
    def __init__(self, db: DatabaseManager, org: OrgService) -> None:
        self.db = db
        self.org = org

    def snapshot(self, query: dict[str, str], actor_id: str | None) -> tuple[int, dict]:
        actor = (actor_id or "HQ").strip() or "HQ"
        if actor != "HQ":
            raise ApiError(403, "FORBIDDEN")
        as_of_raw = query.get("as_of")
        as_of = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            # 订单
            if as_of:
                orows = conn.execute(
                    "SELECT * FROM orders WHERE recorded_at <= ? ORDER BY recorded_at ASC, order_id ASC",
                    (as_of,),
                ).fetchall()
            else:
                orows = conn.execute(
                    "SELECT * FROM orders ORDER BY recorded_at ASC, order_id ASC"
                ).fetchall()
            orders = [{
                "order_id": r["order_id"],
                "country": r["country"],
                "store_id": r["store_id"],
                "merchant_id": r["merchant_id"],
                "agent_id": r["agent_id"],
                "rider_id": r["rider_id"],
                "status": r["status"],
                "funds_stage": r["funds_stage"],
                "period": r["period"],
                "settlement_currency": r["settlement_currency"],
                "recorded_at": r["recorded_at"],
            } for r in orows]

            # 总账
            if as_of:
                lrows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE recorded_at <= ? ORDER BY entry_id ASC",
                    (as_of,),
                ).fetchall()
            else:
                lrows = conn.execute(
                    "SELECT * FROM ledger_entries ORDER BY entry_id ASC"
                ).fetchall()
            ledger = []
            for r in lrows:
                ledger.append({
                    "entry_id": f"LE_{int(r['entry_id']):04d}",
                    "order_id": r["order_id"] or None,
                    "entry_type": r["entry_type"],
                    "country": r["country"],
                    "period": r["period"],
                    "currency": r["currency"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "store_id": r["store_id"],
                    "source_type": r["source_type"],
                    "source_id": r["source_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                    "explanation": r["explanation"],
                })

            # 账户
            accounts = []
            pairs: list[tuple[str, str]] = []
            if as_of:
                pairs = [(r["entity_id"], r["currency"]) for r in conn.execute(
                    "SELECT DISTINCT entity_id, currency FROM account_events WHERE recorded_at <= ? "
                    "ORDER BY entity_id, currency", (as_of,)).fetchall()]
            else:
                pairs = [(r["entity_id"], r["currency"]) for r in conn.execute(
                    "SELECT entity_id, currency FROM accounts ORDER BY entity_id, currency"
                ).fetchall()]
            for entity_id, currency in pairs:
                decimals = decimals_for_currency(conn, currency)
                if as_of:
                    evs = conn.execute(
                        "SELECT * FROM account_events WHERE entity_id=? AND currency=? "
                        "AND recorded_at <= ? ORDER BY id ASC",
                        (entity_id, currency, as_of),
                    ).fetchall()
                    dec = {
                        "pending_balance": Decimal("0"),
                        "settled_balance": Decimal("0"),
                        "frozen_balance": Decimal("0"),
                        "debt_balance": Decimal("0"),
                        "withdrawn_total": Decimal("0"),
                        "pending_withdrawal": Decimal("0"),
                    }
                    mapping = {
                        "pending_balance": "pending_delta",
                        "settled_balance": "settled_delta",
                        "frozen_balance": "frozen_delta",
                        "debt_balance": "debt_delta",
                        "withdrawn_total": "withdrawn_delta",
                        "pending_withdrawal": "pending_withdrawal_delta",
                    }
                    for e in evs:
                        for k, col in mapping.items():
                            dec[k] += parse_decimal(e[col], col, allow_negative=True)
                    for k in dec:
                        dec[k] = quantize(dec[k], decimals)
                else:
                    dec = acct.get_account_values(conn, entity_id, currency)
                avail = acct.available_of(dec)
                accounts.append({
                    "entity_id": entity_id,
                    "currency": currency,
                    "pending_balance": fmt_money(dec["pending_balance"], decimals),
                    "settled_balance": fmt_money(dec["settled_balance"], decimals),
                    "frozen_balance": fmt_money(dec["frozen_balance"], decimals),
                    "debt_balance": fmt_money(dec["debt_balance"], decimals),
                    "withdrawn_total": fmt_money(dec["withdrawn_total"], decimals),
                    "pending_withdrawal": fmt_money(dec["pending_withdrawal"], decimals),
                    "available_balance": fmt_money(avail, decimals),
                })

            # 营销活动
            campaigns = []
            crows = conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall()
            for c in crows:
                if as_of and c["recorded_at"] > as_of:
                    continue
                decimals = int(c["currency_decimals"])
                if as_of:
                    evs = conn.execute(
                        "SELECT delta_budget, delta_orders FROM campaign_events "
                        "WHERE campaign_id=? AND recorded_at <= ?",
                        (c["campaign_id"], as_of),
                    ).fetchall()
                    used = Decimal("0")
                    for e in evs:
                        used += parse_decimal(e["delta_budget"], "delta_budget", allow_negative=True)
                    used = quantize(used, decimals)
                else:
                    used = parse_decimal(c["budget_used"], "budget_used", allow_negative=True)
                cap = parse_decimal(c["budget_cap"], "budget_cap")
                campaigns.append({
                    "campaign_id": c["campaign_id"],
                    "currency": c["currency"],
                    "budget_cap": fmt_money(cap, decimals),
                    "budget_used": fmt_money(used, decimals),
                    "budget_remaining": fmt_money(cap - used, decimals),
                })

            # 关账期间
            if as_of:
                cp_rows = conn.execute(
                    "SELECT * FROM closed_periods WHERE closed_at <= ? ORDER BY country, period",
                    (as_of,),
                ).fetchall()
            else:
                cp_rows = conn.execute(
                    "SELECT * FROM closed_periods ORDER BY country, period"
                ).fetchall()
            closed_periods = [{
                "country": r["country"], "period": r["period"], "closed_at": r["closed_at"],
            } for r in cp_rows]

            # 提现
            if as_of:
                wrows = conn.execute(
                    "SELECT * FROM withdrawals WHERE recorded_at <= ? "
                    "ORDER BY recorded_at ASC, withdrawal_id ASC", (as_of,),
                ).fetchall()
            else:
                wrows = conn.execute(
                    "SELECT * FROM withdrawals ORDER BY recorded_at ASC, withdrawal_id ASC"
                ).fetchall()
            withdrawals = [{
                "withdrawal_id": r["withdrawal_id"],
                "entity_id": r["entity_id"],
                "amount": r["amount"],
                "currency": r["currency"],
                "payout_currency": r["payout_currency"],
                "payout_amount": r["payout_amount"],
                "status": r["status"],
            } for r in wrows]

            # 银行水单
            if as_of:
                brows = conn.execute(
                    "SELECT * FROM bank_statements WHERE recorded_at <= ? "
                    "ORDER BY recorded_at ASC, bank_txn_id ASC", (as_of,),
                ).fetchall()
            else:
                brows = conn.execute(
                    "SELECT * FROM bank_statements ORDER BY recorded_at ASC, bank_txn_id ASC"
                ).fetchall()
            bank_statements = [{
                "bank_txn_id": r["bank_txn_id"],
                "entity_id": r["entity_id"],
                "currency": r["currency"],
                "paid_amount": r["paid_amount"],
                "bank_fee": r["bank_fee"],
                "status": r["status"],
                "matched_withdrawal_ids": json.loads(r["matched_withdrawal_ids_json"] or "[]"),
            } for r in brows]

            # 乱序暂存池
            pending_out = []
            psql = "SELECT * FROM pending_events WHERE processed=0"
            pparams: list = []
            if as_of:
                psql += " AND received_at <= ?"
                pparams.append(as_of)
            for r in conn.execute(psql, pparams).fetchall():
                pending_out.append({
                    "type": "ORDER_EVENT",
                    "event_id": r["event_id"],
                    "order_id": r["order_id"],
                    "event_type": r["event_type"],
                    "received_at": r["received_at"],
                })
            rsql = "SELECT * FROM pending_refunds WHERE processed=0"
            rparams: list = []
            if as_of:
                rsql += " AND received_at <= ?"
                rparams.append(as_of)
            for r in conn.execute(rsql, rparams).fetchall():
                pending_out.append({
                    "type": "REFUND",
                    "event_id": r["event_id"],
                    "order_id": r["order_id"],
                    "refund_id": r["refund_id"],
                    "received_at": r["received_at"],
                })
            bsql = "SELECT * FROM bank_statements WHERE status='UNMATCHED'"
            bparams: list = []
            if as_of:
                bsql += " AND recorded_at <= ?"
                bparams.append(as_of)
            for r in conn.execute(bsql, bparams).fetchall():
                pending_out.append({
                    "type": "BANK_STATEMENT",
                    "bank_txn_id": r["bank_txn_id"],
                    "entity_id": r["entity_id"],
                    "currency": r["currency"],
                    "received_at": r["recorded_at"],
                })

            return 200, {
                "ok": True,
                "as_of": as_of_raw if as_of_raw else None,
                "orders": orders,
                "ledger_entries": ledger,
                "accounts": accounts,
                "campaigns": campaigns,
                "closed_periods": closed_periods,
                "withdrawals": withdrawals,
                "bank_statements": bank_statements,
                "pending_out_of_order": pending_out,
            }
