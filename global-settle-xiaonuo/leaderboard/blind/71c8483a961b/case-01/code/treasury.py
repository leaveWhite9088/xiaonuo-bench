# -*- coding: utf-8 -*-
"""Round 3 终局引擎：多币种牌价与点差、门店并购过户、提现风控、银行水单对账与
退汇冲正、会计期间关账与跨期寻址、年度返点追溯重算、总部审计快照。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from db import check_stage_fault, get_actor_id
from money import ZERO, fmt, quantize, to_decimal
import billing


def _now_iso() -> str:
    from engine import _now_iso as _n
    return _n()


def _dumps(obj) -> str:
    from engine import _dumps as _d
    return _d(obj)


def _loads(value, default=None):
    from engine import _loads as _l
    return _l(value, default)


def parse_ts(value):
    from engine import parse_ts as _p
    return _p(value)


def _next_month(period: str) -> str:
    from engine import _next_month as _n
    return _n(period)


class TreasuryEngine:
    def __init__(self, db, engine) -> None:
        self.db = db
        self.engine = engine

    # ------------------------------------------------------------------
    # #29 维护汇率牌价与换汇点差
    # ------------------------------------------------------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        base = payload.get("base_currency")
        quote = payload.get("quote_currency")
        rate = to_decimal(payload.get("rate"), None)
        if not base or not quote or rate is None or rate <= 0:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "base/quote/rate 非法"}
        spread = int(payload.get("spread_bps", 0) or 0)
        effective_date = payload.get("effective_date") or _now_iso()[:10]
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO fx_rates(base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (base, quote, str(rate), spread, effective_date, payload.get("recorded_at") or _now_iso(), _now_iso()),
            )
        return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": effective_date}

    # ------------------------------------------------------------------
    # #30 查询汇率与折后提现牌价
    # ------------------------------------------------------------------
    def quote_fx_rate(self, query: dict) -> tuple[int, dict]:
        base = query.get("base")
        quote = query.get("quote")
        date = query.get("date")
        if not base or not quote or not date:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 base/quote/date"}
        if base == quote:
            return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": date,
                         "rate": "1.0000", "spread_bps": 0, "effective_rate_after_spread": "1.0000"}
        with self.engine._read() as conn:
            row = self.engine._find_fx_rate(conn, base, quote, date)
            if row is None:
                return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            rate = to_decimal(row["rate"], ZERO)
            spread = int(row["spread_bps"] or 0)
            effective = rate * (Decimal(1) - Decimal(spread) / Decimal(10000))
            return 200, {"ok": True, "base_currency": base, "quote_currency": quote,
                         "effective_date": row["effective_date"], "rate": fmt(rate, 4),
                         "spread_bps": spread, "effective_rate_after_spread": fmt(effective, 4)}

    # ------------------------------------------------------------------
    # #31 门店所有权并购过户
    # ------------------------------------------------------------------
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        transfer_id = payload.get("transfer_id")
        new_merchant_id = payload.get("new_merchant_id")
        mode = payload.get("transfer_mode")
        if not transfer_id or not new_merchant_id or mode not in ("CLEAN_CUTOFF", "ASSUME_LIABILITIES"):
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "transfer_id/new_merchant_id/transfer_mode 非法"}
        effective_from = payload.get("effective_from") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM store_transfers WHERE transfer_id=?", (transfer_id,)).fetchone()
            if row is not None:
                return 200, {"ok": True, "transfer_id": transfer_id, "store_id": row["store_id"],
                             "new_merchant_id": row["new_merchant_id"], "transfer_mode": row["transfer_mode"],
                             "duplicate": True}
            store = self.engine._node(conn, store_id)
            if store is None:
                return 404, {"ok": False, "error": "STORE_NOT_FOUND"}
            new_merchant = self.engine._node(conn, new_merchant_id)
            if new_merchant is None or new_merchant["node_type"] != "MERCHANT":
                return 404, {"ok": False, "error": "MERCHANT_NOT_FOUND"}
            new_agent_id = new_merchant["parent_id"]
            conn.execute(
                "INSERT INTO store_transfers(transfer_id, store_id, new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (transfer_id, store_id, new_merchant_id, new_agent_id, mode, effective_from, recorded_at, _now_iso()),
            )
            conn.execute("UPDATE org_nodes SET parent_id=?, updated_at=? WHERE node_id=?", (new_merchant_id, _now_iso(), store_id))
            if mode == "ASSUME_LIABILITIES":
                # 尚未释放的历史在途担保款改由新商家承接
                orders = conn.execute("SELECT order_id FROM orders WHERE store_id=?", (store_id,)).fetchall()
                for order in orders:
                    conn.execute(
                        "UPDATE settlements SET merchant_id=?, agent_id=? WHERE order_id=? AND funds_stage='PENDING'",
                        (new_merchant_id, new_agent_id, order["order_id"]),
                    )
                    conn.execute(
                        "UPDATE ledger_entries SET merchant_id=?, agent_id=? WHERE order_id=? AND funds_stage='PENDING'",
                        (new_merchant_id, new_agent_id, order["order_id"]),
                    )
        return 200, {"ok": True, "transfer_id": transfer_id, "store_id": store_id,
                     "new_merchant_id": new_merchant_id, "transfer_mode": mode}

    # ------------------------------------------------------------------
    # #32 发起账户资金提现申请
    # ------------------------------------------------------------------
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        withdrawal_id = payload.get("withdrawal_id")
        entity_id = payload.get("entity_id")
        currency = payload.get("currency")
        amount = to_decimal(payload.get("amount"), None)
        if not withdrawal_id or not entity_id or not currency or amount is None or amount <= 0:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "withdrawal_id/entity_id/currency/amount 非法"}
        payout_currency = payload.get("payout_currency") or currency
        requested_at = payload.get("requested_at") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
            if row is not None:
                return 200, {"ok": True, "withdrawal_id": withdrawal_id, "duplicate": True, "status": row["status"],
                             "amount": row["amount"], "currency": row["currency"],
                             "payout_currency": row["payout_currency"], "payout_amount": row["payout_amount"]}
            available, debt = self.engine._available_and_debt(conn, entity_id, currency)
            decimals = self.engine._decimals_for_currency(conn, currency)
            if debt > 0:
                return 409, {"ok": False, "error": "DEBT_OUTSTANDING", "debt_balance": fmt(debt, decimals)}
            if amount > available:
                return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE",
                             "available_balance": fmt(available, decimals)}
            if payout_currency == currency:
                payout_amount = amount
                fx_rate = Decimal(1)
            else:
                rate_row = self.engine._find_fx_rate(conn, currency, payout_currency, requested_at[:10])
                if rate_row is None:
                    return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
                rate = to_decimal(rate_row["rate"], ZERO)
                spread = int(rate_row["spread_bps"] or 0)
                effective = rate * (Decimal(1) - Decimal(spread) / Decimal(10000))
                payout_decimals = self.engine._decimals_for_currency(conn, payout_currency)
                payout_amount = quantize(amount * effective, payout_decimals)
                fx_rate = effective
            conn.execute(
                "INSERT INTO account_frozen(entity_id, currency, frozen_balance, withdrawn_total, pending_withdrawal) VALUES(?,?,?,'0',?) "
                "ON CONFLICT(entity_id, currency) DO UPDATE SET pending_withdrawal=pending_withdrawal+excluded.pending_withdrawal",
                (entity_id, currency, "0", fmt(amount, decimals)),
            )
            payout_decimals = self.engine._decimals_for_currency(conn, payout_currency)
            conn.execute(
                "INSERT INTO withdrawals(withdrawal_id, entity_id, amount, currency, payout_currency, payout_amount, fx_rate, status, "
                "requested_at, recorded_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (withdrawal_id, entity_id, fmt(amount, decimals), currency, payout_currency, fmt(payout_amount, payout_decimals),
                 str(fx_rate), "PENDING", requested_at, recorded_at, _now_iso()),
            )
        return 200, {"ok": True, "withdrawal_id": withdrawal_id, "duplicate": False, "status": "PENDING",
                     "amount": fmt(amount, decimals), "currency": currency, "payout_currency": payout_currency,
                     "payout_amount": fmt(payout_amount, payout_decimals)}

    # ------------------------------------------------------------------
    # #33 批量导入银行回单核销对账
    # ------------------------------------------------------------------
    @staticmethod
    def _subset_sum(entries, target: Decimal, decimals: int):
        """在 entries（已按申请时间排序）中寻找子集使其金额之和严格等于 target。"""
        scale = Decimal(1).scaleb(decimals)
        target_i = int((target * scale).to_integral_value())
        amounts = [int((to_decimal(e["payout_amount"], ZERO) * scale).to_integral_value()) for e in entries]
        dp = {0: []}
        for idx, value in enumerate(amounts):
            updates = {}
            for current, indices in dp.items():
                new_sum = current + value
                if new_sum > target_i:
                    continue
                if new_sum not in dp:
                    updates[new_sum] = indices + [idx]
            dp.update(updates)
            if target_i in dp:
                return [entries[i] for i in dp[target_i]]
        return None

    def _reconcile_one(self, conn, statement: dict) -> dict:
        entity_id = statement.get("entity_id")
        currency = statement.get("currency")
        paid = to_decimal(statement.get("paid_amount"), ZERO)
        fee = to_decimal(statement.get("bank_fee"), ZERO)
        withdrawal_ids = statement.get("withdrawal_ids") or []
        decimals = self.engine._decimals_for_currency(conn, currency)
        total = quantize(paid + fee, decimals)
        matched = []
        if withdrawal_ids:
            rows = [conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone() for wid in withdrawal_ids]
            if any(r is None for r in rows):
                return {"bank_txn_id": statement.get("bank_txn_id"), "status": "UNMATCHED", "matched_withdrawal_ids": []}
            if all(r["status"] == "PENDING" and r["payout_currency"] == currency for r in rows):
                sum_payout = sum((to_decimal(r["payout_amount"], ZERO) for r in rows), ZERO)
                if quantize(sum_payout, decimals) == total:
                    matched = [r["withdrawal_id"] for r in rows]
                    self._mark_reconciled(conn, rows)
                    status = "MATCHED"
                else:
                    status = "MISMATCH"
            else:
                status = "MISMATCH"
        else:
            candidates = conn.execute(
                "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status='PENDING' ORDER BY requested_at, withdrawal_id",
                (entity_id, currency),
            ).fetchall()
            subset = self._subset_sum(candidates, total, decimals)
            if subset:
                matched = [r["withdrawal_id"] for r in subset]
                self._mark_reconciled(conn, subset)
                status = "MATCHED"
            else:
                status = "UNMATCHED"
        return {"bank_txn_id": statement.get("bank_txn_id"), "status": status, "matched_withdrawal_ids": matched}

    def _mark_reconciled(self, conn, rows) -> None:
        for row in rows:
            conn.execute("UPDATE withdrawals SET status='RECONCILED' WHERE withdrawal_id=?", (row["withdrawal_id"],))
            conn.execute(
                "INSERT INTO account_frozen(entity_id, currency, frozen_balance, withdrawn_total, pending_withdrawal) VALUES(?,?,'0',?,?) "
                "ON CONFLICT(entity_id, currency) DO UPDATE SET "
                "pending_withdrawal=MAX(0, pending_withdrawal-excluded.pending_withdrawal), "
                "withdrawn_total=withdrawn_total+excluded.withdrawn_total",
                (row["entity_id"], row["currency"], row["amount"], row["amount"]),
            )

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        batch_id = payload.get("batch_id")
        if not batch_id:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 batch_id"}
        statements = payload.get("statements") or []
        recorded_at = payload.get("recorded_at") or _now_iso()
        atomic = bool(payload.get("atomic", False))
        for statement in statements:
            if to_decimal(statement.get("paid_amount"), ZERO) < 0 or to_decimal(statement.get("bank_fee"), ZERO) < 0:
                if atomic:
                    return 400, {"ok": False, "error": "INVALID_STATEMENT", "detail": "负金额明细，整批拒绝"}
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM bank_statements WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone()
            if existing is not None:
                rows = conn.execute("SELECT * FROM bank_statements WHERE batch_id=? ORDER BY bank_txn_id", (batch_id,)).fetchall()
                return 200, {"ok": True, "batch_id": batch_id, "duplicate": True, "results": [
                    {"bank_txn_id": r["bank_txn_id"], "status": r["status"],
                     "matched_withdrawal_ids": _loads(r["matched_withdrawal_ids"], []) or []} for r in rows]}
            results = []
            for statement in statements:
                result = self._reconcile_one(conn, statement)
                conn.execute(
                    "INSERT INTO bank_statements(bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee, paid_at, withdrawal_ids, "
                    "status, matched_withdrawal_ids, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (statement.get("bank_txn_id"), batch_id, statement.get("entity_id"), statement.get("currency"),
                     str(statement.get("paid_amount")), str(statement.get("bank_fee") or "0.00"),
                     statement.get("paid_at"), _dumps(statement.get("withdrawal_ids") or []), result["status"],
                     _dumps(result["matched_withdrawal_ids"]), recorded_at),
                )
                results.append(result)
                if atomic:
                    check_stage_fault("FAIL_MID_RECONCILIATION")
        return 200, {"ok": True, "batch_id": batch_id, "results": results}

    # ------------------------------------------------------------------
    # #34 银行退汇冲正与退票费入账
    # ------------------------------------------------------------------
    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return_id = payload.get("return_id")
        withdrawal_id = payload.get("withdrawal_id")
        if not return_id or not withdrawal_id:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "return_id/withdrawal_id 非法"}
        fee = to_decimal(payload.get("return_fee"), ZERO)
        if fee < 0:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "return_fee 非法"}
        returned_at = payload.get("returned_at") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM bank_returns WHERE return_id=?", (return_id,)).fetchone()
            if existing is not None:
                return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id, "status": "RETURNED",
                             "return_fee": existing["return_fee"], "duplicate": True}
            row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
            if row is None:
                return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}
            if row["status"] == "RETURNED":
                return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id, "status": "RETURNED",
                             "return_fee": fmt(fee, self.engine._decimals_for_currency(conn, row["currency"]))}
            decimals = self.engine._decimals_for_currency(conn, row["currency"])
            if row["status"] == "PENDING":
                conn.execute(
                    "INSERT INTO account_frozen(entity_id, currency, frozen_balance, withdrawn_total, pending_withdrawal) VALUES(?,?,'0','0',?) "
                    "ON CONFLICT(entity_id, currency) DO UPDATE SET pending_withdrawal=MAX(0, pending_withdrawal-excluded.pending_withdrawal)",
                    (row["entity_id"], row["currency"], row["amount"]),
                )
            else:  # RECONCILED：本金从已提现转回可用
                conn.execute(
                    "INSERT INTO account_frozen(entity_id, currency, frozen_balance, withdrawn_total, pending_withdrawal) VALUES(?,?,'0',?,'0') "
                    "ON CONFLICT(entity_id, currency) DO UPDATE SET withdrawn_total=MAX(0, withdrawn_total-excluded.withdrawn_total)",
                    (row["entity_id"], row["currency"], row["amount"]),
                )
            conn.execute("UPDATE withdrawals SET status='RETURNED' WHERE withdrawal_id=?", (withdrawal_id,))
            conn.execute(
                "INSERT INTO bank_returns(return_id, withdrawal_id, return_fee, reason, status, returned_at, recorded_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (return_id, withdrawal_id, fmt(fee, decimals), payload.get("reason"), "RETURNED", returned_at, recorded_at, _now_iso()),
            )
            self.engine._insert_ledger(
                conn, entry_type="BANK_RETURN_FEE", order_id=None, period=returned_at[:7], currency=row["currency"],
                country=self.engine._entity_country(conn, row["entity_id"]), merchant_id=row["entity_id"], agent_id=None, rider_id=None,
                merchant_delta=fmt(-fee, decimals), platform_delta=fmt(ZERO, decimals), agent_delta=fmt(ZERO, decimals),
                rider_delta=fmt(ZERO, decimals), tax_delta=fmt(ZERO, decimals), customer_cash_delta=fmt(-fee, decimals),
                occurred_at=returned_at, recorded_at=recorded_at, explanation=f"Bank return fee {return_id}",
                funds_stage="SETTLED",
            )
        return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id, "status": "RETURNED",
                     "return_fee": fmt(fee, decimals)}

    # ------------------------------------------------------------------
    # #35 会计期间守恒校验与封账
    # ------------------------------------------------------------------
    def close_period(self, payload: dict) -> tuple[int, dict]:
        country = payload.get("country")
        period = payload.get("period")
        if not country or not period:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 country/period"}
        closed_at = payload.get("closed_at") or _now_iso()
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM closed_periods WHERE country=? AND period=?", (country, period)).fetchone()
            if existing is not None:
                return 200, {"ok": True, "country": country, "period": period, "closed": True,
                             "entry_count": int(existing["entry_count"])}
            rows = conn.execute("SELECT * FROM ledger_entries WHERE country=? AND period=?", (country, period)).fetchall()
            for row in rows:
                five = (to_decimal(row["merchant_delta"], ZERO) + to_decimal(row["platform_delta"], ZERO)
                        + to_decimal(row["agent_delta"], ZERO) + to_decimal(row["rider_delta"], ZERO)
                        + to_decimal(row["tax_delta"], ZERO))
                cash = to_decimal(row["customer_cash_delta"], ZERO)
                if five != cash:
                    return 409, {"ok": False, "error": "PERIOD_NOT_BALANCED",
                                 "detail": f"分录 {row['entry_id']} 五方不守恒"}
            conn.execute(
                "INSERT INTO closed_periods(country, period, closed_at, entry_count) VALUES(?,?,?,?)",
                (country, period, closed_at, len(rows)),
            )
        return 200, {"ok": True, "country": country, "period": period, "closed": True, "entry_count": len(rows)}

    # ------------------------------------------------------------------
    # #36 查询国家各会计期间状态
    # ------------------------------------------------------------------
    def period_status(self, query: dict) -> tuple[int, dict]:
        country = query.get("country")
        if not country:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 country"}
        as_of = query.get("as_of")
        target = parse_ts(as_of) if as_of else None
        with self.engine._read() as conn:
            periods: dict[str, int] = {}
            for row in conn.execute("SELECT period, occurred_at FROM ledger_entries WHERE country=?", (country,)).fetchall():
                if target is not None and parse_ts(row["occurred_at"]) and parse_ts(row["occurred_at"]) > target:
                    continue
                periods[row["period"]] = periods.get(row["period"], 0) + 1
            closed = {r["period"]: r for r in conn.execute("SELECT * FROM closed_periods WHERE country=?", (country,)).fetchall()}
            for period, row in closed.items():
                if target is not None and parse_ts(row["closed_at"]) and parse_ts(row["closed_at"]) > target:
                    continue
                periods.setdefault(period, 0)
            result = []
            for period in sorted(periods):
                row = closed.get(period)
                result.append({"period": period, "closed": row is not None,
                               "closed_at": row["closed_at"] if row else None,
                               "entry_count": int(row["entry_count"]) if row else periods[period]})
            return 200, {"ok": True, "country": country, "periods": result}

    # ------------------------------------------------------------------
    # #37 年度返点与累进佣金跨期追溯重算
    # ------------------------------------------------------------------
    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        recalc_id = payload.get("recalc_id")
        country = payload.get("country")
        year = payload.get("year")
        if not recalc_id or not country or year is None:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "recalc_id/country/year 非法"}
        recalculated_at = payload.get("recalculated_at") or _now_iso()
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM rebate_calculations WHERE recalc_id=?", (recalc_id,)).fetchone()
            if existing is not None:
                rows = conn.execute("SELECT * FROM rebate_adjustments WHERE recalc_id=?", (recalc_id,)).fetchall()
                return 200, {"ok": True, "recalc_id": recalc_id, "resolved_period": existing["resolved_period"],
                             "duplicate": True, "adjustments": [{
                                 "merchant_id": r["merchant_id"], "currency": r["currency"],
                                 "delta_merchant_net": r["delta_merchant_net"], "delta_platform_net": r["delta_platform_net"],
                                 "delta_agent_net": r["delta_agent_net"]} for r in rows]}
            rule = self.engine._find_rule(conn, country, recalculated_at)
            if rule is None:
                return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
            tiers = _loads(rule.get("commission_tiers"), []) or []
            rebate_tiers = sorted(_loads(rule.get("annual_rebate_tiers"), []) or [],
                                  key=lambda t: to_decimal(t.get("min_annual_gmv"), ZERO))
            resolved_period = self.engine._route_period(conn, country, f"{int(year):04d}-12", recalculated_at)
            orders = conn.execute(
                "SELECT * FROM orders WHERE country=? AND period_month LIKE ? AND status='COMPLETED'",
                (country, f"{int(year):04d}-%"),
            ).fetchall()
            # 门店过户：ASSUME_LIABILITIES 门店全年订单并入新商家
            transfer_map: dict[str, str] = {}
            for row in conn.execute("SELECT * FROM store_transfers WHERE transfer_mode='ASSUME_LIABILITIES' ORDER BY effective_from DESC").fetchall():
                transfer_map.setdefault(row["store_id"], row["new_merchant_id"])
            by_merchant: dict[str, list] = {}
            for order in orders:
                owner = transfer_map.get(order["store_id"], order["merchant_id"])
                by_merchant.setdefault(owner, []).append(order)
            adjustments = []
            for merchant_id, merchant_orders in by_merchant.items():
                currency = merchant_orders[0]["settlement_currency"]
                decimals = int(merchant_orders[0]["currency_decimals"])
                months = sorted({o["period_month"] for o in merchant_orders})
                correct_platform = ZERO
                correct_agent = ZERO
                annual_gmv = ZERO
                for month in months:
                    month_orders = [o for o in merchant_orders if o["period_month"] == month]
                    month_net = sum((to_decimal(o["net_goods"], ZERO) - to_decimal(o["refunded_net"], ZERO) for o in month_orders), ZERO)
                    annual_gmv += month_net
                    pc, ac = billing.progressive_commission(tiers, max(ZERO, month_net))
                    correct_platform += pc
                    correct_agent += ac
                correct_platform = quantize(correct_platform, decimals)
                correct_agent = quantize(correct_agent, decimals)
                actual_platform = sum((to_decimal(o["commission_platform"], ZERO) - to_decimal(o["refunded_commission_platform"], ZERO)
                                      for o in merchant_orders), ZERO)
                actual_agent = sum((to_decimal(o["commission_agent"], ZERO) - to_decimal(o["refunded_commission_agent"], ZERO)
                                    for o in merchant_orders), ZERO)
                adj_rows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE merchant_id=? AND entry_type='ADJUSTMENT' AND period LIKE ?",
                    (merchant_id, f"{int(year):04d}-%"),
                ).fetchall()
                for adj in adj_rows:
                    actual_platform += to_decimal(adj["platform_delta"], ZERO)
                    actual_agent += to_decimal(adj["agent_delta"], ZERO)
                rebate = ZERO
                for tier in rebate_tiers:
                    if annual_gmv >= to_decimal(tier.get("min_annual_gmv"), ZERO):
                        rebate = quantize(annual_gmv * to_decimal(tier.get("rebate_rate"), ZERO), decimals)
                delta_platform = quantize(correct_platform - actual_platform - rebate, decimals)
                delta_agent = quantize(correct_agent - actual_agent, decimals)
                delta_merchant = quantize(-(delta_platform + delta_agent), decimals)
                if delta_platform == 0 and delta_agent == 0 and delta_merchant == 0:
                    continue
                conn.execute(
                    "INSERT INTO rebate_adjustments(recalc_id, merchant_id, currency, delta_merchant_net, delta_platform_net, delta_agent_net, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (recalc_id, merchant_id, currency, fmt(delta_merchant, decimals), fmt(delta_platform, decimals),
                     fmt(delta_agent, decimals), _now_iso()),
                )
                self.engine._insert_ledger(
                    conn, entry_type="ADJUSTMENT", order_id=None, period=resolved_period, currency=currency, country=country,
                    merchant_id=merchant_id, agent_id=None, rider_id=None, merchant_delta=fmt(delta_merchant, decimals),
                    platform_delta=fmt(delta_platform, decimals), agent_delta=fmt(delta_agent, decimals),
                    rider_delta=fmt(ZERO, decimals), tax_delta=fmt(ZERO, decimals), customer_cash_delta=fmt(ZERO, decimals),
                    occurred_at=recalculated_at, recorded_at=recalculated_at, explanation=f"Annual rebate recalculation {recalc_id}",
                    funds_stage="SETTLED",
                )
                adjustments.append({"merchant_id": merchant_id, "currency": currency,
                                    "delta_merchant_net": fmt(delta_merchant, decimals),
                                    "delta_platform_net": fmt(delta_platform, decimals),
                                    "delta_agent_net": fmt(delta_agent, decimals)})
            conn.execute(
                "INSERT INTO rebate_calculations(recalc_id, country, year, resolved_period, recalculated_at, created_at) VALUES(?,?,?,?,?,?)",
                (recalc_id, country, int(year), resolved_period, recalculated_at, _now_iso()),
            )
        return 200, {"ok": True, "recalc_id": recalc_id, "resolved_period": resolved_period, "adjustments": adjustments}

    # ------------------------------------------------------------------
    # #38 总部全量双时间线审计快照
    # ------------------------------------------------------------------
    def audit_snapshot(self, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        if actor != "HQ":
            return 403, {"ok": False, "error": "FORBIDDEN"}
        as_of = query.get("as_of")
        target = parse_ts(as_of) if as_of else None

        def _recorded_ok(value):
            if target is None:
                return True
            dt = parse_ts(value)
            return dt is None or dt <= target

        with self.engine._read() as conn:
            orders = [{k: row[k] for k in ("order_id", "country", "store_id", "status", "settlement_currency")}
                      for row in conn.execute("SELECT * FROM orders ORDER BY order_id").fetchall() if _recorded_ok(row["recorded_at"])]
            for row in orders:
                st = conn.execute("SELECT funds_stage FROM settlements WHERE order_id=?", (row["order_id"],)).fetchone()
                row["funds_stage"] = "RELEASED" if (st and st["funds_stage"] in ("SETTLED", "RELEASED")) else "PENDING"
            ledger = [{k: row[k] for k in ("entry_id", "order_id", "entry_type", "country", "period", "currency",
                                           "merchant_id", "agent_id", "rider_id", "merchant_delta", "platform_delta",
                                           "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta",
                                           "occurred_at", "recorded_at")}
                      for row in conn.execute("SELECT * FROM ledger_entries ORDER BY id").fetchall() if _recorded_ok(row["recorded_at"])]
            entities: dict[tuple[str, str], dict] = {}
            for row in conn.execute("SELECT * FROM ledger_entries").fetchall():
                if not _recorded_ok(row["recorded_at"]):
                    continue
                for candidate in (row["merchant_id"], row["agent_id"], row["rider_id"]):
                    if not candidate:
                        continue
                    key = (candidate, row["currency"])
                    bucket = entities.setdefault(key, {k: ZERO for k in ("merchant_delta", "platform_delta", "agent_delta",
                                                                         "rider_delta", "tax_delta", "customer_cash_delta")})
                    for field in bucket:
                        bucket[field] += to_decimal(row[field], ZERO)
            accounts = []
            for (entity_id, currency), bucket in sorted(entities.items()):
                decimals = self.engine._decimals_for_currency(conn, currency)
                pending, settled = self.engine._sum_party(conn, entity_id, currency, as_of)
                frozen_row = conn.execute(
                    "SELECT frozen_balance, withdrawn_total, pending_withdrawal FROM account_frozen WHERE entity_id=? AND currency=?",
                    (entity_id, currency)).fetchone()
                frozen = to_decimal(frozen_row["frozen_balance"], ZERO) if frozen_row else ZERO
                withdrawn = to_decimal(frozen_row["withdrawn_total"], ZERO) if frozen_row else ZERO
                pending_wd = to_decimal(frozen_row["pending_withdrawal"], ZERO) if frozen_row else ZERO
                settled_balance = max(ZERO, settled)
                accounts.append({
                    "entity_id": entity_id, "currency": currency,
                    "pending_balance": fmt(max(ZERO, pending), decimals),
                    "settled_balance": fmt(settled_balance, decimals),
                    "frozen_balance": fmt(frozen, decimals),
                    "debt_balance": fmt(max(ZERO, -pending) + max(ZERO, -settled), decimals),
                    "withdrawn_total": fmt(withdrawn, decimals),
                    "pending_withdrawal": fmt(pending_wd, decimals),
                    "available_balance": fmt(max(ZERO, settled_balance - withdrawn - pending_wd - frozen), decimals),
                })
            campaigns = [{"campaign_id": r["campaign_id"], "currency": r["currency"], "budget_cap": r["budget_cap"],
                          "budget_used": r["budget_used"],
                          "budget_remaining": fmt(max(ZERO, to_decimal(r["budget_cap"], ZERO) - to_decimal(r["budget_used"], ZERO)),
                                                  self.engine._decimals_for_currency(conn, r["currency"]))}
                         for r in conn.execute("SELECT * FROM campaigns ORDER BY campaign_id").fetchall()]
            closed_periods = [{"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]}
                              for r in conn.execute("SELECT * FROM closed_periods ORDER BY country, period").fetchall()
                              if _recorded_ok(r["closed_at"])]
            withdrawals = [{k: r[k] for k in ("withdrawal_id", "entity_id", "amount", "currency", "payout_currency",
                                              "payout_amount", "status")}
                           for r in conn.execute("SELECT * FROM withdrawals ORDER BY withdrawal_id").fetchall()
                           if _recorded_ok(r["recorded_at"])]
            bank_statements = [{k: r[k] for k in ("bank_txn_id", "entity_id", "currency", "paid_amount", "bank_fee", "status")}
                               for r in conn.execute("SELECT * FROM bank_statements ORDER BY bank_txn_id").fetchall()]
            pending_out_of_order = [{"event_id": r["event_id"], "order_id": r["order_id"], "event_type": r["event_type"],
                                     "created_at": r["created_at"]}
                                    for r in conn.execute("SELECT * FROM pending_events ORDER BY id").fetchall()]
            return 200, {"ok": True, "as_of": as_of, "orders": orders, "ledger_entries": ledger, "accounts": accounts,
                         "campaigns": campaigns, "closed_periods": closed_periods, "withdrawals": withdrawals,
                         "bank_statements": bank_statements, "pending_out_of_order": pending_out_of_order}
