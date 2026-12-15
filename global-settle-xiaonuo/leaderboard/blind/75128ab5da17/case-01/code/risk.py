# -*- coding: utf-8 -*-
"""投诉争议仲裁冻结与解冻扣罚、增值服务扣费、穿仓欠款主动追偿。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3

from db import check_stage_fault
from ledger import LedgerService
from money import (
    ONE,
    ZERO,
    ValidationError,
    fmt_amount,
    quantize_amount,
    to_non_negative_decimal,
)
from orgs import OrgService
from rules import RuleService
from time_utils import add_days_utc_key, now_utc_iso, period_of, to_utc_key

VALID_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


class RiskService:
    def __init__(self, orgs: OrgService, rules: RuleService, ledger: LedgerService) -> None:
        self.orgs = orgs
        self.rules = rules
        self.ledger = ledger

    def open_dispute(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        dispute_id = str(payload.get("dispute_id") or "").strip()
        order_id = str(payload.get("order_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "EUR").strip().upper()
        reason = payload.get("reason")
        opened_at = str(payload.get("opened_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not dispute_id or not order_id or not merchant_id:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_PAYLOAD"}

        try:
            freeze_amt = to_non_negative_decimal(payload.get("freeze_amount"), "freeze_amount")
            opened_utc = to_utc_key(opened_at)
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_FIELD", "detail": str(exc)}

        existing = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "dispute_id": existing["dispute_id"],
                "status": existing["status"],
                "frozen_amount": existing["frozen_amount"],
            }

        decimals = self.rules.get_currency_decimals(conn, currency)
        freeze_q = quantize_amount(freeze_amt, decimals)
        freeze_str = fmt_amount(freeze_q, decimals)

        conn.execute(
            """
            INSERT INTO disputes(
                dispute_id, order_id, merchant_id, currency,
                orig_freeze_amount, frozen_amount, status, verdict,
                penalty_total, merchant_penalty_ratio, reason,
                opened_at, opened_at_utc, opened_recorded_at, opened_recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', NULL, ?, NULL, ?, ?, ?, ?, ?)
            """,
            (
                dispute_id,
                order_id,
                merchant_id,
                currency,
                freeze_str,
                freeze_str,
                fmt_amount(ZERO, decimals),
                reason,
                opened_at,
                opened_utc,
                recorded_at,
                rec_utc,
            ),
        )

        if freeze_q > ZERO:
            self.ledger.post_movement(
                conn,
                entity_id=merchant_id,
                currency=currency,
                decimals=decimals,
                movement_type="DISPUTE_FREEZE",
                frozen_delta=freeze_q,
                ref_type="DISPUTE",
                ref_id=dispute_id,
                occurred_at=opened_at,
                recorded_at=recorded_at,
            )

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "OPEN",
            "frozen_amount": freeze_str,
        }

    def resolve_dispute(
        self, conn: sqlite3.Connection, dispute_id: str, payload: dict
    ) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        verdict = str(payload.get("verdict") or "").strip().upper()
        occurred_at = str(payload.get("occurred_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not event_id or not dispute_id or verdict not in VALID_VERDICTS:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_RESOLVE_PAYLOAD"}

        try:
            penalty_total = to_non_negative_decimal(payload.get("penalty_total", "0"), "penalty_total")
            merch_ratio = to_non_negative_decimal(
                payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio"
            )
            if merch_ratio > ONE:
                return 400, {"ok": False, "error": "INVALID_MERCHANT_PENALTY_RATIO"}
            occ_utc = to_utc_key(occurred_at)
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_RESOLVE_FIELD", "detail": str(exc)}

        dup = conn.execute("SELECT resource_id FROM idempotency_events WHERE event_id = ?", (event_id,)).fetchone()
        dispute = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
        if not dispute:
            return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

        if dup or dispute["status"] == "RESOLVED":
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "status": dispute["status"],
                "verdict": dispute["verdict"],
            }

        currency = dispute["currency"]
        decimals = self.rules.get_currency_decimals(conn, currency)
        merchant_id = dispute["merchant_id"]
        frozen_amt = Decimal(dispute["frozen_amount"])

        # 获取商户所属代理与门店过户责任主体
        agent_id = None
        liab_merchant_id = merchant_id
        ord_country = None
        ord_row = conn.execute(
            "SELECT country, store_id, agent_id_at_occ FROM orders WHERE order_id = ?",
            (dispute["order_id"],),
        ).fetchone()
        if ord_row:
            ord_country = ord_row["country"]
            _, agent_id = self.orgs.resolve_store_ancestors(conn, ord_row["store_id"], at_utc=occ_utc)
            if not agent_id:
                agent_id = ord_row["agent_id_at_occ"]
            liab_merchant_id, liab_agent_id = self.orgs.resolve_liability_parties(
                conn, ord_row["store_id"], merchant_id, agent_id, occ_utc
            )
            agent_id = liab_agent_id
        if not agent_id:
            nodes = self.orgs.load_org_snapshot(conn, at_utc=occ_utc)
            m_node = nodes.get(liab_merchant_id)
            if m_node:
                agent_id = m_node.get("parent_id")

        pen_q = quantize_amount(penalty_total, decimals)
        zero_q = quantize_amount(ZERO, decimals)
        merch_delta = zero_q
        agent_delta = zero_q
        plat_delta = zero_q

        if verdict == "MERCHANT_PENALTY":
            merch_delta = -pen_q
            plat_delta = pen_q
        elif verdict == "SPLIT_LIABILITY":
            merch_pen = quantize_amount(pen_q * merch_ratio, decimals)
            agent_pen = quantize_amount(pen_q - merch_pen, decimals)
            merch_delta = -merch_pen
            agent_delta = -agent_pen
            plat_delta = pen_q

        self.ledger.record_ledger_entry(
            conn,
            order_id=dispute["order_id"],
            entry_type="DISPUTE_DISMISS" if verdict == "DISMISS" else "DISPUTE_PENALTY",
            country=ord_country,
            currency=currency,
            decimals=decimals,
            merchant_id=liab_merchant_id,
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=merch_delta,
            platform_delta=plat_delta,
            agent_delta=agent_delta,
            rider_delta=zero_q,
            tax_delta=zero_q,
            customer_cash_delta=zero_q,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Dispute {dispute_id} resolved: {verdict}",
            meta={"dispute_id": dispute_id, "verdict": verdict},
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        # 解冻冻结余额（解冻原立案冻结账户）
        if frozen_amt > ZERO:
            self.ledger.post_movement(
                conn,
                entity_id=merchant_id,
                currency=currency,
                decimals=decimals,
                movement_type="DISPUTE_UNFREEZE",
                frozen_delta=-frozen_amt,
                ref_type="DISPUTE",
                ref_id=dispute_id,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )

        # 扣罚直接从责任方已结算余额扣除（若穿仓自动转入 debt_balance）
        if merch_delta != ZERO:
            self.ledger.post_movement(
                conn,
                entity_id=liab_merchant_id,
                currency=currency,
                decimals=decimals,
                movement_type="DISPUTE_PENALTY",
                settled_delta=merch_delta,
                ref_type="DISPUTE",
                ref_id=dispute_id,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
        if agent_id and agent_delta != ZERO:
            self.ledger.post_movement(
                conn,
                entity_id=agent_id,
                currency=currency,
                decimals=decimals,
                movement_type="DISPUTE_PENALTY",
                settled_delta=agent_delta,
                ref_type="DISPUTE",
                ref_id=dispute_id,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
        if plat_delta != ZERO:
            self.ledger.post_movement(
                conn,
                entity_id="PLATFORM",
                currency=currency,
                decimals=decimals,
                movement_type="DISPUTE_PENALTY",
                settled_delta=plat_delta,
                ref_type="DISPUTE",
                ref_id=dispute_id,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )

        conn.execute(
            """
            UPDATE disputes
            SET status = 'RESOLVED',
                verdict = ?,
                frozen_amount = ?,
                penalty_total = ?,
                merchant_penalty_ratio = ?,
                resolved_at = ?,
                resolved_at_utc = ?,
                resolved_recorded_at = ?,
                resolved_recorded_at_utc = ?
            WHERE dispute_id = ?
            """,
            (
                verdict,
                fmt_amount(ZERO, decimals),
                fmt_amount(pen_q, decimals),
                str(merch_ratio),
                occurred_at,
                occ_utc,
                recorded_at,
                rec_utc,
                dispute_id,
            ),
        )

        conn.execute(
            """
            INSERT INTO idempotency_events(event_id, event_type, resource_id, response_json, created_at)
            VALUES (?, 'DISPUTE_RESOLVE', ?, '{}', ?)
            """,
            (event_id, dispute_id, recorded_at),
        )
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": verdict,
        }

    def get_dispute(
        self, conn: sqlite3.Connection, dispute_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        dispute = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
        if not dispute or (as_of_utc and dispute["opened_recorded_at_utc"] > as_of_utc):
            return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

        if not self.orgs.authorize_entity_access(conn, dispute["merchant_id"]):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        decimals = self.rules.get_currency_decimals(conn, dispute["currency"])
        if as_of_utc and (
            not dispute["resolved_recorded_at_utc"] or dispute["resolved_recorded_at_utc"] > as_of_utc
        ):
            status = "OPEN"
            verdict = None
            frozen_amount = dispute["orig_freeze_amount"]
            penalty_total = fmt_amount(ZERO, decimals)
        else:
            status = dispute["status"]
            verdict = dispute["verdict"]
            frozen_amount = dispute["frozen_amount"]
            penalty_total = dispute["penalty_total"]

        return 200, {
            "ok": True,
            "dispute_id": dispute["dispute_id"],
            "order_id": dispute["order_id"],
            "merchant_id": dispute["merchant_id"],
            "currency": dispute["currency"],
            "status": status,
            "verdict": verdict,
            "frozen_amount": frozen_amount,
            "penalty_total": penalty_total,
        }

    def charge_value_added(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        charge_id = str(payload.get("charge_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        country = str(payload.get("country") or "GLOBAL").strip().upper()
        currency = str(payload.get("currency") or "EUR").strip().upper()
        service_type = str(payload.get("service_type") or "VAS").strip()
        occurred_at = str(payload.get("occurred_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not charge_id or not merchant_id:
            return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}

        try:
            amt_ex = to_non_negative_decimal(payload.get("amount_ex_tax"), "amount_ex_tax")
            tax_rate = to_non_negative_decimal(payload.get("tax_rate", "0"), "tax_rate")
            occ_utc = to_utc_key(occurred_at)
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_VAS_FIELD", "detail": str(exc)}

        existing = conn.execute(
            "SELECT charge_id, total_charged, debt_incurred FROM value_added_charges WHERE charge_id = ?",
            (charge_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "charge_id": existing["charge_id"],
                "total_charged": existing["total_charged"],
                "debt_incurred": existing["debt_incurred"],
            }

        decimals = self.rules.get_currency_decimals(conn, currency)
        amt_ex_q = quantize_amount(amt_ex, decimals)
        tax_q = quantize_amount(amt_ex_q * tax_rate, decimals)
        total_q = quantize_amount(amt_ex_q + tax_q, decimals)
        zero_q = quantize_amount(ZERO, decimals)

        bal_before = conn.execute(
            "SELECT debt_balance FROM account_balances WHERE entity_id = ? AND currency = ?",
            (merchant_id, currency),
        ).fetchone()
        debt_before = Decimal(bal_before["debt_balance"]) if bal_before else ZERO

        nodes = self.orgs.load_org_snapshot(conn, at_utc=occ_utc)
        m_node = nodes.get(merchant_id)
        agent_id = m_node["parent_id"] if m_node else None

        self.ledger.record_ledger_entry(
            conn,
            order_id=charge_id,
            entry_type="VALUE_ADDED_CHARGE",
            country=country,
            currency=currency,
            decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=-total_q,
            platform_delta=amt_ex_q,
            agent_delta=zero_q,
            rider_delta=zero_q,
            tax_delta=tax_q,
            customer_cash_delta=zero_q,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Value-added service charge: {service_type}",
            meta={"charge_id": charge_id, "service_type": service_type},
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        if total_q > ZERO:
            self.ledger.post_movement(
                conn,
                entity_id=merchant_id,
                currency=currency,
                decimals=decimals,
                movement_type="VAS_CHARGE",
                settled_delta=-total_q,
                ref_type="VAS",
                ref_id=charge_id,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
        if amt_ex_q > ZERO:
            self.ledger.post_movement(
                conn,
                entity_id="PLATFORM",
                currency=currency,
                decimals=decimals,
                movement_type="VAS_CHARGE",
                settled_delta=amt_ex_q,
                ref_type="VAS",
                ref_id=charge_id,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )

        bal_after = conn.execute(
            "SELECT debt_balance FROM account_balances WHERE entity_id = ? AND currency = ?",
            (merchant_id, currency),
        ).fetchone()
        debt_after = Decimal(bal_after["debt_balance"]) if bal_after else ZERO
        debt_incurred = max(ZERO, debt_after - debt_before)

        conn.execute(
            """
            INSERT INTO value_added_charges(
                charge_id, merchant_id, country, currency, service_type,
                amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
                period, occurred_at, occurred_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                charge_id,
                merchant_id,
                country,
                currency,
                service_type,
                fmt_amount(amt_ex_q, decimals),
                str(tax_rate),
                fmt_amount(tax_q, decimals),
                fmt_amount(total_q, decimals),
                fmt_amount(debt_incurred, decimals),
                period_of(occurred_at),
                occurred_at,
                occ_utc,
                recorded_at,
                rec_utc,
            ),
        )

        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": fmt_amount(total_q, decimals),
            "debt_incurred": fmt_amount(debt_incurred, decimals),
        }

    def clawback_debt(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        clawback_id = str(payload.get("clawback_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "EUR").strip().upper()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not clawback_id or not merchant_id:
            return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}

        try:
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT * FROM debt_clawbacks WHERE clawback_id = ?",
            (clawback_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "clawback_id": existing["clawback_id"],
                "merchant_id": existing["merchant_id"],
                "recovered_amount": existing["recovered_amount"],
                "remaining_debt": existing["remaining_debt"],
            }

        decimals = self.rules.get_currency_decimals(conn, currency)
        bal_before = conn.execute(
            "SELECT settled_balance, debt_balance FROM account_balances WHERE entity_id = ? AND currency = ?",
            (merchant_id, currency),
        ).fetchone()
        debt_before = Decimal(bal_before["debt_balance"]) if bal_before else ZERO

        if debt_before > ZERO:
            # 提前结转该商家名下已满担保期的待结算订单以冲抵欠款
            pending_orders = conn.execute(
                """
                SELECT order_id, settlement_delay_days, occurred_at,
                       merchant_id_at_occ, agent_id_at_occ, rider_id, splits_json
                FROM orders
                WHERE merchant_id_at_occ = ?
                  AND settlement_currency = ?
                  AND funds_stage = 'PENDING'
                  AND status IN ('COMPLETED', 'CANCELLED')
                ORDER BY occurred_at_utc ASC, order_id ASC
                """,
                (merchant_id, currency),
            ).fetchall()

            for ord_row in pending_orders:
                delay_days = int(ord_row["settlement_delay_days"] or 0)
                eligible_utc = add_days_utc_key(ord_row["occurred_at"], delay_days)
                if eligible_utc > rec_utc:
                    continue

                check_stage_fault("FAIL_MID_SETTLEMENT")
                splits = self.ledger.release_single_order_locked(
                    conn,
                    ord_row=ord_row,
                    currency=currency,
                    decimals=decimals,
                    release_id=clawback_id,
                    released_at=recorded_at,
                    recorded_at=recorded_at,
                )
                _ = splits

        bal_after = conn.execute(
            "SELECT debt_balance FROM account_balances WHERE entity_id = ? AND currency = ?",
            (merchant_id, currency),
        ).fetchone()
        debt_after = Decimal(bal_after["debt_balance"]) if bal_after else ZERO
        recovered = max(ZERO, debt_before - debt_after)

        conn.execute(
            """
            INSERT INTO debt_clawbacks(
                clawback_id, merchant_id, currency,
                recovered_amount, remaining_debt, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clawback_id,
                merchant_id,
                currency,
                fmt_amount(recovered, decimals),
                fmt_amount(debt_after, decimals),
                recorded_at,
                rec_utc,
            ),
        )

        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": fmt_amount(recovered, decimals),
            "remaining_debt": fmt_amount(debt_after, decimals),
        }
