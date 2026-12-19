# -*- coding: utf-8 -*-
"""总部全量双时间线审计快照。"""
from __future__ import annotations

from decimal import Decimal

import campaigns
import ledger
from money import ZERO, ApiError, fmt, jload, parse_ts


def snapshot(db, actor: str, query: dict) -> tuple[int, dict]:
    if actor != "HQ":
        raise ApiError(403, "FORBIDDEN")
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        def cut(col: str) -> tuple[str, list]:
            return (f" WHERE {col}<=?", [as_of]) if as_of else ("", [])

        w, a = cut("recorded_at")
        orders = [{"order_id": o["order_id"], "country": o["country"], "store_id": o["store_id"], "status": o["status"],
                   "funds_stage": o["funds_stage"], "settlement_currency": o["settlement_currency"]}
                  for o in conn.execute("SELECT * FROM orders" + w + " ORDER BY order_id", a).fetchall()]
        entries = []
        for e in conn.execute("SELECT * FROM ledger_entries" + w + " ORDER BY seq", a).fetchall():
            d = ledger.entry_to_dict(e)
            d.pop("explanation", None)
            d["country"] = e["country"]
            entries.append(d)
        # 账户：按 postings 还原知晓时点；无 as_of 时直接用余额缓存
        pools: dict[tuple, dict] = {}
        if as_of:
            for p in conn.execute("SELECT entity_id, currency, pool, amount FROM postings WHERE recorded_at<=?", [as_of]).fetchall():
                row = pools.setdefault((p["entity_id"], p["currency"]), {k: ZERO for k in ledger.POOLS})
                row[p["pool"]] += Decimal(p["amount"])
        else:
            for p in conn.execute("SELECT entity_id, currency, pool, amount FROM balances").fetchall():
                row = pools.setdefault((p["entity_id"], p["currency"]), {k: ZERO for k in ledger.POOLS})
                row[p["pool"]] += Decimal(p["amount"])
        accounts = []
        for (ent, ccy), p in sorted(pools.items()):
            d = ledger.currency_decimals(conn, ccy)
            accounts.append({"entity_id": ent, "currency": ccy, "pending_balance": fmt(p["PENDING"], d),
                             "settled_balance": fmt(p["SETTLED"], d), "frozen_balance": fmt(p["FROZEN"], d),
                             "debt_balance": fmt(p["DEBT"], d), "withdrawn_total": fmt(p["WITHDRAWN"], d),
                             "pending_withdrawal": fmt(p["PENDING_WITHDRAWAL"], d),
                             "available_balance": fmt(ledger.available_of(p), d)})
        camps = []
        for c in conn.execute("SELECT campaign_id FROM campaigns ORDER BY campaign_id").fetchall():
            try:
                _, body = campaigns.get_campaign(db, c["campaign_id"], {"as_of": as_of} if as_of else {})
            except ApiError:
                continue
            camps.append({k: body[k] for k in ("campaign_id", "currency", "budget_cap", "budget_used", "budget_remaining")})
        closed = []
        for r in conn.execute("SELECT * FROM period_closures ORDER BY country, period").fetchall():
            if as_of and r["closed_at"] and r["closed_at"] > as_of:
                continue
            closed.append({"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]})
        wds = []
        for r in conn.execute("SELECT * FROM withdrawals" + w + " ORDER BY withdrawal_id", a).fetchall():
            status = r["status"]
            if as_of:
                if status == "RECONCILED" and r["reconciled_at"] and r["reconciled_at"] > as_of:
                    status = "PENDING"
                elif status == "RETURNED" and r["returned_at"] and r["returned_at"] > as_of:
                    status = "PENDING"
            d, pd = ledger.currency_decimals(conn, r["currency"]), ledger.currency_decimals(conn, r["payout_currency"])
            wds.append({"withdrawal_id": r["withdrawal_id"], "entity_id": r["entity_id"],
                        "amount": fmt(Decimal(r["amount"]), d), "currency": r["currency"],
                        "payout_currency": r["payout_currency"], "payout_amount": fmt(Decimal(r["payout_amount"]), pd),
                        "status": status})
        stmts = []
        for r in conn.execute("SELECT * FROM bank_statements" + w + " ORDER BY bank_txn_id", a).fetchall():
            d = ledger.currency_decimals(conn, r["currency"])
            stmts.append({"bank_txn_id": r["bank_txn_id"], "entity_id": r["entity_id"], "currency": r["currency"],
                          "paid_amount": fmt(Decimal(r["paid_amount"]), d), "bank_fee": fmt(Decimal(r["bank_fee"]), d),
                          "status": r["status"]})
        pending = []
        for r in conn.execute("SELECT * FROM pending_events ORDER BY id").fetchall():
            pending.append({"kind": r["kind"], "order_id": r["order_id"], "event_id": r["event_id"],
                            "business_time": r["business_time"]})
        for r in conn.execute("SELECT * FROM refunds WHERE status='PENDING_ORDER'" + (" AND recorded_at<=?" if as_of else ""),
                              a).fetchall():
            pending.append({"kind": "REFUND", "order_id": r["order_id"], "event_id": r["event_id"],
                            "business_time": r["refunded_at"]})
        for r in stmts:
            if r["status"] == "UNMATCHED":
                pending.append({"kind": "BANK_STATEMENT", "bank_txn_id": r["bank_txn_id"], "entity_id": r["entity_id"]})
        return 200, {"ok": True, "as_of": as_of, "orders": orders, "ledger_entries": entries, "accounts": accounts,
                     "campaigns": camps, "closed_periods": closed, "withdrawals": wds, "bank_statements": stmts,
                     "pending_out_of_order": pending}
    finally:
        conn.close()
