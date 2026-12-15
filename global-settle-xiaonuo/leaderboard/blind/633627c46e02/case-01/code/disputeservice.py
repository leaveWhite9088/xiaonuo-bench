# -*- coding: utf-8 -*-
"""风控域服务（#20–#24）：争议冻结与仲裁、增值服务扣费、穿仓欠款主动追偿。

闭环铁律：仲裁罚没与增值扣费全部写总账分录（严禁只改账户不写账）；
商家扣款穿仓自动入 debt_balance，available_balance 永不为负。
"""
from __future__ import annotations

import json
from decimal import Decimal

from db import DatabaseManager, check_stage_fault, get_actor_id
from errors import bad_request, conflict, forbidden, not_found
from money import ZERO, dec_str, fmt, parse_dec, q
from timeutil import plus_days, ts
import ledger

VERDICTS = ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY")


class DisputeService:
    def __init__(self, dbm: DatabaseManager, org, rules) -> None:
        self.dbm = dbm
        self.org = org
        self.rules = rules

    # ---------------- #20 立案发起投诉争议冻结 ----------------
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        dispute_id = payload.get("dispute_id")
        merchant_id = payload.get("merchant_id")
        currency = payload.get("currency")
        if not dispute_id:
            raise bad_request("MISSING_FIELD", "missing field: dispute_id")
        if not merchant_id or not currency:
            raise bad_request("MISSING_FIELD", "merchant_id and currency are required")
        try:
            freeze_amount = q(parse_dec(payload.get("freeze_amount", "0"), "freeze_amount"), 2)
            if freeze_amount < 0:
                raise ValueError("freeze_amount must be >= 0")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))

        with self.dbm.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM disputes WHERE dispute_id = ?", (str(dispute_id),)
            ).fetchone()
            if existing is not None:
                return 200, {"ok": True, "dispute_id": str(dispute_id), "status": existing["status"],
                             "frozen_amount": existing["freeze_amount"], "duplicate": True}
            # ASSUME 过户生效后针对历史老订单的新争议，责任商家重定向为新商家
            merchant_target = str(merchant_id)
            if payload.get("order_id"):
                order = conn.execute(
                    "SELECT store_id FROM orders WHERE order_id = ?", (payload["order_id"],)
                ).fetchone()
                if order is not None:
                    from orderservice import liable_parties_for_store
                    liable_m, _ = liable_parties_for_store(conn, self.org, order["store_id"],
                                                          payload.get("opened_at"))
                    if liable_m:
                        merchant_target = liable_m
            # 冻结挂到商家账户（可超额挂冻：frozen 允许超过 settled）
            ledger.bump_account(conn, merchant_target, str(currency), "frozen", freeze_amount,
                                order_id=payload.get("order_id"), ref_kind="DISPUTE_FREEZE",
                                ref_id=str(dispute_id), recorded_at=payload.get("recorded_at"))
            conn.execute(
                """INSERT INTO disputes(dispute_id, order_id, merchant_id, currency,
                   freeze_amount, reason, status, opened_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)""",
                (str(dispute_id), payload.get("order_id"), merchant_target, str(currency),
                 dec_str(freeze_amount), payload.get("reason"), payload.get("opened_at")),
            )
        return 200, {"ok": True, "dispute_id": str(dispute_id), "status": "OPEN",
                     "frozen_amount": dec_str(freeze_amount)}

    # ---------------- #21 仲裁结案与责任扣罚 ----------------
    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        event_id = payload.get("event_id")
        verdict = payload.get("verdict")
        if not event_id:
            raise bad_request("MISSING_FIELD", "missing field: event_id")
        if verdict not in VERDICTS:
            raise bad_request("INVALID_VERDICT", f"verdict must be one of {VERDICTS}")

        with self.dbm.transaction() as conn:
            dup = conn.execute(
                "SELECT result_json FROM processed_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if dup is not None:
                body = json.loads(dup["result_json"])
                body["duplicate"] = True
                return 200, body

            row = conn.execute(
                "SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)
            ).fetchone()
            if row is None:
                raise not_found("DISPUTE_NOT_FOUND")
            if row["status"] == "RESOLVED":
                raise conflict("DISPUTE_ALREADY_RESOLVED")

            dispute = dict(row)
            merchant_id = dispute["merchant_id"]
            currency = dispute["currency"]
            freeze = parse_dec(dispute["freeze_amount"], "freeze_amount")
            occurred_at = payload.get("occurred_at")
            recorded_at = payload.get("recorded_at")

            try:
                penalty = q(parse_dec(payload.get("penalty_total", "0"), "penalty_total"), 2)
                ratio = parse_dec(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
            except (ValueError, ArithmeticError) as e:
                raise bad_request("INVALID_AMOUNT", str(e))

            check_stage_fault("FAIL_MID_DISPUTE_RESOLVE")
            # 全额解除该争议冻结
            if freeze > 0:
                ledger.bump_account(conn, merchant_id, currency, "frozen", -freeze,
                                    order_id=dispute["order_id"], ref_kind="DISPUTE_UNFREEZE",
                                    ref_id=dispute_id, recorded_at=recorded_at)

            if verdict == "MERCHANT_PENALTY":
                if penalty <= 0:
                    raise bad_request("INVALID_PENALTY", "penalty_total must be > 0")
                deltas = {"merchant": -penalty, "platform": penalty, "agent": ZERO,
                          "rider": ZERO, "tax": ZERO}
                _ = ledger.take_from_entity(conn, merchant_id, currency, penalty,
                                            ref_kind="DISPUTE_PENALTY", ref_id=dispute_id,
                                            recorded_at=recorded_at)
            elif verdict == "SPLIT_LIABILITY":
                if penalty <= 0:
                    raise bad_request("INVALID_PENALTY", "penalty_total must be > 0")
                if ratio < 0 or ratio > Decimal("1"):
                    raise bad_request("INVALID_RATIO", "merchant_penalty_ratio must be in [0,1]")
                merchant_pays = q(penalty * ratio, 2)
                agent_pays = penalty - merchant_pays
                deltas = {"merchant": -merchant_pays, "platform": penalty, "agent": -agent_pays,
                          "rider": ZERO, "tax": ZERO}
                if merchant_pays > 0:
                    _ = ledger.take_from_entity(conn, merchant_id, currency, merchant_pays,
                                                ref_kind="DISPUTE_PENALTY", ref_id=dispute_id,
                                                recorded_at=recorded_at)
                agent_id = self._agent_of(conn, merchant_id)
                if agent_pays > 0 and agent_id:
                    _ = ledger.take_from_entity(conn, agent_id, currency, agent_pays,
                                                ref_kind="DISPUTE_PENALTY", ref_id=dispute_id,
                                                recorded_at=recorded_at)
            else:  # DISMISS
                deltas = {k: ZERO for k in ("merchant", "platform", "agent", "rider", "tax")}

            entry_type = "DISPUTE_PENALTY" if verdict != "DISMISS" else "DISPUTE_RESOLVE"
            ledger.append_entry(
                conn, order_id=dispute.get("order_id") or dispute_id, entry_type=entry_type,
                period=occurred_at[:7] if occurred_at else None, currency=currency,
                country=self._country_of(conn, merchant_id), merchant_id=merchant_id,
                agent_id=self._agent_of(conn, merchant_id), rider_id=None,
                deltas=deltas, customer_cash=ZERO,
                occurred_at=occurred_at, recorded_at=recorded_at,
                explanation=f"Dispute resolution verdict={verdict} penalty={dec_str(penalty)}",
            )
            conn.execute(
                "UPDATE disputes SET status = 'RESOLVED', verdict = ?, penalty_total = ?, resolved_at = ?"
                " WHERE dispute_id = ?",
                (verdict, dec_str(penalty), occurred_at, dispute_id),
            )
            result = {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}
            conn.execute(
                """INSERT INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
                   VALUES (?, 'DISPUTE_RESOLVE', ?, ?, ?)""",
                (event_id, dispute.get("order_id"), json.dumps(result, ensure_ascii=False), recorded_at),
            )
        return 200, result

    # ---------------- #22 查询争议详情 ----------------
    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.dbm.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)
            ).fetchone()
            if row is None:
                raise not_found("DISPUTE_NOT_FOUND")
            actor = get_actor_id()
            if actor != "HQ" and actor != row["merchant_id"] \
                    and actor not in self.org.ancestor_chain(conn, row["merchant_id"]):
                raise forbidden()
            frozen_now = ZERO if row["status"] == "RESOLVED" else parse_dec(row["freeze_amount"], "f")
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": row["order_id"],
                "merchant_id": row["merchant_id"],
                "currency": row["currency"],
                "status": row["status"],
                "verdict": row["verdict"],
                "frozen_amount": fmt(frozen_now, 2),
                "penalty_total": row["penalty_total"] or "0.00",
            }

    # ---------------- #23 扣收商家增值服务费 ----------------
    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        charge_id = payload.get("charge_id")
        merchant_id = payload.get("merchant_id")
        currency = payload.get("currency")
        country = payload.get("country")
        if not charge_id:
            raise bad_request("MISSING_FIELD", "missing field: charge_id")
        if not merchant_id or not currency:
            raise bad_request("MISSING_FIELD", "merchant_id and currency are required")
        try:
            ex_tax = parse_dec(payload.get("amount_ex_tax", "0"), "amount_ex_tax")
            rate = parse_dec(payload.get("tax_rate", "0"), "tax_rate")
            if ex_tax < 0 or rate < 0:
                raise ValueError("amount_ex_tax / tax_rate must be >= 0")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))

        decimals = 2
        with self.dbm.transaction() as conn:
            dup = conn.execute(
                "SELECT result_json FROM processed_events WHERE event_id = ?", (str(charge_id),)
            ).fetchone()
            if dup is not None:
                body = json.loads(dup["result_json"])
                body["duplicate"] = True
                return 200, body
            if country:
                rule = self.rules.find_active(conn, country, at=payload.get("occurred_at"))
                if rule and rule["settlement_currency"] == currency:
                    decimals = rule["currency_decimals"]
            ex_tax = q(ex_tax, decimals)
            tax = q(ex_tax * rate, decimals)
            total = ex_tax + tax

            check_stage_fault("FAIL_MID_VAS")
            debt_inc = ledger.take_from_entity(conn, str(merchant_id), str(currency), total,
                                               ref_kind="VAS_CHARGE", ref_id=str(charge_id),
                                               recorded_at=payload.get("recorded_at"))
            deltas = {"merchant": -total, "platform": ex_tax, "tax": tax, "agent": ZERO, "rider": ZERO}
            ledger.append_entry(
                conn, order_id=str(charge_id), entry_type="VAS_CHARGE",
                period=(payload.get("occurred_at") or "")[:7], currency=str(currency),
                country=country, merchant_id=str(merchant_id), agent_id=None, rider_id=None,
                deltas=deltas, customer_cash=ZERO,
                occurred_at=payload.get("occurred_at"), recorded_at=payload.get("recorded_at"),
                explanation=f"Value-added service charge ({payload.get('service_type') or 'SERVICE'})",
            )
            conn.execute(
                """INSERT INTO vas_charges(charge_id, merchant_id, country, currency, service_type,
                   amount_ex_tax, tax_rate, tax_amount, occurred_at, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (str(charge_id), str(merchant_id), country, str(currency),
                 payload.get("service_type"), dec_str(ex_tax), dec_str(rate), dec_str(tax),
                 payload.get("occurred_at"), payload.get("recorded_at")),
            )
            result = {"ok": True, "charge_id": str(charge_id),
                      "total_charged": fmt(total, decimals),
                      "debt_incurred": fmt(debt_inc, decimals)}
            conn.execute(
                """INSERT INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
                   VALUES (?, 'VAS_CHARGE', NULL, ?, ?)""",
                (str(charge_id), json.dumps(result, ensure_ascii=False), payload.get("recorded_at")),
            )
        return 200, result

    # ---------------- #24 穿仓欠款主动追偿冲抵 ----------------
    def clawback(self, payload: dict) -> tuple[int, dict]:
        clawback_id = payload.get("clawback_id")
        merchant_id = payload.get("merchant_id")
        currency = payload.get("currency")
        if not clawback_id:
            raise bad_request("MISSING_FIELD", "missing field: clawback_id")
        if not merchant_id or not currency:
            raise bad_request("MISSING_FIELD", "merchant_id and currency are required")
        recorded_at = payload.get("recorded_at")

        with self.dbm.transaction() as conn:
            dup = conn.execute(
                "SELECT result_json FROM processed_events WHERE event_id = ?", (str(clawback_id),)
            ).fetchone()
            if dup is not None:
                body = json.loads(dup["result_json"])
                body["duplicate"] = True
                return 200, body

            check_stage_fault("FAIL_MID_CLAWBACK")
            # 1) 已满担保期的在途款提前结转（完单时间 + settlement_delay_days <= recorded_at）
            now = ts(recorded_at) if recorded_at else None
            matured = conn.execute(
                """SELECT order_id, completed_at, cancelled_at, settlement_delay_days
                   FROM orders WHERE merchant_id_at = ? AND funds_stage = 'PENDING'""",
                (str(merchant_id),),
            ).fetchall()
            released = 0
            for row in matured:
                business_at = ts(row["completed_at"] or row["cancelled_at"] or "")
                delay = int(row["settlement_delay_days"] or 0)
                if business_at is None or now is None or plus_days(business_at, delay) > now:
                    continue
                ledger.release_order_funds(conn, row["order_id"], str(clawback_id), recorded_at)
                conn.execute("UPDATE orders SET funds_stage = 'RELEASED' WHERE order_id = ?",
                             (row["order_id"],))
                released += 1

            # 2) 可用已结算资金优先偿还欠款
            pools = ledger._account_pools(conn, str(merchant_id), str(currency))
            recovered = min(pools["debt"],
                            max(pools["settled"] - pools["frozen"] - pools["pending_withdrawal"], ZERO))
            if recovered > 0:
                ledger.bump_account(conn, str(merchant_id), str(currency), "settled", -recovered,
                                    ref_kind="DEBT_CLAWBACK", ref_id=str(clawback_id),
                                    recorded_at=recorded_at)
                ledger.bump_account(conn, str(merchant_id), str(currency), "debt", -recovered,
                                    ref_kind="DEBT_CLAWBACK", ref_id=str(clawback_id),
                                    recorded_at=recorded_at)
            remaining = max(pools["debt"] - recovered, ZERO)
            ledger.append_entry(
                conn, order_id=str(clawback_id), entry_type="DEBT_CLAWBACK",
                period=(recorded_at or "")[:7] or None, currency=str(currency),
                country=self._country_of(conn, str(merchant_id)),
                merchant_id=str(merchant_id),
                agent_id=None, rider_id=None,
                deltas={k: ZERO for k in ("merchant", "platform", "agent", "rider", "tax")},
                customer_cash=ZERO, occurred_at=recorded_at, recorded_at=recorded_at,
                explanation=f"Debt clawback recovered={dec_str(recovered)} "
                            f"remaining={dec_str(remaining)} early_released={released}",
            )
            result = {"ok": True, "clawback_id": str(clawback_id), "merchant_id": str(merchant_id),
                      "recovered_amount": fmt(recovered, 2), "remaining_debt": fmt(remaining, 2)}
            conn.execute(
                """INSERT INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
                   VALUES (?, 'DEBT_CLAWBACK', NULL, ?, ?)""",
                (str(clawback_id), json.dumps(result, ensure_ascii=False), recorded_at),
            )
        return 200, result

    def _country_of(self, conn, entity_id: str) -> str | None:
        state = self.org.node_state(conn, entity_id)
        return state["country"] if state else None

    def _agent_of(self, conn, merchant_id: str) -> str | None:
        chain = self.org.ancestor_chain(conn, merchant_id)
        for nid in chain[1:]:
            state = self.org.node_state(conn, nid)
            if state and state["node_type"] == "AGENT":
                return nid
        return None
