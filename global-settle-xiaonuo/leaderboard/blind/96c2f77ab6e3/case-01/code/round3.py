"""Round 3 treasury, ownership transfer, reconciliation and close-period extensions."""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import check_stage_fault, get_actor_id
from errors import APIError, forbidden, not_found
from money import ONE, ZERO, allocate, dec, iso_key, money, pct, qmoney


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _next_month(period: str) -> str:
    year, month = map(int, period.split("-"))
    month += 1
    if month == 13:
        year, month = year + 1, 1
    return f"{year:04d}-{month:02d}"


class Round3Mixin:
    # -------------------------- periods and FX --------------------------
    def _resolve_period(self, conn, country: str, natural_period: str, recorded_at: str) -> str:
        period = max(natural_period[:7], recorded_at[:7])
        for _ in range(240):
            closed = conn.execute("SELECT 1 FROM closed_periods WHERE country=? AND period=?", (country, period)).fetchone()
            if closed is None:
                return period
            period = _next_month(period)
        raise APIError(409, "NO_OPEN_PERIOD")

    def _ledger_country_sql(self) -> str:
        return ("COALESCE((SELECT o.country FROM orders o WHERE o.order_id=l.order_id),"
                "json_extract(l.metadata_json,'$.country'),'DE')")

    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        for key in ("base_currency", "quote_currency", "rate", "effective_date", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        rate = dec(payload["rate"], field="rate")
        spread = int(payload.get("spread_bps", 0))
        if rate <= ZERO or spread < 0:
            raise APIError(400, "INVALID_FX_RATE")
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO fx_rates(base_currency,quote_currency,rate,spread_bps,effective_date,recorded_at) VALUES(?,?,?,?,?,?) "
                         "ON CONFLICT(base_currency,quote_currency,effective_date) DO UPDATE SET rate=excluded.rate,spread_bps=excluded.spread_bps,recorded_at=excluded.recorded_at",
                         (payload["base_currency"], payload["quote_currency"], format(rate, "f"), spread, payload["effective_date"], payload["recorded_at"]))
            conn.execute("INSERT OR IGNORE INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (f"FX:{payload['base_currency']}:{payload['quote_currency']}:{payload['effective_date']}", "FX_RATE", None, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_FX")
        return 200, {"ok": True, "base_currency": payload["base_currency"], "quote_currency": payload["quote_currency"],
                     "effective_date": payload["effective_date"]}

    def _fx_row(self, conn, base: str, quote: str, date: str, as_of: str | None = None):
        if base == quote:
            return {"rate": ONE, "spread_bps": 0, "effective_date": date}
        sql = "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date<=?"
        args: list[Any] = [base, quote, date]
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(iso_key(as_of))
        sql += " ORDER BY effective_date DESC,recorded_at DESC LIMIT 1"
        return conn.execute(sql, args).fetchone()

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        base, quote, date = query.get("base"), query.get("quote"), query.get("date")
        if not base or not quote or not date:
            raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction(immediate=False) as conn:
            row = self._fx_row(conn, base, quote, date, query.get("as_of"))
            if row is None:
                not_found("fx_rate")
            rate = dec(row["rate"])
            spread = int(row["spread_bps"])
        effective = rate * (ONE - Decimal(spread) / Decimal(10000))
        return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": row["effective_date"],
                     "rate": format(rate, "f"), "spread_bps": spread, "effective_rate_after_spread": format(effective, "f")}

    def _lock_fx_rate(self, conn, base: str, quote: str, ordered_at: str, recorded_at: str) -> str:
        if base == quote:
            return "1"
        row = self._fx_row(conn, base, quote, ordered_at[:10], recorded_at)
        if row is None:
            raise APIError(409, "FX_RATE_NOT_FOUND")
        return format(dec(row["rate"]), "f")

    def _currency_decimals(self, conn, currency: str) -> int:
        row = conn.execute("SELECT rule_json FROM rules WHERE json_extract(rule_json,'$.settlement_currency')=? ORDER BY effective_from DESC LIMIT 1", (currency,)).fetchone()
        return int(json.loads(row[0]).get("currency_decimals", 2)) if row else (0 if currency == "JPY" else 2)

    # -------------------------- ownership transfer --------------------------
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        for key in ("transfer_id", "new_merchant_id", "transfer_mode", "effective_from", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        if payload["transfer_mode"] not in {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}:
            raise APIError(400, "INVALID_TRANSFER_MODE")
        with self.db.transaction() as conn:
            store = conn.execute("SELECT * FROM orgs WHERE node_id=?", (store_id,)).fetchone()
            new_merchant = conn.execute("SELECT * FROM orgs WHERE node_id=?", (payload["new_merchant_id"],)).fetchone()
            if store is None or store["node_type"] != "STORE":
                not_found("store")
            if new_merchant is None or new_merchant["node_type"] != "MERCHANT":
                raise APIError(400, "INVALID_MERCHANT")
            new_agent = conn.execute("SELECT * FROM orgs WHERE node_id=?", (new_merchant["parent_id"],)).fetchone()
            if new_agent is None or new_agent["node_type"] != "AGENT":
                raise APIError(400, "INVALID_ORG_TREE")
            prior = conn.execute("SELECT * FROM store_transfers WHERE transfer_id=?", (payload["transfer_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "transfer_id": payload["transfer_id"], "store_id": store_id,
                             "new_merchant_id": prior["new_merchant_id"], "transfer_mode": prior["transfer_mode"], "duplicate": True}
            old_merchant = conn.execute("SELECT * FROM orgs WHERE node_id=?", (store["parent_id"],)).fetchone()
            old_agent = conn.execute("SELECT * FROM orgs WHERE node_id=?", (old_merchant["parent_id"],)).fetchone()
            conn.execute("INSERT INTO store_transfers(transfer_id,store_id,old_merchant_id,old_agent_id,new_merchant_id,new_agent_id,transfer_mode,effective_from,recorded_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?)",
                         (payload["transfer_id"], store_id, old_merchant["node_id"], old_agent["node_id"], new_merchant["node_id"],
                          new_agent["node_id"], payload["transfer_mode"], payload["effective_from"], payload["recorded_at"]))
            conn.execute("INSERT INTO org_history(change_id,node_id,node_type,parent_id,country,effective_from,recorded_at,metadata_json) VALUES(?,?,?,?,?,?,?,?)",
                         (payload["transfer_id"], store_id, "STORE", new_merchant["node_id"], store["country"], payload["effective_from"],
                          payload["recorded_at"], _json({"transfer_id": payload["transfer_id"]})))
            conn.execute("UPDATE orgs SET parent_id=?,effective_from=?,recorded_at=? WHERE node_id=?",
                         (new_merchant["node_id"], payload["effective_from"], payload["recorded_at"], store_id))
            if payload["transfer_mode"] == "ASSUME_LIABILITIES":
                pending = conn.execute("SELECT l.entry_id FROM ledger_entries l JOIN orders o ON o.order_id=l.order_id "
                                       "WHERE o.store_id=? AND o.released_at IS NULL AND l.funds_stage='PENDING'", (store_id,)).fetchall()
                for entry in pending:
                    conn.execute("UPDATE ledger_entries SET merchant_id=?,agent_id=? WHERE entry_id=?", (new_merchant["node_id"], new_agent["node_id"], entry[0]))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["transfer_id"], "STORE_TRANSFER", None, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_TRANSFER")
        return 200, {"ok": True, "transfer_id": payload["transfer_id"], "store_id": store_id,
                     "new_merchant_id": payload["new_merchant_id"], "transfer_mode": payload["transfer_mode"]}

    def _responsible_party(self, conn, order, occurred_at: str) -> tuple[str, str]:
        attribution = json.loads(order["attribution_json"] or "{}")
        merchant_id = attribution.get("merchant_id_at_occurrence", order["merchant_id"])
        agent_id = attribution.get("agent_id_at_occurrence", order["agent_id"])
        transfer = conn.execute("SELECT * FROM store_transfers WHERE store_id=? AND transfer_mode='ASSUME_LIABILITIES' AND effective_from<=? "
                                "ORDER BY effective_from DESC,recorded_at DESC LIMIT 1", (order["store_id"], iso_key(occurred_at))).fetchone()
        if transfer:
            merchant_id, agent_id = transfer["new_merchant_id"], transfer["new_agent_id"]
        return merchant_id, agent_id

    # -------------------------- withdrawals --------------------------
    def _withdrawal_totals(self, conn, entity_id: str, currency: str, as_of: str | None = None) -> tuple[Decimal, Decimal]:
        pending = withdrawn = ZERO
        sql = "SELECT amount,status,recorded_at FROM withdrawals WHERE entity_id=? AND currency=?"
        args: list[Any] = [entity_id, currency]
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(iso_key(as_of))
        for row in conn.execute(sql, args).fetchall():
            if row["status"] == "PENDING":
                pending += dec(row["amount"])
            elif row["status"] == "RECONCILED":
                withdrawn += dec(row["amount"])
        return pending, withdrawn

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        for key in ("withdrawal_id", "entity_id", "amount", "currency", "requested_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        amount = dec(payload["amount"], field="amount")
        if amount <= ZERO:
            raise APIError(400, "INVALID_AMOUNT")
        currency = payload["currency"]
        payout_currency = payload.get("payout_currency") or currency
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (payload["withdrawal_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "withdrawal_id": prior["withdrawal_id"], "duplicate": True, "status": prior["status"],
                             "amount": prior["amount"], "currency": prior["currency"], "payout_currency": prior["payout_currency"],
                             "payout_amount": prior["payout_amount"]}
            entity = conn.execute("SELECT node_type FROM orgs WHERE node_id=?", (payload["entity_id"],)).fetchone()
            rider = conn.execute("SELECT 1 FROM riders WHERE rider_id=?", (payload["entity_id"],)).fetchone() if entity is None else None
            if entity is not None and entity["node_type"] not in {"MERCHANT", "AGENT"} and rider is None:
                raise APIError(400, "INVALID_ENTITY")
            if entity is None and rider is None:
                raise APIError(400, "INVALID_ENTITY")
            settled = self._merchant_totals(conn, payload["entity_id"], currency)["settled"] if entity and entity["node_type"] == "MERCHANT" else ZERO
            if entity and entity["node_type"] == "AGENT":
                settled = sum((dec(row[0]) for row in conn.execute("SELECT agent_delta FROM ledger_entries WHERE agent_id=? AND currency=? AND funds_stage='RELEASED'", (payload["entity_id"], currency))), ZERO)
            elif rider:
                settled = sum((dec(row[0]) for row in conn.execute("SELECT rider_delta FROM ledger_entries WHERE rider_id=? AND currency=? AND funds_stage='RELEASED'", (payload["entity_id"], currency))), ZERO)
            pending_withdrawal, withdrawn = self._withdrawal_totals(conn, payload["entity_id"], currency)
            frozen = ZERO
            if entity and entity["node_type"] == "MERCHANT":
                frozen = sum((dec(row[0]) for row in conn.execute("SELECT freeze_amount FROM disputes WHERE merchant_id=? AND currency=? AND status='OPEN'", (payload["entity_id"], currency))), ZERO)
            debt = max(-(settled - pending_withdrawal - withdrawn), ZERO)
            available = max(settled - pending_withdrawal - withdrawn - frozen, ZERO)
            if debt > ZERO:
                raise APIError(409, "DEBT_OUTSTANDING")
            if amount > available:
                raise APIError(409, "INSUFFICIENT_AVAILABLE_BALANCE")
            if payout_currency == currency:
                payout_amount = amount
            else:
                fx = self._fx_row(conn, currency, payout_currency, payload["requested_at"][:10], payload["recorded_at"])
                if fx is None:
                    raise APIError(409, "FX_RATE_NOT_FOUND")
                effective = dec(fx["rate"]) * (ONE - Decimal(int(fx["spread_bps"])) / Decimal(10000))
                payout_amount = qmoney(amount * effective, self._currency_decimals(conn, payout_currency))
            conn.execute("INSERT INTO withdrawals(withdrawal_id,entity_id,amount,currency,payout_currency,payout_amount,status,requested_at,recorded_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (payload["withdrawal_id"], payload["entity_id"], money(amount, self._currency_decimals(conn, currency)), currency,
                          payout_currency, money(payout_amount, self._currency_decimals(conn, payout_currency)), "PENDING", payload["requested_at"], payload["recorded_at"]))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["withdrawal_id"], "WITHDRAWAL_REQUEST", None, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_WITHDRAWAL")
            self._try_match_unmatched(conn, payload["entity_id"], payout_currency)
            row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (payload["withdrawal_id"],)).fetchone()
        return 200, {"ok": True, "withdrawal_id": row["withdrawal_id"], "duplicate": False, "status": row["status"],
                     "amount": row["amount"], "currency": row["currency"], "payout_currency": row["payout_currency"], "payout_amount": row["payout_amount"]}

    # -------------------------- bank reconciliation --------------------------
    def _subset_match(self, rows, target: Decimal):
        sums: dict[Decimal, tuple[int, ...]] = {ZERO: ()}
        for index, row in enumerate(rows):
            amount = dec(row["payout_amount"])
            for current, indices in list(sums.items()):
                new_sum = current + amount
                if new_sum not in sums:
                    sums[new_sum] = (*indices, index)
        indices = sums.get(target)
        return [rows[index]["withdrawal_id"] for index in indices] if indices is not None else None

    def _match_statement(self, conn, statement):
        explicit = json.loads(statement["withdrawal_ids_json"] or "[]")
        if explicit:
            rows = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id IN (%s) ORDER BY requested_at,withdrawal_id" %
                                ",".join("?" for _ in explicit), explicit).fetchall()
            if len(rows) != len(explicit) or any(row["status"] != "PENDING" for row in rows):
                return "UNMATCHED" if len(rows) != len(explicit) else "MISMATCH", []
        else:
            rows = conn.execute("SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status='PENDING' "
                                "ORDER BY requested_at,withdrawal_id", (statement["entity_id"], statement["currency"])).fetchall()
        target = dec(statement["paid_amount"]) + dec(statement["bank_fee"])
        matched_ids = [row["withdrawal_id"] for row in rows] if explicit else self._subset_match(rows, target)
        if matched_ids is None:
            return "UNMATCHED", []
        if sum((dec(row["payout_amount"]) for row in rows if row["withdrawal_id"] in matched_ids), ZERO) != target:
            return "MISMATCH", []
        for withdrawal_id in matched_ids:
            conn.execute("UPDATE withdrawals SET status='RECONCILED',reconciled_at=? WHERE withdrawal_id=? AND status='PENDING'",
                         (statement["paid_at"], withdrawal_id))
        return "MATCHED", matched_ids

    def _try_match_unmatched(self, conn, entity_id: str, currency: str) -> None:
        rows = conn.execute("SELECT * FROM bank_statements WHERE entity_id=? AND currency=? AND status='UNMATCHED' ORDER BY recorded_at,bank_txn_id",
                            (entity_id, currency)).fetchall()
        for statement in rows:
            status, matched = self._match_statement(conn, statement)
            if status != "UNMATCHED":
                conn.execute("UPDATE bank_statements SET status=?,matched_withdrawal_ids_json=? WHERE bank_txn_id=?",
                             (status, _json(matched), statement["bank_txn_id"]))

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        for key in ("batch_id", "recorded_at", "statements"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        if not isinstance(payload["statements"], list):
            raise APIError(400, "INVALID_STATEMENTS")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT result_json FROM reconciliation_batches WHERE batch_id=?", (payload["batch_id"],)).fetchone()
            if prior:
                return 200, {**json.loads(prior[0]), "duplicate": True}
            for raw in payload["statements"]:
                for key in ("bank_txn_id", "entity_id", "currency", "paid_amount", "paid_at"):
                    if key not in raw:
                        raise APIError(400, "INVALID_STATEMENT")
                if dec(raw["paid_amount"], field="paid_amount") < ZERO or dec(raw.get("bank_fee", "0"), field="bank_fee") < ZERO:
                    raise APIError(400, "INVALID_STATEMENT")
            results = []
            for raw in payload["statements"]:
                duplicate = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?", (raw["bank_txn_id"],)).fetchone()
                if duplicate:
                    results.append({"bank_txn_id": raw["bank_txn_id"], "status": duplicate["status"],
                                    "matched_withdrawal_ids": json.loads(duplicate["matched_withdrawal_ids_json"])})
                    continue
                statement = {"bank_txn_id": raw["bank_txn_id"], "entity_id": raw["entity_id"], "currency": raw["currency"],
                             "paid_amount": raw["paid_amount"], "bank_fee": raw.get("bank_fee", "0"), "paid_at": raw["paid_at"],
                             "withdrawal_ids_json": _json(raw.get("withdrawal_ids") or [])}
                conn.execute("INSERT INTO bank_statements(bank_txn_id,batch_id,entity_id,currency,paid_amount,bank_fee,paid_at,recorded_at,status,withdrawal_ids_json,matched_withdrawal_ids_json) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (raw["bank_txn_id"], payload["batch_id"], raw["entity_id"], raw["currency"], statement["paid_amount"],
                              statement["bank_fee"], raw["paid_at"], payload["recorded_at"], "UNMATCHED", statement["withdrawal_ids_json"], "[]"))
                row = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?", (raw["bank_txn_id"],)).fetchone()
                status, matched = self._match_statement(conn, row)
                conn.execute("UPDATE bank_statements SET status=?,matched_withdrawal_ids_json=? WHERE bank_txn_id=?",
                             (status, _json(matched), raw["bank_txn_id"]))
                results.append({"bank_txn_id": raw["bank_txn_id"], "status": status, "matched_withdrawal_ids": matched})
                check_stage_fault("FAIL_MID_BANK_STATEMENT")
            result = {"ok": True, "batch_id": payload["batch_id"], "results": results}
            conn.execute("INSERT INTO reconciliation_batches(batch_id,recorded_at,result_json) VALUES(?,?,?)",
                         (payload["batch_id"], payload["recorded_at"], _json(result)))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["batch_id"], "BANK_STATEMENTS", None, _json(payload), payload["recorded_at"]))
        return 200, result

    def bank_return(self, payload: dict) -> tuple[int, dict]:
        for key in ("return_id", "withdrawal_id", "return_fee", "returned_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        fee = dec(payload["return_fee"], field="return_fee")
        if fee < ZERO:
            raise APIError(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            withdrawal = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (payload["withdrawal_id"],)).fetchone()
            if withdrawal is None:
                not_found("withdrawal")
            prior = conn.execute("SELECT * FROM bank_returns WHERE return_id=?", (payload["return_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "return_id": payload["return_id"], "withdrawal_id": prior["withdrawal_id"],
                             "status": "RETURNED", "return_fee": prior["return_fee"], "duplicate": True}
            if withdrawal["status"] == "RETURNED":
                raise APIError(409, "WITHDRAWAL_ALREADY_RETURNED")
            entity = conn.execute("SELECT node_type,country FROM orgs WHERE node_id=?", (withdrawal["entity_id"],)).fetchone()
            rider = conn.execute("SELECT country FROM riders WHERE rider_id=?", (withdrawal["entity_id"],)).fetchone() if entity is None else None
            country = entity["country"] if entity else rider[0]
            decimals = self._currency_decimals(conn, withdrawal["currency"])
            period = self._resolve_period(conn, country, payload["returned_at"][:7], payload["recorded_at"])
            merchant_delta = agent_delta = rider_delta = ZERO
            if entity and entity["node_type"] == "MERCHANT":
                merchant_delta = -fee
            elif entity and entity["node_type"] == "AGENT":
                agent_delta = -fee
            else:
                rider_delta = -fee
            conn.execute(
                "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
                "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("", "BANK_RETURN_FEE", period, withdrawal["currency"], withdrawal["entity_id"] if merchant_delta else "",
                 withdrawal["entity_id"] if agent_delta else "", withdrawal["entity_id"] if rider_delta else None,
                 money(merchant_delta, decimals), money(ZERO, decimals), money(agent_delta, decimals), money(rider_delta, decimals),
                 money(ZERO, decimals), money(-fee, decimals), payload["returned_at"], payload["recorded_at"],
                 payload.get("reason", "Bank return fee"), "RELEASED", _json({"country": country, "return_id": payload["return_id"]})),
            )
            conn.execute("UPDATE withdrawals SET status='RETURNED',returned_at=? WHERE withdrawal_id=?", (payload["returned_at"], payload["withdrawal_id"]))
            conn.execute("INSERT INTO bank_returns(return_id,withdrawal_id,return_fee,reason,returned_at,recorded_at) VALUES(?,?,?,?,?,?)",
                         (payload["return_id"], payload["withdrawal_id"], money(fee, decimals), payload.get("reason", ""), payload["returned_at"], payload["recorded_at"]))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["return_id"], "BANK_RETURN", None, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_BANK_RETURN")
        return 200, {"ok": True, "return_id": payload["return_id"], "withdrawal_id": payload["withdrawal_id"],
                     "status": "RETURNED", "return_fee": money(fee, decimals)}

    # -------------------------- close periods --------------------------
    def close_period(self, payload: dict) -> tuple[int, dict]:
        for key in ("country", "period", "closed_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT * FROM closed_periods WHERE country=? AND period=?", (payload["country"], payload["period"])).fetchone()
            if prior:
                return 200, {"ok": True, "country": payload["country"], "period": payload["period"], "closed": True,
                             "entry_count": prior["entry_count"], "duplicate": True}
            country_expr = self._ledger_country_sql()
            rows = conn.execute(f"SELECT l.* FROM ledger_entries l WHERE {country_expr}=? AND l.period=?", (payload["country"], payload["period"])).fetchall()
            for row in rows:
                total = sum((dec(row[key]) for key in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta")), ZERO)
                if total != dec(row["customer_cash_delta"]):
                    raise APIError(409, "UNBALANCED_PERIOD")
            conn.execute("INSERT INTO closed_periods(country,period,closed_at,entry_count) VALUES(?,?,?,?)",
                         (payload["country"], payload["period"], payload["closed_at"], len(rows)))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (f"CLOSE:{payload['country']}:{payload['period']}", "PERIOD_CLOSE", None, _json(payload), payload["closed_at"]))
            check_stage_fault("FAIL_MID_PERIOD_CLOSE")
        return 200, {"ok": True, "country": payload["country"], "period": payload["period"], "closed": True, "entry_count": len(rows)}

    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        country = query.get("country")
        if not country:
            raise APIError(400, "INVALID_REQUEST")
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            country_expr = self._ledger_country_sql()
            counts = {row[0]: row[1] for row in conn.execute(f"SELECT l.period,COUNT(*) FROM ledger_entries l WHERE {country_expr}=? GROUP BY l.period", (country,)).fetchall()}
            closed = {row["period"]: row for row in conn.execute("SELECT * FROM closed_periods WHERE country=?", (country,)).fetchall()}
            periods = []
            for period in sorted(set(counts) | set(closed)):
                row = closed.get(period)
                if as_of and row and iso_key(row["closed_at"]) > iso_key(as_of):
                    row = None
                periods.append({"period": period, "closed": row is not None, "closed_at": row["closed_at"] if row else None,
                                "entry_count": counts.get(period, 0)})
        return 200, {"ok": True, "country": country, "periods": periods}

    # -------------------------- annual rebate recalculation --------------------------
    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        for key in ("recalc_id", "country", "year", "recalculated_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        year = int(payload["year"])
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT result_json FROM rebate_recalculations WHERE recalc_id=?", (payload["recalc_id"],)).fetchone()
            if prior:
                return 200, {**json.loads(prior[0]), "duplicate": True}
            rule_row = self._active_rule_row(conn, payload["country"], payload["recalculated_at"], payload["recalculated_at"])
            if rule_row is None:
                not_found("rule")
            country_rule = json.loads(rule_row["rule_json"])
            orders = conn.execute("SELECT * FROM orders WHERE country=? AND status='COMPLETED' AND substr(settlement_at,1,4)=? ORDER BY settlement_at,order_id",
                                  (payload["country"], str(year))).fetchall()
            groups: dict[str, list] = {}
            for order in orders:
                transfer = conn.execute("SELECT * FROM store_transfers WHERE store_id=? AND transfer_mode='ASSUME_LIABILITIES' AND effective_from<=? "
                                        "ORDER BY effective_from DESC,recorded_at DESC LIMIT 1", (order["store_id"], iso_key(payload["recalculated_at"]))).fetchone()
                attribution = json.loads(order["attribution_json"] or "{}")
                merchant_id = transfer["new_merchant_id"] if transfer else attribution.get("merchant_id_at_occurrence", order["merchant_id"])
                groups.setdefault(merchant_id, []).append(order)
            resolved_period = self._resolve_period(conn, payload["country"], f"{year}-12", payload["recalculated_at"])
            adjustments = []
            for merchant_id, merchant_orders in groups.items():
                rule = dict(country_rule)
                contract = None
                for order in merchant_orders:
                    contract = self._contract_at(conn, order["store_id"], "STORE", payload["recalculated_at"])
                    if contract:
                        break
                if contract is None:
                    contract = self._contract_at(conn, merchant_id, "MERCHANT", payload["recalculated_at"])
                if contract:
                    rule["commission_tiers"] = json.loads(contract["commission_tiers_json"])
                decimals = int(rule.get("currency_decimals", 2))
                monthly: dict[str, Decimal] = {}
                order_ids = []
                for order in merchant_orders:
                    order_ids.append(order["order_id"])
                    splits = json.loads(order["splits_json"] or "{}")
                    month = order["settlement_at"][:7]
                    monthly[month] = monthly.get(month, ZERO) + dec(splits.get("effective_gmv", splits.get("product_net", "0")))
                    for refund in conn.execute("SELECT result_json FROM refunds WHERE order_id=? AND status='APPLIED'", (order["order_id"],)).fetchall():
                        monthly[month] -= dec(json.loads(refund[0]).get("gmv_reduction", "0"))
                new_platform = new_agent = ZERO
                for month in sorted(monthly):
                    platform, agent = self._progressive_commission(ZERO, max(ZERO, monthly[month]), rule)
                    new_platform += platform
                    new_agent += agent
                annual_gmv = sum(monthly.values(), ZERO)
                rebate_rate = ZERO
                for tier in sorted(rule.get("annual_rebate_tiers", []), key=lambda item: dec(item.get("min_annual_gmv", "0"))):
                    if annual_gmv >= dec(tier.get("min_annual_gmv", "0")):
                        rebate_rate = dec(tier.get("rebate_rate", "0"))
                rebate = qmoney(annual_gmv * rebate_rate, decimals)
                new_platform = qmoney(new_platform, decimals) - rebate
                new_agent = qmoney(new_agent, decimals)
                old_platform = old_agent = ZERO
                placeholders = ",".join("?" for _ in order_ids)
                ledger_rows = conn.execute(
                    f"SELECT l.metadata_json,l.entry_type,o.splits_json FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id "
                    f"WHERE l.entry_type IN ('SETTLEMENT','REFUND','ADJUSTMENT') AND (l.order_id IN ({placeholders}) OR l.merchant_id=?)",
                    [*order_ids, merchant_id]).fetchall()
                for ledger in ledger_rows:
                    metadata = json.loads(ledger["metadata_json"] or "{}")
                    if "platform_commission" in metadata:
                        old_platform += dec(metadata["platform_commission"])
                        old_agent += dec(metadata.get("agent_commission", "0"))
                    elif ledger["entry_type"] == "SETTLEMENT" and ledger["splits_json"]:
                        splits = json.loads(ledger["splits_json"])
                        if "platform_commission" in splits:
                            old_platform += dec(splits["platform_commission"])
                            old_agent += dec(splits.get("agent_commission", "0"))
                        else:
                            gmv = dec(splits.get("effective_gmv", splits.get("product_net", "0")))
                            old_platform += pct(gmv, dec(splits.get("platform_rate", "0")), decimals)
                            old_agent += pct(gmv, dec(splits.get("agent_rate", "0")), decimals)
                delta_platform = new_platform - old_platform
                delta_agent = new_agent - old_agent
                delta_merchant = -delta_platform - delta_agent
                if delta_merchant == ZERO and delta_platform == ZERO and delta_agent == ZERO:
                    continue
                representative = merchant_orders[0]
                conn.execute(
                    "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
                    "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("", "ADJUSTMENT", resolved_period, representative["settlement_currency"], merchant_id, representative["agent_id"], None,
                     money(delta_merchant, decimals), money(delta_platform, decimals), money(delta_agent, decimals), money(ZERO, decimals),
                     money(ZERO, decimals), money(ZERO, decimals), payload["recalculated_at"], payload["recalculated_at"],
                     "Annual rebate and progressive commission true-up", "RELEASED", _json({"country": payload["country"],
                     "platform_commission": money(delta_platform, decimals), "agent_commission": money(delta_agent, decimals),
                     "rebate_amount": money(rebate, decimals), "recalc_id": payload["recalc_id"]})),
                )
                adjustments.append({"merchant_id": merchant_id, "currency": representative["settlement_currency"],
                                    "delta_merchant_net": money(delta_merchant, decimals), "delta_platform_net": money(delta_platform, decimals),
                                    "delta_agent_net": money(delta_agent, decimals)})
                check_stage_fault("FAIL_MID_REBATE")
            result = {"ok": True, "recalc_id": payload["recalc_id"], "resolved_period": resolved_period, "adjustments": adjustments}
            conn.execute("INSERT INTO rebate_recalculations(recalc_id,country,year,recalculated_at,resolved_period,result_json) VALUES(?,?,?,?,?,?)",
                         (payload["recalc_id"], payload["country"], year, payload["recalculated_at"], resolved_period, _json(result)))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["recalc_id"], "REBATE_RECALCULATE", None, _json(payload), payload["recalculated_at"]))
        return 200, result

    # -------------------------- audit snapshot --------------------------
    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        if get_actor_id() != "HQ":
            forbidden()
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            orders = conn.execute("SELECT * FROM orders ORDER BY ordered_at,order_id").fetchall()
            if as_of:
                orders = [order for order in orders if iso_key(order["recorded_at"]) <= iso_key(as_of)]
            order_output = [{"order_id": order["order_id"], "country": order["country"], "store_id": order["store_id"],
                             "status": order["status"], "funds_stage": "RELEASED" if order["released_at"] else ("PENDING" if order["settlement_at"] else "NONE"),
                             "settlement_currency": order["settlement_currency"]} for order in orders]
            country_expr = self._ledger_country_sql()
            ledger = conn.execute(f"SELECT l.*,{country_expr} AS country FROM ledger_entries l ORDER BY l.entry_id").fetchall()
            if as_of:
                ledger = [entry for entry in ledger if iso_key(entry["recorded_at"]) <= iso_key(as_of)]
            ledger_output = [{"entry_id": f"LE_{entry['entry_id']:04d}", "order_id": entry["order_id"], "entry_type": entry["entry_type"],
                              "country": entry["country"], "period": entry["period"], "currency": entry["currency"], "merchant_id": entry["merchant_id"],
                              "agent_id": entry["agent_id"], "rider_id": entry["rider_id"], "merchant_delta": entry["merchant_delta"],
                              "platform_delta": entry["platform_delta"], "agent_delta": entry["agent_delta"], "rider_delta": entry["rider_delta"],
                              "tax_delta": entry["tax_delta"], "customer_cash_delta": entry["customer_cash_delta"],
                              "occurred_at": entry["occurred_at"], "recorded_at": entry["recorded_at"]} for entry in ledger]
            entities = conn.execute("SELECT node_id,node_type,country FROM orgs WHERE node_type IN ('MERCHANT','AGENT')").fetchall()
            riders = conn.execute("SELECT rider_id,country FROM riders").fetchall()
            currencies = {row[0] for row in conn.execute("SELECT DISTINCT currency FROM ledger_entries")}
            currencies |= {row[0] for row in conn.execute("SELECT DISTINCT currency FROM withdrawals")}
            accounts = []
            for entity in [*entities, *riders]:
                entity_id = entity["node_id"] if "node_id" in entity.keys() else entity["rider_id"]
                for currency in sorted(currencies):
                    if "node_type" in entity.keys():
                        column = "merchant" if entity["node_type"] == "MERCHANT" else "agent"
                        rows = conn.execute(f"SELECT {column}_delta,funds_stage FROM ledger_entries WHERE {column}_id=? AND currency=?", (entity_id, currency)).fetchall()
                    else:
                        rows = conn.execute("SELECT rider_delta,funds_stage FROM ledger_entries WHERE rider_id=? AND currency=?", (entity_id, currency)).fetchall()
                    pending = settled = ZERO
                    for row in rows:
                        if row["funds_stage"] == "RELEASED":
                            settled += dec(row[0])
                        else:
                            pending += dec(row[0])
                    pending_withdrawal, withdrawn = self._withdrawal_totals(conn, entity_id, currency, as_of)
                    frozen = ZERO
                    if "node_type" in entity.keys() and entity["node_type"] == "MERCHANT":
                        frozen = sum((dec(row[0]) for row in conn.execute(
                            "SELECT freeze_amount FROM disputes WHERE merchant_id=? AND currency=? AND status='OPEN'", (entity_id, currency))
                            if not as_of or iso_key(row["recorded_at"]) <= iso_key(as_of)), ZERO)
                    decimals = self._currency_decimals(conn, currency)
                    accounts.append({"entity_id": entity_id, "currency": currency, "pending_balance": money(pending, decimals),
                                     "settled_balance": money(settled, decimals), "frozen_balance": money(frozen, decimals),
                                     "debt_balance": money(max(-(settled - pending_withdrawal - withdrawn), ZERO), decimals),
                                     "withdrawn_total": money(withdrawn, decimals), "pending_withdrawal": money(pending_withdrawal, decimals),
                                     "available_balance": money(max(settled - pending_withdrawal - withdrawn - frozen, ZERO), decimals)})
            campaigns = conn.execute("SELECT * FROM campaigns ORDER BY campaign_id").fetchall()
            if as_of:
                campaigns = [row for row in campaigns if iso_key(row["recorded_at"]) <= iso_key(as_of)]
            campaign_output = [{"campaign_id": row["campaign_id"], "currency": row["currency"], "budget_cap": row["budget_cap"],
                                "budget_used": row["budget_used"], "budget_remaining": money(dec(row["budget_cap"]) - dec(row["budget_used"]), 2)} for row in campaigns]
            closed = conn.execute("SELECT * FROM closed_periods ORDER BY country,period").fetchall()
            if as_of:
                closed = [row for row in closed if iso_key(row["closed_at"]) <= iso_key(as_of)]
            withdrawals = conn.execute("SELECT * FROM withdrawals ORDER BY requested_at,withdrawal_id").fetchall()
            if as_of:
                withdrawals = [row for row in withdrawals if iso_key(row["recorded_at"]) <= iso_key(as_of)]
            statements = conn.execute("SELECT * FROM bank_statements ORDER BY paid_at,bank_txn_id").fetchall()
            if as_of:
                statements = [row for row in statements if iso_key(row["recorded_at"]) <= iso_key(as_of)]
            pending_events = conn.execute("SELECT order_id,event_type,event_id,occurred_at,recorded_at FROM pending_events").fetchall()
            pending_refunds = conn.execute("SELECT order_id,refund_id,event_id,refunded_at,recorded_at FROM pending_refunds").fetchall()
            unmatched = conn.execute("SELECT bank_txn_id,entity_id,currency,paid_amount,bank_fee,status FROM bank_statements WHERE status='UNMATCHED'").fetchall()
        return 200, {"ok": True, "as_of": as_of, "orders": order_output, "ledger_entries": ledger_output, "accounts": accounts,
                     "campaigns": campaign_output, "closed_periods": [{"country": row["country"], "period": row["period"], "closed_at": row["closed_at"]} for row in closed],
                     "withdrawals": [{"withdrawal_id": row["withdrawal_id"], "entity_id": row["entity_id"], "amount": row["amount"],
                                      "currency": row["currency"], "payout_currency": row["payout_currency"], "payout_amount": row["payout_amount"],
                                      "status": row["status"]} for row in withdrawals],
                     "bank_statements": [{"bank_txn_id": row["bank_txn_id"], "entity_id": row["entity_id"], "currency": row["currency"],
                                          "paid_amount": row["paid_amount"], "bank_fee": row["bank_fee"], "status": row["status"]} for row in statements],
                     "pending_out_of_order": [{"type": "EVENT", **dict(row)} for row in pending_events] +
                                              [{"type": "REFUND", **dict(row)} for row in pending_refunds] +
                                              [{"type": "BANK_STATEMENT", **dict(row)} for row in unmatched]}
