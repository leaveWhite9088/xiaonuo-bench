# -*- coding: utf-8 -*-
"""投诉争议仲裁冻结、增值服务费扣收、穿仓欠款追偿与月度超额累进阶梯回补服务。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import DatabaseManager, get_actor_id
from ledger_service import (
    PLATFORM_ENTITY_ID,
    apply_balance_delta,
    normalize_entity_debt,
    query_entity_pools,
    record_ledger_entry,
    release_due_orders_for_scope,
)
from money import (
    ONE,
    ValidationError,
    ZERO,
    fmt_dec,
    fmt_money,
    json_dumps,
    now_utc,
    parse_iso,
    period_of_iso,
    q,
    to_dec,
)
from org_service import can_access_entity, is_hq_actor, resolve_lineage
from promo_service import resolve_effective_contract
from rule_service import resolve_active_rule, resolve_currency_decimals
from settlement_calc import compute_marginal_commission
from treasury_service import resolve_effective_order_owner

VALID_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


def _d(raw: Any) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "risk_amount")


class RiskService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def open_dispute(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            dispute_id = str(payload.get("dispute_id") or "").strip()
            order_id = str(payload.get("order_id") or "").strip() or None
            merchant_id = str(payload.get("merchant_id") or "").strip()
            currency = str(payload.get("currency") or "").strip().upper()
            reason = str(payload.get("reason") or "")
            if not dispute_id or not merchant_id or not currency:
                raise ValidationError("dispute_id, merchant_id, currency 不能为空")
            freeze_amt = to_dec(payload.get("freeze_amount"), "freeze_amount")
            if freeze_amt < ZERO:
                raise ValidationError("freeze_amount 不能为负")
            opened_iso, opened_us = parse_iso(payload.get("opened_at"), "opened_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = opened_iso, opened_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if existing is not None:
                dec = int(existing["currency_decimals"])
                return 200, {
                    "ok": True,
                    "dispute_id": dispute_id,
                    "status": str(existing["status"]),
                    "frozen_amount": fmt_money(_d(existing["frozen_amount_current"]), dec),
                }

            dec = resolve_currency_decimals(conn, currency)
            freeze_q = q(freeze_amt, dec)
            agent_id = None
            if order_id:
                ord_row = conn.execute(
                    "SELECT agent_id_at_occurrence, store_id FROM orders WHERE order_id=?",
                    (order_id,),
                ).fetchone()
                if ord_row is not None:
                    agent_id = ord_row["agent_id_at_occurrence"]
                    if agent_id is None and ord_row["store_id"]:
                        _, agent_id, _ = resolve_lineage(conn, str(ord_row["store_id"]), at_us=opened_us)
            if agent_id is None:
                _, agent_id, _ = resolve_lineage(conn, merchant_id, at_us=opened_us)

            conn.execute(
                """
                INSERT INTO disputes(
                    dispute_id, order_id, merchant_id, agent_id, currency, currency_decimals,
                    freeze_amount_initial, frozen_amount_current, status,
                    opened_at, opened_at_us, open_recorded_at, open_recorded_at_us, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?)
                """,
                (
                    dispute_id,
                    order_id,
                    merchant_id,
                    agent_id,
                    currency,
                    dec,
                    fmt_dec(freeze_q),
                    fmt_dec(freeze_q),
                    opened_iso,
                    opened_us,
                    rec_iso,
                    rec_us,
                    reason,
                ),
            )
            conn.execute(
                """
                INSERT INTO dispute_events(dispute_id, event_type, frozen_delta, recorded_at_us)
                VALUES (?, 'OPEN', ?, ?)
                """,
                (dispute_id, fmt_dec(freeze_q), rec_us),
            )
            apply_balance_delta(
                conn,
                merchant_id,
                currency,
                frozen_delta=freeze_q,
                event_type="DISPUTE_FREEZE",
                ref_id=dispute_id,
                recorded_at_us=rec_us,
            )

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "OPEN",
            "frozen_amount": fmt_money(freeze_q, dec),
        }

    def resolve_dispute(self, dispute_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            verdict = str(payload.get("verdict") or "").strip().upper()
            if not event_id:
                raise ValidationError("event_id 不能为空")
            if verdict not in VALID_VERDICTS:
                raise ValidationError(f"非法仲裁结果 verdict: {verdict}")
            penalty_total = to_dec(payload.get("penalty_total", "0"), "penalty_total")
            m_ratio = to_dec(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
            if penalty_total < ZERO or m_ratio < ZERO or m_ratio > ONE:
                raise ValidationError("罚金不能为负且 merchant_penalty_ratio 必须在 [0, 1] 内")
            occ_iso, occ_us = parse_iso(payload.get("occurred_at"), "occurred_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = occ_iso, occ_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if row is None:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if str(row["status"]) == "RESOLVED":
                return 200, {
                    "ok": True,
                    "dispute_id": dispute_id,
                    "status": "RESOLVED",
                    "verdict": str(row["verdict"]),
                    "duplicate": True,
                }

            dec = int(row["currency_decimals"])
            ccy = str(row["currency"])
            merchant_id = str(row["merchant_id"])
            agent_id = row["agent_id"]
            if agent_id is None:
                _, agent_id, _ = resolve_lineage(conn, merchant_id, at_us=occ_us)
            liable_merchant_id = merchant_id
            liable_agent_id = agent_id
            dispute_country = None
            dispute_store_id = None
            if row["order_id"]:
                ord_row = conn.execute(
                    "SELECT store_id, ordered_at_us, country, merchant_id_at_occurrence, agent_id_at_occurrence FROM orders WHERE order_id=?",
                    (row["order_id"],),
                ).fetchone()
                if ord_row is not None:
                    dispute_country = str(ord_row["country"])
                    dispute_store_id = str(ord_row["store_id"])
                    eff_m, eff_a = resolve_effective_order_owner(
                        conn,
                        dispute_store_id,
                        int(ord_row["ordered_at_us"]),
                        ord_row["merchant_id_at_occurrence"],
                        ord_row["agent_id_at_occurrence"],
                        occ_us,
                    )
                    if eff_m:
                        liable_merchant_id = eff_m
                        liable_agent_id = eff_a

            frozen_cur = _d(row["frozen_amount_current"])
            penalty_q = q(penalty_total, dec)
            entry_id = None

            # 先全额解除本争议立案时的冻结（冻结原挂账商户）
            apply_balance_delta(
                conn,
                merchant_id,
                ccy,
                frozen_delta=-frozen_cur,
                event_type="DISPUTE_UNFREEZE",
                ref_id=dispute_id,
                recorded_at_us=rec_us,
            )

            period = period_of_iso(occ_iso)
            if verdict == "MERCHANT_PENALTY" and penalty_q > ZERO:
                entry_id, _, _ = record_ledger_entry(
                    conn,
                    order_id=row["order_id"] or dispute_id,
                    entry_type="DISPUTE_PENALTY",
                    period=period,
                    currency=ccy,
                    decimals=dec,
                    merchant_id=liable_merchant_id,
                    agent_id=liable_agent_id,
                    rider_id=None,
                    merchant_delta=-penalty_q,
                    platform_delta=penalty_q,
                    agent_delta=ZERO,
                    rider_delta=ZERO,
                    tax_delta=ZERO,
                    customer_cash_delta=ZERO,
                    funds_stage="RELEASED",
                    occurred_at=occ_iso,
                    occurred_at_us=occ_us,
                    recorded_at=rec_iso,
                    recorded_at_us=rec_us,
                    explanation=f"Dispute {dispute_id} penalty (MERCHANT_PENALTY)",
                    source_event_id=event_id,
                    store_id=dispute_store_id,
                    country=dispute_country,
                )
            elif verdict == "SPLIT_LIABILITY" and penalty_q > ZERO:
                m_pen = q(penalty_q * m_ratio, dec)
                a_pen = penalty_q - m_pen
                entry_id, _, _ = record_ledger_entry(
                    conn,
                    order_id=row["order_id"] or dispute_id,
                    entry_type="DISPUTE_PENALTY",
                    period=period,
                    currency=ccy,
                    decimals=dec,
                    merchant_id=liable_merchant_id,
                    agent_id=liable_agent_id,
                    rider_id=None,
                    merchant_delta=-m_pen,
                    platform_delta=penalty_q,
                    agent_delta=-a_pen,
                    rider_delta=ZERO,
                    tax_delta=ZERO,
                    customer_cash_delta=ZERO,
                    funds_stage="RELEASED",
                    occurred_at=occ_iso,
                    occurred_at_us=occ_us,
                    recorded_at=rec_iso,
                    recorded_at_us=rec_us,
                    explanation=f"Dispute {dispute_id} penalty (SPLIT_LIABILITY)",
                    source_event_id=event_id,
                    store_id=dispute_store_id,
                    country=dispute_country,
                )

            conn.execute(
                """
                UPDATE disputes
                SET frozen_amount_current='0', status='RESOLVED', verdict=?,
                    penalty_total=?, merchant_penalty_ratio=?,
                    resolved_at=?, resolved_at_us=?,
                    resolve_recorded_at=?, resolve_recorded_at_us=?,
                    resolve_event_id=?, entry_id=?
                WHERE dispute_id=?
                """,
                (
                    verdict,
                    fmt_dec(penalty_q if verdict != "DISMISS" else ZERO),
                    fmt_dec(m_ratio),
                    occ_iso,
                    occ_us,
                    rec_iso,
                    rec_us,
                    event_id,
                    entry_id,
                    dispute_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO dispute_events(dispute_id, event_type, frozen_delta, verdict, penalty_total, recorded_at_us)
                VALUES (?, 'RESOLVE', ?, ?, ?, ?)
                """,
                (dispute_id, fmt_dec(-frozen_cur), verdict, fmt_dec(penalty_q if verdict != "DISMISS" else ZERO), rec_us),
            )

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": verdict,
        }

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        actor_id = get_actor_id()
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if row is None:
                return (404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}) if is_hq_actor(conn, actor_id, as_of_us=as_of_us) else (403, {"ok": False, "error": "FORBIDDEN"})
            if not can_access_entity(conn, actor_id, str(row["merchant_id"]), as_of_us=as_of_us):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            dec = int(row["currency_decimals"])
            if as_of_us is None:
                status = str(row["status"])
                verdict = row["verdict"]
                frozen_amt = _d(row["frozen_amount_current"])
                penalty = _d(row["penalty_total"])
            else:
                if int(row["open_recorded_at_us"]) > as_of_us:
                    return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
                if row["resolve_recorded_at_us"] is not None and int(row["resolve_recorded_at_us"]) <= as_of_us:
                    status = "RESOLVED"
                    verdict = row["verdict"]
                    frozen_amt = ZERO
                    penalty = _d(row["penalty_total"])
                else:
                    status = "OPEN"
                    verdict = None
                    frozen_amt = _d(row["freeze_amount_initial"])
                    penalty = ZERO
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": row["order_id"],
                "merchant_id": str(row["merchant_id"]),
                "currency": str(row["currency"]),
                "status": status,
                "verdict": verdict,
                "frozen_amount": fmt_money(frozen_amt, dec),
                "penalty_total": fmt_money(penalty, dec),
            }
        finally:
            conn.close()

    def charge_value_added(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            charge_id = str(payload.get("charge_id") or "").strip()
            merchant_id = str(payload.get("merchant_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            currency = str(payload.get("currency") or "").strip().upper()
            service_type = str(payload.get("service_type") or "VAS").strip()
            if not charge_id or not merchant_id or not country or not currency:
                raise ValidationError("charge_id, merchant_id, country, currency 不能为空")
            amt_ex_tax = to_dec(payload.get("amount_ex_tax"), "amount_ex_tax")
            tax_rate = to_dec(payload.get("tax_rate", "0"), "tax_rate")
            if amt_ex_tax < ZERO or tax_rate < ZERO:
                raise ValidationError("费用与税率不能为负")
            occ_iso, occ_us = parse_iso(payload.get("occurred_at"), "occurred_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = occ_iso, occ_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM value_added_charges WHERE charge_id=?", (charge_id,)).fetchone()
            if existing is not None:
                dec = int(existing["currency_decimals"])
                return 200, {
                    "ok": True,
                    "charge_id": charge_id,
                    "total_charged": fmt_money(_d(existing["total_charged"]), dec),
                    "debt_incurred": fmt_money(_d(existing["debt_incurred"]), dec),
                    "duplicate": True,
                }
            dec = resolve_currency_decimals(conn, currency)
            ex_q = q(amt_ex_tax, dec)
            tax_q = q(ex_q * tax_rate, dec)
            total_q = ex_q + tax_q
            period = period_of_iso(occ_iso)
            _, agent_id, _ = resolve_lineage(conn, merchant_id, at_us=occ_us)

            entry_id, debt_inc, _ = record_ledger_entry(
                conn,
                order_id=charge_id,
                entry_type="VAS_CHARGE",
                period=period,
                currency=currency,
                decimals=dec,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=-total_q,
                platform_delta=ex_q,
                agent_delta=ZERO,
                rider_delta=ZERO,
                tax_delta=tax_q,
                customer_cash_delta=ZERO,
                funds_stage="RELEASED",
                occurred_at=occ_iso,
                occurred_at_us=occ_us,
                recorded_at=rec_iso,
                recorded_at_us=rec_us,
                explanation=f"Value-added service charge ({service_type})",
                source_event_id=charge_id,
                country=country,
            )
            conn.execute(
                """
                INSERT INTO value_added_charges(
                    charge_id, merchant_id, country, currency, currency_decimals,
                    service_type, amount_ex_tax, tax_rate, tax_amount, total_charged,
                    debt_incurred, occurred_at, occurred_at_us, recorded_at, recorded_at_us,
                    period, entry_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    charge_id,
                    merchant_id,
                    country,
                    currency,
                    dec,
                    service_type,
                    fmt_dec(ex_q),
                    fmt_dec(tax_rate),
                    fmt_dec(tax_q),
                    fmt_dec(total_q),
                    fmt_dec(debt_inc),
                    occ_iso,
                    occ_us,
                    rec_iso,
                    rec_us,
                    period,
                    entry_id,
                ),
            )

        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": fmt_money(total_q, dec),
            "debt_incurred": fmt_money(debt_inc, dec),
        }

    def clawback_debt(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            clawback_id = str(payload.get("clawback_id") or "").strip()
            merchant_id = str(payload.get("merchant_id") or "").strip()
            currency = str(payload.get("currency") or "").strip().upper()
            if not clawback_id or not merchant_id or not currency:
                raise ValidationError("clawback_id, merchant_id, currency 不能为空")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = now_utc()
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            dec = resolve_currency_decimals(conn, currency)
            existing = conn.execute("SELECT * FROM debt_clawbacks WHERE clawback_id=?", (clawback_id,)).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "clawback_id": clawback_id,
                    "merchant_id": merchant_id,
                    "recovered_amount": fmt_money(_d(existing["recovered_amount"]), dec),
                    "remaining_debt": fmt_money(_d(existing["remaining_debt"]), dec),
                    "duplicate": True,
                }

            before = query_entity_pools(conn, merchant_id, currency, None)
            debt_before = before["debt_balance"]
            # 先按当前欠款状态冲抵一次可能残留的可用余额
            normalize_entity_debt(conn, merchant_id, currency, ref_id=clawback_id, recorded_at_us=rec_us)
            if debt_before > ZERO:
                release_due_orders_for_scope(
                    conn,
                    release_id=clawback_id,
                    until_iso=rec_iso,
                    until_us=rec_us,
                    rec_iso=rec_iso,
                    rec_us=rec_us,
                    merchant_id=merchant_id,
                    currency=currency,
                    enable_fault_hook=False,
                )
            after = query_entity_pools(conn, merchant_id, currency, None)
            debt_after = after["debt_balance"]
            recovered = max(ZERO, debt_before - debt_after)

            conn.execute(
                """
                INSERT INTO debt_clawbacks(
                    clawback_id, merchant_id, currency, recovered_amount,
                    remaining_debt, recorded_at, recorded_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (clawback_id, merchant_id, currency, fmt_dec(recovered), fmt_dec(debt_after), rec_iso, rec_us),
            )

        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": fmt_money(recovered, dec),
            "remaining_debt": fmt_money(debt_after, dec),
        }

    def settle_period_brackets(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            settlement_id = str(payload.get("settlement_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            period = str(payload.get("period") or "").strip()
            if not settlement_id or not country or len(period) != 7:
                raise ValidationError("settlement_id, country, period(YYYY-MM) 不能为空或格式非法")
            settled_iso, settled_us = parse_iso(payload.get("settled_at"), "settled_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = settled_iso, settled_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT result_json FROM bracket_settlements WHERE settlement_id=?",
                (settlement_id,),
            ).fetchone()
            if existing is not None:
                saved = json.loads(existing["result_json"])
                saved["duplicate"] = True
                return 200, saved

            rows = conn.execute(
                """
                SELECT order_id, store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
                       settlement_currency, currency_decimals, ordered_at_us,
                       goods_net_amount, effective_commission_base, refunded_commission_base,
                       contract_id_used, rule_id_used
                FROM orders
                WHERE country=? AND status='COMPLETED' AND settled_period=?
                  AND merchant_id_at_occurrence IS NOT NULL
                ORDER BY merchant_id_at_occurrence, order_id
                """,
                (country, period),
            ).fetchall()

            groups: dict[tuple[str, str], list[Any]] = {}
            for r in rows:
                key = (str(r["merchant_id_at_occurrence"]), str(r["settlement_currency"]))
                groups.setdefault(key, []).append(r)

            adjustments: list[dict[str, str]] = []
            for (mid, ccy), ords in sorted(groups.items()):
                dec = int(ords[0]["currency_decimals"])
                aid = ords[0]["agent_id_at_occurrence"]

                # 按实际命中的阶梯档位集合分组，避免门店专属协议与国家规则混算
                tier_buckets: dict[str, tuple[list[dict[str, Any]], Decimal]] = {}
                for r in ords:
                    contract = resolve_effective_contract(
                        conn,
                        str(r["store_id"]),
                        mid,
                        int(r["ordered_at_us"]),
                        rec_us,
                    )
                    if contract is not None and contract["commission_tiers"]:
                        tiers = contract["commission_tiers"]
                    else:
                        rule = resolve_active_rule(conn, country, int(r["ordered_at_us"]), rec_us)
                        tiers = rule["commission_tiers"] if rule is not None else []
                    base_orig = _d(r["effective_commission_base"]) if r["effective_commission_base"] is not None else _d(r["goods_net_amount"])
                    base_ref = _d(r["refunded_commission_base"])
                    net_base = max(ZERO, base_orig - base_ref)
                    sig = json_dumps(tiers)
                    prev_tiers, prev_sum = tier_buckets.get(sig, (tiers, ZERO))
                    tier_buckets[sig] = (prev_tiers, prev_sum + net_base)

                expected_plat = ZERO
                expected_agent = ZERO
                for tiers, bucket_gmv in tier_buckets.values():
                    ep, ea = compute_marginal_commission(ZERO, bucket_gmv, tiers, dec)
                    expected_plat += ep
                    expected_agent += ea

                lrows = conn.execute(
                    """
                    SELECT platform_comm_delta, agent_comm_delta
                    FROM ledger_entries
                    WHERE merchant_id=? AND currency=? AND COALESCE(source_period, period)=?
                      AND entry_type IN ('SETTLEMENT', 'REFUND', 'ADJUSTMENT')
                    """,
                    (mid, ccy, period),
                ).fetchall()
                actual_plat = sum((_d(lr["platform_comm_delta"]) for lr in lrows), ZERO)
                actual_agent = sum((_d(lr["agent_comm_delta"]) for lr in lrows), ZERO)

                delta_plat = q(expected_plat - actual_plat, dec)
                delta_agent = q(expected_agent - actual_agent, dec)
                delta_merch = -(delta_plat + delta_agent)
                if delta_plat == ZERO and delta_agent == ZERO and delta_merch == ZERO:
                    continue

                record_ledger_entry(
                    conn,
                    order_id=f"{settlement_id}:{mid}",
                    entry_type="ADJUSTMENT",
                    period=period,
                    currency=ccy,
                    decimals=dec,
                    merchant_id=mid,
                    agent_id=aid,
                    rider_id=None,
                    merchant_delta=delta_merch,
                    platform_delta=delta_plat,
                    agent_delta=delta_agent,
                    rider_delta=ZERO,
                    tax_delta=ZERO,
                    customer_cash_delta=ZERO,
                    funds_stage="RELEASED",
                    occurred_at=settled_iso,
                    occurred_at_us=settled_us,
                    recorded_at=rec_iso,
                    recorded_at_us=rec_us,
                    explanation=f"Monthly marginal bracket true-up ({period})",
                    source_event_id=settlement_id,
                    platform_comm_delta=delta_plat,
                    agent_comm_delta=delta_agent,
                    country=country,
                    target_year=int(period[:4]),
                )
                adjustments.append(
                    {
                        "merchant_id": mid,
                        "currency": ccy,
                        "delta_merchant_net": fmt_money(delta_merch, dec),
                        "delta_platform_net": fmt_money(delta_plat, dec),
                        "delta_agent_net": fmt_money(delta_agent, dec),
                    }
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
                INSERT INTO bracket_settlements(
                    settlement_id, country, period, settled_at, settled_at_us,
                    recorded_at, recorded_at_us, result_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (settlement_id, country, period, settled_iso, settled_us, rec_iso, rec_us, json_dumps(resp)),
            )

        return 200, resp
