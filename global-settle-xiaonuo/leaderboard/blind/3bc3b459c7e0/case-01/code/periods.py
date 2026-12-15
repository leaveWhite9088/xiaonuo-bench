# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算与跨单退单跌破门槛回补。"""
from __future__ import annotations

import calendar
from datetime import datetime

from common import ApiError, add_months, dumps, loads, max_period, month_of, now_iso
from contracts import ContractService
from db import DatabaseManager, check_stage_fault
from money import ZERO, dec, fmt, from_minor, quant
from pricing import progressive_commission
from rules import RuleService


class PeriodService:
    def __init__(self, db: DatabaseManager, accounts, rules: RuleService, contracts: ContractService) -> None:
        self.db = db
        self.accounts = accounts
        self.rules = rules
        self.contracts = contracts

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        settlement_id = str(payload.get("settlement_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        period = str(payload.get("period") or "").strip()
        settled_at = str(payload.get("settled_at") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())
        if not settlement_id or not country or not period:
            raise ApiError(400, "INVALID_ARGUMENT", "settlement_id/country/period 必填")
        try:
            year, month = (int(x) for x in period.split("-"))
            last_day = calendar.monthrange(year, month)[1]
        except Exception:
            raise ApiError(400, "INVALID_ARGUMENT", "period 必须为 YYYY-MM") from None
        period_end = f"{period}-{last_day:02d}T23:59:59Z"

        with self.db.transaction() as conn:
            dup = conn.execute(
                "SELECT * FROM period_settlements WHERE settlement_id=?", (settlement_id,)
            ).fetchone()
            if dup is not None:
                adjustments = loads(dup["adjustments"], []) or []
                return 200, {"ok": True, "settlement_id": settlement_id, "period": dup["period"],
                             "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}

            rule = self.rules.get_rule_at(conn, country, period_end)
            if rule is None:
                raise ApiError(404, "RULE_NOT_FOUND", f"{country} 在 {period} 无生效规则")
            decimals = int(rule["currency_decimals"])
            merchants = conn.execute(
                "SELECT DISTINCT merchant_id_at_occurrence AS merchant_id FROM orders "
                "WHERE country=? AND status='COMPLETED' AND substr(completed_at,1,7)=? "
                "AND merchant_id_at_occurrence IS NOT NULL",
                (country, period),
            ).fetchall()
            adjustments = []
            for mrow in merchants:
                merchant_id = mrow["merchant_id"]
                orders = conn.execute(
                    "SELECT * FROM orders WHERE merchant_id_at_occurrence=? AND country=? "
                    "AND status='COMPLETED' AND substr(completed_at,1,7)=?",
                    (merchant_id, country, period),
                ).fetchall()
                total_minor = 0
                charged_p = ZERO
                charged_a = ZERO
                for order in orders:
                    refunded_net_minor = _to_minor_safe(order["refunded_gmv_net"], decimals)
                    net_minor = int(order["gmv_net_minor"] or 0) - refunded_net_minor
                    if net_minor < 0:
                        net_minor = 0
                    total_minor += net_minor
                    splits = loads(order["splits"], {}) or {}
                    fee = dec(order["customer_delivery_fee_original"] or "0")
                    rider = dec(order["rider_net_original"] or splits.get("rider_net", "0"))
                    pdel = dec(order["platform_delivery_original"] or "0")
                    if pdel == 0:
                        pdel = quant(fee - rider, decimals)
                    pcomm = dec(order["platform_commission_original"] or "0")
                    if pcomm == 0:
                        pcomm = quant(dec(splits.get("platform_net", "0")) - pdel, decimals)
                    acomm = dec(order["agent_commission_original"] or splits.get("agent_net", "0"))
                    charged_p += pcomm - dec(order["refunded_platform_commission"] or "0")
                    charged_a += acomm - dec(order["refunded_agent_commission"] or "0")
                # 同期间历史阶梯调整计入已收佣金，保证重复清算幂等
                for le in conn.execute(
                    "SELECT * FROM ledger_entries WHERE country=? AND entry_type='ADJUSTMENT'",
                    (country,),
                ).fetchall():
                    extra = loads(le["extra"], {}) or {}
                    if extra.get("settlement_id") and extra.get("period") == period and le["merchant_id"] == merchant_id:
                        charged_p += dec(le["platform_delta"] or "0")
                        charged_a += dec(le["agent_delta"] or "0")

                total_net = from_minor(total_minor, decimals)
                merged_rule = self.contracts.apply_override(conn, rule, "__NO_STORE__", merchant_id, period_end)
                target_p, target_a, _seg = progressive_commission(merged_rule, ZERO, total_net)
                delta_p = quant(target_p - charged_p, decimals)
                delta_a = quant(target_a - charged_a, decimals)
                delta_m = quant(-(delta_p + delta_a), decimals)
                if delta_p == 0 and delta_a == 0 and delta_m == 0:
                    continue
                self.accounts.record_custom_entry(
                    conn, entry_type="ADJUSTMENT", order_id=None, currency=rule["settlement_currency"],
                    decimals=decimals, occurred_at=settled_at, recorded_at=recorded_at,
                    explanation=f"Monthly progressive commission true-up {period}",
                    merchant_id=merchant_id, merchant_delta=delta_m,
                    platform_delta=delta_p, agent_delta=delta_a, customer_cash_delta=ZERO,
                    extra={"settlement_id": settlement_id, "period": period},
                    order_funds_stage=None, country=country,
                )
                adjustments.append({
                    "merchant_id": merchant_id,
                    "currency": rule["settlement_currency"],
                    "delta_merchant_net": fmt(delta_m, decimals),
                    "delta_platform_net": fmt(delta_p, decimals),
                    "delta_agent_net": fmt(delta_a, decimals),
                })
            conn.execute(
                "INSERT INTO period_settlements(settlement_id, country, period, settled_at, recorded_at, "
                "adjustments, created_at) VALUES(?,?,?,?,?,?,?)",
                (settlement_id, country, period, settled_at, recorded_at, dumps(adjustments), now_iso()),
            )
        return 200, {"ok": True, "settlement_id": settlement_id, "period": period,
                     "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}

    # ------------------------------------------------------------------ 封账
    def close_period(self, payload: dict) -> tuple[int, dict]:
        country = str(payload.get("country") or "").strip().upper()
        period = str(payload.get("period") or "").strip()
        closed_at = str(payload.get("closed_at") or now_iso())
        if not country or not period:
            raise ApiError(400, "INVALID_ARGUMENT", "country/period 必填")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM closed_periods WHERE country=? AND period=?",
                               (country, period)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "country": country, "period": period, "closed": True,
                             "entry_count": int(dup["entry_count"])}
            rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE country=? AND period=? ORDER BY seq",
                (country, period),
            ).fetchall()
            bad = []
            for le in rows:
                total = sum((dec(le[k] or "0") for k in
                             ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta")), ZERO)
                if total != dec(le["customer_cash_delta"] or "0"):
                    bad.append(le["entry_id"])
            if bad:
                raise ApiError(409, "CONSERVATION_BROKEN",
                               f"期间 {period} 存在不守恒分录: {bad[:10]}")
            check_stage_fault("FAIL_MID_PERIOD_CLOSE")
            conn.execute(
                "INSERT INTO closed_periods(country, period, closed_at, entry_count) VALUES(?,?,?,?)",
                (country, period, closed_at, len(rows)),
            )
        return 200, {"ok": True, "country": country, "period": period, "closed": True,
                     "entry_count": len(rows)}

    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        country = str(query.get("country") or "").strip().upper()
        as_of = query.get("as_of")
        if not country:
            raise ApiError(400, "INVALID_ARGUMENT", "country 必填")
        with self.db.transaction(immediate=False) as conn:
            counts = {}
            for le in conn.execute(
                "SELECT period, recorded_at FROM ledger_entries WHERE country=? AND period IS NOT NULL",
                (country,),
            ).fetchall():
                if as_of and le["recorded_at"] and str(le["recorded_at"]) > str(as_of):
                    continue
                counts[le["period"]] = counts.get(le["period"], 0) + 1
            closed_rows = conn.execute(
                "SELECT * FROM closed_periods WHERE country=? ORDER BY period", (country,)
            ).fetchall()
            periods: dict[str, dict] = {}
            for p, c in counts.items():
                periods[p] = {"period": p, "closed": False, "closed_at": None, "entry_count": c}
            for row in closed_rows:
                if as_of and str(row["closed_at"]) > str(as_of):
                    continue
                periods[row["period"]] = {
                    "period": row["period"], "closed": True,
                    "closed_at": row["closed_at"], "entry_count": int(row["entry_count"]),
                }
            ordered = [periods[p] for p in sorted(periods)]
        return 200, {"ok": True, "country": country, "periods": ordered}

    # ------------------------------------------------------------------ 年度返点追溯
    def rebates_recalculate(self, payload: dict) -> tuple[int, dict]:
        recalc_id = str(payload.get("recalc_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        try:
            year = int(payload.get("year"))
        except (TypeError, ValueError):
            raise ApiError(400, "INVALID_ARGUMENT", "year 必须是整数") from None
        recalculated_at = str(payload.get("recalculated_at") or now_iso())
        if not recalc_id or not country:
            raise ApiError(400, "INVALID_ARGUMENT", "recalc_id/country/year 必填")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM rebate_recalculations WHERE recalc_id=?",
                               (recalc_id,)).fetchone()
            if dup is not None:
                stored = loads(dup["adjustments"], []) or []
                return 200, {"ok": True, "recalc_id": recalc_id,
                             "resolved_period": dup["resolved_period"],
                             "adjustments": [_public_adjustment(a) for a in stored]}
            resolved_period = _resolve_open_period(
                conn, country, f"{year}-12-31T23:59:59Z", recalculated_at)
            rule = self.rules.get_rule_at(conn, country, recalculated_at, as_of=recalculated_at)
            if rule is None:
                raise ApiError(404, "RULE_NOT_FOUND", f"{country} 无生效规则")
            decimals = int(rule["currency_decimals"])
            # ASSUME_LIABILITIES：该门店全年订单整体并入最新承债新商家
            assume_map = _assume_store_map(conn, country, year)
            orders = conn.execute(
                "SELECT * FROM orders WHERE country=? AND status='COMPLETED' "
                "AND substr(completed_at,1,7) LIKE ?", (country, f"{year}-%")
            ).fetchall()
            monthly: dict[str, dict[str, int]] = {}
            charged: dict[str, list] = {}
            for o in orders:
                merchant_id = assume_map.get(o["store_id"]) or o["merchant_id_at_occurrence"]
                if not merchant_id:
                    continue
                month = (o["completed_at"] or "")[:7]
                net_minor = int(o["gmv_net_minor"] or 0) - _to_minor_safe(o["refunded_gmv_net"], decimals)
                if net_minor < 0:
                    net_minor = 0
                monthly.setdefault(merchant_id, {})
                monthly[merchant_id][month] = monthly[merchant_id].get(month, 0) + net_minor
                splits = loads(o["splits"], {}) or {}
                fee = dec(o["customer_delivery_fee_original"] or "0")
                rider = dec(o["rider_net_original"] or splits.get("rider_net", "0"))
                pdel = dec(o["platform_delivery_original"] or "0")
                if pdel == 0:
                    pdel = quant(fee - rider, decimals)
                pcomm = dec(o["platform_commission_original"] or "0")
                if pcomm == 0:
                    pcomm = quant(dec(splits.get("platform_net", "0")) - pdel, decimals)
                acomm = dec(o["agent_commission_original"] or splits.get("agent_net", "0"))
                bucket = charged.setdefault(merchant_id, [ZERO, ZERO])
                bucket[0] += pcomm - dec(o["refunded_platform_commission"] or "0")
                bucket[1] += acomm - dec(o["refunded_agent_commission"] or "0")
            # 历史追溯调整累计（同一国家同一年度）
            prior: dict[str, dict] = {}
            for le in conn.execute(
                "SELECT * FROM ledger_entries WHERE country=? AND entry_type='ADJUSTMENT'",
                (country,),
            ).fetchall():
                extra = loads(le["extra"], {}) or {}
                if extra.get("settlement_id") and str(extra.get("period") or le["period"]).startswith(str(year)):
                    mid = le["merchant_id"]
                    if mid:
                        cur = prior.setdefault(mid, {"p": ZERO, "a": ZERO, "rebate": ZERO})
                        cur["p"] += dec(le["platform_delta"] or "0")
                        cur["a"] += dec(le["agent_delta"] or "0")
            for rr in conn.execute(
                "SELECT * FROM rebate_recalculations WHERE country=? AND year=?", (country, year)
            ).fetchall():
                for adj in loads(rr["adjustments"], []) or []:
                    mid = adj.get("merchant_id")
                    if not mid:
                        continue
                    cur = prior.setdefault(mid, {"p": ZERO, "a": ZERO, "rebate": ZERO})
                    cur["p"] += dec(adj.get("_delta_platform", adj.get("delta_platform_net", "0")))
                    cur["a"] += dec(adj.get("_delta_agent", adj.get("delta_agent_net", "0")))
                    cur["rebate"] += dec(adj.get("_rebate_amount", "0"))
            adjustments = []
            for merchant_id in sorted(set(monthly) | set(charged)):
                merged_rule = self.contracts.apply_override(conn, rule, "__NO_STORE__",
                                                            merchant_id, recalculated_at)
                target_p = target_a = ZERO
                annual_minor = 0
                for month, minor in sorted(monthly.get(merchant_id, {}).items()):
                    t_p, t_a, _ = progressive_commission(merged_rule, ZERO, from_minor(minor, decimals))
                    target_p += t_p
                    target_a += t_a
                    annual_minor += minor
                c_p, c_a = charged.get(merchant_id, [ZERO, ZERO])
                prior_info = prior.get(merchant_id, {"p": ZERO, "a": ZERO, "rebate": ZERO})
                actual_p = c_p + prior_info["p"]
                actual_a = c_a + prior_info["a"]
                commission_delta_p = quant(target_p - actual_p, decimals)
                commission_delta_a = quant(target_a - actual_a, decimals)
                annual_net = from_minor(annual_minor, decimals)
                rebate = _annual_rebate(merged_rule, annual_net, decimals)
                rebate_delta = quant(rebate - prior_info["rebate"], decimals)
                delta_p = quant(commission_delta_p - rebate_delta, decimals)
                delta_a = commission_delta_a
                delta_m = quant(-(commission_delta_p + commission_delta_a) + rebate_delta, decimals)
                if delta_p == 0 and delta_a == 0 and delta_m == 0:
                    continue
                self.accounts.record_custom_entry(
                    conn, entry_type="ADJUSTMENT", order_id=None,
                    currency=rule["settlement_currency"], decimals=decimals,
                    occurred_at=recalculated_at, recorded_at=recalculated_at,
                    explanation=f"Annual rebate & commission recalculation {year}",
                    merchant_id=merchant_id, merchant_delta=delta_m,
                    platform_delta=delta_p, agent_delta=delta_a, customer_cash_delta=ZERO,
                    extra={"recalc_id": recalc_id, "year": year}, order_funds_stage=None,
                    country=country,
                )
                adjustments.append({
                    "merchant_id": merchant_id,
                    "currency": rule["settlement_currency"],
                    "delta_merchant_net": fmt(delta_m, decimals),
                    "delta_platform_net": fmt(delta_p, decimals),
                    "delta_agent_net": fmt(delta_a, decimals),
                    "_delta_platform": fmt(delta_p, decimals),
                    "_delta_agent": fmt(delta_a, decimals),
                    "_rebate_amount": fmt(rebate, decimals),
                })
            check_stage_fault("FAIL_MID_REBATE")
            conn.execute(
                "INSERT INTO rebate_recalculations(recalc_id, country, year, resolved_period, "
                "recalculated_at, adjustments, created_at) VALUES(?,?,?,?,?,?,?)",
                (recalc_id, country, year, resolved_period, recalculated_at,
                 dumps(adjustments), now_iso()),
            )
        return 200, {"ok": True, "recalc_id": recalc_id, "resolved_period": resolved_period,
                     "adjustments": [_public_adjustment(a) for a in adjustments]}


def _public_adjustment(adj: dict) -> dict:
    return {k: v for k, v in adj.items() if not k.startswith("_")}


def _resolve_open_period(conn, country: str, occurred_at: str, recorded_at: str) -> str:
    natural = month_of(occurred_at)
    system = month_of(recorded_at) or natural
    period = max_period(natural, system)
    for _ in range(240):
        row = conn.execute("SELECT 1 FROM closed_periods WHERE country=? AND period=?",
                           (country, period)).fetchone()
        if row is None:
            return period
        period = add_months(period, 1)
    return period


def _annual_rebate(rule: dict, annual_net, decimals: int):
    tiers = rule.get("annual_rebate_tiers") or []
    best = ZERO
    best_min = None
    for tier in tiers:
        try:
            lo = dec(tier.get("min_annual_gmv", "0"))
        except Exception:
            continue
        if annual_net >= lo and (best_min is None or lo > best_min):
            best_min = lo
            best = quant(annual_net * dec(tier.get("rebate_rate", "0")), decimals)
    return best


def _assume_store_map(conn, country: str, year: int) -> dict[str, str]:
    """返回当年（含此前生效）ASSUME_LIABILITIES 门店最终承接商家。"""
    year_end = f"{year}-12-31T23:59:59Z"
    rows = conn.execute(
        "SELECT * FROM store_transfers WHERE transfer_mode='ASSUME_LIABILITIES' "
        "AND effective_from <= ? ORDER BY effective_from, created_at", (year_end,)
    ).fetchall()
    out: dict[str, tuple[str, str]] = {}
    for row in rows:
        store = conn.execute(
            "SELECT country FROM org_changes WHERE node_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
            (row["store_id"],),
        ).fetchone()
        if store is None or str(store["country"] or "").upper() != country:
            continue
        out[row["store_id"]] = (row["new_merchant_id"], row["effective_from"])
    return {k: v[0] for k, v in out.items()}


def _to_minor_safe(value, decimals: int) -> int:
    try:
        d = dec(value or "0")
    except Exception:
        return 0
    return int(quant(d, decimals).scaleb(decimals))
