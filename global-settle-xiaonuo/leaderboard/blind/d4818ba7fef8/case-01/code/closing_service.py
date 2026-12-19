# -*- coding: utf-8 -*-
"""会计期间守恒封账、年度返点与超额累进佣金跨期追溯重算、总部双时间线全量审计快照服务。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import DatabaseManager, get_actor_id
from ledger_service import query_entity_pools, record_ledger_entry, resolve_open_period
from money import MAX_TS_US, ValidationError, ZERO, fmt_money, json_dumps, parse_iso, q, to_dec, to_int
from org_service import is_hq_actor
from promo_service import resolve_effective_contract
from rule_service import resolve_active_rule, resolve_currency_decimals
from settlement_calc import compute_marginal_commission
from treasury_service import resolve_effective_order_owner


def _d(raw: Any) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "closing_amount")


def _select_annual_rebate_rate(annual_gmv: Decimal, rebate_tiers: list[dict[str, Any]]) -> Decimal:
    best_min = Decimal("-1")
    best_rate = ZERO
    for t in rebate_tiers:
        mg = to_dec(t.get("min_annual_gmv", "0"), "annual_rebate_tiers.min_annual_gmv")
        rr = to_dec(t.get("rebate_rate", "0"), "annual_rebate_tiers.rebate_rate")
        if annual_gmv >= mg and mg >= best_min:
            best_min = mg
            best_rate = rr
    return best_rate


class ClosingService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def close_period(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            country = str(payload.get("country") or "").strip().upper()
            period = str(payload.get("period") or "").strip()
            if not country or len(period) != 7:
                raise ValidationError("country 与 period(YYYY-MM) 不能为空或格式非法")
            closed_iso, closed_us = parse_iso(payload.get("closed_at"), "closed_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT entry_count FROM closed_periods WHERE country=? AND period=?",
                (country, period),
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "country": country,
                    "period": period,
                    "closed": True,
                    "entry_count": int(existing["entry_count"]),
                }

            rows = conn.execute(
                """
                SELECT entry_id, merchant_delta, platform_delta, agent_delta,
                       rider_delta, tax_delta, customer_cash_delta
                FROM ledger_entries
                WHERE country=? AND period=?
                """,
                (country, period),
            ).fetchall()

            for r in rows:
                s5 = (
                    _d(r["merchant_delta"])
                    + _d(r["platform_delta"])
                    + _d(r["agent_delta"])
                    + _d(r["rider_delta"])
                    + _d(r["tax_delta"])
                )
                if s5 != _d(r["customer_cash_delta"]):
                    return 409, {
                        "ok": False,
                        "error": "PERIOD_UNBALANCED",
                        "entry_id": str(r["entry_id"]),
                    }

            entry_count = len(rows)
            conn.execute(
                """
                INSERT INTO closed_periods(country, period, closed_at, closed_at_us, entry_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                (country, period, closed_iso, closed_us, entry_count),
            )

        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": entry_count,
        }

    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        country = str(query.get("country") or "").strip().upper()
        if not country:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": "缺少 country 参数"}
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        rec_us = MAX_TS_US if as_of_us is None else as_of_us
        conn = self.db.connect()
        try:
            crows = conn.execute(
                "SELECT period, closed_at, closed_at_us FROM closed_periods WHERE country=? AND closed_at_us <= ?",
                (country, rec_us),
            ).fetchall()
            closed_map = {str(r["period"]): str(r["closed_at"]) for r in crows}

            lrows = conn.execute(
                """
                SELECT period, COUNT(*) AS cnt
                FROM ledger_entries
                WHERE country=? AND recorded_at_us <= ?
                GROUP BY period
                """,
                (country, rec_us),
            ).fetchall()
            counts = {str(r["period"]): int(r["cnt"]) for r in lrows}
            all_periods = sorted(set(closed_map.keys()) | set(counts.keys()))
            return 200, {
                "ok": True,
                "country": country,
                "periods": [
                    {
                        "period": p,
                        "closed": p in closed_map,
                        "closed_at": closed_map.get(p),
                        "entry_count": counts.get(p, 0),
                    }
                    for p in all_periods
                ],
            }
        finally:
            conn.close()

    def recalculate_rebates(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            recalc_id = str(payload.get("recalc_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            year = to_int(payload.get("year"), "year", min_value=2000)
            if not recalc_id or not country:
                raise ValidationError("recalc_id, country 不能为空")
            recalc_iso, recalc_us = parse_iso(payload.get("recalculated_at"), "recalculated_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT result_json FROM rebate_recalculations WHERE recalc_id=?",
                (recalc_id,),
            ).fetchone()
            if existing is not None:
                saved = json.loads(existing["result_json"])
                saved["duplicate"] = True
                return 200, saved

            resolved_period = resolve_open_period(conn, country, f"{year:04d}-12", recalc_iso[:7])
            year_prefix = f"{year:04d}-%"

            orders = conn.execute(
                """
                SELECT order_id, store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
                       settlement_currency, currency_decimals, ordered_at_us, occurred_at,
                       goods_net_amount, effective_commission_base, refunded_commission_base,
                       platform_commission_amount, refunded_platform_comm,
                       agent_commission_amount, refunded_agent_comm
                FROM orders
                WHERE country=? AND status='COMPLETED' AND occurred_at LIKE ?
                ORDER BY occurred_at_us ASC, order_id ASC
                """,
                (country, year_prefix),
            ).fetchall()

            # 按最终有效责任归属商家（考虑 ASSUME_LIABILITIES 过户）分组
            groups: dict[tuple[str, str], list[tuple[Any, str | None]]] = {}
            for r in orders:
                eff_m, eff_a = resolve_effective_order_owner(
                    conn,
                    str(r["store_id"]),
                    int(r["ordered_at_us"]),
                    r["merchant_id_at_occurrence"],
                    r["agent_id_at_occurrence"],
                    recalc_us,
                    as_of_us=recalc_us,
                )
                if not eff_m:
                    continue
                groups.setdefault((eff_m, str(r["settlement_currency"])), []).append((r, eff_a))

            # 获取本国截至 recalculated_at 最新生效规则（用于年度返点阶梯）
            year_end_iso, year_end_us = parse_iso(f"{year:04d}-12-31T23:59:59Z", "year_end")
            country_rule = resolve_active_rule(conn, country, year_end_us, recalc_us)
            if country_rule is None:
                country_rule = resolve_active_rule(conn, country, recalc_us, recalc_us)

            adjustments: list[dict[str, str]] = []
            for (mid, ccy), items in sorted(groups.items()):
                dec = int(items[0][0]["currency_decimals"])
                aid = items[-1][1]

                # 按月 + 阶梯签名的超额累进重算
                monthly_buckets: dict[tuple[str, str], tuple[list[dict[str, Any]], Decimal]] = {}
                annual_gmv = ZERO
                for r, _ in items:
                    month = str(r["occurred_at"])[:7]
                    contract = resolve_effective_contract(conn, str(r["store_id"]), mid, int(r["ordered_at_us"]), recalc_us)
                    if contract is not None and contract["commission_tiers"]:
                        tiers = contract["commission_tiers"]
                    else:
                        rule_for_ord = resolve_active_rule(conn, country, int(r["ordered_at_us"]), recalc_us) or country_rule
                        tiers = rule_for_ord["commission_tiers"] if rule_for_ord else []
                    base_orig = _d(r["effective_commission_base"]) if r["effective_commission_base"] is not None else _d(r["goods_net_amount"])
                    base_ref = _d(r["refunded_commission_base"])
                    net_base = max(ZERO, base_orig - base_ref)
                    annual_gmv += net_base
                    sig = json_dumps(tiers)
                    prev_t, prev_s = monthly_buckets.get((month, sig), (tiers, ZERO))
                    monthly_buckets[(month, sig)] = (prev_t, prev_s + net_base)

                exp_plat_comm = ZERO
                exp_agent_comm = ZERO
                for tiers, b_gmv in monthly_buckets.values():
                    ep, ea = compute_marginal_commission(ZERO, b_gmv, tiers, dec)
                    exp_plat_comm += ep
                    exp_agent_comm += ea

                rebate_tiers = country_rule["annual_rebate_tiers"] if country_rule else []
                rebate_rate = _select_annual_rebate_rate(annual_gmv, rebate_tiers)
                exp_rebate = q(annual_gmv * rebate_rate, dec)

                # 对比该主体对应年度已入账佣金（若有过户归并订单，按订单自身净已计佣金 + 该商家名下 ADJUSTMENT 聚合）
                order_booked_plat = ZERO
                order_booked_agent = ZERO
                for r, _ in items:
                    pc_orig = _d(r["platform_commission_amount"])
                    pc_ref = _d(r["refunded_platform_comm"])
                    ac_orig = _d(r["agent_commission_amount"])
                    ac_ref = _d(r["refunded_agent_comm"])
                    order_booked_plat += pc_orig - pc_ref
                    order_booked_agent += ac_orig - ac_ref

                adj_rows = conn.execute(
                    """
                    SELECT platform_comm_delta, agent_comm_delta, rebate_paid_delta
                    FROM ledger_entries
                    WHERE merchant_id=? AND currency=? AND target_year=? AND entry_type='ADJUSTMENT'
                    """,
                    (mid, ccy, year),
                ).fetchall()
                adj_plat = sum((_d(ar["platform_comm_delta"]) for ar in adj_rows), ZERO)
                adj_agent = sum((_d(ar["agent_comm_delta"]) for ar in adj_rows), ZERO)
                actual_rebate = sum((_d(ar["rebate_paid_delta"]) for ar in adj_rows), ZERO)

                delta_plat_comm = q(exp_plat_comm - (order_booked_plat + adj_plat), dec)
                delta_agent_comm = q(exp_agent_comm - (order_booked_agent + adj_agent), dec)
                delta_rebate = q(exp_rebate - actual_rebate, dec)

                delta_plat = delta_plat_comm - delta_rebate
                delta_agent = delta_agent_comm
                delta_merch = -(delta_plat + delta_agent)
                if delta_plat == ZERO and delta_agent == ZERO and delta_merch == ZERO:
                    continue

                record_ledger_entry(
                    conn,
                    order_id=f"{recalc_id}:{mid}",
                    entry_type="ADJUSTMENT",
                    period=resolved_period,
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
                    occurred_at=recalc_iso,
                    occurred_at_us=recalc_us,
                    recorded_at=recalc_iso,
                    recorded_at_us=recalc_us,
                    explanation=f"Annual rebate & commission recalculation ({year})",
                    source_event_id=recalc_id,
                    platform_comm_delta=delta_plat_comm,
                    agent_comm_delta=delta_agent_comm,
                    rebate_paid_delta=delta_rebate,
                    country=country,
                    target_year=year,
                    source_period=f"{year:04d}-ANNUAL",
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
                "recalc_id": recalc_id,
                "resolved_period": resolved_period,
                "adjustments": adjustments,
            }
            conn.execute(
                """
                INSERT INTO rebate_recalculations(
                    recalc_id, country, year, resolved_period,
                    recalculated_at, recalculated_at_us, result_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (recalc_id, country, year, resolved_period, recalc_iso, recalc_us, json_dumps(resp)),
            )

        return 200, resp

    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            as_of_iso, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        actor_id = get_actor_id()
        rec_us = MAX_TS_US if as_of_us is None else as_of_us
        conn = self.db.connect()
        try:
            if not is_hq_actor(conn, actor_id, as_of_us=as_of_us):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            ord_rows = conn.execute(
                """
                SELECT order_id, country, store_id, status, funds_stage,
                       settlement_currency, order_currency, settled_recorded_at_us
                FROM orders
                WHERE create_recorded_at_us <= ?
                ORDER BY order_id
                """,
                (rec_us,),
            ).fetchall()
            orders_out = []
            for o in ord_rows:
                st = str(o["status"])
                fs = str(o["funds_stage"])
                if as_of_us is not None:
                    if o["settled_recorded_at_us"] is None or int(o["settled_recorded_at_us"]) > as_of_us:
                        st = "CREATED"
                        fs = "NONE"
                    elif fs != "NONE":
                        rel = conn.execute(
                            "SELECT 1 FROM settlement_release_events WHERE order_id=? AND recorded_at_us <= ? LIMIT 1",
                            (o["order_id"], as_of_us),
                        ).fetchone()
                        fs = "RELEASED" if rel is not None else "PENDING"
                orders_out.append(
                    {
                        "order_id": str(o["order_id"]),
                        "country": str(o["country"]),
                        "store_id": str(o["store_id"]),
                        "status": st,
                        "funds_stage": fs,
                        "settlement_currency": str(o["settlement_currency"] or o["order_currency"]),
                    }
                )

            lrows = conn.execute(
                "SELECT * FROM ledger_entries WHERE recorded_at_us <= ? ORDER BY seq ASC",
                (rec_us,),
            ).fetchall()
            ledgers_out = []
            for r in lrows:
                dec = int(r["currency_decimals"])
                ledgers_out.append(
                    {
                        "entry_id": str(r["entry_id"]),
                        "order_id": str(r["order_id"]),
                        "entry_type": str(r["entry_type"]),
                        "country": r["country"],
                        "period": str(r["period"]),
                        "currency": str(r["currency"]),
                        "merchant_id": r["merchant_id"],
                        "agent_id": r["agent_id"],
                        "rider_id": r["rider_id"],
                        "merchant_delta": fmt_money(_d(r["merchant_delta"]), dec),
                        "platform_delta": fmt_money(_d(r["platform_delta"]), dec),
                        "agent_delta": fmt_money(_d(r["agent_delta"]), dec),
                        "rider_delta": fmt_money(_d(r["rider_delta"]), dec),
                        "tax_delta": fmt_money(_d(r["tax_delta"]), dec),
                        "customer_cash_delta": fmt_money(_d(r["customer_cash_delta"]), dec),
                        "occurred_at": str(r["occurred_at"]),
                        "recorded_at": str(r["recorded_at"]),
                    }
                )

            if as_of_us is None:
                acct_keys = conn.execute(
                    "SELECT entity_id, currency FROM account_balances ORDER BY entity_id, currency"
                ).fetchall()
            else:
                acct_keys = conn.execute(
                    "SELECT DISTINCT entity_id, currency FROM account_pool_events WHERE recorded_at_us <= ? ORDER BY entity_id, currency",
                    (as_of_us,),
                ).fetchall()
            accounts_out = []
            for ak in acct_keys:
                eid = str(ak["entity_id"])
                ccy = str(ak["currency"])
                dec = resolve_currency_decimals(conn, ccy)
                pools = query_entity_pools(conn, eid, ccy, as_of_us)
                avail = max(
                    ZERO,
                    pools["settled_balance"]
                    - pools["frozen_balance"]
                    - pools["withdrawn_total"]
                    - pools["pending_withdrawal"],
                )
                accounts_out.append(
                    {
                        "entity_id": eid,
                        "currency": ccy,
                        "pending_balance": fmt_money(pools["pending_balance"], dec),
                        "settled_balance": fmt_money(pools["settled_balance"], dec),
                        "frozen_balance": fmt_money(pools["frozen_balance"], dec),
                        "debt_balance": fmt_money(pools["debt_balance"], dec),
                        "withdrawn_total": fmt_money(pools["withdrawn_total"], dec),
                        "pending_withdrawal": fmt_money(pools["pending_withdrawal"], dec),
                        "available_balance": fmt_money(avail, dec),
                    }
                )

            c_rows = conn.execute(
                "SELECT * FROM campaigns WHERE recorded_at_us <= ? ORDER BY campaign_id",
                (rec_us,),
            ).fetchall()
            campaigns_out = []
            for c in c_rows:
                dec = int(c["currency_decimals"])
                cap = _d(c["budget_cap"])
                if as_of_us is None:
                    used = _d(c["budget_used"])
                else:
                    evts = conn.execute(
                        "SELECT event_type, subsidy_amount FROM campaign_events WHERE campaign_id=? AND recorded_at_us <= ?",
                        (c["campaign_id"], as_of_us),
                    ).fetchall()
                    used = sum(
                        (_d(e["subsidy_amount"]) if e["event_type"] == "CONSUME" else -_d(e["subsidy_amount"]) for e in evts),
                        ZERO,
                    )
                    used = max(ZERO, used)
                campaigns_out.append(
                    {
                        "campaign_id": str(c["campaign_id"]),
                        "currency": str(c["currency"]),
                        "budget_cap": fmt_money(cap, dec),
                        "budget_used": fmt_money(used, dec),
                        "budget_remaining": fmt_money(max(ZERO, cap - used), dec),
                    }
                )

            cp_rows = conn.execute(
                "SELECT country, period, closed_at FROM closed_periods WHERE closed_at_us <= ? ORDER BY country, period",
                (rec_us,),
            ).fetchall()
            closed_out = [
                {"country": str(r["country"]), "period": str(r["period"]), "closed_at": str(r["closed_at"])}
                for r in cp_rows
            ]

            w_rows = conn.execute(
                "SELECT * FROM withdrawals WHERE recorded_at_us <= ? ORDER BY seq ASC",
                (rec_us,),
            ).fetchall()
            wd_out = []
            for w in w_rows:
                st = str(w["status"])
                if as_of_us is not None:
                    if w["returned_at_us"] is not None and int(w["returned_at_us"]) <= as_of_us:
                        st = "RETURNED"
                    elif w["reconciled_at_us"] is not None and int(w["reconciled_at_us"]) <= as_of_us:
                        st = "RECONCILED"
                    else:
                        st = "PENDING"
                wd_out.append(
                    {
                        "withdrawal_id": str(w["withdrawal_id"]),
                        "entity_id": str(w["entity_id"]),
                        "amount": fmt_money(_d(w["amount"]), int(w["currency_decimals"])),
                        "currency": str(w["currency"]),
                        "payout_currency": str(w["payout_currency"]),
                        "payout_amount": fmt_money(_d(w["payout_amount"]), int(w["payout_decimals"])),
                        "status": st,
                    }
                )

            bs_rows = conn.execute(
                "SELECT * FROM bank_statements WHERE recorded_at_us <= ? ORDER BY seq ASC",
                (rec_us,),
            ).fetchall()
            bs_out = [
                {
                    "bank_txn_id": str(b["bank_txn_id"]),
                    "entity_id": str(b["entity_id"]),
                    "currency": str(b["currency"]),
                    "paid_amount": fmt_money(_d(b["paid_amount"]), int(b["currency_decimals"])),
                    "bank_fee": fmt_money(_d(b["bank_fee"]), int(b["currency_decimals"])),
                    "status": str(b["status"]),
                }
                for b in bs_rows
            ]

            pending_ooo = []
            for po in conn.execute(
                "SELECT event_id, order_id, event_type FROM pending_order_events WHERE consumed=0 AND recorded_at_us <= ? ORDER BY seq ASC",
                (rec_us,),
            ).fetchall():
                pending_ooo.append({"kind": "ORDER_EVENT", "event_id": str(po["event_id"]), "order_id": str(po["order_id"]), "event_type": str(po["event_type"])})
            for pr in conn.execute(
                "SELECT event_id, refund_id, order_id FROM pending_refund_events WHERE consumed=0 AND recorded_at_us <= ? ORDER BY seq ASC",
                (rec_us,),
            ).fetchall():
                pending_ooo.append({"kind": "REFUND_EVENT", "event_id": str(pr["event_id"]), "refund_id": str(pr["refund_id"]), "order_id": str(pr["order_id"])})
            for bs in bs_rows:
                if str(bs["status"]) == "UNMATCHED":
                    pending_ooo.append({"kind": "BANK_STATEMENT", "bank_txn_id": str(bs["bank_txn_id"]), "entity_id": str(bs["entity_id"])})

            return 200, {
                "ok": True,
                "as_of": as_of_iso,
                "orders": orders_out,
                "ledger_entries": ledgers_out,
                "accounts": accounts_out,
                "campaigns": campaigns_out,
                "closed_periods": closed_out,
                "withdrawals": wd_out,
                "bank_statements": bs_out,
                "pending_out_of_order": pending_ooo,
            }
        finally:
            conn.close()
