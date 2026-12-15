# -*- coding: utf-8 -*-
"""争议仲裁、增值服务费与穿仓欠款追偿。"""
from __future__ import annotations

from datetime import timedelta

from common import ApiError, loads, now_iso, parse_time, try_parse_time
from db import DatabaseManager
from money import AmountError, ZERO, dec, fmt, quant

VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


class RiskService:
    def __init__(self, db: DatabaseManager, accounts, orgs) -> None:
        self.db = db
        self.accounts = accounts
        self.orgs = orgs

    # ------------------------------------------------------------------ 争议
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        dispute_id = str(payload.get("dispute_id") or "").strip()
        order_id = str(payload.get("order_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        if not dispute_id or not order_id or not merchant_id or not currency:
            raise ApiError(400, "INVALID_ARGUMENT", "dispute_id/order_id/merchant_id/currency 必填")
        with self.db.transaction() as conn:
            decimals = self._decimals_conn(conn, currency)
            try:
                freeze = quant(dec(payload.get("freeze_amount"), "freeze_amount"), decimals)
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            if freeze < 0:
                raise ApiError(400, "INVALID_AMOUNT", "freeze_amount 不能为负")
            dup = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "dispute_id": dispute_id,
                             "status": dup["status"],
                             "frozen_amount": fmt(dec(dup["freeze_amount"]), 2)
                             if dup["status"] == "OPEN" else "0.00"}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
            if order["assume_merchant_id"] and order["assume_effective_from"] and str(payload.get("opened_at") or "") >= str(order["assume_effective_from"]):
                merchant_id = order["assume_merchant_id"]
            if freeze > 0:
                self.accounts._move_amount(conn, merchant_id, currency, "FROZEN", freeze, order_id,
                                           None, None, "DISPUTE_FREEZE",
                                           payload.get("opened_at"), payload.get("recorded_at"),
                                           "dispute freeze")
            conn.execute(
                "INSERT INTO disputes(dispute_id, order_id, merchant_id, currency, freeze_amount, reason, "
                "status, opened_at, recorded_at, created_at) VALUES(?,?,?,?,?,?,'OPEN',?,?,?)",
                (dispute_id, order_id, merchant_id, currency, str(freeze), payload.get("reason"),
                 payload.get("opened_at"), payload.get("recorded_at"), now_iso()),
            )
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "OPEN",
                     "frozen_amount": fmt(freeze, 2)}

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        verdict = str(payload.get("verdict") or "").strip().upper()
        if not event_id:
            raise ApiError(400, "INVALID_ARGUMENT", "event_id 必填")
        if verdict not in VERDICTS:
            raise ApiError(400, "INVALID_VERDICT", f"非法 verdict: {verdict}")
        with self.db.transaction() as conn:
            d = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if d is None:
                raise ApiError(404, "DISPUTE_NOT_FOUND", f"争议不存在: {dispute_id}")
            if d["status"] == "RESOLVED":
                if d["resolve_event_id"] == event_id:
                    return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED",
                                 "verdict": d["verdict"], "duplicate": True}
                raise ApiError(409, "ALREADY_RESOLVED", "争议已结案")
            decimals = self._decimals_conn(conn, d["currency"])
            freeze = dec(d["freeze_amount"])
            if freeze > 0:
                self.accounts._move_amount(conn, d["merchant_id"], d["currency"], "FROZEN", -freeze,
                                           d["order_id"], None, None, "DISPUTE_UNFREEZE",
                                           payload.get("occurred_at"), payload.get("recorded_at"),
                                           "dispute unfreeze")
            penalty = ZERO
            if verdict in ("MERCHANT_PENALTY", "SPLIT_LIABILITY"):
                try:
                    penalty = quant(dec(payload.get("penalty_total", "0"), "penalty_total"), decimals)
                except AmountError as e:
                    raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
                if penalty < 0:
                    raise ApiError(400, "INVALID_AMOUNT", "penalty_total 不能为负")
            if verdict == "MERCHANT_PENALTY" and penalty != 0:
                order = conn.execute("SELECT funds_stage, agent_id_at_occurrence, assume_agent_id, "
                                     "assume_effective_from FROM orders WHERE order_id=?",
                                     (d["order_id"],)).fetchone()
                event_at = str(payload.get("occurred_at") or now_iso())
                agent_id = _effective_agent(order, event_at) if order else None
                self.accounts.record_custom_entry(
                    conn, entry_type="DISPUTE_PENALTY", order_id=d["order_id"], currency=d["currency"],
                    decimals=decimals, occurred_at=event_at,
                    recorded_at=str(payload.get("recorded_at") or now_iso()),
                    explanation="Dispute penalty (merchant liable)",
                    merchant_id=d["merchant_id"], agent_id=agent_id, merchant_delta=-penalty,
                    platform_delta=penalty, customer_cash_delta=ZERO,
                    extra={"dispute_id": dispute_id, "verdict": verdict},
                    order_funds_stage=(order["funds_stage"] if order else None),
                )
            elif verdict == "SPLIT_LIABILITY" and penalty != 0:
                try:
                    ratio = dec(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
                except AmountError as e:
                    raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
                if ratio < 0 or ratio > 1:
                    raise ApiError(400, "INVALID_RATIO", "merchant_penalty_ratio 必须在 [0,1]")
                merchant_part = quant(penalty * ratio, decimals)
                agent_part = quant(penalty - merchant_part, decimals)
                order = conn.execute("SELECT funds_stage, agent_id_at_occurrence, assume_agent_id, "
                                     "assume_effective_from FROM orders WHERE order_id=?",
                                     (d["order_id"],)).fetchone()
                event_at = str(payload.get("occurred_at") or now_iso())
                agent_id = _effective_agent(order, event_at) if order else None
                self.accounts.record_custom_entry(
                    conn, entry_type="DISPUTE_PENALTY", order_id=d["order_id"], currency=d["currency"],
                    decimals=decimals, occurred_at=event_at,
                    recorded_at=str(payload.get("recorded_at") or now_iso()),
                    explanation="Dispute penalty (split liability)",
                    merchant_id=d["merchant_id"], merchant_delta=-merchant_part,
                    agent_id=agent_id,
                    platform_delta=penalty, agent_delta=-agent_part, customer_cash_delta=ZERO,
                    extra={"dispute_id": dispute_id, "verdict": verdict},
                    order_funds_stage=(order["funds_stage"] if order else None),
                )
            conn.execute(
                "UPDATE disputes SET status='RESOLVED', verdict=?, penalty_total=?, "
                "merchant_penalty_ratio=?, resolved_at=?, recorded_at=?, resolve_event_id=? "
                "WHERE dispute_id=?",
                (verdict, str(penalty), payload.get("merchant_penalty_ratio"),
                 payload.get("occurred_at"), payload.get("recorded_at"), event_id, dispute_id),
            )
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        from db import get_actor_id
        actor = get_actor_id()
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            d = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if d is None:
                raise ApiError(404, "DISPUTE_NOT_FOUND", f"争议不存在: {dispute_id}")
            if not self.orgs.can_view_entity_conn(conn, actor, d["merchant_id"]):
                raise ApiError(403, "FORBIDDEN")
            status, verdict, frozen, penalty = d["status"], d["verdict"], d["freeze_amount"], d["penalty_total"]
            if as_of:
                cutoff = try_parse_time(as_of)
                resolved = try_parse_time(d["resolved_at"]) if d["resolved_at"] else None
                if status == "RESOLVED" and (cutoff is None or resolved is None or resolved > cutoff):
                    status, verdict, frozen, penalty = "OPEN", None, d["freeze_amount"], None
            decimals = self._decimals_conn(conn, d["currency"])
            return 200, {
                "ok": True, "dispute_id": dispute_id, "order_id": d["order_id"],
                "merchant_id": d["merchant_id"], "currency": d["currency"],
                "status": status, "verdict": verdict,
                "frozen_amount": fmt(dec(frozen or "0"), decimals),
                "penalty_total": fmt(dec(penalty), decimals) if penalty else None,
            }

    # ------------------------------------------------------------------ 增值服务费
    def value_added_charge(self, payload: dict) -> tuple[int, dict]:
        charge_id = str(payload.get("charge_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        if not charge_id or not merchant_id or not currency:
            raise ApiError(400, "INVALID_ARGUMENT", "charge_id/merchant_id/currency 必填")
        with self.db.transaction() as conn:
            decimals = self._decimals_conn(conn, currency)
            try:
                ex_tax = quant(dec(payload.get("amount_ex_tax"), "amount_ex_tax"), decimals)
                rate = dec(payload.get("tax_rate", "0"), "tax_rate")
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            if ex_tax < 0 or rate < 0:
                raise ApiError(400, "INVALID_AMOUNT", "金额/税率不能为负")
            tax = quant(ex_tax * rate, decimals)
            total = quant(ex_tax + tax, decimals)
            dup = conn.execute("SELECT * FROM value_added_charges WHERE charge_id=?", (charge_id,)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "charge_id": charge_id,
                             "total_charged": dup["total_charged"], "debt_incurred": "0.00"}
            occurred = str(payload.get("occurred_at") or now_iso())
            recorded = str(payload.get("recorded_at") or now_iso())
            _entry, debts = self.accounts.record_custom_entry(
                conn, entry_type="VALUE_ADDED", order_id=None, currency=currency, decimals=decimals,
                occurred_at=occurred, recorded_at=recorded,
                explanation=f"Value-added service charge ({payload.get('service_type')})",
                merchant_id=merchant_id, merchant_delta=-total, platform_delta=ex_tax,
                tax_delta=tax, customer_cash_delta=ZERO,
                extra={"charge_id": charge_id, "service_type": payload.get("service_type")},
                order_funds_stage=None,
            )
            debt = debts.get(merchant_id, ZERO)
            conn.execute(
                "INSERT INTO value_added_charges(charge_id, merchant_id, country, currency, service_type, "
                "amount_ex_tax, tax_rate, tax_amount, total_charged, occurred_at, recorded_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (charge_id, merchant_id, payload.get("country"), currency, payload.get("service_type"),
                 str(ex_tax), str(rate), str(tax), str(total), occurred, recorded, now_iso()),
            )
        return 200, {"ok": True, "charge_id": charge_id, "total_charged": fmt(total, decimals),
                     "debt_incurred": fmt(debt, decimals)}

    # ------------------------------------------------------------------ 欠款追偿
    def clawback(self, payload: dict) -> tuple[int, dict]:
        clawback_id = str(payload.get("clawback_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        recorded_at = str(payload.get("recorded_at") or now_iso())
        if not clawback_id or not merchant_id or not currency:
            raise ApiError(400, "INVALID_ARGUMENT", "clawback_id/merchant_id/currency 必填")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM debt_clawbacks WHERE clawback_id=?", (clawback_id,)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                             "recovered_amount": dup["recovered_amount"],
                             "remaining_debt": dup["remaining_debt"]}
            before = self._debt(conn, merchant_id, currency)
            # 提前结转该商家已满担保期的待结算款
            orders = conn.execute(
                "SELECT * FROM orders WHERE merchant_id_at_occurrence=? AND settlement_currency=? "
                "AND funds_stage='PENDING' ORDER BY business_time, order_id",
                (merchant_id, currency),
            ).fetchall()
            until = parse_time(recorded_at)
            for order in orders:
                bt = try_parse_time(order["business_time"])
                if bt is None:
                    continue
                delay = int(order["settlement_delay_days"] or 0)
                if bt + timedelta(days=delay) > until:
                    continue
                pending = self.accounts._order_pending(conn, merchant_id, currency, order["order_id"])
                if pending > 0:
                    self.accounts._move_amount(conn, merchant_id, currency, "PENDING", -pending,
                                               order["order_id"], None, clawback_id,
                                               "CLAWBACK_RELEASE", order["business_time"], recorded_at,
                                               "clawback settle pending")
                    self.accounts._move_amount(conn, merchant_id, currency, "SETTLED", pending,
                                               order["order_id"], None, clawback_id,
                                               "CLAWBACK_RELEASE", order["business_time"], recorded_at,
                                               "clawback settle pending")
            self.accounts.repay_debt(conn, merchant_id, currency, recorded_at)
            after = self._debt(conn, merchant_id, currency)
            recovered = before - after
            if recovered < 0:
                recovered = ZERO
            decimals = self._decimals_conn(conn, currency)
            conn.execute(
                "INSERT INTO debt_clawbacks(clawback_id, merchant_id, currency, recovered_amount, "
                "remaining_debt, recorded_at, created_at) VALUES(?,?,?,?,?,?,?)",
                (clawback_id, merchant_id, currency, fmt(recovered, decimals),
                 fmt(after, decimals), recorded_at, now_iso()),
            )
        return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                     "recovered_amount": fmt(recovered, decimals), "remaining_debt": fmt(after, decimals)}

    def _debt(self, conn, merchant_id: str, currency: str):
        row = conn.execute(
            "SELECT debt_balance FROM accounts WHERE entity_id=? AND currency=?", (merchant_id, currency)
        ).fetchone()
        return dec(row["debt_balance"]) if row else ZERO

    def _decimals(self, currency: str) -> int:
        with self.db.transaction(immediate=False) as conn:
            return self._decimals_conn(conn, currency)

    def _decimals_conn(self, conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency=? "
            "ORDER BY effective_from DESC, published_at DESC LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2


def _effective_agent(order, event_at: str):
    if order is None:
        return None
    assume = order["assume_agent_id"] if "assume_agent_id" in order.keys() else None
    eff = order["assume_effective_from"] if "assume_effective_from" in order.keys() else None
    if assume and eff and str(event_at) >= str(eff):
        return assume
    return order["agent_id_at_occurrence"]
