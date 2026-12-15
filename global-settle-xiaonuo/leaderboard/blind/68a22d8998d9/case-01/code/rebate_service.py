# -*- coding: utf-8 -*-
"""Round 3 年度返点与累进佣金跨期追溯重算（自动寻址未关账期间、幂等）。"""
from __future__ import annotations

from decimal import Decimal
import json

import accounting as acct
from db import DatabaseManager
from money import (
    ApiError,
    fmt_money,
    now_iso,
    parse_decimal,
    period_of,
    quantize,
)
from org_service import OrgService, maybe_inject_mid_fault, norm_ts
from periods_util import resolve_posting_period
from promo_service import decimals_for_currency
from settle_math import cumulative_commission, view_rule


class RebateService:
    def __init__(self, db: DatabaseManager, org: OrgService) -> None:
        self.db = db
        self.org = org

    def _pick_tiers(self, conn, merchant_id, rows, recalc_ts, default_tiers, year: int):
        store_ids = sorted({r["store_id"] for r in rows if r["store_id"]})
        year_start = f"{year:04d}-01-01T00:00:00Z"
        # effective_to 在年度内到期的协议仍应参与追溯重算
        params: list = [recalc_ts, year_start, recalc_ts, merchant_id]
        sql = (
            "SELECT commission_tiers_json FROM contracts WHERE effective_from <= ? "
            "AND (effective_to IS NULL OR effective_to > ?) AND recorded_at <= ? "
            "AND ((target_type='MERCHANT' AND target_id=?)"
        )
        if store_ids:
            ph = ",".join("?" for _ in store_ids)
            sql += f" OR (target_type='STORE' AND target_id IN ({ph}))"
            params.extend(store_ids)
        sql += ") ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if row is not None and row["commission_tiers_json"]:
            loaded = json.loads(row["commission_tiers_json"] or "[]")
            if loaded:
                return loaded
        return default_tiers

    def _pick_rule(self, conn, country, recalculated_at):
        row = conn.execute(
            "SELECT * FROM rules WHERE country=? AND published_at <= ? AND effective_from <= ? "
            "ORDER BY effective_from DESC, published_at DESC, rule_id DESC LIMIT 1",
            (country, recalculated_at, recalculated_at),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM rules WHERE country=? ORDER BY effective_from DESC, "
                "published_at DESC, rule_id DESC LIMIT 1",
                (country,),
            ).fetchone()
        return row

    def recalculate(self, payload: dict) -> tuple[int, dict]:
        recalc_id = str(payload.get("recalc_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        if not recalc_id or not country:
            raise ApiError(400, "INVALID_BODY", "recalc_id and country are required")
        try:
            year = int(payload.get("year"))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "INVALID_VALUE", "year must be integer") from exc
        if year < 2000 or year > 2100:
            raise ApiError(400, "INVALID_VALUE", "year out of range")
        recalculated_at = norm_ts(payload.get("recalculated_at"), "recalculated_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM rebate_recalculations WHERE recalc_id=?",
                (recalc_id,),
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            rule_row = self._pick_rule(conn, country, recalculated_at)
            if rule_row is None:
                raise ApiError(400, "NO_ACTIVE_RULE", f"no rule for {country}")
            rule = view_rule(rule_row)
            resolved_period = resolve_posting_period(
                conn, country, period_of(recalculated_at), recalculated_at)
            rows = conn.execute(
                "SELECT * FROM orders WHERE country=? AND substr(period,1,4)=? "
                "AND status IN ('COMPLETED','CANCELLED')",
                (country, f"{year:04d}"),
            ).fetchall()
            groups: dict[tuple[str, str], list] = {}
            for r in rows:
                if not r["merchant_id"] or not r["settlement_currency"]:
                    continue
                groups.setdefault((r["merchant_id"], r["settlement_currency"]), []).append(r)
            adjustments = []
            for (merchant_id, currency), mrows in sorted(groups.items()):
                decimals = decimals_for_currency(conn, currency)
                tiers = self._pick_tiers(
                    conn, merchant_id, mrows, recalculated_at, rule.commission_tiers, year)
                monthly: dict[str, Decimal] = {}
                agent_id = None
                agent_counts: dict[str, int] = {}
                for r in mrows:
                    p = r["period"] or period_of(r["business_at"] or r["recorded_at"])
                    if not p:
                        continue
                    gmv = Decimal("0")
                    if r["net_goods_amount"]:
                        gmv = parse_decimal(r["net_goods_amount"], "net_goods_amount",
                                            allow_negative=True)
                    monthly[p] = monthly.get(p, Decimal("0")) + gmv
                    if r["agent_id"]:
                        agent_counts[r["agent_id"]] = agent_counts.get(r["agent_id"], 0) + 1
                if agent_counts:
                    agent_id = max(agent_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
                # 目标全年各月累进佣金
                target_p = Decimal("0")
                target_a = Decimal("0")
                annual_gmv = Decimal("0")
                for p, gmv in sorted(monthly.items()):
                    if gmv < 0:
                        gmv = Decimal("0")
                    annual_gmv += gmv
                    tp, ta = cumulative_commission(gmv, tiers, decimals)
                    target_p += tp
                    target_a += ta
                # 已入账佣金：订单当前佣金 + 月度阶梯调整 + 历史年度重算佣金调整
                booked_p = Decimal("0")
                booked_a = Decimal("0")
                for r in mrows:
                    booked_p += parse_decimal(
                        r["commission_platform_current"] or "0",
                        "commission_platform_current", allow_negative=True)
                    booked_a += parse_decimal(
                        r["commission_agent_current"] or "0",
                        "commission_agent_current", allow_negative=True)
                b_rows = conn.execute(
                    "SELECT delta_platform, delta_agent FROM bracket_adjustments "
                    "WHERE merchant_id=? AND country=? AND currency=? AND substr(period,1,4)=?",
                    (merchant_id, country, currency, f"{year:04d}"),
                ).fetchall()
                for b in b_rows:
                    booked_p += parse_decimal(b["delta_platform"], "delta_platform",
                                              allow_negative=True)
                    booked_a += parse_decimal(b["delta_agent"], "delta_agent",
                                              allow_negative=True)
                r_rows = conn.execute(
                    "SELECT commission_delta_platform, commission_delta_agent, rebate_amount "
                    "FROM rebate_adjustments WHERE merchant_id=? AND country=? AND year=? "
                    "AND currency=?",
                    (merchant_id, country, year, currency),
                ).fetchall()
                prior_rebate = Decimal("0")
                for rr in r_rows:
                    booked_p += parse_decimal(
                        rr["commission_delta_platform"], "commission_delta_platform",
                        allow_negative=True)
                    booked_a += parse_decimal(
                        rr["commission_delta_agent"], "commission_delta_agent",
                        allow_negative=True)
                    prior_rebate += parse_decimal(
                        rr["rebate_amount"], "rebate_amount", allow_negative=True)
                delta_p_comm = quantize(target_p - booked_p, decimals)
                delta_a_comm = quantize(target_a - booked_a, decimals)
                # 全年返点（取满足门槛的最高档）
                target_rebate = Decimal("0")
                best_rate = None
                for t in rule.annual_rebate_tiers or []:
                    mn = parse_decimal(t.get("min_annual_gmv", "0"),
                                       "annual_rebate_tiers.min_annual_gmv", default="0")
                    rr = parse_decimal(t.get("rebate_rate", "0"),
                                       "annual_rebate_tiers.rebate_rate", default="0")
                    if annual_gmv >= mn and (best_rate is None or rr > best_rate):
                        best_rate = rr
                if best_rate is not None and annual_gmv > 0:
                    target_rebate = quantize(annual_gmv * best_rate, decimals)
                delta_rebate = quantize(target_rebate - prior_rebate, decimals)
                delta_m = quantize(-(delta_p_comm + delta_a_comm) + delta_rebate, decimals)
                delta_p = quantize(delta_p_comm - delta_rebate, decimals)
                delta_a = quantize(delta_a_comm, decimals)
                if delta_m == 0 and delta_p == 0 and delta_a == 0:
                    continue
                acct.apply_signed_settled(
                    conn, merchant_id, currency, decimals, delta_m,
                    event_type="ADJUSTMENT", order_id="",
                    occurred_at=recalculated_at, recorded_at=recalculated_at,
                )
                acct.apply_signed_settled(
                    conn, acct.PLATFORM_ENTITY, currency, decimals, delta_p,
                    event_type="ADJUSTMENT", order_id="",
                    occurred_at=recalculated_at, recorded_at=recalculated_at,
                )
                if agent_id and delta_a != 0:
                    acct.apply_signed_settled(
                        conn, agent_id, currency, decimals, delta_a,
                        event_type="ADJUSTMENT", order_id="",
                        occurred_at=recalculated_at, recorded_at=recalculated_at,
                    )
                acct.insert_ledger_entry(
                    conn,
                    order_id="",
                    entry_type="ADJUSTMENT",
                    country=country,
                    currency=currency,
                    decimals=decimals,
                    merchant_id=merchant_id,
                    agent_id=agent_id,
                    merchant_delta=delta_m,
                    platform_delta=delta_p,
                    agent_delta=delta_a,
                    occurred_at=recalculated_at,
                    recorded_at=recalculated_at,
                    explanation="Annual rebate and progressive commission recalculation",
                    source_type="REBATE_RECALC",
                    source_id=recalc_id,
                    period=resolved_period,
                )
                conn.execute(
                    "INSERT INTO rebate_adjustments(recalc_id,merchant_id,country,year,period,"
                    "currency,delta_merchant,delta_platform,delta_agent,"
                    "commission_delta_platform,commission_delta_agent,rebate_amount,recorded_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        recalc_id, merchant_id, country, year, resolved_period, currency,
                        fmt_money(delta_m, decimals), fmt_money(delta_p, decimals),
                        fmt_money(delta_a, decimals), fmt_money(delta_p_comm, decimals),
                        fmt_money(delta_a_comm, decimals), fmt_money(delta_rebate, decimals),
                        recalculated_at,
                    ),
                )
                adjustments.append({
                    "merchant_id": merchant_id,
                    "currency": currency,
                    "delta_merchant_net": fmt_money(delta_m, decimals),
                    "delta_platform_net": fmt_money(delta_p, decimals),
                    "delta_agent_net": fmt_money(delta_a, decimals),
                })
                maybe_inject_mid_fault()
            response = {
                "ok": True,
                "recalc_id": recalc_id,
                "resolved_period": resolved_period,
                "adjustments": adjustments,
            }
            conn.execute(
                "INSERT INTO rebate_recalculations(recalc_id,country,year,resolved_period,"
                "recalculated_at,response_json) VALUES (?,?,?,?,?,?)",
                (recalc_id, country, year, resolved_period, recalculated_at,
                 json.dumps(response, ensure_ascii=False)),
            )
            return 200, response
