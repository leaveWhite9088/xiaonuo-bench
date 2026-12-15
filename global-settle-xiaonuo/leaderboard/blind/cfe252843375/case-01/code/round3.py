from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import json

from common import OrderConflict, error
from db import check_stage_fault, get_actor_id
from money import MoneyError, ZERO, decimal_value, money, quantize, rate


ROUND3_SCHEMA = """
CREATE TABLE IF NOT EXISTS fx_rates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, base_currency TEXT NOT NULL, quote_currency TEXT NOT NULL,
    rate TEXT NOT NULL, spread_bps INTEGER NOT NULL, effective_date TEXT NOT NULL, recorded_at TEXT NOT NULL,
    UNIQUE(base_currency, quote_currency, effective_date, recorded_at)
);
CREATE INDEX IF NOT EXISTS idx_fx_quote ON fx_rates(base_currency, quote_currency, effective_date, recorded_at);
CREATE TABLE IF NOT EXISTS store_transfers (
    transfer_id TEXT PRIMARY KEY, store_id TEXT NOT NULL, old_merchant_id TEXT NOT NULL,
    new_merchant_id TEXT NOT NULL, old_agent_id TEXT NOT NULL, new_agent_id TEXT NOT NULL,
    transfer_mode TEXT NOT NULL, effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfer_store ON store_transfers(store_id, effective_from, recorded_at);
CREATE TABLE IF NOT EXISTS withdrawals (
    withdrawal_id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, amount TEXT NOT NULL,
    currency TEXT NOT NULL, decimals INTEGER NOT NULL, payout_currency TEXT NOT NULL,
    payout_amount TEXT NOT NULL, payout_decimals INTEGER NOT NULL, fx_rate_used TEXT NOT NULL,
    status TEXT NOT NULL, requested_at TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_withdrawal_match ON withdrawals(entity_id, payout_currency, status, requested_at);
CREATE TABLE IF NOT EXISTS bank_statement_batches (
    batch_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, response_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bank_statements (
    bank_txn_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, entity_id TEXT NOT NULL,
    currency TEXT NOT NULL, paid_amount TEXT NOT NULL, bank_fee TEXT NOT NULL,
    paid_at TEXT NOT NULL, recorded_at TEXT NOT NULL, requested_ids_json TEXT,
    matched_ids_json TEXT, status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_statement_retry ON bank_statements(entity_id, currency, status);
CREATE TABLE IF NOT EXISTS bank_returns (
    return_id TEXT PRIMARY KEY, withdrawal_id TEXT NOT NULL, return_fee TEXT NOT NULL,
    reason TEXT, returned_at TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS closed_periods (
    country TEXT NOT NULL, period TEXT NOT NULL, closed_at TEXT NOT NULL,
    entry_count INTEGER NOT NULL, PRIMARY KEY(country, period)
);
CREATE TABLE IF NOT EXISTS rebate_runs (
    recalc_id TEXT PRIMARY KEY, country TEXT NOT NULL, year INTEGER NOT NULL,
    recalculated_at TEXT NOT NULL, response_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rebate_results (
    merchant_id TEXT NOT NULL, year INTEGER NOT NULL, platform_adjustment TEXT NOT NULL,
    agent_adjustment TEXT NOT NULL, PRIMARY KEY(merchant_id, year)
);
"""


class Round3Mixin:
    def init_round3_schema(self) -> None:
        with self.db.transaction() as conn:
            conn.executescript(ROUND3_SCHEMA)
            order_columns = {row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}
            additions = {"fx_rate_used": "TEXT NOT NULL DEFAULT '1.0000'", "occurrence_merchant_id": "TEXT", "occurrence_agent_id": "TEXT"}
            for name, definition in additions.items():
                if name not in order_columns:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {definition}")
            conn.execute("UPDATE orders SET occurrence_merchant_id=merchant_id WHERE occurrence_merchant_id IS NULL")
            conn.execute("UPDATE orders SET occurrence_agent_id=agent_id WHERE occurrence_agent_id IS NULL")
            journal_columns = {row["name"] for row in conn.execute("PRAGMA table_info(journal_entries)").fetchall()}
            if "country" not in journal_columns:
                conn.execute("ALTER TABLE journal_entries ADD COLUMN country TEXT")
            conn.execute("""UPDATE journal_entries SET country=(SELECT country FROM orders WHERE orders.order_id=journal_entries.order_id)
                            WHERE country IS NULL AND order_id IS NOT NULL""")
            conn.execute("""UPDATE journal_entries SET country=(SELECT country FROM org_nodes WHERE org_nodes.node_id=journal_entries.merchant_id)
                            WHERE country IS NULL AND merchant_id IS NOT NULL""")

    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        try:
            value = decimal_value(payload["rate"], "rate")
            if value <= 0 or int(payload.get("spread_bps", 0)) < 0:
                raise MoneyError("invalid fx")
        except (MoneyError, KeyError, ValueError):
            return error(400, "INVALID_FX_RATE")
        with self.db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO fx_rates(base_currency,quote_currency,rate,spread_bps,effective_date,recorded_at) VALUES (?,?,?,?,?,?)",
                         (payload["base_currency"], payload["quote_currency"], str(value), int(payload.get("spread_bps", 0)),
                          payload["effective_date"], payload["recorded_at"]))
        return 200, {"ok": True, "base_currency": payload["base_currency"], "quote_currency": payload["quote_currency"],
                     "effective_date": payload["effective_date"]}

    def _fx_at(self, conn, base: str, quote: str, date: str, as_of: str | None = None):
        sql = "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date<=?"
        params = [base, quote, date]
        if as_of:
            sql += " AND recorded_at<=?"
            params.append(as_of)
        return conn.execute(sql + " ORDER BY effective_date DESC,recorded_at DESC,id DESC LIMIT 1", params).fetchone()

    def quote_fx_rate(self, query: dict[str, str]) -> tuple[int, dict]:
        base = query.get("base", "")
        quote = query.get("quote", "")
        if base == quote:
            return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": query.get("date"),
                         "rate": "1.0000", "spread_bps": 0, "effective_rate_after_spread": "1.0000"}
        with closing(self.db.connect()) as conn:
            row = self._fx_at(conn, base, quote, query.get("date", ""), query.get("as_of"))
            if row is None:
                return error(404, "NOT_FOUND")
            value = Decimal(row["rate"])
            effective = value * (Decimal("1") - Decimal(row["spread_bps"]) / Decimal("10000"))
            return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": row["effective_date"],
                         "rate": format(value, ".4f"), "spread_bps": row["spread_bps"], "effective_rate_after_spread": format(effective, ".4f")}

    def _convert_order_payload(self, payload: dict, fx_rate: Decimal, decimals: int) -> None:
        def convert(value):
            return money(decimal_value(value, allow_negative=True) * fx_rate, decimals)
        for line in payload["lines"]:
            line["unit_price"] = convert(line["unit_price"])
        for key in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
            pricing = payload["delivery_pricing"]
            pricing[key] = convert(pricing.get(key, "0"))
        payload["customer_paid"] = convert(payload["customer_paid"])
        if payload.get("tax_charged") is not None:
            payload["tax_charged"] = convert(payload["tax_charged"])
        for coupon in payload.get("coupons") or []:
            if coupon.get("discount_amount") is not None and not coupon.get("coupon_id"):
                coupon["discount_amount"] = convert(coupon["discount_amount"])
            elif coupon.get("discount_amount") is not None:
                coupon["discount_amount"] = convert(coupon["discount_amount"])

    def _reserve_order_extras(self, conn, payload: dict, rule: dict) -> None:
        decimals = int(rule["currency_decimals"])
        source = payload["order_currency"]
        target = rule["settlement_currency"]
        if source == target:
            payload["_fx_rate_used"] = "1.0000"
        else:
            if payload.get("fx_rate") is not None:
                fx = decimal_value(payload["fx_rate"], "fx_rate")
            else:
                row = self._fx_at(conn, source, target, payload["ordered_at"][:10], payload["recorded_at"])
                if row is None:
                    raise OrderConflict("FX_RATE_NOT_FOUND")
                fx = Decimal(row["rate"])
            if fx <= 0:
                raise MoneyError("invalid fx")
            payload["_fx_rate_used"] = format(fx, ".4f")
            payload["_original_order_currency"] = source
            self._convert_order_payload(payload, fx, decimals)
        super()._reserve_order_extras(conn, payload, rule)

    def _convert_refund_payload(self, order_row, payload: dict) -> dict:
        source = order_row["payload_json"]
        order = json.loads(source)
        original_currency = order.get("_original_order_currency", order_row["currency"])
        if original_currency == order_row["currency"] or payload.get("_settlement_converted"):
            return payload
        fx = decimal_value(payload.get("fx_rate") or order_row["fx_rate_used"] or "1", "fx_rate")
        decimals = order_row["decimals"]
        converted = dict(payload)
        for key in ("refund_items_amount", "refund_delivery_amount", "refund_tax_amount", "total_refund_to_customer"):
            if converted.get(key) is not None:
                converted[key] = money(decimal_value(converted[key]) * fx, decimals)
        converted["line_refunds"] = [dict(item, refund_amount=money(decimal_value(item["refund_amount"]) * fx, decimals))
                                     for item in (payload.get("line_refunds") or [])]
        converted["_settlement_converted"] = True
        return converted

    def _apply_refund(self, conn, refund):
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (refund["order_id"],)).fetchone()
        if order is not None:
            payload = self._convert_refund_payload(order, json.loads(refund["payload_json"]))
            if payload != json.loads(refund["payload_json"]):
                conn.execute("UPDATE refunds SET payload_json=? WHERE refund_id=?", (json.dumps(payload), refund["refund_id"]))
                refund = dict(refund)
                refund["payload_json"] = json.dumps(payload)
            earlier = conn.execute("""SELECT * FROM store_transfers WHERE store_id=? AND transfer_mode='ASSUME_LIABILITIES'
                AND effective_from>? ORDER BY effective_from,recorded_at LIMIT 1""", (order["store_id"], payload["refunded_at"])).fetchone()
            if earlier and order["occurrence_merchant_id"]:
                refund_order = dict(order)
                refund_order["merchant_id"] = order["occurrence_merchant_id"]
                refund_order["agent_id"] = order["occurrence_agent_id"]
                return self._apply_refund_with_order(conn, refund, refund_order)
        return super()._apply_refund(conn, refund)

    def _apply_refund_with_order(self, conn, refund, order_override):
        original = conn.execute("SELECT merchant_id,agent_id FROM orders WHERE order_id=?", (refund["order_id"],)).fetchone()
        conn.execute("UPDATE orders SET merchant_id=?,agent_id=? WHERE order_id=?", (order_override["merchant_id"], order_override["agent_id"], refund["order_id"]))
        try:
            return super()._apply_refund(conn, refund)
        finally:
            conn.execute("UPDATE orders SET merchant_id=?,agent_id=? WHERE order_id=?", (original["merchant_id"], original["agent_id"], refund["order_id"]))

    def _before_resolve_dispute(self, conn, dispute, payload: dict) -> None:
        if payload.get("verdict") not in {"MERCHANT_PENALTY", "SPLIT_LIABILITY"}:
            return
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (dispute["order_id"],)).fetchone()
        transfer = conn.execute("""SELECT * FROM store_transfers WHERE store_id=? AND transfer_mode='ASSUME_LIABILITIES'
            AND effective_from<=? ORDER BY effective_from DESC,recorded_at DESC LIMIT 1""",
            (order["store_id"], payload["occurred_at"])).fetchone() if order else None
        if transfer and dispute["merchant_id"] != transfer["new_merchant_id"]:
            frozen = Decimal(dispute["frozen_amount"])
            self._account_event(conn, f"DISPUTE_TRANSFER:{dispute_id}:old", dispute["merchant_id"], dispute["order_id"],
                                dispute["currency"], dispute["decimals"], "DISPUTE_TRANSFER", payload["occurred_at"],
                                payload["recorded_at"], frozen=-frozen)
            self._account_event(conn, f"DISPUTE_TRANSFER:{dispute_id}:new", transfer["new_merchant_id"], dispute["order_id"],
                                dispute["currency"], dispute["decimals"], "DISPUTE_TRANSFER", payload["occurred_at"],
                                payload["recorded_at"], frozen=frozen)
            conn.execute("UPDATE disputes SET merchant_id=?,agent_id=? WHERE dispute_id=?",
                         (transfer["new_merchant_id"], transfer["new_agent_id"], dispute_id))

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        if payload.get("transfer_mode") not in {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}:
            return error(400, "INVALID_TRANSFER_MODE")
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM store_transfers WHERE transfer_id=?", (payload["transfer_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "transfer_id": payload["transfer_id"], "store_id": store_id,
                             "new_merchant_id": existing["new_merchant_id"], "transfer_mode": existing["transfer_mode"]}
            store = conn.execute("SELECT * FROM org_nodes WHERE node_id=? AND node_type='STORE'", (store_id,)).fetchone()
            new_merchant = conn.execute("SELECT * FROM org_nodes WHERE node_id=? AND node_type='MERCHANT'", (payload["new_merchant_id"],)).fetchone()
            if store is None or new_merchant is None:
                return error(404, "NOT_FOUND")
            conn.execute("""INSERT INTO store_transfers VALUES (?,?,?,?,?,?,?,?,?)""",
                         (payload["transfer_id"], store_id, store["parent_id"], new_merchant["node_id"],
                          conn.execute("SELECT parent_id FROM org_nodes WHERE node_id=?", (store["parent_id"],)).fetchone()["parent_id"],
                          new_merchant["parent_id"], payload["transfer_mode"], payload["effective_from"], payload["recorded_at"]))
            conn.execute("UPDATE org_nodes SET parent_id=?,effective_from=?,recorded_at=? WHERE node_id=?",
                         (new_merchant["node_id"], payload["effective_from"], payload["recorded_at"], store_id))
            conn.execute("INSERT INTO org_changes VALUES (?,?,?,?,?,?,?,?)",
                         (payload["transfer_id"], store_id, "STORE", new_merchant["node_id"], store["country"],
                          payload["effective_from"], payload["recorded_at"], store["metadata_json"]))
            if payload["transfer_mode"] == "ASSUME_LIABILITIES":
                pending_orders = conn.execute("SELECT * FROM orders WHERE store_id=? AND ordered_at<? AND funds_stage='PENDING'",
                                              (store_id, payload["effective_from"])).fetchall()
                for order in pending_orders:
                    splits = json.loads(order["splits_json"])
                    for role, old_entity, new_entity in (("merchant", order["merchant_id"], new_merchant["node_id"]),
                                                         ("agent", order["agent_id"], new_merchant["parent_id"])):
                        amount = Decimal(splits[f"{role}_net"])
                        if amount:
                            self._account_event(conn, f"TRANSFER:{payload['transfer_id']}:{order['order_id']}:{role}:old", old_entity,
                                                order["order_id"], order["currency"], order["decimals"], "OWNERSHIP_TRANSFER",
                                                payload["effective_from"], payload["recorded_at"], pending=-amount)
                            self._account_event(conn, f"TRANSFER:{payload['transfer_id']}:{order['order_id']}:{role}:new", new_entity,
                                                order["order_id"], order["currency"], order["decimals"], "OWNERSHIP_TRANSFER",
                                                payload["effective_from"], payload["recorded_at"], pending=amount)
                conn.execute("""UPDATE orders SET merchant_id=?,agent_id=? WHERE store_id=? AND ordered_at<?""",
                             (new_merchant["node_id"], new_merchant["parent_id"], store_id, payload["effective_from"]))
            check_stage_fault("FAIL_MID_TRANSFER")
        return 200, {"ok": True, "transfer_id": payload["transfer_id"], "store_id": store_id,
                     "new_merchant_id": payload["new_merchant_id"], "transfer_mode": payload["transfer_mode"]}

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        try:
            amount = decimal_value(payload["amount"], "amount")
            if amount <= 0:
                return error(400, "INVALID_AMOUNT")
        except (MoneyError, KeyError):
            return error(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (payload["withdrawal_id"],)).fetchone()
            if existing:
                return 200, self._withdrawal_response(existing, True)
            totals = self._account_totals(conn, payload["entity_id"], payload["currency"])
            decimals = self._currency_decimals(conn, payload["currency"])
            amount = quantize(amount, decimals)
            if totals["debt"] > 0 or amount > totals["available"]:
                return error(409, "INSUFFICIENT_AVAILABLE_BALANCE")
            payout_currency = payload.get("payout_currency") or payload["currency"]
            payout_decimals = self._currency_decimals(conn, payout_currency)
            if payout_currency == payload["currency"]:
                payout = amount
                fx_used = "1.0000"
            else:
                fx = self._fx_at(conn, payload["currency"], payout_currency, payload["requested_at"][:10], payload["recorded_at"])
                if fx is None:
                    return error(409, "FX_RATE_NOT_FOUND")
                effective = Decimal(fx["rate"]) * (Decimal("1") - Decimal(fx["spread_bps"]) / Decimal("10000"))
                payout = quantize(amount * effective, payout_decimals)
                fx_used = format(effective, ".4f")
            conn.execute("INSERT INTO withdrawals VALUES (?,?,?,?,?,?,?,?,?,'PENDING',?,?)",
                         (payload["withdrawal_id"], payload["entity_id"], money(amount, decimals), payload["currency"], decimals,
                          payout_currency, money(payout, payout_decimals), payout_decimals, fx_used, payload["requested_at"], payload["recorded_at"]))
            self._account_event(conn, f"WITHDRAWAL:{payload['withdrawal_id']}", payload["entity_id"], None, payload["currency"], decimals,
                                "WITHDRAWAL_REQUEST", payload["requested_at"], payload["recorded_at"], pending_withdrawal=amount)
            unmatched = conn.execute("SELECT * FROM bank_statements WHERE entity_id=? AND currency=? AND status='UNMATCHED' ORDER BY paid_at,bank_txn_id",
                                     (payload["entity_id"], payout_currency)).fetchall()
            for statement in unmatched:
                self._match_statement(conn, statement)
            row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (payload["withdrawal_id"],)).fetchone()
            check_stage_fault("FAIL_MID_WITHDRAWAL")
            return 200, self._withdrawal_response(row, False)

    def _withdrawal_response(self, row, duplicate=False):
        return {"ok": True, "withdrawal_id": row["withdrawal_id"], "duplicate": duplicate, "status": row["status"],
                "amount": row["amount"], "currency": row["currency"], "payout_currency": row["payout_currency"],
                "payout_amount": row["payout_amount"]}

    def _find_subset(self, withdrawals: list, target: Decimal):
        states = {ZERO: []}
        for withdrawal in withdrawals:
            value = Decimal(withdrawal["payout_amount"])
            for subtotal, ids in list(states.items())[::-1]:
                new_total = subtotal + value
                if new_total <= target and new_total not in states:
                    states[new_total] = ids + [withdrawal["withdrawal_id"]]
            if target in states:
                return states[target]
        return states.get(target)

    def _match_statement(self, conn, statement):
        requested = json.loads(statement["requested_ids_json"] or "[]")
        target = Decimal(statement["paid_amount"]) + Decimal(statement["bank_fee"])
        if requested:
            rows = []
            for withdrawal_id in requested:
                row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=? AND entity_id=? AND payout_currency=?",
                                   (withdrawal_id, statement["entity_id"], statement["currency"])).fetchone()
                if row is None:
                    return "UNMATCHED"
                rows.append(row)
        else:
            candidates = conn.execute("""SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status='PENDING'
                                         ORDER BY requested_at,withdrawal_id""", (statement["entity_id"], statement["currency"])).fetchall()
            matched = self._find_subset(candidates, target)
            if matched is None:
                return "UNMATCHED"
            rows = [row for row in candidates if row["withdrawal_id"] in matched]
        if any(row["status"] != "PENDING" for row in rows):
            return "MISMATCH"
        if sum((Decimal(row["payout_amount"]) for row in rows), ZERO) != target:
            return "MISMATCH"
        ids = []
        for row in rows:
            conn.execute("UPDATE withdrawals SET status='RECONCILED' WHERE withdrawal_id=? AND status='PENDING'", (row["withdrawal_id"],))
            self._account_event(conn, f"BANK_MATCH:{statement['bank_txn_id']}:{row['withdrawal_id']}", row["entity_id"], None,
                                row["currency"], row["decimals"], "WITHDRAWAL_RECONCILED", statement["paid_at"], statement["recorded_at"],
                                pending_withdrawal=-Decimal(row["amount"]), withdrawn=Decimal(row["amount"]))
            ids.append(row["withdrawal_id"])
        conn.execute("UPDATE bank_statements SET status='MATCHED',matched_ids_json=? WHERE bank_txn_id=?",
                     (json.dumps(ids), statement["bank_txn_id"]))
        return "MATCHED"

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        try:
            for statement in payload["statements"]:
                paid = decimal_value(statement["paid_amount"], "paid_amount")
                fee = decimal_value(statement.get("bank_fee", "0"), "bank_fee")
                if paid < 0 or fee < 0:
                    raise MoneyError("negative statement")
        except (MoneyError, KeyError):
            return error(400, "INVALID_STATEMENT")
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT response_json FROM bank_statement_batches WHERE batch_id=?", (payload["batch_id"],)).fetchone()
            if existing:
                return 200, json.loads(existing["response_json"])
            results = []
            for statement in payload["statements"]:
                old = conn.execute("SELECT status,matched_ids_json FROM bank_statements WHERE bank_txn_id=?", (statement["bank_txn_id"],)).fetchone()
                if old:
                    results.append({"bank_txn_id": statement["bank_txn_id"], "status": old["status"],
                                    "matched_withdrawal_ids": json.loads(old["matched_ids_json"] or "[]")})
                    continue
                conn.execute("""INSERT INTO bank_statements(bank_txn_id,batch_id,entity_id,currency,paid_amount,bank_fee,paid_at,
                    recorded_at,requested_ids_json,matched_ids_json,status) VALUES (?,?,?,?,?,?,?,?,?,?,'UNMATCHED')""",
                    (statement["bank_txn_id"], payload["batch_id"], statement["entity_id"], statement["currency"], statement["paid_amount"],
                     statement.get("bank_fee", "0"), statement["paid_at"], payload["recorded_at"],
                     json.dumps(statement.get("withdrawal_ids") or []), "[]"))
                stored = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?", (statement["bank_txn_id"],)).fetchone()
                status = self._match_statement(conn, stored)
                if status != "MATCHED":
                    conn.execute("UPDATE bank_statements SET status=? WHERE bank_txn_id=?", (status, statement["bank_txn_id"]))
                results.append({"bank_txn_id": statement["bank_txn_id"], "status": status,
                                "matched_withdrawal_ids": json.loads(conn.execute("SELECT matched_ids_json FROM bank_statements WHERE bank_txn_id=?", (statement["bank_txn_id"],)).fetchone()["matched_ids_json"] or "[]")})
            response = {"ok": True, "batch_id": payload["batch_id"], "results": results}
            conn.execute("INSERT INTO bank_statement_batches VALUES (?,?,?)", (payload["batch_id"], payload["recorded_at"], json.dumps(response)))
            check_stage_fault("FAIL_MID_RECONCILIATION")
        return 200, response

    def return_bank_withdrawal(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            withdrawal = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (payload["withdrawal_id"],)).fetchone()
            if withdrawal is None:
                return error(404, "NOT_FOUND")
            existing = conn.execute("SELECT return_fee FROM bank_returns WHERE return_id=?", (payload["return_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "return_id": payload["return_id"], "withdrawal_id": payload["withdrawal_id"],
                             "status": "RETURNED", "return_fee": existing["return_fee"]}
            if withdrawal["status"] == "RETURNED":
                return error(409, "ALREADY_RETURNED")
            fee = quantize(decimal_value(payload.get("return_fee", "0")), withdrawal["decimals"])
            amount = Decimal(withdrawal["amount"])
            if withdrawal["status"] == "PENDING":
                self._account_event(conn, f"BANK_RETURN:{payload['return_id']}", withdrawal["entity_id"], None, withdrawal["currency"],
                                    withdrawal["decimals"], "BANK_RETURN", payload["returned_at"], payload["recorded_at"], pending_withdrawal=-amount)
            elif withdrawal["status"] == "RECONCILED":
                self._account_event(conn, f"BANK_RETURN:{payload['return_id']}", withdrawal["entity_id"], None, withdrawal["currency"],
                                    withdrawal["decimals"], "BANK_RETURN", payload["returned_at"], payload["recorded_at"], withdrawn=-amount)
            else:
                return error(409, "INVALID_WITHDRAWAL_STATE")
            self._apply_released_delta(conn, f"BANK_RETURN_FEE:{payload['return_id']}", withdrawal["entity_id"], None,
                                       withdrawal["currency"], withdrawal["decimals"], -fee, "BANK_RETURN_FEE", payload["returned_at"], payload["recorded_at"])
            entity = conn.execute("SELECT node_type FROM org_nodes WHERE node_id=?", (withdrawal["entity_id"],)).fetchone()
            role = "rider" if entity is None else ("agent" if entity["node_type"] == "AGENT" else "merchant")
            order = conn.execute("SELECT merchant_id,agent_id,rider_id,country FROM orders WHERE merchant_id=? OR agent_id=? OR rider_id=? ORDER BY recorded_at DESC LIMIT 1",
                                 (withdrawal["entity_id"], withdrawal["entity_id"], withdrawal["entity_id"])).fetchone()
            merchant_id = withdrawal["entity_id"] if role == "merchant" else (order["merchant_id"] if order else None)
            agent_id = withdrawal["entity_id"] if role == "agent" else (order["agent_id"] if order else None)
            rider_id = withdrawal["entity_id"] if role == "rider" else (order["rider_id"] if order else None)
            deltas = {role: -fee, "customer": -fee}
            self._journal(conn, f"BANK_RETURN_FEE:{payload['return_id']}", payload["return_id"], None, "BANK_RETURN_FEE",
                          withdrawal["currency"], withdrawal["decimals"], merchant_id, agent_id, rider_id, deltas,
                          payload["returned_at"], payload["recorded_at"], payload.get("reason", "Bank return fee"))
            conn.execute("UPDATE withdrawals SET status='RETURNED' WHERE withdrawal_id=?", (payload["withdrawal_id"],))
            conn.execute("INSERT INTO bank_returns VALUES (?,?,?,?,?,?)",
                         (payload["return_id"], payload["withdrawal_id"], money(fee, withdrawal["decimals"]), payload.get("reason"),
                          payload["returned_at"], payload["recorded_at"]))
        return 200, {"ok": True, "return_id": payload["return_id"], "withdrawal_id": payload["withdrawal_id"],
                     "status": "RETURNED", "return_fee": money(fee, withdrawal["decimals"])}

    def _country_for_entry(self, conn, order_id: str | None, merchant_id: str | None) -> str | None:
        if order_id:
            row = conn.execute("SELECT country FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row:
                return row["country"]
        if merchant_id:
            row = conn.execute("SELECT country FROM org_nodes WHERE node_id=?", (merchant_id,)).fetchone()
            if row:
                return row["country"]
        return None

    def _resolved_period(self, conn, country: str | None, natural_period: str, recorded_at: str) -> str:
        period = max(natural_period, recorded_at[:7])
        if not country:
            return period
        while conn.execute("SELECT 1 FROM closed_periods WHERE country=? AND period=?", (country, period)).fetchone():
            year, month = map(int, period.split("-"))
            month += 1
            if month == 13:
                year += 1
                month = 1
            period = f"{year:04d}-{month:02d}"
        return period

    def _journal(self, conn, event_id: str, reference_id: str, order_id: str | None, entry_type: str,
                 currency: str, decimals: int, merchant_id: str | None, agent_id: str | None, rider_id: str | None,
                 deltas: dict, occurred_at: str, recorded_at: str, explanation: str):
        super()._journal(conn, event_id, reference_id, order_id, entry_type, currency, decimals, merchant_id, agent_id, rider_id,
                         deltas, occurred_at, recorded_at, explanation)
        country = self._country_for_entry(conn, order_id, merchant_id)
        period = self._resolved_period(conn, country, occurred_at[:7], recorded_at)
        conn.execute("UPDATE journal_entries SET country=?,period=? WHERE event_id=?", (country, period, event_id))

    def _persist_settlement(self, conn, order_row, status: str, occurred_at: str, recorded_at: str,
                            splits: dict, breakdown: dict, net_goods: Decimal, explanation: str):
        response = super()._persist_settlement(conn, order_row, status, occurred_at, recorded_at, splits, breakdown, net_goods, explanation)
        period = self._resolved_period(conn, order_row["country"], occurred_at[:7], recorded_at)
        conn.execute("UPDATE ledger_entries SET period=? WHERE order_id=?", (period, order_row["order_id"]))
        return response

    def close_period(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT entry_count FROM closed_periods WHERE country=? AND period=?", (payload["country"], payload["period"])).fetchone()
            if existing:
                return 200, {"ok": True, "country": payload["country"], "period": payload["period"], "closed": True, "entry_count": existing["entry_count"]}
            entries = []
            rows = conn.execute("""SELECT l.*,o.country FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id
                                   WHERE o.country=? AND l.period=?""", (payload["country"], payload["period"])).fetchall()
            entries.extend(rows)
            entries.extend(conn.execute("SELECT * FROM journal_entries WHERE country=? AND period=?", (payload["country"], payload["period"])).fetchall())
            for entry in entries:
                parties = sum((Decimal(entry[key]) for key in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta")), ZERO)
                if parties != Decimal(entry["customer_cash_delta"]):
                    return error(409, "LEDGER_NOT_BALANCED")
            conn.execute("INSERT INTO closed_periods VALUES (?,?,?,?)", (payload["country"], payload["period"], payload["closed_at"], len(entries)))
        return 200, {"ok": True, "country": payload["country"], "period": payload["period"], "closed": True, "entry_count": len(entries)}

    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            periods = set(row["period"] for row in conn.execute("SELECT period FROM closed_periods WHERE country=?", (query["country"],)).fetchall())
            periods.update(row["period"] for row in conn.execute("SELECT period FROM ledger_entries l JOIN orders o ON o.order_id=l.order_id WHERE o.country=?", (query["country"],)).fetchall())
            periods.update(row["period"] for row in conn.execute("SELECT period FROM journal_entries WHERE country=?", (query["country"],)).fetchall())
            result = []
            for period in sorted(periods):
                closed = conn.execute("SELECT * FROM closed_periods WHERE country=? AND period=?", (query["country"], period)).fetchone()
                as_of = query.get("as_of")
                is_closed = closed is not None and (not as_of or closed["closed_at"] <= as_of)
                count = conn.execute("SELECT COUNT(*) AS n FROM ledger_entries l JOIN orders o ON o.order_id=l.order_id WHERE o.country=? AND l.period=?" + (" AND l.recorded_at<=?" if as_of else ""),
                                     (query["country"], period, as_of) if as_of else (query["country"], period)).fetchone()["n"]
                count += conn.execute("SELECT COUNT(*) AS n FROM journal_entries WHERE country=? AND period=?" + (" AND recorded_at<=?" if as_of else ""),
                                      (query["country"], period, as_of) if as_of else (query["country"], period)).fetchone()["n"]
                result.append({"period": period, "closed": is_closed, "closed_at": closed["closed_at"] if is_closed else None, "entry_count": count})
            return 200, {"ok": True, "country": query["country"], "periods": result}

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT response_json FROM rebate_runs WHERE recalc_id=?", (payload["recalc_id"],)).fetchone()
            if existing:
                return 200, json.loads(existing["response_json"])
            natural = f"{int(payload['year']):04d}-12"
            resolved = self._resolved_period(conn, payload["country"], natural, payload["recalculated_at"])
            merchants = conn.execute("""SELECT DISTINCT merchant_id FROM orders WHERE country=? AND status='COMPLETED'
                                        AND substr(occurred_at,1,4)=? ORDER BY merchant_id""", (payload["country"], str(payload["year"]))).fetchall()
            adjustments = []
            for merchant_row in merchants:
                merchant_id = merchant_row["merchant_id"]
                orders = conn.execute("""SELECT * FROM orders WHERE merchant_id=? AND status='COMPLETED' AND substr(occurred_at,1,4)=?
                                         ORDER BY occurred_at,order_id""", (merchant_id, str(payload["year"]))).fetchall()
                previous_by_month = {}
                target_p = ZERO
                target_a = ZERO
                original_p = ZERO
                original_a = ZERO
                annual_gmv = ZERO
                latest_rule = None
                for order in orders:
                    rule_row = self._rule_at(conn, payload["country"], payload["recalculated_at"], payload["recalculated_at"])
                    if rule_row is None:
                        continue
                    rule = self._effective_rule(conn, merchant_id, order["store_id"], payload["recalculated_at"], json.loads(rule_row["payload_json"]))
                    latest_rule = rule
                    effective = Decimal(order["net_goods"] or "0") - Decimal(order["refund_base_total"] or "0")
                    month = order["occurred_at"][:7]
                    previous = previous_by_month.get(month, ZERO)
                    p, a = self._progressive_commission(rule.get("commission_tiers", []), previous, effective)
                    target_p += p
                    target_a += a
                    previous_by_month[month] = previous + effective
                    annual_gmv += effective
                    commission = json.loads(order["commission_json"] or '{"platform":"0","agent":"0"}')
                    original_p += Decimal(commission["platform"])
                    original_a += Decimal(commission["agent"])
                if not orders or latest_rule is None:
                    continue
                decimals = orders[0]["decimals"]
                currency = orders[0]["currency"]
                agent_id = orders[-1]["agent_id"]
                refunded_p = ZERO
                refunded_a = ZERO
                refund_rows = conn.execute("""SELECT r.platform_commission,r.agent_commission FROM refunds r JOIN orders o ON o.order_id=r.order_id
                    WHERE o.merchant_id=? AND substr(o.occurred_at,1,4)=? AND r.status='APPLIED'""", (merchant_id, str(payload["year"]))).fetchall()
                refunded_p = sum((Decimal(row["platform_commission"]) for row in refund_rows), ZERO)
                refunded_a = sum((Decimal(row["agent_commission"]) for row in refund_rows), ZERO)
                prior_result = conn.execute("SELECT * FROM rebate_results WHERE merchant_id=? AND year=?", (merchant_id, int(payload["year"]))).fetchone()
                prior_p = Decimal(prior_result["platform_adjustment"]) if prior_result else ZERO
                prior_a = Decimal(prior_result["agent_adjustment"]) if prior_result else ZERO
                brackets = conn.execute("SELECT platform_commission,agent_commission FROM bracket_results WHERE merchant_id=? AND substr(period,1,4)=?",
                                        (merchant_id, str(payload["year"]))).fetchall()
                actual_p = original_p - refunded_p + prior_p + sum((Decimal(row["platform_commission"]) for row in brackets), ZERO)
                actual_a = original_a - refunded_a + prior_a + sum((Decimal(row["agent_commission"]) for row in brackets), ZERO)
                rebate_rate = ZERO
                for tier in sorted(latest_rule.get("annual_rebate_tiers", []), key=lambda item: decimal_value(item["min_annual_gmv"])):
                    if annual_gmv >= decimal_value(tier["min_annual_gmv"]):
                        rebate_rate = rate(tier["rebate_rate"])
                rebate = annual_gmv * rebate_rate
                delta_p = quantize(target_p - actual_p - rebate, decimals)
                delta_a = quantize(target_a - actual_a, decimals)
                conn.execute("INSERT OR REPLACE INTO rebate_results VALUES (?,?,?,?)",
                             (merchant_id, int(payload["year"]), money(prior_p + delta_p, decimals), money(prior_a + delta_a, decimals)))
                if delta_p or delta_a:
                    deltas = {"merchant": -delta_p - delta_a, "platform": delta_p, "agent": delta_a}
                    event_id = f"REBATE:{payload['recalc_id']}:{merchant_id}"
                    self._apply_released_delta(conn, event_id + ":merchant", merchant_id, None, currency, decimals, deltas["merchant"],
                                               "ANNUAL_REBATE", payload["recalculated_at"], payload["recalculated_at"])
                    if delta_a:
                        self._apply_released_delta(conn, event_id + ":agent", agent_id, None, currency, decimals, delta_a,
                                                   "ANNUAL_REBATE", payload["recalculated_at"], payload["recalculated_at"])
                    self._journal(conn, event_id, payload["recalc_id"], None, "ADJUSTMENT", currency, decimals, merchant_id, agent_id, None,
                                  deltas, payload["recalculated_at"], payload["recalculated_at"], f"Annual commission and rebate recalculation {payload['year']}")
                    adjustments.append({"merchant_id": merchant_id, "currency": currency, "delta_merchant_net": money(deltas["merchant"], decimals),
                                        "delta_platform_net": money(delta_p, decimals), "delta_agent_net": money(delta_a, decimals)})
            response = {"ok": True, "recalc_id": payload["recalc_id"], "resolved_period": resolved, "adjustments": adjustments}
            conn.execute("INSERT INTO rebate_runs VALUES (?,?,?,?,?)",
                         (payload["recalc_id"], payload["country"], int(payload["year"]), payload["recalculated_at"], json.dumps(response)))
            check_stage_fault("FAIL_MID_REBATE")
        return 200, response

    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        if get_actor_id() != "HQ":
            return error(403, "FORBIDDEN")
        as_of = query.get("as_of")
        with closing(self.db.connect()) as conn:
            suffix = " AND recorded_at<=?" if as_of else ""
            params = (as_of,) if as_of else ()
            orders = [{"order_id": row["order_id"], "country": row["country"], "store_id": row["store_id"], "status": row["status"],
                       "funds_stage": row["funds_stage"], "settlement_currency": row["currency"]}
                      for row in conn.execute("SELECT * FROM orders WHERE 1=1" + suffix + " ORDER BY order_id", params).fetchall()]
            ledger = []
            for row in conn.execute("SELECT l.*,o.country FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id WHERE 1=1" + (" AND l.recorded_at<=?" if as_of else ""), params).fetchall():
                ledger.append({"entry_id": f"LE_{row['id']:04d}", "order_id": row["order_id"], "entry_type": row["entry_type"],
                               "country": row["country"], "period": row["period"], "currency": row["currency"], "merchant_id": row["merchant_id"],
                               "agent_id": row["agent_id"], "rider_id": row["rider_id"], "merchant_delta": row["merchant_delta"],
                               "platform_delta": row["platform_delta"], "agent_delta": row["agent_delta"], "rider_delta": row["rider_delta"],
                               "tax_delta": row["tax_delta"], "customer_cash_delta": row["customer_cash_delta"],
                               "occurred_at": row["occurred_at"], "recorded_at": row["recorded_at"]})
            for row in conn.execute("SELECT * FROM journal_entries WHERE 1=1" + suffix + " ORDER BY id", params).fetchall():
                entry = self._journal_dict(row)
                entry["country"] = row["country"]
                ledger.append(entry)
            pairs = conn.execute("SELECT DISTINCT entity_id,currency FROM account_entries UNION SELECT DISTINCT entity_id,currency FROM account_events").fetchall()
            accounts = []
            for pair in pairs:
                totals = {name: ZERO for name in ("pending", "settled", "frozen", "debt", "withdrawn", "pending_withdrawal")}
                decimals = self._currency_decimals(conn, pair["currency"])
                for table in ("account_entries", "account_events"):
                    for row in conn.execute(f"SELECT * FROM {table} WHERE entity_id=? AND currency=?" + (" AND recorded_at<=?" if as_of else ""),
                                            (pair["entity_id"], pair["currency"], as_of) if as_of else (pair["entity_id"], pair["currency"])).fetchall():
                        for name in totals:
                            totals[name] += Decimal(row[f"{name}_delta"])
                        if "decimals" in row.keys() and row["decimals"] is not None:
                            decimals = row["decimals"]
                available = max(ZERO, totals["settled"] - totals["frozen"] - totals["withdrawn"] - totals["pending_withdrawal"])
                accounts.append({"entity_id": pair["entity_id"], "currency": pair["currency"],
                                 **{f"{name}_balance" if name not in {"withdrawn", "pending_withdrawal"} else ("withdrawn_total" if name == "withdrawn" else "pending_withdrawal"): money(value, decimals) for name, value in totals.items()},
                                 "available_balance": money(available, decimals)})
            campaigns = [{"campaign_id": row["campaign_id"], "currency": row["currency"], "budget_cap": row["budget_cap"],
                          "budget_used": row["budget_used"], "budget_remaining": money(Decimal(row["budget_cap"]) - Decimal(row["budget_used"]), 0 if row["currency"] == "JPY" else 2)}
                         for row in conn.execute("SELECT * FROM campaigns WHERE 1=1" + suffix + " ORDER BY campaign_id", params).fetchall()]
            closed = [{"country": row["country"], "period": row["period"], "closed_at": row["closed_at"]}
                      for row in conn.execute("SELECT * FROM closed_periods WHERE 1=1" + (" AND closed_at<=?" if as_of else "") + " ORDER BY country,period", params).fetchall()]
            withdrawals = [{"withdrawal_id": row["withdrawal_id"], "entity_id": row["entity_id"], "amount": row["amount"],
                            "currency": row["currency"], "payout_currency": row["payout_currency"], "payout_amount": row["payout_amount"], "status": row["status"]}
                           for row in conn.execute("SELECT * FROM withdrawals WHERE 1=1" + suffix + " ORDER BY withdrawal_id", params).fetchall()]
            statements = [{"bank_txn_id": row["bank_txn_id"], "entity_id": row["entity_id"], "currency": row["currency"],
                           "paid_amount": row["paid_amount"], "bank_fee": row["bank_fee"], "status": row["status"]}
                          for row in conn.execute("SELECT * FROM bank_statements WHERE 1=1" + suffix + " ORDER BY bank_txn_id", params).fetchall()]
            pending = [{"type": "ORDER_EVENT", "order_id": row["order_id"], "event_type": row["event_type"]} for row in conn.execute("SELECT * FROM order_events WHERE response_json IS NULL").fetchall()]
            pending += [{"type": "REFUND", "order_id": row["order_id"], "refund_id": row["refund_id"]} for row in conn.execute("SELECT * FROM refunds WHERE status='PENDING_ORDER'").fetchall()]
            return 200, {"ok": True, "as_of": as_of, "orders": orders, "ledger_entries": ledger, "accounts": accounts,
                         "campaigns": campaigns, "closed_periods": closed, "withdrawals": withdrawals,
                         "bank_statements": statements, "pending_out_of_order": pending}
