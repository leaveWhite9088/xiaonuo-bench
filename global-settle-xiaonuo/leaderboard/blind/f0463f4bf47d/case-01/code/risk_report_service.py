# -*- coding: utf-8 -*-
"""投诉争议仲裁、增值服务费扣收、月度超额累进阶梯清算回补与多视角审计报表服务（#20–#23, #25–#28）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from account_service import AccountService
from db import DatabaseManager, get_actor_id
from org_service import OrgRuleService
from settlement_engine import compute_progressive_commission
from utils import (
    extract_period,
    fmt_amt,
    iso_le,
    maybe_trigger_named_fault,
    parse_iso_dt,
    quantize_amt,
    to_dec,
)

VALID_DISPUTE_VERDICTS = ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY")


class RiskReportService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgRuleService,
        account_service: AccountService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.account_service = account_service

    # -------------------- #20 立案发起投诉争议冻结 --------------------
    def open_dispute(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        dispute_id = str(payload.get("dispute_id") or "").strip()
        order_id = str(payload.get("order_id") or "").strip() or None
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "EUR").strip().upper()
        reason = str(payload.get("reason") or "").strip()
        opened_at = str(payload.get("opened_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or opened_at).strip()

        if not dispute_id or not merchant_id or not currency or not opened_at:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_OPEN_PAYLOAD"}
        try:
            parse_iso_dt(opened_at)
            parse_iso_dt(recorded_at)
            freeze_amt = to_dec(payload.get("freeze_amount"))
            if freeze_amt is None or freeze_amt < Decimal("0"):
                return 400, {"ok": False, "error": "INVALID_FREEZE_AMOUNT"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_FIELDS"}

        with self.db.transaction(immediate=True) as conn:
            decimals = self.org_service.get_currency_decimals(conn, currency)
            existing = conn.execute(
                "SELECT dispute_id, status, freeze_amount FROM disputes WHERE dispute_id = ?",
                (dispute_id,),
            ).fetchone()
            if existing:
                f_str = fmt_amt(Decimal("0"), decimals) if existing["status"] == "RESOLVED" else existing["freeze_amount"]
                return 200, {
                    "ok": True,
                    "dispute_id": dispute_id,
                    "status": existing["status"],
                    "frozen_amount": f_str,
                }

            if order_id:
                ord_row = conn.execute("SELECT order_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if not ord_row:
                    return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

            freeze_q = quantize_amt(freeze_amt, decimals)
            freeze_str = fmt_amt(freeze_q, decimals)
            zero_str = fmt_amt(Decimal("0"), decimals)

            conn.execute(
                """
                INSERT INTO disputes (
                    dispute_id, order_id, merchant_id, currency, freeze_amount,
                    status, verdict, penalty_total, reason, opened_at, opened_recorded_at
                ) VALUES (?, ?, ?, ?, ?, 'OPEN', NULL, ?, ?, ?, ?)
                """,
                (dispute_id, order_id, merchant_id, currency, freeze_str, zero_str, reason, opened_at, recorded_at),
            )

            self.account_service.adjust_frozen_balance(
                conn=conn,
                entity_id=merchant_id,
                currency=currency,
                decimals=decimals,
                freeze_delta=freeze_q,
                ref_id=dispute_id,
                movement_type="DISPUTE_FREEZE",
                occurred_at=opened_at,
                recorded_at=recorded_at,
            )
            maybe_trigger_named_fault("DISPUTE_OPEN")

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "OPEN",
            "frozen_amount": freeze_str,
        }

    # -------------------- #21 仲裁结案与责任扣罚 --------------------
    def resolve_dispute(self, dispute_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        event_id = str(payload.get("event_id") or "").strip()
        verdict = str(payload.get("verdict") or "").strip().upper()
        occurred_at = str(payload.get("occurred_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or occurred_at).strip()

        if not dispute_id or verdict not in VALID_DISPUTE_VERDICTS or not occurred_at:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_RESOLVE_PAYLOAD"}
        try:
            parse_iso_dt(occurred_at)
            parse_iso_dt(recorded_at)
            pen_total = to_dec(payload.get("penalty_total", "0.00"))
            m_ratio = to_dec(payload.get("merchant_penalty_ratio", "1.00"))
            if (
                pen_total is None or pen_total < Decimal("0")
                or m_ratio is None or m_ratio < Decimal("0") or m_ratio > Decimal("1")
            ):
                return 400, {"ok": False, "error": "INVALID_PENALTY_AMOUNT_OR_RATIO"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_RESOLVE_NUMBERS"}

        with self.db.transaction(immediate=True) as conn:
            disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if not disp:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

            if disp["status"] == "RESOLVED":
                if (event_id and disp["resolved_event_id"] == event_id) or disp["verdict"] == verdict:
                    return 200, {
                        "ok": True,
                        "dispute_id": dispute_id,
                        "status": "RESOLVED",
                        "verdict": disp["verdict"],
                    }
                return 409, {"ok": False, "error": "DISPUTE_ALREADY_RESOLVED"}

            frozen_merchant_id = disp["merchant_id"]
            currency = disp["currency"]
            order_id = disp["order_id"]
            decimals = self.org_service.get_currency_decimals(conn, currency)
            zero = quantize_amt(Decimal("0"), decimals)
            zero_str = fmt_amt(zero, decimals)

            freeze_q = quantize_amt(to_dec(disp["freeze_amount"]) or zero, decimals)
            self.account_service.adjust_frozen_balance(
                conn=conn,
                entity_id=frozen_merchant_id,
                currency=currency,
                decimals=decimals,
                freeze_delta=quantize_amt(-freeze_q, decimals),
                ref_id=dispute_id,
                movement_type="DISPUTE_UNFREEZE",
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )

            store_id = None
            liable_merchant_id = frozen_merchant_id
            liable_agent_id = None
            country = "GLOBAL"

            if order_id:
                ord_row = conn.execute(
                    "SELECT store_id, merchant_id_at_occurrence, agent_id_at_occurrence, country FROM orders WHERE order_id = ?",
                    (order_id,),
                ).fetchone()
                if ord_row:
                    store_id = ord_row["store_id"]
                    country = ord_row["country"]
                    liable_m, liable_a = self.org_service.resolve_liable_merchant_for_store_order(
                        conn=conn,
                        store_id=store_id,
                        orig_merchant_id=ord_row["merchant_id_at_occurrence"] or frozen_merchant_id,
                        orig_agent_id=ord_row["agent_id_at_occurrence"],
                        event_time=occurred_at,
                    )
                    if liable_m:
                        liable_merchant_id = liable_m
                    liable_agent_id = liable_a

            if not liable_agent_id:
                org_map = self.org_service.resolve_org_map(conn, at_time=occurred_at)
                m_node = org_map.get(liable_merchant_id)
                if not m_node:
                    org_map_all = self.org_service.resolve_org_map(conn)
                    m_node = org_map_all.get(liable_merchant_id)
                if m_node:
                    liable_agent_id = m_node.get("parent_id")
                    country = m_node.get("country") or country

            if verdict == "DISMISS":
                pen_q = zero
                m_pen = zero
                a_pen = zero
            elif verdict == "MERCHANT_PENALTY":
                pen_q = quantize_amt(pen_total, decimals)
                m_pen = pen_q
                a_pen = zero
            else:
                pen_q = quantize_amt(pen_total, decimals)
                m_pen = quantize_amt(pen_q * m_ratio, decimals)
                a_pen = quantize_amt(pen_q - m_pen, decimals)

            conn.execute(
                """
                UPDATE disputes SET
                    status = 'RESOLVED',
                    verdict = ?,
                    penalty_total = ?,
                    merchant_penalty_ratio = ?,
                    resolved_event_id = ?,
                    resolved_at = ?,
                    resolved_recorded_at = ?
                WHERE dispute_id = ?
                """,
                (
                    verdict,
                    fmt_amt(pen_q, decimals),
                    str(m_ratio),
                    event_id or f"RES_{dispute_id}",
                    occurred_at,
                    recorded_at,
                    dispute_id,
                ),
            )

            if pen_q > zero:
                seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
                next_seq = int(seq_row["next_seq"]) if seq_row else 1
                entry_id = f"LE_{next_seq:04d}"
                natural_period = extract_period(occurred_at)
                posting_period = self.org_service.resolve_open_period(conn, country, natural_period, recorded_at)

                m_delta = quantize_amt(-m_pen, decimals)
                a_delta = quantize_amt(-a_pen, decimals)
                p_delta = pen_q

                conn.execute(
                    """
                    INSERT INTO ledger_entries (
                        entry_id, order_id, entry_type, period, natural_period, country, currency,
                        store_id, merchant_id, agent_id, rider_id,
                        merchant_delta, platform_delta, agent_delta, rider_delta,
                        tax_delta, customer_cash_delta, net_items_delta,
                        platform_comm_delta, agent_comm_delta, ref_id,
                        tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
                    ) VALUES (?, ?, 'DISPUTE_PENALTY', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'RELEASED', ?, ?, ?)
                    """,
                    (
                        entry_id,
                        order_id,
                        posting_period,
                        natural_period,
                        country,
                        currency,
                        store_id,
                        liable_merchant_id,
                        liable_agent_id,
                        fmt_amt(m_delta, decimals),
                        fmt_amt(p_delta, decimals),
                        fmt_amt(a_delta, decimals),
                        zero_str,
                        zero_str,
                        zero_str,
                        zero_str,
                        zero_str,
                        zero_str,
                        dispute_id,
                        occurred_at,
                        recorded_at,
                        f"Dispute penalty ({verdict}: {dispute_id})",
                    ),
                )

                if m_pen > zero:
                    self.account_service.apply_settled_delta(
                        conn, liable_merchant_id, currency, decimals, m_delta, dispute_id, "DISPUTE_PENALTY", occurred_at, recorded_at
                    )
                if a_pen > zero and liable_agent_id:
                    self.account_service.apply_settled_delta(
                        conn, liable_agent_id, currency, decimals, a_delta, dispute_id, "DISPUTE_PENALTY", occurred_at, recorded_at
                    )
                self.account_service.apply_settled_delta(
                    conn, "HQ", currency, decimals, p_delta, dispute_id, "DISPUTE_PENALTY", occurred_at, recorded_at
                )

            maybe_trigger_named_fault("DISPUTE_RESOLVE")

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": verdict,
        }

    # -------------------- #22 查询争议详情 --------------------
    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if not disp:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if as_of and (not iso_le(disp["opened_recorded_at"], as_of) or not iso_le(disp["opened_at"], as_of)):
                return 404, {"ok": False, "error": "DISPUTE_NOT_OPENED_AS_OF"}

            actor_id = get_actor_id()
            if not self.org_service.check_actor_can_access_entity(conn, actor_id, disp["merchant_id"], as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = self.org_service.get_currency_decimals(conn, disp["currency"])
            zero_str = fmt_amt(Decimal("0"), decimals)

            is_resolved = disp["status"] == "RESOLVED"
            if is_resolved and as_of:
                if not iso_le(disp["resolved_recorded_at"], as_of) or not iso_le(disp["resolved_at"], as_of):
                    is_resolved = False

            if is_resolved:
                eff_status = "RESOLVED"
                eff_verdict = disp["verdict"]
                eff_frozen = zero_str
                eff_penalty = fmt_amt(to_dec(disp["penalty_total"]) or Decimal("0"), decimals)
            else:
                eff_status = "OPEN"
                eff_verdict = None
                eff_frozen = fmt_amt(to_dec(disp["freeze_amount"]) or Decimal("0"), decimals)
                eff_penalty = zero_str

            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": disp["order_id"],
                "merchant_id": disp["merchant_id"],
                "currency": disp["currency"],
                "status": eff_status,
                "verdict": eff_verdict,
                "frozen_amount": eff_frozen,
                "penalty_total": eff_penalty,
            }
        finally:
            conn.close()

    # -------------------- #23 扣收商家增值服务费 --------------------
    def charge_value_added(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        charge_id = str(payload.get("charge_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        currency = str(payload.get("currency") or "EUR").strip().upper()
        service_type = str(payload.get("service_type") or "VAS").strip()
        occurred_at = str(payload.get("occurred_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or occurred_at).strip()

        if not charge_id or not merchant_id or not country or not currency or not occurred_at:
            return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}
        try:
            parse_iso_dt(occurred_at)
            parse_iso_dt(recorded_at)
            amt_ex = to_dec(payload.get("amount_ex_tax"))
            t_rate = to_dec(payload.get("tax_rate", "0.00"))
            if amt_ex is None or amt_ex <= Decimal("0") or t_rate is None or t_rate < Decimal("0"):
                return 400, {"ok": False, "error": "INVALID_VAS_AMOUNT_OR_TAX"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_VAS_NUMBERS"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT total_charged, debt_incurred FROM vas_charges WHERE charge_id = ?",
                (charge_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "charge_id": charge_id,
                    "total_charged": existing["total_charged"],
                    "debt_incurred": existing["debt_incurred"],
                }

            decimals = self.org_service.get_currency_decimals(conn, currency)
            zero = quantize_amt(Decimal("0"), decimals)
            zero_str = fmt_amt(zero, decimals)

            amt_ex_q = quantize_amt(amt_ex, decimals)
            tax_q = quantize_amt(amt_ex_q * t_rate, decimals)
            total_q = quantize_amt(amt_ex_q + tax_q, decimals)
            natural_period = extract_period(occurred_at)
            posting_period = self.org_service.resolve_open_period(conn, country, natural_period, recorded_at)

            agent_id = self.org_service.get_merchant_agent(conn, merchant_id, at_time=occurred_at)

            debt_incurred = self.account_service.apply_settled_delta(
                conn=conn,
                entity_id=merchant_id,
                currency=currency,
                decimals=decimals,
                raw_delta=quantize_amt(-total_q, decimals),
                ref_id=charge_id,
                movement_type="VAS_CHARGE",
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
            self.account_service.apply_settled_delta(
                conn=conn,
                entity_id="HQ",
                currency=currency,
                decimals=decimals,
                raw_delta=amt_ex_q,
                ref_id=charge_id,
                movement_type="VAS_CHARGE",
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )

            conn.execute(
                """
                INSERT INTO vas_charges (
                    charge_id, merchant_id, country, currency, service_type,
                    amount_ex_tax, tax_rate, tax_amount, total_charged,
                    debt_incurred, period, occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    charge_id,
                    merchant_id,
                    country,
                    currency,
                    service_type,
                    fmt_amt(amt_ex_q, decimals),
                    str(t_rate),
                    fmt_amt(tax_q, decimals),
                    fmt_amt(total_q, decimals),
                    fmt_amt(debt_incurred, decimals),
                    posting_period,
                    occurred_at,
                    recorded_at,
                ),
            )

            seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
            next_seq = int(seq_row["next_seq"]) if seq_row else 1
            entry_id = f"LE_{next_seq:04d}"

            conn.execute(
                """
                INSERT INTO ledger_entries (
                    entry_id, order_id, entry_type, period, natural_period, country, currency,
                    store_id, merchant_id, agent_id, rider_id,
                    merchant_delta, platform_delta, agent_delta, rider_delta,
                    tax_delta, customer_cash_delta, net_items_delta,
                    platform_comm_delta, agent_comm_delta, ref_id,
                    tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
                ) VALUES (?, NULL, 'VAS_CHARGE', ?, ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'RELEASED', ?, ?, ?)
                """,
                (
                    entry_id,
                    posting_period,
                    natural_period,
                    country,
                    currency,
                    merchant_id,
                    agent_id,
                    fmt_amt(-total_q, decimals),
                    fmt_amt(amt_ex_q, decimals),
                    zero_str,
                    zero_str,
                    fmt_amt(tax_q, decimals),
                    zero_str,
                    zero_str,
                    zero_str,
                    zero_str,
                    charge_id,
                    occurred_at,
                    recorded_at,
                    f"Value-added service charge ({service_type}: {charge_id})",
                ),
            )
            maybe_trigger_named_fault("VAS_CHARGE")

        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": fmt_amt(total_q, decimals),
            "debt_incurred": fmt_amt(debt_incurred, decimals),
        }

    # -------------------- #25 月度超额累进阶梯清算回补 --------------------
    def settle_period_brackets(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        settlement_id = str(payload.get("settlement_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        period = str(payload.get("period") or "").strip()
        settled_at = str(payload.get("settled_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or settled_at).strip()

        if not settlement_id or not country or not period or not settled_at:
            return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLEMENT_PAYLOAD"}
        try:
            parse_iso_dt(settled_at)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT response_json FROM bracket_settlements WHERE settlement_id = ?",
                (settlement_id,),
            ).fetchone()
            if existing:
                return 200, json.loads(existing["response_json"])

            posting_period = self.org_service.resolve_open_period(conn, country, period, recorded_at)
            adjustments = self._recalculate_brackets_for_period_in_tx(
                conn=conn,
                country=country,
                source_period=period,
                posting_period=posting_period,
                settled_at=settled_at,
                recorded_at=recorded_at,
                ref_id=settlement_id,
            )

            resp = {
                "ok": True,
                "settlement_id": settlement_id,
                "period": period,
                "adjusted_merchants_count": len(adjustments),
                "adjustments": adjustments,
            }
            conn.execute(
                """
                INSERT INTO bracket_settlements (
                    settlement_id, country, period, settled_at, recorded_at, response_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (settlement_id, country, period, settled_at, recorded_at, json.dumps(resp, ensure_ascii=False)),
            )
            maybe_trigger_named_fault("BRACKET_SETTLEMENT")
            return 200, resp

    def _recalculate_brackets_for_period_in_tx(
        self,
        conn: sqlite3.Connection,
        country: str,
        source_period: str,
        posting_period: str,
        settled_at: str,
        recorded_at: str,
        ref_id: str,
        target_merchant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if target_merchant_id:
            merch_ids = [target_merchant_id]
        else:
            m_rows = conn.execute(
                """
                SELECT DISTINCT merchant_id FROM ledger_entries
                WHERE country = ? AND (period = ? OR natural_period = ?) AND merchant_id IS NOT NULL
                ORDER BY merchant_id ASC
                """,
                (country, source_period, source_period),
            ).fetchall()
            merch_ids = [r["merchant_id"] for r in m_rows if r["merchant_id"]]

        adjustments: list[dict[str, Any]] = []
        for merchant_id in merch_ids:
            eff_rule = self.org_service.get_effective_rule_for_order(
                conn=conn,
                country=country,
                store_id=None,
                merchant_id=merchant_id,
                at_time=settled_at,
            )
            if not eff_rule:
                continue

            ccy = eff_rule["settlement_currency"]
            decimals = int(eff_rule["currency_decimals"])
            zero = quantize_amt(Decimal("0"), decimals)
            zero_str = fmt_amt(zero, decimals)

            le_rows = conn.execute(
                """
                SELECT le.*, o.status AS ord_status
                FROM ledger_entries le
                LEFT JOIN orders o ON o.order_id = le.order_id
                WHERE le.merchant_id = ? AND le.country = ?
                  AND (COALESCE(le.natural_period, le.period) = ? OR le.explanation LIKE ?)
                ORDER BY le.seq_id ASC
                """,
                (merchant_id, country, source_period, f"%[source_period={source_period}]%"),
            ).fetchall()

            valid_gmv = zero
            actual_p_comm = zero
            actual_a_comm = zero

            for le in le_rows:
                etype = le["entry_type"]
                if etype in ("SETTLEMENT", "REFUND") and le["ord_status"] == "COMPLETED":
                    valid_gmv = quantize_amt(valid_gmv + (to_dec(le["net_items_delta"]) or zero), decimals)

                if etype in ("SETTLEMENT", "REFUND", "ADJUSTMENT", "BRACKET_ADJUSTMENT", "RETRO_ADJUSTMENT"):
                    if le["platform_comm_delta"] is not None:
                        actual_p_comm = quantize_amt(actual_p_comm + (to_dec(le["platform_comm_delta"]) or zero), decimals)
                        actual_a_comm = quantize_amt(actual_a_comm + (to_dec(le["agent_comm_delta"]) or zero), decimals)
                    elif etype == "SETTLEMENT" and le["ord_status"] == "COMPLETED":
                        a_c = quantize_amt(to_dec(le["agent_delta"]) or zero, decimals)
                        m_c = quantize_amt(to_dec(le["merchant_delta"]) or zero, decimals)
                        ni_c = quantize_amt(to_dec(le["net_items_delta"]) or zero, decimals)
                        p_c = max(zero, quantize_amt(ni_c - m_c - a_c, decimals))
                        actual_p_comm = quantize_amt(actual_p_comm + p_c, decimals)
                        actual_a_comm = quantize_amt(actual_a_comm + a_c, decimals)

            valid_gmv = max(zero, valid_gmv)
            target_p_comm, target_a_comm = compute_progressive_commission(
                start_gmv=zero,
                delta_gmv=valid_gmv,
                commission_tiers=eff_rule.get("commission_tiers") or [],
                decimals=decimals,
            )

            delta_p = quantize_amt(target_p_comm - actual_p_comm, decimals)
            delta_a = quantize_amt(target_a_comm - actual_a_comm, decimals)
            delta_m = quantize_amt(-(delta_p + delta_a), decimals)

            if delta_p == zero and delta_a == zero:
                continue

            agent_id = self.org_service.get_merchant_agent(conn, merchant_id, at_time=settled_at)
            seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
            next_seq = int(seq_row["next_seq"]) if seq_row else 1
            entry_id = f"LE_{next_seq:04d}"

            conn.execute(
                """
                INSERT INTO ledger_entries (
                    entry_id, order_id, entry_type, period, natural_period, country, currency,
                    store_id, merchant_id, agent_id, rider_id,
                    merchant_delta, platform_delta, agent_delta, rider_delta,
                    tax_delta, customer_cash_delta, net_items_delta,
                    platform_comm_delta, agent_comm_delta, ref_id,
                    tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
                ) VALUES (?, NULL, 'ADJUSTMENT', ?, ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'RELEASED', ?, ?, ?)
                """,
                (
                    entry_id,
                    posting_period,
                    source_period,
                    country,
                    ccy,
                    merchant_id,
                    agent_id,
                    fmt_amt(delta_m, decimals),
                    fmt_amt(delta_p, decimals),
                    fmt_amt(delta_a, decimals),
                    zero_str,
                    zero_str,
                    zero_str,
                    zero_str,
                    fmt_amt(delta_p, decimals),
                    fmt_amt(delta_a, decimals),
                    ref_id,
                    settled_at,
                    recorded_at,
                    f"Monthly progressive bracket settlement adjustment [source_period={source_period}] ({ref_id})",
                ),
            )

            self.account_service.apply_settled_delta(
                conn, merchant_id, ccy, decimals, delta_m, ref_id, "BRACKET_ADJUSTMENT", settled_at, recorded_at
            )
            if agent_id:
                self.account_service.apply_settled_delta(
                    conn, agent_id, ccy, decimals, delta_a, ref_id, "BRACKET_ADJUSTMENT", settled_at, recorded_at
                )
            self.account_service.apply_settled_delta(
                conn, "HQ", ccy, decimals, delta_p, ref_id, "BRACKET_ADJUSTMENT", settled_at, recorded_at
            )

            adjustments.append({
                "merchant_id": merchant_id,
                "currency": ccy,
                "delta_merchant_net": fmt_amt(delta_m, decimals),
                "delta_platform_net": fmt_amt(delta_p, decimals),
                "delta_agent_net": fmt_amt(delta_a, decimals),
            })

        return adjustments

    # -------------------- #26 组织视角账本汇总查询 --------------------
    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        period = (query.get("period") or "").strip() or None
        as_of = (query.get("as_of") or "").strip() or None
        attribution_mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
        if attribution_mode not in ("OCCURRENCE", "CURRENT"):
            return 400, {"ok": False, "error": "INVALID_ATTRIBUTION_MODE"}
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            org_map = self.org_service.resolve_org_map(conn, as_of=as_of)
            if org_id not in org_map and org_id != "HQ":
                return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

            actor_id = get_actor_id()
            if not self.org_service.check_actor_can_access_org(conn, actor_id, org_id, as_of=as_of, org_map=org_map):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            root_node = org_map.get(org_id, {"node_id": "HQ", "node_type": "HQ", "parent_id": None})
            root_type = root_node["node_type"]

            children_by_parent: dict[str, list[str]] = {}
            for nid, node in org_map.items():
                pid = node.get("parent_id")
                if pid:
                    children_by_parent.setdefault(pid, []).append(nid)

            subtree_ids: set[str] = {org_id}
            stack = [org_id]
            while stack:
                curr = stack.pop()
                for ch in children_by_parent.get(curr, []):
                    if ch not in subtree_ids:
                        subtree_ids.add(ch)
                        stack.append(ch)

            all_entries = conn.execute("SELECT * FROM ledger_entries ORDER BY seq_id ASC").fetchall()
            matched_entries: list[dict[str, Any]] = []
            totals_dec: dict[str, dict[str, Decimal]] = {}
            ccy_decimals: dict[str, int] = {}

            for le in all_entries:
                if as_of and (not iso_le(le["recorded_at"], as_of) or not iso_le(le["occurred_at"], as_of)):
                    continue
                if period and le["period"] != period:
                    continue

                if root_type == "HQ":
                    is_match = True
                elif attribution_mode == "OCCURRENCE":
                    if root_type == "STORE":
                        is_match = (le["store_id"] == org_id)
                    elif root_type == "MERCHANT":
                        is_match = (le["merchant_id"] == org_id)
                    elif root_type == "AGENT":
                        is_match = (le["agent_id"] == org_id)
                    else:
                        is_match = (
                            le["store_id"] in subtree_ids
                            or le["merchant_id"] in subtree_ids
                            or le["agent_id"] in subtree_ids
                        )
                else:
                    st_id = le["store_id"]
                    if st_id and st_id in org_map:
                        is_match = (st_id in subtree_ids)
                    elif le["merchant_id"] and le["merchant_id"] in org_map:
                        is_match = (le["merchant_id"] in subtree_ids)
                    else:
                        is_match = (
                            le["store_id"] in subtree_ids
                            or le["merchant_id"] in subtree_ids
                            or le["agent_id"] in subtree_ids
                        )

                if not is_match:
                    continue

                ccy = le["currency"]
                if ccy not in ccy_decimals:
                    ccy_decimals[ccy] = self.org_service.get_currency_decimals(conn, ccy)
                dec = ccy_decimals[ccy]
                zero = quantize_amt(Decimal("0"), dec)

                if ccy not in totals_dec:
                    totals_dec[ccy] = {
                        "merchant_delta": zero,
                        "platform_delta": zero,
                        "agent_delta": zero,
                        "rider_delta": zero,
                        "tax_delta": zero,
                        "customer_cash_delta": zero,
                    }

                m_d = quantize_amt(to_dec(le["merchant_delta"]) or zero, dec)
                p_d = quantize_amt(to_dec(le["platform_delta"]) or zero, dec)
                a_d = quantize_amt(to_dec(le["agent_delta"]) or zero, dec)
                r_d = quantize_amt(to_dec(le["rider_delta"]) or zero, dec)
                t_d = quantize_amt(to_dec(le["tax_delta"]) or zero, dec)
                c_d = quantize_amt(to_dec(le["customer_cash_delta"]) or zero, dec)

                totals_dec[ccy]["merchant_delta"] = quantize_amt(totals_dec[ccy]["merchant_delta"] + m_d, dec)
                totals_dec[ccy]["platform_delta"] = quantize_amt(totals_dec[ccy]["platform_delta"] + p_d, dec)
                totals_dec[ccy]["agent_delta"] = quantize_amt(totals_dec[ccy]["agent_delta"] + a_d, dec)
                totals_dec[ccy]["rider_delta"] = quantize_amt(totals_dec[ccy]["rider_delta"] + r_d, dec)
                totals_dec[ccy]["tax_delta"] = quantize_amt(totals_dec[ccy]["tax_delta"] + t_d, dec)
                totals_dec[ccy]["customer_cash_delta"] = quantize_amt(totals_dec[ccy]["customer_cash_delta"] + c_d, dec)

                matched_entries.append({
                    "entry_id": le["entry_id"],
                    "order_id": le["order_id"],
                    "entry_type": le["entry_type"],
                    "period": le["period"],
                    "currency": ccy,
                    "store_id": le["store_id"],
                    "merchant_id": le["merchant_id"],
                    "agent_id": le["agent_id"],
                    "rider_id": le["rider_id"],
                    "merchant_delta": fmt_amt(m_d, dec),
                    "platform_delta": fmt_amt(p_d, dec),
                    "agent_delta": fmt_amt(a_d, dec),
                    "rider_delta": fmt_amt(r_d, dec),
                    "tax_delta": fmt_amt(t_d, dec),
                    "customer_cash_delta": fmt_amt(c_d, dec),
                    "occurred_at": le["occurred_at"],
                    "recorded_at": le["recorded_at"],
                    "explanation": le["explanation"],
                })

            totals_by_currency: dict[str, dict[str, str]] = {}
            for ccy, tmap in totals_dec.items():
                dec = ccy_decimals[ccy]
                totals_by_currency[ccy] = {k: fmt_amt(v, dec) for k, v in tmap.items()}

            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": attribution_mode,
                "entry_count": len(matched_entries),
                "totals_by_currency": totals_by_currency,
                "entries": matched_entries,
            }
        finally:
            conn.close()

    # -------------------- #27 骑手收入对账单查询 --------------------
    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        currency = (query.get("currency") or "").strip().upper() or None
        period = (query.get("period") or "").strip() or None
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            actor_id = get_actor_id()
            if not self.org_service.check_actor_can_access_entity(conn, actor_id, rider_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            if not currency:
                acc_row = conn.execute(
                    "SELECT currency FROM accounts WHERE entity_id = ? LIMIT 1",
                    (rider_id,),
                ).fetchone()
                if acc_row:
                    currency = acc_row["currency"]
                else:
                    r_info = self.org_service.get_rider_at(conn, rider_id, as_of=as_of)
                    if r_info and r_info.get("country"):
                        rule_row = conn.execute(
                            "SELECT settlement_currency FROM rules WHERE country = ? ORDER BY seq_id DESC LIMIT 1",
                            (r_info["country"],),
                        ).fetchone()
                        if rule_row:
                            currency = rule_row["settlement_currency"]
                currency = currency or "EUR"

            decimals = self.org_service.get_currency_decimals(conn, currency)
            zero = quantize_amt(Decimal("0"), decimals)

            _, bal_resp = self.account_service.get_account_balance(
                rider_id, {"currency": currency, **({"as_of": as_of} if as_of else {})}
            )
            pending_balance = bal_resp.get("pending_balance", fmt_amt(zero, decimals))
            settled_balance = bal_resp.get("settled_balance", fmt_amt(zero, decimals))

            le_rows = conn.execute(
                "SELECT rider_delta, period, occurred_at, recorded_at FROM ledger_entries WHERE rider_id = ? AND currency = ?",
                (rider_id, currency),
            ).fetchall()
            total_earned = zero
            for le in le_rows:
                if as_of and (not iso_le(le["recorded_at"], as_of) or not iso_le(le["occurred_at"], as_of)):
                    continue
                if period and le["period"] != period:
                    continue
                total_earned = quantize_amt(total_earned + (to_dec(le["rider_delta"]) or zero), decimals)

            ord_rows = conn.execute(
                "SELECT status, occurred_at, settled_recorded_at, splits_json FROM orders WHERE rider_id = ? AND settlement_currency = ?",
                (rider_id, currency),
            ).fetchall()
            completed_count = 0
            cancelled_comp_count = 0
            for o in ord_rows:
                occ = o["occurred_at"]
                rec = o["settled_recorded_at"]
                if not occ or not rec:
                    continue
                if as_of and (not iso_le(rec, as_of) or not iso_le(occ, as_of)):
                    continue
                if period and extract_period(occ) != period:
                    continue
                if o["status"] == "COMPLETED":
                    completed_count += 1
                elif o["status"] == "CANCELLED":
                    sp = json.loads(o["splits_json"] or "{}")
                    r_net = to_dec(sp.get("rider_net", "0")) or zero
                    if r_net > zero:
                        cancelled_comp_count += 1

            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": currency,
                "pending_balance": pending_balance,
                "settled_balance": settled_balance,
                "total_earned": fmt_amt(total_earned, decimals),
                "completed_orders_count": completed_count,
                "cancelled_comp_count": cancelled_comp_count,
            }
        finally:
            conn.close()

    # -------------------- #28 商家月度税务与发票预览单 --------------------
    def preview_merchant_invoice(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        period = (query.get("period") or "").strip()
        currency = (query.get("currency") or "EUR").strip().upper()
        as_of = (query.get("as_of") or "").strip() or None

        if not period or not currency:
            return 400, {"ok": False, "error": "MISSING_PERIOD_OR_CURRENCY"}
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            actor_id = get_actor_id()
            if not self.org_service.check_actor_can_access_org(conn, actor_id, merchant_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = self.org_service.get_currency_decimals(conn, currency)
            zero = quantize_amt(Decimal("0"), decimals)

            le_rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE merchant_id = ? AND period = ? AND currency = ? ORDER BY seq_id ASC",
                (merchant_id, period, currency),
            ).fetchall()

            gross_customer_paid = zero
            total_order_tax = zero
            net_merchant_revenue = zero
            tax_by_cat_dec: dict[str, Decimal] = {}

            for le in le_rows:
                if as_of and (not iso_le(le["recorded_at"], as_of) or not iso_le(le["occurred_at"], as_of)):
                    continue
                c_d = quantize_amt(to_dec(le["customer_cash_delta"]) or zero, decimals)
                m_d = quantize_amt(to_dec(le["merchant_delta"]) or zero, decimals)
                t_d = quantize_amt(to_dec(le["tax_delta"]) or zero, decimals)

                gross_customer_paid = quantize_amt(gross_customer_paid + c_d, decimals)
                net_merchant_revenue = quantize_amt(net_merchant_revenue + m_d, decimals)

                if le["entry_type"] in ("SETTLEMENT", "REFUND"):
                    total_order_tax = quantize_amt(total_order_tax + t_d, decimals)
                    ltb = json.loads(le["tax_breakdown_json"] or "{}")
                    for cat, val in ltb.items():
                        v_dec = quantize_amt(to_dec(val) or zero, decimals)
                        tax_by_cat_dec[cat] = quantize_amt(tax_by_cat_dec.get(cat, zero) + v_dec, decimals)

            vas_rows = conn.execute(
                "SELECT amount_ex_tax, tax_amount, occurred_at, recorded_at FROM vas_charges "
                "WHERE merchant_id = ? AND period = ? AND currency = ?",
                (merchant_id, period, currency),
            ).fetchall()

            vas_ex_tax = zero
            vas_tax = zero
            for vr in vas_rows:
                if as_of and (not iso_le(vr["recorded_at"], as_of) or not iso_le(vr["occurred_at"], as_of)):
                    continue
                vas_ex_tax = quantize_amt(vas_ex_tax + (to_dec(vr["amount_ex_tax"]) or zero), decimals)
                vas_tax = quantize_amt(vas_tax + (to_dec(vr["tax_amount"]) or zero), decimals)

            tax_by_category_str = {
                cat: fmt_amt(val, decimals)
                for cat, val in tax_by_cat_dec.items()
            }

            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": currency,
                "gross_customer_paid": fmt_amt(gross_customer_paid, decimals),
                "total_tax": fmt_amt(total_order_tax, decimals),
                "tax_by_category": tax_by_category_str,
                "value_added_fees_ex_tax": fmt_amt(vas_ex_tax, decimals),
                "value_added_tax": fmt_amt(vas_tax, decimals),
                "net_merchant_revenue": fmt_amt(net_merchant_revenue, decimals),
            }
        finally:
            conn.close()
