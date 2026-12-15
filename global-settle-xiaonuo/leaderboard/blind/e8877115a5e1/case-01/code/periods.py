# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算回补。

实时结算时每单按『当时累计有效成交额』超额累进计费；月底若发生退款使真实有效净成交额
跌回低档，就必须按全月最终有效成交额重算应缴佣金，与账本里该月已收/已退佣金求差，
生成幂等的 ADJUSTMENT 分录（商家、平台、代理三方差额之和严格为 0）。
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import contracts
import fiscal
import ledger
import refunds as refund_repo
import rules as rule_repo
from errors import bad_request, conflict
from money import ZERO, fmt, parse_amount, quantize
from pricing import progressive_commission
from timeutil import period_of


def _dec(value: Any, field: str = "amount") -> Decimal:
    return parse_amount(value, field, allow_negative=True)


def settle_brackets(conn, payload: dict, recorded_at: str, decimals_for) -> dict:
    settlement_id = (payload.get("settlement_id") or "").strip()
    if not settlement_id:
        raise bad_request("settlement_id 缺失")
    existing = conn.execute(
        "SELECT * FROM bracket_settlements WHERE settlement_id = ?", (settlement_id,)
    ).fetchone()
    if existing is not None:
        adjustments = json.loads(existing["adjustments_json"] or "[]")
        return {
            "ok": True,
            "settlement_id": settlement_id,
            "period": existing["period"],
            "adjusted_merchants_count": int(existing["adjusted_merchants_count"]),
            "adjustments": adjustments,
            "duplicate": True,
        }

    country = (payload.get("country") or "").strip().upper()
    period = (payload.get("period") or "").strip()
    if not country or not period:
        raise bad_request("country 与 period 缺失")
    settled_at = payload["_settled_at"]

    rows = conn.execute(
        """SELECT DISTINCT merchant_id, settlement_currency FROM orders
           WHERE country = ? AND period = ? AND status = 'COMPLETED' AND merchant_id IS NOT NULL
           ORDER BY merchant_id ASC""",
        (country, period),
    ).fetchall()

    adjustments: list[dict] = []
    for row in rows:
        merchant_id = row["merchant_id"]
        currency = row["settlement_currency"]
        decimals = decimals_for(currency)

        rule_row = rule_repo.resolve(conn, country, settled_at, None)
        if rule_row is None:
            continue
        rule = rule_repo.to_view(rule_row)
        tiers, _delay, _contract = contracts.resolve_terms(
            conn, rule, None, merchant_id, settled_at, recorded_at
        )

        orders = conn.execute(
            """SELECT * FROM orders WHERE merchant_id = ? AND period = ? AND status = 'COMPLETED'
               AND settlement_currency = ? ORDER BY occurred_at ASC, order_id ASC""",
            (merchant_id, period, currency),
        ).fetchall()
        if not orders:
            continue

        charged_platform = ZERO
        charged_agent = ZERO
        expected_platform = ZERO
        expected_agent = ZERO
        final_cum = ZERO
        for order in orders:
            comp = refund_repo.order_components(conn, order, decimals)
            state = refund_repo._cumulative(conn, order["order_id"])
            base_final = comp.base - state["base_reversed"]
            charged_platform += comp.platform_commission - state["commission_targets"]["platform"]
            charged_agent += comp.agent_commission - state["commission_targets"]["agent"]
            # 按最终有效成交额把该单放回「最终累计」位置重算一次超额累进
            exp_platform, exp_agent, _segments = progressive_commission(
                tiers, final_cum, base_final, decimals
            )
            expected_platform += exp_platform
            expected_agent += exp_agent
            final_cum += base_final

        for adj in conn.execute(
            """SELECT delta_platform, delta_agent FROM bracket_adjustments
               WHERE merchant_id = ? AND period = ? AND currency = ?""",
            (merchant_id, period, currency),
        ).fetchall():
            charged_platform += _dec(adj["delta_platform"])
            charged_agent += _dec(adj["delta_agent"])

        delta_platform = expected_platform - charged_platform
        delta_agent = expected_agent - charged_agent
        delta_merchant = -(delta_platform + delta_agent)
        if delta_platform == ZERO and delta_agent == ZERO and delta_merchant == ZERO:
            continue

        entry_id = ledger.post_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=period,
            currency=currency,
            merchant_id=merchant_id,
            agent_id=orders[0]["agent_id"],
            rider_id=None,
            merchant_delta=delta_merchant,
            platform_delta=delta_platform,
            agent_delta=delta_agent,
            rider_delta=ZERO,
            tax_delta=ZERO,
            customer_cash_delta=ZERO,
            occurred_at=settled_at,
            recorded_at=recorded_at,
            explanation=f"Monthly progressive bracket settlement {period}",
            ref_id=settlement_id,
        )
        ledger.apply_charge_delta(conn, merchant_id, currency, delta_merchant, entry_id,
                                  settled_at, recorded_at)
        ledger.apply_charge_delta(conn, orders[0]["agent_id"], currency, delta_agent, entry_id,
                                  settled_at, recorded_at)
        conn.execute(
            """INSERT INTO bracket_adjustments
               (settlement_id, merchant_id, period, currency, delta_merchant, delta_platform,
                delta_agent, entry_id, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (settlement_id, merchant_id, period, currency, str(delta_merchant),
             str(delta_platform), str(delta_agent), entry_id, recorded_at),
        )
        adjustments.append({
            "merchant_id": merchant_id,
            "currency": currency,
            "delta_merchant_net": fmt(delta_merchant, decimals),
            "delta_platform_net": fmt(delta_platform, decimals),
            "delta_agent_net": fmt(delta_agent, decimals),
        })

    conn.execute(
        """INSERT INTO bracket_settlements
           (settlement_id, country, period, settled_at, recorded_at, adjusted_merchants_count,
            adjustments_json) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (settlement_id, country, period, settled_at, recorded_at, len(adjustments),
         json.dumps(adjustments, ensure_ascii=False)),
    )
    return {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }


# ================================================================== 第 3 轮：关账与年度返点
def close_period(conn, payload: dict) -> dict:
    """会计期间守恒校验与封账：任一分录五方不守恒即 409，通过后永久封存。"""
    country = (payload.get("country") or "").strip().upper()
    period = (payload.get("period") or "").strip()
    if not country or not period:
        raise bad_request("country / period 缺失")
    closed_at = payload["_closed_at"]

    existing = conn.execute(
        "SELECT * FROM period_closures WHERE country = ? AND period = ?", (country, period)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "country": country, "period": period, "closed": True,
                "entry_count": int(existing["entry_count"]), "duplicate": True}

    rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE country = ? AND period = ? ORDER BY id ASC",
        (country, period),
    ).fetchall()
    for row in rows:
        total = (_dec(row["merchant_delta"]) + _dec(row["platform_delta"])
                 + _dec(row["agent_delta"]) + _dec(row["rider_delta"]) + _dec(row["tax_delta"]))
        if total != _dec(row["customer_cash_delta"]):
            raise conflict(
                f"分录 {row['entry_id']} 五方不守恒（合计 {total} ≠ 顾客现金 "
                f"{row['customer_cash_delta']}），期间不可封账",
                "PERIOD_NOT_BALANCED",
            )

    conn.execute(
        """INSERT INTO period_closures (country, period, closed_at, recorded_at, entry_count)
           VALUES (?, ?, ?, ?, ?)""",
        (country, period, closed_at, payload.get("_recorded_at") or closed_at, len(rows)),
    )
    return {"ok": True, "country": country, "period": period, "closed": True,
            "entry_count": len(rows)}


def period_status(conn, country: str, as_of: str | None) -> dict:
    country = (country or "").strip().upper()
    periods: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT * FROM period_closures WHERE country = ? ORDER BY period ASC", (country,)
    ).fetchall():
        if as_of and row["closed_at"] and row["closed_at"] > as_of:
            continue
        periods[row["period"]] = {
            "period": row["period"], "closed": True,
            "closed_at": row["closed_at"], "entry_count": int(row["entry_count"]),
        }
    sql = "SELECT period, COUNT(*) AS n FROM ledger_entries WHERE country = ?"
    params: list[Any] = [country]
    if as_of:
        sql += " AND recorded_at <= ?"
        params.append(as_of)
    sql += " GROUP BY period"
    for row in conn.execute(sql, params).fetchall():
        bucket = periods.setdefault(row["period"], {
            "period": row["period"], "closed": False, "closed_at": None, "entry_count": 0,
        })
        bucket["entry_count"] = int(row["n"])
    return {"ok": True, "country": country,
            "periods": [periods[key] for key in sorted(periods)]}


def _pick_rebate_rate(tiers: list[dict], annual_gmv: Decimal) -> Decimal:
    """取满足 min_annual_gmv <= 全年有效净成交额 的最高一档返点率。"""
    chosen = ZERO
    for tier in tiers or []:
        threshold = parse_amount(tier.get("min_annual_gmv", "0"), "min_annual_gmv")
        rate = parse_amount(tier.get("rebate_rate", "0"), "rebate_rate")
        if annual_gmv >= threshold and rate > chosen:
            chosen = rate
    return chosen


def recalculate_rebates(conn, payload: dict, recorded_at: str, decimals_for) -> dict:
    """年度返点与各月超额累进佣金跨期追溯重算；落账期间由系统自行推导。"""
    import transfers

    recalc_id = (payload.get("recalc_id") or "").strip()
    if not recalc_id:
        raise bad_request("recalc_id 缺失")
    existing = conn.execute(
        "SELECT * FROM rebate_recalcs WHERE recalc_id = ?", (recalc_id,)
    ).fetchone()
    if existing is not None:
        return {
            "ok": True, "recalc_id": recalc_id,
            "resolved_period": existing["resolved_period"],
            "adjustments": json.loads(existing["adjustments_json"] or "[]"),
            "duplicate": True,
        }

    country = (payload.get("country") or "").strip().upper()
    try:
        year = int(payload.get("year"))
    except (TypeError, ValueError):
        raise bad_request("year 必须是整数")
    recalculated_at = payload["_recalculated_at"]
    resolved_period = fiscal.resolve_period(conn, country, f"{year:04d}-12", recalculated_at)

    rule_row = rule_repo.resolve(conn, country, recalculated_at, None)
    if rule_row is None:
        raise bad_request(f"国家 {country} 无可用规则", "RULE_NOT_FOUND")
    rule = rule_repo.to_view(rule_row)

    orders = conn.execute(
        """SELECT * FROM orders WHERE country = ? AND substr(period, 1, 4) = ?
           AND status = 'COMPLETED' ORDER BY occurred_at ASC, order_id ASC""",
        (country, f"{year:04d}"),
    ).fetchall()

    groups: dict[tuple, list] = {}
    for order in orders:
        merchant_id = transfers.attribution_merchant(conn, order)
        key = (merchant_id, order["settlement_currency"])
        groups.setdefault(key, []).append(order)

    adjustments: list[dict] = []
    for (merchant_id, currency), group in sorted(groups.items(), key=lambda item: str(item[0])):
        decimals = decimals_for(currency)
        tiers, _delay, _contract = contracts.resolve_terms(
            conn, rule, None, merchant_id, recalculated_at, recorded_at
        )

        by_month: dict[str, list] = {}
        for order in group:
            by_month.setdefault(order["period"], []).append(order)

        expected_platform = ZERO
        expected_agent = ZERO
        charged_platform = ZERO
        charged_agent = ZERO
        annual_gmv = ZERO
        for month in sorted(by_month):
            cumulative = ZERO
            for order in by_month[month]:
                comp = refund_repo.order_components(conn, order, decimals)
                state = refund_repo._cumulative(conn, order["order_id"])
                base_final = comp.base - state["base_reversed"]
                exp_platform, exp_agent, _segments = progressive_commission(
                    tiers, cumulative, base_final, decimals
                )
                expected_platform += exp_platform
                expected_agent += exp_agent
                charged_platform += comp.platform_commission - state["commission_targets"]["platform"]
                charged_agent += comp.agent_commission - state["commission_targets"]["agent"]
                annual_gmv += base_final
                cumulative += base_final

        for row in conn.execute(
            """SELECT commission_platform, commission_agent, rebate FROM rebate_adjustments
               WHERE merchant_id = ? AND year = ? AND currency = ?""",
            (merchant_id, year, currency),
        ).fetchall():
            charged_platform += _dec(row["commission_platform"])
            charged_agent += _dec(row["commission_agent"])

        already_rebated = ZERO
        for row in conn.execute(
            "SELECT rebate FROM rebate_adjustments WHERE merchant_id = ? AND year = ? AND currency = ?",
            (merchant_id, year, currency),
        ).fetchall():
            already_rebated += _dec(row["rebate"])

        rebate_rate = _pick_rebate_rate(rule.annual_rebate_tiers, annual_gmv)
        expected_rebate = (quantize(annual_gmv * rebate_rate, decimals)
                           if rebate_rate > ZERO else ZERO)

        delta_commission_platform = expected_platform - charged_platform
        delta_commission_agent = expected_agent - charged_agent
        delta_rebate = expected_rebate - already_rebated
        delta_platform = delta_commission_platform - delta_rebate
        delta_agent = delta_commission_agent
        delta_merchant = -(delta_platform + delta_agent)

        if delta_platform == ZERO and delta_agent == ZERO and delta_merchant == ZERO:
            continue

        entry_id = ledger.post_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=resolved_period,
            currency=currency,
            merchant_id=merchant_id,
            agent_id=group[0]["agent_id"],
            rider_id=None,
            merchant_delta=delta_merchant,
            platform_delta=delta_platform,
            agent_delta=delta_agent,
            rider_delta=ZERO,
            tax_delta=ZERO,
            customer_cash_delta=ZERO,
            occurred_at=recalculated_at,
            recorded_at=recorded_at,
            explanation=f"Annual rebate & progressive commission recalculation {year}",
            ref_id=recalc_id,
            country=country,
        )
        ledger.apply_charge_delta(conn, merchant_id, currency, delta_merchant, entry_id,
                                  recalculated_at, recorded_at)
        ledger.apply_charge_delta(conn, group[0]["agent_id"], currency, delta_agent, entry_id,
                                  recalculated_at, recorded_at)
        conn.execute(
            """INSERT INTO rebate_adjustments
               (recalc_id, merchant_id, year, currency, delta_merchant, delta_platform,
                delta_agent, commission_platform, commission_agent, rebate, entry_id, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (recalc_id, merchant_id, year, currency, str(delta_merchant), str(delta_platform),
             str(delta_agent), str(delta_commission_platform), str(delta_commission_agent),
             str(delta_rebate), entry_id, recorded_at),
        )
        adjustments.append({
            "merchant_id": merchant_id,
            "currency": currency,
            "delta_merchant_net": fmt(delta_merchant, decimals),
            "delta_platform_net": fmt(delta_platform, decimals),
            "delta_agent_net": fmt(delta_agent, decimals),
        })

    conn.execute(
        """INSERT INTO rebate_recalcs (recalc_id, country, year, resolved_period,
           recalculated_at, recorded_at, adjustments_json) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (recalc_id, country, year, resolved_period, recalculated_at, recorded_at,
         json.dumps(adjustments, ensure_ascii=False)),
    )
    return {"ok": True, "recalc_id": recalc_id, "resolved_period": resolved_period,
            "adjustments": adjustments}

