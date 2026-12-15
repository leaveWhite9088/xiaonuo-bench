# -*- coding: utf-8 -*-
"""司库域服务（#29–#32）：官方牌价与点差、门店双模式并购过户、跨币种提现。

换汇口径：effective_rate = rate * (1 - spread_bps / 10000)，1 bps = 0.0001；
跨境建单在下单事务内锁定不晚于 ordered_at[:10] 的最新已记录牌价（无牌价拒单）。
"""
from __future__ import annotations

from decimal import Decimal

from db import DatabaseManager, check_stage_fault
from errors import bad_request, conflict, not_found
from money import ZERO, dec_str, fmt, parse_dec, q
import ledger

TRANSFER_MODES = ("CLEAN_CUTOFF", "ASSUME_LIABILITIES")


class TreasuryService:
    def __init__(self, dbm: DatabaseManager, org) -> None:
        self.dbm = dbm
        self.org = org

    # ---------------- #29 维护汇率牌价与换汇点差 ----------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        base = payload.get("base_currency")
        quote = payload.get("quote_currency")
        rate = payload.get("rate")
        effective_date = payload.get("effective_date")
        if not base or not quote:
            raise bad_request("MISSING_FIELD", "base_currency and quote_currency are required")
        if not effective_date:
            raise bad_request("MISSING_FIELD", "effective_date is required")
        try:
            rate_dec = parse_dec(rate if rate is not None else "1", "rate")
            if rate_dec <= 0:
                raise ValueError("rate must be > 0")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_RATE", str(e))
        spread = payload.get("spread_bps", 0)
        try:
            spread = int(spread)
            if spread < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise bad_request("INVALID_SPREAD", "spread_bps must be a non-negative integer")

        with self.dbm.transaction() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO fx_rates
                   (base_currency, quote_currency, effective_date, rate, spread_bps, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (str(base), str(quote), str(effective_date), dec_str(rate_dec), spread,
                 payload.get("recorded_at")),
            )
        return 200, {"ok": True, "base_currency": str(base), "quote_currency": str(quote),
                     "effective_date": str(effective_date)}

    # ---------------- #30 查询汇率与折后提现牌价 ----------------
    def quote_fx_rate(self, query: dict[str, str]) -> tuple[int, dict]:
        base = query.get("base")
        quote = query.get("quote")
        date = query.get("date")
        as_of = query.get("as_of")
        if not base or not quote:
            raise bad_request("MISSING_FIELD", "base and quote are required")
        if base == quote:
            return 200, {"ok": True, "base_currency": base, "quote_currency": quote,
                         "effective_date": date, "rate": "1.0000", "spread_bps": 0,
                         "effective_rate_after_spread": "1.0000"}
        with self.dbm.transaction(immediate=False) as conn:
            rate_row = self.find_rate(conn, base, quote, date, as_of)
        if rate_row is None:
            raise not_found("FX_RATE_NOT_FOUND")
        rate = parse_dec(rate_row["rate"], "rate")
        spread = int(rate_row["spread_bps"] or 0)
        effective = q(rate * (Decimal("1") - Decimal(spread) / Decimal("10000")), 4)
        return 200, {"ok": True, "base_currency": base, "quote_currency": quote,
                     "effective_date": rate_row["effective_date"], "rate": rate_row["rate"],
                     "spread_bps": spread,
                     "effective_rate_after_spread": fmt(effective, 4)}

    @staticmethod
    def find_rate(conn, base: str, quote: str, date: str | None, as_of: str | None = None):
        rows = conn.execute(
            "SELECT * FROM fx_rates WHERE base_currency = ? AND quote_currency = ?",
            (base, quote),
        ).fetchall()
        from timeutil import ts
        date_dt = ts(date + "T00:00:00Z") if date else None
        best = None
        for row in rows:
            if date_dt is not None and row["effective_date"] > date:
                continue
            if as_of:
                rat = ts(row["recorded_at"] or "")
                cutoff = ts(as_of)
                if rat is None or cutoff is None or rat > cutoff:
                    continue
            if best is None or row["effective_date"] > best["effective_date"]:
                best = row
        return best

    # ---------------- #31 门店所有权并购过户 ----------------
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        transfer_id = payload.get("transfer_id")
        new_merchant_id = payload.get("new_merchant_id")
        mode = payload.get("transfer_mode")
        effective_from = payload.get("effective_from")
        recorded_at = payload.get("recorded_at")
        if not transfer_id:
            raise bad_request("MISSING_FIELD", "missing field: transfer_id")
        if not new_merchant_id:
            raise bad_request("MISSING_FIELD", "missing field: new_merchant_id")
        if mode not in TRANSFER_MODES:
            raise bad_request("INVALID_MODE", f"transfer_mode must be one of {TRANSFER_MODES}")

        with self.dbm.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM store_transfers WHERE transfer_id = ?", (str(transfer_id),)
            ).fetchone()
            if existing is not None:
                row = existing
                return 200, {"ok": True, "transfer_id": row["transfer_id"], "store_id": row["store_id"],
                             "new_merchant_id": row["new_merchant_id"],
                             "transfer_mode": row["transfer_mode"], "duplicate": True}
            store = self.org.node_state(conn, store_id)
            if store is None or store["node_type"] != "STORE":
                raise not_found("STORE_NOT_FOUND")
            merchant = self.org.node_state(conn, str(new_merchant_id))
            if merchant is None or merchant["node_type"] != "MERCHANT":
                raise not_found("MERCHANT_NOT_FOUND")

            # 组织树切换：自 effective_from 起门店挂到新商家（双时间线事件）
            conn.execute(
                """INSERT INTO org_node_events
                   (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
                   VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?)""",
                (str(transfer_id), store_id, str(new_merchant_id), store["country"],
                 effective_from, recorded_at,
                 f'{{"transfer_id": "{transfer_id}", "mode": "{mode}"}}'),
            )
            conn.execute(
                """INSERT INTO store_transfers
                   (transfer_id, store_id, new_merchant_id, transfer_mode, effective_from, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (str(transfer_id), store_id, str(new_merchant_id), mode, effective_from, recorded_at),
            )
            if mode == "ASSUME_LIABILITIES":
                self._assume_pending_funds(conn, store_id, str(new_merchant_id), effective_from)
        return 200, {"ok": True, "transfer_id": str(transfer_id), "store_id": store_id,
                     "new_merchant_id": str(new_merchant_id), "transfer_mode": mode}

    def _assume_pending_funds(self, conn, store_id: str, new_merchant_id: str, effective_from) -> None:
        """承债模式：该门店尚未释放的历史在途担保款自过户起改由新商家承接。"""
        rows = conn.execute(
            """SELECT of.seq AS fund_seq, of.entity_id AS entity_id, of.currency AS currency,
                      of.delta AS delta
               FROM order_funds of JOIN orders o ON o.order_id = of.order_id
               WHERE o.store_id = ? AND of.state = 'PENDING'""",
            (store_id,),
        ).fetchall()
        for row in rows:
            if row["entity_id"] == new_merchant_id:
                continue
            old_entity = row["entity_id"]
            # 仅迁移商家实体行（代理/骑手仍归原主体）
            node = self.org.node_state(conn, old_entity)
            if node is None or node["node_type"] != "MERCHANT":
                continue
            delta = parse_dec(row["delta"], "delta")
            currency = row["currency"]
            ledger.bump_account(conn, old_entity, currency, "pending", -delta,
                                order_id=None, ref_kind="TRANSFER_ASSUME", ref_id=store_id,
                                recorded_at=effective_from)
            ledger.bump_account(conn, new_merchant_id, currency, "pending", delta,
                                order_id=None, ref_kind="TRANSFER_ASSUME", ref_id=store_id,
                                recorded_at=effective_from)
            conn.execute("UPDATE order_funds SET entity_id = ? WHERE seq = ?",
                         (new_merchant_id, row["fund_seq"]))

    # ---------------- #32 发起账户资金提现申请 ----------------
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        withdrawal_id = payload.get("withdrawal_id")
        entity_id = payload.get("entity_id")
        currency = payload.get("currency")
        requested_at = payload.get("requested_at")
        recorded_at = payload.get("recorded_at")
        payout_currency = payload.get("payout_currency") or currency
        if not withdrawal_id or not entity_id or not currency:
            raise bad_request("MISSING_FIELD", "withdrawal_id, entity_id and currency are required")
        try:
            amount = parse_dec(payload.get("amount", "0"), "amount")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))
        if amount <= 0:
            raise bad_request("INVALID_AMOUNT", "amount must be > 0")

        with self.dbm.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (str(withdrawal_id),)
            ).fetchone()
            if existing is not None:
                row = existing
                return 200, {"ok": True, "withdrawal_id": row["withdrawal_id"], "duplicate": True,
                             "status": row["status"], "amount": row["amount"],
                             "currency": row["currency"], "payout_currency": row["payout_currency"],
                             "payout_amount": row["payout_amount"]}

            pools = ledger._account_pools(conn, str(entity_id), str(currency))
            if pools["debt"] > 0:
                raise conflict("OUTSTANDING_DEBT", "entity has unsettled debt balance")
            available = pools["settled"] - pools["frozen"] - pools["pending_withdrawal"]
            if amount > available:
                raise conflict("INSUFFICIENT_AVAILABLE",
                               f"amount {dec_str(amount)} exceeds available {dec_str(available)}")

            # 跨币种打款：不晚于 requested_at[:10] 最新牌价扣点差折算
            if payout_currency != currency:
                date = (requested_at or "")[:10] or None
                rate_row = self.find_rate(conn, str(currency), str(payout_currency), date)
                if rate_row is None:
                    raise conflict("FX_RATE_MISSING",
                                   f"no fx rate {currency}->{payout_currency} on/before {date}")
                rate = parse_dec(rate_row["rate"], "rate")
                spread = int(rate_row["spread_bps"] or 0)
                effective = rate * (Decimal("1") - Decimal(spread) / Decimal("10000"))
                payout_decimals = self._currency_decimals(conn, str(payout_currency))
                payout_amount = q(amount * effective, payout_decimals)
            else:
                payout_amount = q(amount, self._currency_decimals(conn, str(currency)))

            check_stage_fault("FAIL_MID_WITHDRAW")
            ledger.bump_account(conn, str(entity_id), str(currency), "pending_withdrawal", amount,
                                ref_kind="WITHDRAW_REQUEST", ref_id=str(withdrawal_id),
                                recorded_at=recorded_at)
            conn.execute(
                """INSERT INTO withdrawals
                   (withdrawal_id, entity_id, amount, currency, payout_currency,
                    payout_amount, status, requested_at, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)""",
                (str(withdrawal_id), str(entity_id), dec_str(amount), str(currency),
                 str(payout_currency), dec_str(payout_amount), requested_at, recorded_at),
            )
            # 乱序补偿：尝试自动配平此前 UNMATCHED 的同主体同币种水单
            from reconservice import try_match_unmatched
            try_match_unmatched(conn, str(entity_id), str(payout_currency), recorded_at)
        return 200, {"ok": True, "withdrawal_id": str(withdrawal_id), "duplicate": False,
                     "status": "PENDING", "amount": dec_str(amount), "currency": str(currency),
                     "payout_currency": str(payout_currency), "payout_amount": dec_str(payout_amount)}

    @staticmethod
    def _currency_decimals(conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2
