# -*- coding: utf-8 -*-
"""提现风控、银行水单自动对账与退汇冲正。"""
from __future__ import annotations

from common import ApiError, dumps, loads, now_iso, parse_time
from db import DatabaseManager, check_stage_fault
from fx import FXService, apply_spread
from money import AmountError, ZERO, dec, fmt as money_fmt, quant, to_minor


class TreasuryService:
    def __init__(self, db: DatabaseManager, accounts, orgs, fx: FXService) -> None:
        self.db = db
        self.accounts = accounts
        self.orgs = orgs
        self.fx = fx

    # ------------------------------------------------------------------ 提现
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        entity_id = str(payload.get("entity_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        if not withdrawal_id or not entity_id or not currency:
            raise ApiError(400, "INVALID_ARGUMENT", "withdrawal_id/entity_id/currency 必填")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
            if dup is not None:
                return 200, self._withdrawal_response(dup, duplicate=True)
            decimals = self.fx.currency_decimals(conn, currency)
            try:
                amount = quant(dec(payload.get("amount"), "amount"), decimals)
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            if amount <= 0:
                raise ApiError(400, "INVALID_AMOUNT", "amount 必须为正")
            row = conn.execute(
                "SELECT * FROM accounts WHERE entity_id=? AND currency=?", (entity_id, currency)
            ).fetchone()
            debt = dec(row["debt_balance"]) if row else ZERO
            settled = dec(row["settled_balance"]) if row else ZERO
            frozen = dec(row["frozen_balance"]) if row else ZERO
            pending_wd = dec(row["pending_withdrawal"]) if row else ZERO
            if debt > 0:
                raise ApiError(409, "DEBT_OUTSTANDING", "存在未结清穿仓欠款，禁止提现")
            available = settled - frozen - pending_wd
            if available < 0:
                available = ZERO
            if amount > available:
                raise ApiError(409, "INSUFFICIENT_AVAILABLE",
                               f"申请 {amount} 超过可用余额 {available}")
            payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
            requested_at = str(payload.get("requested_at") or now_iso())
            recorded_at = str(payload.get("recorded_at") or now_iso())
            if payout_currency == currency:
                payout_amount = amount
            else:
                fx_row = self.fx.get_rate_conn(conn, currency, payout_currency, requested_at[:10],
                                               as_of=recorded_at)
                if fx_row is None:
                    raise ApiError(404, "FX_RATE_NOT_FOUND",
                                   f"{currency}/{payout_currency} 无可用牌价")
                effective = apply_spread(fx_row["rate"], int(fx_row["spread_bps"] or 0))
                payout_decimals = self.fx.currency_decimals(conn, payout_currency)
                payout_amount = quant(amount * effective, payout_decimals)
            check_stage_fault("FAIL_MID_WITHDRAWAL")
            conn.execute(
                "INSERT INTO withdrawals(withdrawal_id, event_id, entity_id, currency, amount, status, "
                "created_at, payout_currency, payout_amount, requested_at, recorded_at) "
                "VALUES(?,?,?,?,?,'PENDING',?,?,?,?,?)",
                (withdrawal_id, withdrawal_id, entity_id, currency, str(amount), now_iso(),
                 payout_currency, str(payout_amount), requested_at, recorded_at),
            )
            self.accounts._move_amount(conn, entity_id, currency, "PENDING_WITHDRAWAL", amount,
                                       None, None, None, "WITHDRAWAL_REQUEST",
                                       requested_at, recorded_at, "withdrawal pending")
            # 新提现单可能补全此前 UNMATCHED 的水单
            self._retry_unmatched(conn, entity_id, payout_currency, recorded_at)
            w = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
            return 200, self._withdrawal_response(w, duplicate=False)

    def _withdrawal_response(self, row, duplicate: bool) -> dict:
        return {"ok": True, "withdrawal_id": row["withdrawal_id"], "duplicate": duplicate,
                "status": row["status"], "amount": row["amount"], "currency": row["currency"],
                "payout_currency": row["payout_currency"] or row["currency"],
                "payout_amount": row["payout_amount"] or row["amount"]}

    # ------------------------------------------------------------------ 银行水单
    def bank_statements(self, payload: dict) -> tuple[int, dict]:
        batch_id = str(payload.get("batch_id") or "").strip()
        if not batch_id:
            raise ApiError(400, "INVALID_ARGUMENT", "batch_id 必填")
        statements = payload.get("statements")
        if not isinstance(statements, list) or not statements:
            raise ApiError(400, "INVALID_ARGUMENT", "statements 必须是非空数组")
        atomic = bool(payload.get("atomic", True))
        recorded_at = str(payload.get("recorded_at") or now_iso())
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM bank_batches WHERE batch_id=?", (batch_id,)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "batch_id": batch_id, "results": loads(dup["results"], [])}
            # 先整批校验，atomic 模式下任何非法明细整批拒绝且零副作用
            normalized = []
            for idx, st in enumerate(statements):
                if not isinstance(st, dict):
                    raise ApiError(400, "INVALID_STATEMENT", f"statements[{idx}] 必须是对象")
                bank_txn_id = str(st.get("bank_txn_id") or "").strip()
                entity_id = str(st.get("entity_id") or "").strip()
                currency = str(st.get("currency") or "").strip().upper()
                if not bank_txn_id or not entity_id or not currency:
                    raise ApiError(400, "INVALID_STATEMENT",
                                   f"statements[{idx}] 缺少 bank_txn_id/entity_id/currency")
                try:
                    paid = quant(dec(st.get("paid_amount"), "paid_amount"),
                                 self.fx.currency_decimals(conn, currency))
                    fee = quant(dec(st.get("bank_fee", "0") or "0", "bank_fee"),
                                self.fx.currency_decimals(conn, currency))
                except AmountError as e:
                    raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
                if paid < 0 or fee < 0:
                    raise ApiError(400, "INVALID_AMOUNT", f"statements[{idx}] 金额不能为负")
                ids = st.get("withdrawal_ids") or []
                if not isinstance(ids, list):
                    raise ApiError(400, "INVALID_STATEMENT", "withdrawal_ids 必须是数组")
                normalized.append({
                    "bank_txn_id": bank_txn_id, "entity_id": entity_id, "currency": currency,
                    "paid_amount": paid, "bank_fee": fee, "paid_at": st.get("paid_at"),
                    "withdrawal_ids": [str(x).strip() for x in ids if str(x).strip()],
                })
            check_stage_fault("FAIL_MID_BANK_MATCH")
            results = []
            for st in normalized:
                existing = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?",
                                        (st["bank_txn_id"],)).fetchone()
                if existing is not None:
                    results.append({"bank_txn_id": existing["bank_txn_id"], "status": existing["status"],
                                    "matched_withdrawal_ids": loads(existing["matched_ids"], [])})
                    continue
                status, matched = self._try_match(
                    conn, st["entity_id"], st["currency"], st["paid_amount"], st["bank_fee"],
                    st["withdrawal_ids"], recorded_at)
                conn.execute(
                    "INSERT INTO bank_statements(batch_id, bank_txn_id, entity_id, currency, paid_amount, "
                    "bank_fee, paid_at, requested_ids, status, matched_ids, recorded_at, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (batch_id, st["bank_txn_id"], st["entity_id"], st["currency"],
                     str(st["paid_amount"]), str(st["bank_fee"]), st["paid_at"],
                     dumps(st["withdrawal_ids"]), status, dumps(matched), recorded_at, now_iso()),
                )
                results.append({"bank_txn_id": st["bank_txn_id"], "status": status,
                                "matched_withdrawal_ids": matched})
            conn.execute(
                "INSERT INTO bank_batches(batch_id, atomic, recorded_at, results, created_at) "
                "VALUES(?,?,?,?,?)",
                (batch_id, 1 if atomic else 0, recorded_at, dumps(results), now_iso()),
            )
        return 200, {"ok": True, "batch_id": batch_id, "results": results}

    def _try_match(self, conn, entity_id: str, currency: str, paid, fee, requested_ids, recorded_at: str):
        target = quant(dec(paid) + dec(fee), self.fx.currency_decimals(conn, currency))
        if requested_ids:
            rows = []
            for wid in requested_ids:
                w = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
                if w is None:
                    return "UNMATCHED", []
                rows.append(w)
            if any(w["status"] != "PENDING" for w in rows):
                return "MISMATCH", []
            if any(w["entity_id"] != entity_id or (w["payout_currency"] or w["currency"]) != currency
                   for w in rows):
                return "MISMATCH", []
            total = sum((dec(w["payout_amount"]) for w in rows), ZERO)
            if quant(total, self.fx.currency_decimals(conn, currency)) == target:
                self._reconcile(conn, rows, recorded_at)
                return "MATCHED", [w["withdrawal_id"] for w in rows]
            return "MISMATCH", []
        candidates = conn.execute(
            "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status='PENDING' "
            "ORDER BY requested_at, created_at, withdrawal_id", (entity_id, currency)
        ).fetchall()
        decimals = self.fx.currency_decimals(conn, currency)
        target_minor = to_minor(target, decimals)
        reachable: dict[int, list] = {0: []}
        for w in candidates:
            amt = to_minor(dec(w["payout_amount"]), decimals)
            if amt <= 0:
                continue
            snapshot = list(reachable.items())
            for total, combo in snapshot:
                new_total = total + amt
                if new_total <= target_minor and new_total not in reachable:
                    reachable[new_total] = combo + [w]
            if target_minor in reachable:
                break
        if target_minor not in reachable or not reachable[target_minor]:
            return "UNMATCHED", []
        rows = reachable[target_minor]
        self._reconcile(conn, rows, recorded_at)
        return "MATCHED", [w["withdrawal_id"] for w in rows]

    def _reconcile(self, conn, rows, recorded_at: str) -> None:
        for w in rows:
            amount = dec(w["amount"])
            self.accounts._move_amount(conn, w["entity_id"], w["currency"], "PENDING_WITHDRAWAL",
                                       -amount, None, None, None, "WITHDRAWAL_RECONCILE",
                                       w["requested_at"], recorded_at, "withdrawal principal released")
            self.accounts._move_amount(conn, w["entity_id"], w["currency"], "SETTLED",
                                       -amount, None, None, None, "WITHDRAWAL_RECONCILE",
                                       w["requested_at"], recorded_at, "withdrawal principal paid out")
            self.accounts._move_amount(conn, w["entity_id"], w["currency"], "WITHDRAWN",
                                       amount, None, None, None, "WITHDRAWAL_RECONCILE",
                                       w["requested_at"], recorded_at, "withdrawal completed")
            conn.execute(
                "UPDATE withdrawals SET status='RECONCILED', completed_at=?, bank_txn_id=? "
                "WHERE withdrawal_id=?",
                (recorded_at, w["bank_txn_id"] if "bank_txn_id" in w.keys() else None, w["withdrawal_id"]),
            )

    def _retry_unmatched(self, conn, entity_id: str, payout_currency: str, recorded_at: str) -> None:
        rows = conn.execute(
            "SELECT * FROM bank_statements WHERE entity_id=? AND currency=? AND status='UNMATCHED' "
            "ORDER BY id", (entity_id, payout_currency)
        ).fetchall()
        for st in rows:
            ids = loads(st["requested_ids"], []) or []
            status, matched = self._try_match(
                conn, st["entity_id"], st["currency"], dec(st["paid_amount"]), dec(st["bank_fee"]),
                ids, recorded_at)
            if status == "MATCHED":
                conn.execute("UPDATE bank_statements SET status='MATCHED', matched_ids=? WHERE id=?",
                             (dumps(matched), st["id"]))

    # ------------------------------------------------------------------ 退汇
    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return_id = str(payload.get("return_id") or "").strip()
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        if not return_id or not withdrawal_id:
            raise ApiError(400, "INVALID_ARGUMENT", "return_id/withdrawal_id 必填")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM bank_returns WHERE return_id=?", (return_id,)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                             "status": "RETURNED", "return_fee": dup["return_fee"]}
            w = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
            if w is None:
                raise ApiError(404, "WITHDRAWAL_NOT_FOUND", f"提现单不存在: {withdrawal_id}")
            decimals = self.fx.currency_decimals(conn, w["currency"])
            try:
                fee = quant(dec(payload.get("return_fee", "0"), "return_fee"), decimals)
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            if fee < 0:
                raise ApiError(400, "INVALID_AMOUNT", "return_fee 不能为负")
            amount = dec(w["amount"])
            check_stage_fault("FAIL_MID_BANK_RETURN")
            if w["status"] == "PENDING":
                # 仅解除提现冻结；本金本来就还在 settled_balance 中
                self.accounts._move_amount(conn, w["entity_id"], w["currency"], "PENDING_WITHDRAWAL",
                                           -amount, None, None, None, "BANK_RETURN",
                                           payload.get("returned_at"), payload.get("recorded_at"),
                                           "withdrawal reservation released")
            elif w["status"] == "RECONCILED":
                self.accounts._move_amount(conn, w["entity_id"], w["currency"], "WITHDRAWN", -amount,
                                           None, None, None, "BANK_RETURN",
                                           payload.get("returned_at"), payload.get("recorded_at"),
                                           "withdrawal principal returned")
                self.accounts._move_amount(conn, w["entity_id"], w["currency"], "SETTLED", amount,
                                           None, None, None, "BANK_RETURN",
                                           payload.get("returned_at"), payload.get("recorded_at"),
                                           "withdrawal principal returned")
            elif w["status"] != "RETURNED":
                raise ApiError(409, "INVALID_WITHDRAWAL_STATUS", f"提现单状态 {w['status']} 不可退汇")
            conn.execute(
                "UPDATE withdrawals SET status='RETURNED', return_id=?, recorded_at=? WHERE withdrawal_id=?",
                (return_id, payload.get("recorded_at"), withdrawal_id),
            )
            # 退汇手续费总账：主体记 -fee，外部资金流记 -fee
            entity_field = self._entity_delta_field(conn, w["entity_id"])
            kwargs = {entity_field: -fee} if entity_field else {}
            entity_country = self._entity_country(conn, w["entity_id"])
            self.accounts.record_custom_entry(
                conn, entry_type="BANK_RETURN_FEE", order_id=None, currency=w["currency"],
                country=entity_country,
                decimals=decimals, occurred_at=str(payload.get("returned_at") or now_iso()),
                recorded_at=str(payload.get("recorded_at") or now_iso()),
                explanation=f"Bank return fee ({payload.get('reason') or ''})",
                merchant_id=w["entity_id"] if entity_field == "merchant_delta" else None,
                agent_id=w["entity_id"] if entity_field == "agent_delta" else None,
                rider_id=w["entity_id"] if entity_field == "rider_delta" else None,
                customer_cash_delta=-fee, extra={"return_id": return_id, "withdrawal_id": withdrawal_id},
                **kwargs,
            )
            conn.execute(
                "INSERT INTO bank_returns(return_id, withdrawal_id, return_fee, reason, returned_at, "
                "recorded_at, status, created_at) VALUES(?,?,?,?,?,?,'RETURNED',?)",
                (return_id, withdrawal_id, str(fee), payload.get("reason"),
                 payload.get("returned_at"), payload.get("recorded_at"), now_iso()),
            )
        return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                     "status": "RETURNED", "return_fee": money_fmt(fee, decimals)}

    def _entity_country(self, conn, entity_id: str) -> str | None:
        row = conn.execute(
            "SELECT country FROM org_changes WHERE node_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row is not None:
            return row["country"]
        rider = conn.execute(
            "SELECT agent_id FROM riders WHERE rider_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if rider is not None:
            agent = conn.execute(
                "SELECT country FROM org_changes WHERE node_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
                (rider["agent_id"],),
            ).fetchone()
            return agent["country"] if agent else None
        return None

    def _entity_delta_field(self, conn, entity_id: str) -> str | None:
        row = conn.execute(
            "SELECT node_type FROM org_changes WHERE node_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row is not None:
            if row["node_type"] == "AGENT":
                return "agent_delta"
            if row["node_type"] in ("MERCHANT", "STORE"):
                return "merchant_delta"
        rider = conn.execute("SELECT 1 FROM riders WHERE rider_id=? LIMIT 1", (entity_id,)).fetchone()
        if rider is not None:
            return "rider_delta"
        return "merchant_delta"
