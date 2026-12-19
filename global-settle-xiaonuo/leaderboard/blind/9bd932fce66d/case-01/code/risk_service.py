# -*- coding: utf-8 -*-
"""风控争议冻结仲裁、商家增值服务扣费、穿仓欠款主动追偿与月度超额累进阶梯清算服务模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import DatabaseManager, check_stage_fault
from ledger_service import LedgerService, PoolMovement, read_order_pending_splits
from money import (
    ONE,
    ZERO,
    ConflictError,
    NotFoundError,
    ValidationError,
    canonical_ts,
    fmt_money,
    month_period,
    now_iso,
    quantize_money,
    to_decimal,
    to_non_negative_decimal,
    to_positive_decimal,
)
from org_service import OrgService
from pricing import progressive_commission_cumulative_exact
from rule_service import RuleService

VALID_VERDICTS = frozenset({"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"})


class RiskService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgService,
        rule_service: RuleService,
        ledger_service: LedgerService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.rule_service = rule_service
        self.ledger_service = ledger_service

    # -------------------- #20 立案发起投诉争议冻结 --------------------

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        dispute_id = (payload.get("dispute_id") or "").strip()
        merchant_id = (payload.get("merchant_id") or "").strip()
        currency = (payload.get("currency") or "").strip().upper()
        if not dispute_id or not merchant_id or not currency:
            raise ValidationError("dispute_id, merchant_id, currency are required")

        freeze_amount = to_non_negative_decimal(payload.get("freeze_amount", "0"), "freeze_amount")
        order_id = (payload.get("order_id") or "").strip() or None
        reason = str(payload.get("reason") or "")
        opened_raw = payload.get("opened_at") or now_iso()
        opened_ts = canonical_ts(opened_raw, "opened_at")
        rec_raw = payload.get("recorded_at") or opened_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT dispute_id, status, current_frozen_amount, currency_decimals FROM disputes WHERE dispute_id = ?",
                (dispute_id,),
            ).fetchone()
            if existing:
                dec = int(existing["currency_decimals"])
                return 200, {
                    "ok": True,
                    "dispute_id": existing["dispute_id"],
                    "status": existing["status"],
                    "frozen_amount": fmt_money(to_decimal(existing["current_frozen_amount"]), dec),
                }

            decimals = self.rule_service.get_currency_decimals(conn, currency)
            freeze_q = quantize_money(freeze_amount, decimals)

            # 解析商家所属代理与国家（若关联订单且发生 ASSUME_LIABILITIES 过户，责任归属承债新商家）
            agent_id = None
            country = ""
            if order_id:
                ord_row = conn.execute(
                    """
                    SELECT store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
                           country, ordered_at
                    FROM orders WHERE order_id = ?
                    """,
                    (order_id,),
                ).fetchone()
                if ord_row:
                    liable_m, liable_a = self.org_service.resolve_liability_owner(
                        conn,
                        store_id=ord_row["store_id"],
                        orig_merchant_id=ord_row["merchant_id_at_occurrence"] or merchant_id,
                        orig_agent_id=ord_row["agent_id_at_occurrence"],
                        order_ordered_at=ord_row["ordered_at"],
                        event_occurred_at=opened_ts,
                    )
                    if liable_m:
                        merchant_id = liable_m
                    agent_id = liable_a
                    country = ord_row["country"] or ""
            if not agent_id or not country:
                org_snap = self.org_service.load_org_snapshot(conn, at_ts=opened_ts)
                m_node = org_snap.get(merchant_id)
                if m_node:
                    if not agent_id:
                        agent_id = m_node["parent_id"]
                    if not country:
                        country = m_node["country"] or ""

            conn.execute(
                """
                INSERT INTO disputes(
                    dispute_id, order_id, merchant_id, agent_id, country, currency, currency_decimals,
                    freeze_amount, current_frozen_amount, reason, status,
                    opened_at, opened_at_raw, opened_recorded_at, opened_recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?)
                """,
                (
                    dispute_id,
                    order_id,
                    merchant_id,
                    agent_id,
                    country,
                    currency,
                    decimals,
                    fmt_money(freeze_q, decimals),
                    fmt_money(freeze_q, decimals),
                    reason,
                    opened_ts,
                    opened_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

            if freeze_q > ZERO:
                self.ledger_service.apply_movements_batch(
                    conn,
                    [
                        PoolMovement(
                            merchant_id, currency, "FROZEN", freeze_q, "DISPUTE_OPEN", dispute_id, opened_ts, rec_ts
                        )
                    ],
                )

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "OPEN",
            "frozen_amount": fmt_money(freeze_q, decimals),
        }

    # -------------------- #21 仲裁结案与责任扣罚 --------------------

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        dispute_id = (dispute_id or "").strip()
        verdict = (payload.get("verdict") or "").strip().upper()
        if not dispute_id:
            raise ValidationError("dispute_id is required")
        if verdict not in VALID_VERDICTS:
            raise ValidationError(f"Invalid verdict: {verdict}")

        penalty_raw = to_non_negative_decimal(payload.get("penalty_total", "0"), "penalty_total")
        m_ratio = to_non_negative_decimal(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
        if m_ratio > ONE:
            raise ValidationError("merchant_penalty_ratio must be in [0, 1]")

        occ_raw = payload.get("occurred_at") or now_iso()
        occ_ts = canonical_ts(occ_raw, "occurred_at")
        rec_raw = payload.get("recorded_at") or occ_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")
        event_id = (payload.get("event_id") or f"EVT_DRES_{dispute_id}").strip()

        with self.db.transaction(immediate=True) as conn:
            disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if disp is None:
                raise NotFoundError(f"Dispute not found: {dispute_id}")

            if disp["status"] == "RESOLVED":
                if disp["resolved_event_id"] == event_id or disp["verdict"] == verdict:
                    return 200, {
                        "ok": True,
                        "dispute_id": dispute_id,
                        "status": "RESOLVED",
                        "verdict": disp["verdict"],
                        "duplicate": True,
                    }
                raise ConflictError(f"Dispute {dispute_id} already resolved with verdict={disp['verdict']}")

            currency = disp["currency"]
            decimals = int(disp["currency_decimals"])
            z = quantize_money(ZERO, decimals)
            frozen_merchant_id = disp["merchant_id"]
            merchant_id = disp["merchant_id"]
            agent_id = disp["agent_id"]
            country = disp["country"] or ""
            freeze_amt = to_decimal(disp["current_frozen_amount"])

            # 若关联订单在立案后、结案前发生 ASSUME_LIABILITIES 过户，仲裁扣罚归承债新商家及其代理
            store_id = ""
            if disp["order_id"]:
                o_row = conn.execute(
                    """
                    SELECT store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
                           country, ordered_at
                    FROM orders WHERE order_id = ?
                    """,
                    (disp["order_id"],),
                ).fetchone()
                if o_row:
                    store_id = o_row["store_id"]
                    if not country:
                        country = o_row["country"] or ""
                    liable_m, liable_a = self.org_service.resolve_liability_owner(
                        conn,
                        store_id=o_row["store_id"],
                        orig_merchant_id=o_row["merchant_id_at_occurrence"] or merchant_id,
                        orig_agent_id=o_row["agent_id_at_occurrence"] or agent_id,
                        order_ordered_at=o_row["ordered_at"],
                        event_occurred_at=occ_ts,
                    )
                    if liable_m:
                        merchant_id = liable_m
                    if liable_a:
                        agent_id = liable_a

            if not agent_id:
                org_snap = self.org_service.load_org_snapshot(conn, at_ts=occ_ts)
                m_node = org_snap.get(merchant_id)
                if m_node:
                    agent_id = m_node["parent_id"]
                    if not country:
                        country = m_node["country"] or ""

            if verdict == "DISMISS":
                penalty_q = z
                m_pen = z
                a_pen = z
                entry_type = "DISPUTE_DISMISS"
                explanation = f"Dispute {dispute_id} dismissed and unfrozen"
            elif verdict == "MERCHANT_PENALTY":
                penalty_q = quantize_money(penalty_raw, decimals)
                m_pen = penalty_q
                a_pen = z
                entry_type = "DISPUTE_PENALTY"
                explanation = f"Dispute {dispute_id} merchant penalty {fmt_money(m_pen, decimals)}"
            else:  # SPLIT_LIABILITY
                penalty_q = quantize_money(penalty_raw, decimals)
                m_pen = quantize_money(penalty_q * m_ratio, decimals)
                a_pen = quantize_money(penalty_q - m_pen, decimals)
                entry_type = "DISPUTE_PENALTY"
                explanation = (
                    f"Dispute {dispute_id} split liability: merchant={fmt_money(m_pen, decimals)}, "
                    f"agent={fmt_money(a_pen, decimals)}"
                )

            p_gain = quantize_money(m_pen + a_pen, decimals)

            conn.execute(
                """
                UPDATE disputes SET
                    status = 'RESOLVED',
                    verdict = ?,
                    penalty_total = ?,
                    merchant_penalty_ratio = ?,
                    current_frozen_amount = ?,
                    resolved_event_id = ?,
                    resolved_at = ?,
                    resolved_at_raw = ?,
                    resolved_recorded_at = ?,
                    resolved_recorded_at_raw = ?
                WHERE dispute_id = ?
                """,
                (
                    verdict,
                    fmt_money(penalty_q, decimals),
                    format(m_ratio, "f"),
                    fmt_money(z, decimals),
                    event_id,
                    occ_ts,
                    occ_raw,
                    rec_ts,
                    rec_raw,
                    dispute_id,
                ),
            )

            check_stage_fault("FAIL_MID_DISPUTE")

            # 仲裁结案必须全部进总账闭环（五方之和严格为 0）
            self.ledger_service.append_ledger_entry(
                conn,
                order_id=disp["order_id"] or dispute_id,
                entry_type=entry_type,
                period=month_period(occ_raw),
                country=country,
                currency=currency,
                decimals=decimals,
                store_id=store_id,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=quantize_money(-m_pen, decimals),
                platform_delta=p_gain,
                agent_delta=quantize_money(-a_pen, decimals),
                rider_delta=z,
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=occ_ts,
                occurred_at_raw=occ_raw,
                recorded_at=rec_ts,
                recorded_at_raw=rec_raw,
                explanation=explanation,
            )

            # 先解冻争议冻结额（归原冻结主体），再向责任方扣除罚没款
            keys = {(frozen_merchant_id, currency), (merchant_id, currency), ("PLATFORM", currency)}
            if agent_id and a_pen > ZERO:
                keys.add((agent_id, currency))
            running = self.ledger_service.load_balance_rows(conn, keys)
            movements: list[PoolMovement] = []

            if freeze_amt > ZERO:
                running[(frozen_merchant_id, currency)]["frozen_balance"] -= freeze_amt
                movements.append(
                    PoolMovement(
                        frozen_merchant_id, currency, "FROZEN", -freeze_amt, "DISPUTE_UNFREEZE", dispute_id, occ_ts, rec_ts
                    )
                )

            if m_pen > ZERO:
                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id=merchant_id,
                        currency=currency,
                        amount=-m_pen,
                        ref_type="DISPUTE_PENALTY",
                        ref_id=dispute_id,
                        occurred_at=occ_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )
            if a_pen > ZERO and agent_id:
                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id=agent_id,
                        currency=currency,
                        amount=-a_pen,
                        ref_type="DISPUTE_PENALTY",
                        ref_id=dispute_id,
                        occurred_at=occ_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )
            if p_gain > ZERO:
                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id="PLATFORM",
                        currency=currency,
                        amount=p_gain,
                        ref_type="DISPUTE_PENALTY",
                        ref_id=dispute_id,
                        occurred_at=occ_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )

            self.ledger_service.apply_movements_batch(
                conn, movements, preloaded_balances=running, already_updated_in_memory=True
            )

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": verdict,
        }

    # -------------------- #22 查询争议详情 --------------------

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        dispute_id = (dispute_id or "").strip()
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if disp is None:
                raise NotFoundError(f"Dispute not found: {dispute_id}")
            if as_of_ts is not None and disp["opened_recorded_at"] > as_of_ts:
                raise NotFoundError(f"Dispute {dispute_id} not yet recorded as_of {as_of_raw}")

            self.org_service.check_entity_access(conn, disp["merchant_id"], as_of_ts=as_of_ts)

            dec = int(disp["currency_decimals"])
            z = quantize_money(ZERO, dec)
            resolved_visible = disp["status"] == "RESOLVED" and (
                as_of_ts is None
                or (disp["resolved_recorded_at"] is not None and disp["resolved_recorded_at"] <= as_of_ts)
            )
            if resolved_visible:
                status = "RESOLVED"
                verdict = disp["verdict"]
                frozen_str = fmt_money(z, dec)
                penalty_str = fmt_money(to_decimal(disp["penalty_total"]), dec)
            else:
                status = "OPEN"
                verdict = None
                frozen_str = fmt_money(to_decimal(disp["freeze_amount"]), dec)
                penalty_str = fmt_money(z, dec)

            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": disp["order_id"],
                "merchant_id": disp["merchant_id"],
                "currency": disp["currency"],
                "status": status,
                "verdict": verdict,
                "frozen_amount": frozen_str,
                "penalty_total": penalty_str,
            }

    # -------------------- #23 扣收商家增值服务费 --------------------

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        charge_id = (payload.get("charge_id") or "").strip()
        merchant_id = (payload.get("merchant_id") or "").strip()
        country = (payload.get("country") or "").strip().upper()
        currency = (payload.get("currency") or "").strip().upper()
        service_type = (payload.get("service_type") or "SERVICE_FEE").strip().upper()
        if not charge_id or not merchant_id or not country or not currency:
            raise ValidationError("charge_id, merchant_id, country, currency are required")

        amount_ex_tax = to_non_negative_decimal(payload.get("amount_ex_tax"), "amount_ex_tax")
        tax_rate = to_non_negative_decimal(payload.get("tax_rate", "0"), "tax_rate")
        occ_raw = payload.get("occurred_at") or now_iso()
        occ_ts = canonical_ts(occ_raw, "occurred_at")
        rec_raw = payload.get("recorded_at") or occ_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT charge_id, total_charged, debt_incurred, currency_decimals FROM value_added_charges WHERE charge_id = ?",
                (charge_id,),
            ).fetchone()
            if existing:
                dec = int(existing["currency_decimals"])
                return 200, {
                    "ok": True,
                    "charge_id": existing["charge_id"],
                    "total_charged": fmt_money(to_decimal(existing["total_charged"]), dec),
                    "debt_incurred": fmt_money(to_decimal(existing["debt_incurred"]), dec),
                }

            decimals = self.rule_service.get_currency_decimals(conn, currency)
            z = quantize_money(ZERO, decimals)
            ex_tax_q = quantize_money(amount_ex_tax, decimals)
            tax_q = quantize_money(ex_tax_q * tax_rate, decimals)
            total_q = quantize_money(ex_tax_q + tax_q, decimals)

            org_snap = self.org_service.load_org_snapshot(conn, at_ts=occ_ts)
            agent_id = org_snap[merchant_id]["parent_id"] if merchant_id in org_snap else None

            keys = {(merchant_id, currency), ("PLATFORM", currency), ("TAX", currency)}
            running = self.ledger_service.load_balance_rows(conn, keys)
            debt_before = running[(merchant_id, currency)]["debt_balance"]

            movements: list[PoolMovement] = []
            movements.extend(
                self.ledger_service.plan_settled_delta(
                    entity_id=merchant_id,
                    currency=currency,
                    amount=-total_q,
                    ref_type="VALUE_ADDED_FEE",
                    ref_id=charge_id,
                    occurred_at=occ_ts,
                    recorded_at=rec_ts,
                    running_balances=running,
                )
            )
            movements.extend(
                self.ledger_service.plan_settled_delta(
                    entity_id="PLATFORM",
                    currency=currency,
                    amount=ex_tax_q,
                    ref_type="VALUE_ADDED_FEE",
                    ref_id=charge_id,
                    occurred_at=occ_ts,
                    recorded_at=rec_ts,
                    running_balances=running,
                )
            )
            movements.extend(
                self.ledger_service.plan_settled_delta(
                    entity_id="TAX",
                    currency=currency,
                    amount=tax_q,
                    ref_type="VALUE_ADDED_FEE",
                    ref_id=charge_id,
                    occurred_at=occ_ts,
                    recorded_at=rec_ts,
                    running_balances=running,
                )
            )

            debt_after = running[(merchant_id, currency)]["debt_balance"]
            debt_incurred = quantize_money(max(ZERO, debt_after - debt_before), decimals)

            conn.execute(
                """
                INSERT INTO value_added_charges(
                    charge_id, merchant_id, agent_id, country, currency, currency_decimals,
                    service_type, amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
                    period, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    charge_id,
                    merchant_id,
                    agent_id,
                    country,
                    currency,
                    decimals,
                    service_type,
                    fmt_money(ex_tax_q, decimals),
                    format(tax_rate, "f"),
                    fmt_money(tax_q, decimals),
                    fmt_money(total_q, decimals),
                    fmt_money(debt_incurred, decimals),
                    month_period(occ_raw),
                    occ_ts,
                    occ_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

            self.ledger_service.append_ledger_entry(
                conn,
                order_id=charge_id,
                entry_type="VALUE_ADDED_FEE",
                period=month_period(occ_raw),
                country=country,
                currency=currency,
                decimals=decimals,
                store_id="",
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=quantize_money(-total_q, decimals),
                platform_delta=ex_tax_q,
                agent_delta=z,
                rider_delta=z,
                tax_delta=tax_q,
                customer_cash_delta=z,
                occurred_at=occ_ts,
                occurred_at_raw=occ_raw,
                recorded_at=rec_ts,
                recorded_at_raw=rec_raw,
                explanation=f"Value-added service charge {charge_id} ({service_type})",
            )

            self.ledger_service.apply_movements_batch(
                conn, movements, preloaded_balances=running, already_updated_in_memory=True
            )

        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": fmt_money(total_q, decimals),
            "debt_incurred": fmt_money(debt_incurred, decimals),
        }

    # -------------------- #24 穿仓欠款主动追偿冲抵 --------------------

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        clawback_id = (payload.get("clawback_id") or "").strip()
        merchant_id = (payload.get("merchant_id") or "").strip()
        currency = (payload.get("currency") or "").strip().upper()
        if not clawback_id or not merchant_id or not currency:
            raise ValidationError("clawback_id, merchant_id, currency are required")
        rec_raw = payload.get("recorded_at") or now_iso()
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            decimals = self.rule_service.get_currency_decimals(conn, currency)
            existing = conn.execute(
                "SELECT clawback_id, merchant_id, recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?",
                (clawback_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "clawback_id": existing["clawback_id"],
                    "merchant_id": existing["merchant_id"],
                    "recovered_amount": fmt_money(to_decimal(existing["recovered_amount"]), decimals),
                    "remaining_debt": fmt_money(to_decimal(existing["remaining_debt"]), decimals),
                }

            running = self.ledger_service.load_balance_rows(conn, {(merchant_id, currency)})
            bal = running[(merchant_id, currency)]
            debt_before = bal["debt_balance"]
            movements: list[PoolMovement] = []
            recovered = ZERO

            if debt_before > ZERO:
                # 1) 先用账上现有未提现可用已结算余额冲抵欠款
                avail_settled = max(
                    ZERO,
                    bal["settled_balance"]
                    - bal["frozen_balance"]
                    - bal["withdrawn_total"]
                    - bal["pending_withdrawal"],
                )
                if avail_settled > ZERO and bal["debt_balance"] > ZERO:
                    offset = min(avail_settled, bal["debt_balance"])
                    bal["settled_balance"] -= offset
                    bal["debt_balance"] -= offset
                    recovered += offset
                    movements.append(
                        PoolMovement(merchant_id, currency, "SETTLED", -offset, "DEBT_CLAWBACK", clawback_id, rec_ts, rec_ts)
                    )
                    movements.append(
                        PoolMovement(merchant_id, currency, "DEBT", -offset, "DEBT_CLAWBACK", clawback_id, rec_ts, rec_ts)
                    )

                # 2) 将该商家当前名下已满担保期的待结算款提前结转（含承债过户承接的在途单）
                matured = conn.execute(
                    """
                    SELECT order_id, currency_decimals, splits_json, pending_splits_json
                    FROM orders
                    WHERE COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) = ?
                      AND settlement_currency = ?
                      AND funds_stage = 'PENDING'
                      AND status IN ('COMPLETED', 'CANCELLED')
                      AND release_eligible_at IS NOT NULL
                      AND release_eligible_at <= ?
                    ORDER BY settled_at ASC, order_id ASC
                    """,
                    (merchant_id, currency, rec_ts),
                ).fetchall()

                for o in matured:
                    o_dec = int(o["currency_decimals"]) if o["currency_decimals"] is not None else decimals
                    pend = read_order_pending_splits(o)
                    m_amt = pend["merchant_net"]
                    if m_amt == ZERO:
                        continue

                    bal["pending_balance"] -= m_amt
                    ref_id = f"{clawback_id}:{o['order_id']}"
                    movements.append(
                        PoolMovement(merchant_id, currency, "PENDING", -m_amt, "DEBT_CLAWBACK_RELEASE", ref_id, rec_ts, rec_ts)
                    )
                    d_before_step = bal["debt_balance"]
                    movements.extend(
                        self.ledger_service.plan_settled_delta(
                            entity_id=merchant_id,
                            currency=currency,
                            amount=m_amt,
                            ref_type="DEBT_CLAWBACK_RELEASE",
                            ref_id=ref_id,
                            occurred_at=rec_ts,
                            recorded_at=rec_ts,
                            running_balances=running,
                        )
                    )
                    if bal["debt_balance"] < d_before_step:
                        recovered += d_before_step - bal["debt_balance"]

                    # 更新该订单剩余待释放金额（不干扰同单代理与骑手的待释放金额）
                    pend["merchant_net"] = quantize_money(ZERO, o_dec)
                    all_zero = pend["agent_net"] == ZERO and pend["rider_net"] == ZERO
                    if all_zero:
                        conn.execute(
                            """
                            UPDATE orders
                            SET funds_stage = 'RELEASED',
                                pending_splits_json = ?,
                                release_id = ?,
                                released_at = ?,
                                released_recorded_at = ?
                            WHERE order_id = ?
                            """,
                            (
                                json.dumps({k: fmt_money(v, o_dec) for k, v in pend.items()}),
                                clawback_id,
                                rec_ts,
                                rec_ts,
                                o["order_id"],
                            ),
                        )
                    else:
                        conn.execute(
                            "UPDATE orders SET pending_splits_json = ? WHERE order_id = ?",
                            (json.dumps({k: fmt_money(v, o_dec) for k, v in pend.items()}), o["order_id"]),
                        )

            check_stage_fault("FAIL_MID_CLAWBACK")

            if movements:
                self.ledger_service.apply_movements_batch(
                    conn, movements, preloaded_balances=running, already_updated_in_memory=True
                )

            recovered_q = quantize_money(recovered, decimals)
            remaining_q = quantize_money(bal["debt_balance"], decimals)
            conn.execute(
                """
                INSERT INTO debt_clawbacks(
                    clawback_id, merchant_id, currency, recovered_amount, remaining_debt,
                    recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clawback_id,
                    merchant_id,
                    currency,
                    fmt_money(recovered_q, decimals),
                    fmt_money(remaining_q, decimals),
                    rec_ts,
                    rec_raw,
                ),
            )

        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": fmt_money(recovered_q, decimals),
            "remaining_debt": fmt_money(remaining_q, decimals),
        }

    # -------------------- #25 月度超额累进阶梯清算回补 --------------------

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        settlement_id = (payload.get("settlement_id") or "").strip()
        country = (payload.get("country") or "").strip().upper()
        period = (payload.get("period") or "").strip()
        if not settlement_id or not country or not period:
            raise ValidationError("settlement_id, country, period are required")

        settled_raw = payload.get("settled_at") or now_iso()
        settled_ts = canonical_ts(settled_raw, "settled_at")
        rec_raw = payload.get("recorded_at") or settled_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT settlement_id, period, adjusted_merchants_count, adjustments_json FROM bracket_settlements WHERE settlement_id = ?",
                (settlement_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "settlement_id": existing["settlement_id"],
                    "period": existing["period"],
                    "adjusted_merchants_count": int(existing["adjusted_merchants_count"]),
                    "adjustments": json.loads(existing["adjustments_json"] or "[]"),
                }

            orders = conn.execute(
                """
                SELECT order_id, store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
                       settlement_currency, currency_decimals, rule_id_used,
                       goods_net_settled, commission_base_settled,
                       platform_comm_settled, agent_comm_settled,
                       platform_coupon_settled, agent_coupon_settled,
                       refunded_comm_base, refunded_platform_comm, refunded_agent_comm,
                       splits_json, delivery_pricing_json, fx_rate_used
                FROM orders
                WHERE country = ? AND period = ? AND status = 'COMPLETED'
                ORDER BY settled_at ASC, order_id ASC
                """,
                (country, period),
            ).fetchall()

            # 按 (merchant_id, currency) 聚合该月全量已完成单
            groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
            for o in orders:
                mid = o["merchant_id_at_occurrence"]
                ccy = o["settlement_currency"]
                if mid and ccy:
                    groups.setdefault((mid, ccy), []).append(o)

            # 一次性读取历史已落账的月度阶梯调整（保障重跑幂等）
            prior_adjs: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
            if groups:
                mids = sorted({k[0] for k in groups})
                ph = ",".join("?" for _ in mids)
                p_rows = conn.execute(
                    f"""
                    SELECT merchant_id, currency, delta_platform_net, delta_agent_net
                    FROM bracket_merchant_adjustments
                    WHERE period = ? AND merchant_id IN ({ph})
                    """,
                    [period] + mids,
                ).fetchall()
                for pr in p_rows:
                    key = (pr["merchant_id"], pr["currency"])
                    pp, pa = prior_adjs.get(key, (ZERO, ZERO))
                    prior_adjs[key] = (pp + to_decimal(pr["delta_platform_net"]), pa + to_decimal(pr["delta_agent_net"]))

            adjustments_out: list[dict] = []
            affected_keys: set[tuple[str, str]] = set()
            planned_items: list[tuple[str, str | None, str, int, Decimal, Decimal, Decimal]] = []

            for (mid, ccy), m_orders in sorted(groups.items()):
                decimals = int(m_orders[0]["currency_decimals"]) if m_orders[0]["currency_decimals"] is not None else 2
                agent_id = m_orders[0]["agent_id_at_occurrence"]

                booked_plat = ZERO
                booked_agent = ZERO
                # 按生效阶梯配置分桶（支持同商家不同门店存在不同专属协议；通常只有 1 桶）
                gmv_by_tiers_key: dict[str, tuple[list[dict], Decimal]] = {}

                for o in m_orders:
                    fx = to_positive_decimal(o["fx_rate_used"] or "1", "fx_rate_used")
                    orig_base = (
                        to_decimal(o["commission_base_settled"])
                        if o["commission_base_settled"] is not None
                        else to_decimal(o["goods_net_settled"])
                    )
                    if o["platform_comm_settled"] is not None:
                        orig_p_comm = to_decimal(o["platform_comm_settled"])
                    else:
                        sp = json.loads(o["splits_json"] or "{}")
                        dp = json.loads(o["delivery_pricing_json"] or "{}")
                        cust_deliv = quantize_money(to_non_negative_decimal(dp.get("customer_delivery_fee", "0")) * fx, decimals)
                        orig_p_comm = quantize_money(
                            to_decimal(sp.get("platform_net", "0"))
                            + to_decimal(o["platform_coupon_settled"] or "0")
                            - cust_deliv
                            + to_decimal(sp.get("rider_net", "0")),
                            decimals,
                        )
                    if o["agent_comm_settled"] is not None:
                        orig_a_comm = to_decimal(o["agent_comm_settled"])
                    else:
                        sp = json.loads(o["splits_json"] or "{}")
                        orig_a_comm = quantize_money(
                            to_decimal(sp.get("agent_net", "0")) + to_decimal(o["agent_coupon_settled"] or "0"),
                            decimals,
                        )

                    net_base = max(ZERO, orig_base - to_decimal(o["refunded_comm_base"] or "0"))
                    booked_plat += orig_p_comm - to_decimal(o["refunded_platform_comm"] or "0")
                    booked_agent += orig_a_comm - to_decimal(o["refunded_agent_comm"] or "0")

                    eff_rule = self.rule_service.resolve_effective_rule(
                        conn,
                        country=country,
                        store_id=o["store_id"],
                        merchant_id=mid,
                        at_ts=settled_ts,
                    )
                    if eff_rule is None:
                        eff_rule = self.rule_service.resolve_rule_by_id(conn, o["rule_id_used"])
                    tiers = eff_rule["commission_tiers"] if eff_rule else []
                    t_key = json.dumps(tiers, sort_keys=True)
                    prev_tiers, prev_gmv = gmv_by_tiers_key.get(t_key, (tiers, ZERO))
                    gmv_by_tiers_key[t_key] = (prev_tiers, prev_gmv + net_base)

                prior_p, prior_a = prior_adjs.get((mid, ccy), (ZERO, ZERO))
                booked_plat += prior_p
                booked_agent += prior_a

                owed_plat_exact = ZERO
                owed_agent_exact = ZERO
                for tiers, bucket_gmv in gmv_by_tiers_key.values():
                    p_ex, a_ex = progressive_commission_cumulative_exact(tiers, bucket_gmv)
                    owed_plat_exact += p_ex
                    owed_agent_exact += a_ex

                owed_plat = quantize_money(owed_plat_exact, decimals)
                owed_agent = quantize_money(owed_agent_exact, decimals)

                delta_plat = quantize_money(owed_plat - booked_plat, decimals)
                delta_agent = quantize_money(owed_agent - booked_agent, decimals)
                delta_merch = quantize_money(-(delta_plat + delta_agent), decimals)

                if delta_plat == ZERO and delta_agent == ZERO:
                    continue

                planned_items.append((mid, agent_id, ccy, decimals, delta_merch, delta_plat, delta_agent))
                affected_keys.add((mid, ccy))
                affected_keys.add(("PLATFORM", ccy))
                if agent_id:
                    affected_keys.add((agent_id, ccy))

            running = self.ledger_service.load_balance_rows(conn, affected_keys)
            movements: list[PoolMovement] = []

            for mid, agent_id, ccy, dec, d_merch, d_plat, d_agent in planned_items:
                z = quantize_money(ZERO, dec)
                ref_id = f"{settlement_id}:{mid}"

                self.ledger_service.append_ledger_entry(
                    conn,
                    order_id=f"BRK:{settlement_id}:{mid}",
                    entry_type="ADJUSTMENT",
                    period=period,
                    country=country,
                    currency=ccy,
                    decimals=dec,
                    store_id="",
                    merchant_id=mid,
                    agent_id=agent_id,
                    rider_id=None,
                    merchant_delta=d_merch,
                    platform_delta=d_plat,
                    agent_delta=d_agent,
                    rider_delta=z,
                    tax_delta=z,
                    customer_cash_delta=z,
                    occurred_at=settled_ts,
                    occurred_at_raw=settled_raw,
                    recorded_at=rec_ts,
                    recorded_at_raw=rec_raw,
                    explanation=f"Monthly progressive bracket true-up ({settlement_id}, {period})",
                )

                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id=mid,
                        currency=ccy,
                        amount=d_merch,
                        ref_type="BRACKET_ADJUSTMENT",
                        ref_id=ref_id,
                        occurred_at=settled_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )
                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id="PLATFORM",
                        currency=ccy,
                        amount=d_plat,
                        ref_type="BRACKET_ADJUSTMENT",
                        ref_id=ref_id,
                        occurred_at=settled_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )
                if agent_id and d_agent != ZERO:
                    movements.extend(
                        self.ledger_service.plan_settled_delta(
                            entity_id=agent_id,
                            currency=ccy,
                            amount=d_agent,
                            ref_type="BRACKET_ADJUSTMENT",
                            ref_id=ref_id,
                            occurred_at=settled_ts,
                            recorded_at=rec_ts,
                            running_balances=running,
                        )
                    )

                conn.execute(
                    """
                    INSERT INTO bracket_merchant_adjustments(
                        settlement_id, merchant_id, period, currency,
                        delta_merchant_net, delta_platform_net, delta_agent_net, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        settlement_id,
                        mid,
                        period,
                        ccy,
                        fmt_money(d_merch, dec),
                        fmt_money(d_plat, dec),
                        fmt_money(d_agent, dec),
                        rec_ts,
                    ),
                )
                adjustments_out.append(
                    {
                        "merchant_id": mid,
                        "currency": ccy,
                        "delta_merchant_net": fmt_money(d_merch, dec),
                        "delta_platform_net": fmt_money(d_plat, dec),
                        "delta_agent_net": fmt_money(d_agent, dec),
                    }
                )

            check_stage_fault("FAIL_MID_BRACKET")

            if movements:
                self.ledger_service.apply_movements_batch(
                    conn, movements, preloaded_balances=running, already_updated_in_memory=True
                )

            conn.execute(
                """
                INSERT INTO bracket_settlements(
                    settlement_id, country, period, adjusted_merchants_count,
                    adjustments_json, settled_at, settled_at_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    settlement_id,
                    country,
                    period,
                    len(adjustments_out),
                    json.dumps(adjustments_out, ensure_ascii=False),
                    settled_ts,
                    settled_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

        return 200, {
            "ok": True,
            "settlement_id": settlement_id,
            "period": period,
            "adjusted_merchants_count": len(adjustments_out),
            "adjustments": adjustments_out,
        }
