# -*- coding: utf-8 -*-
"""年度返点与累进佣金跨期追溯重算（#37）。

- 基于截至 recalculated_at 最新规则与协议、结合门店过户模式重算各商家各月
  超额累进佣金及全年达标返点（平台返还商家）；
- 与账本已入账佣金及历史调整项求净差额，幂等写入 ADJUSTMENT/REBATE 分录；
- 落账期间自动路由至最早可用未关账月（返回 resolved_period）。
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from decimal import Decimal

import accounts
import periods as periods_mod
import transfers
from contracts import resolve_contract
from ledger import get_entry, write_entry
from money import fmt_money, parse_decimal, quantize
from orgs import current_org
from rules import active_rule
from settlement import SplitResult, pick_commission_tier, progressive_commission


def _zero_splits(**kwargs) -> SplitResult:
    base = dict(customer_paid=Decimal("0"), merchant_net=Decimal("0"),
                platform_net=Decimal("0"), agent_net=Decimal("0"),
                rider_net=Decimal("0"), tax_amount=Decimal("0"),
                tax_breakdown={}, goods_gross=Decimal("0"), goods_net=Decimal("0"))
    base.update(kwargs)
    result = SplitResult(**base)
    result.check_conservation()
    return result


def _collected(conn: sqlite3.Connection, order: sqlite3.Row,
               tiers: list[dict], decimals: int) -> tuple[Decimal, Decimal]:
    p = parse_decimal(order["platform_comm"], allow_none=True)
    a = parse_decimal(order["agent_comm"], allow_none=True)
    if p is None or a is None:
        goods_net = parse_decimal(order["goods_net"] or "0")
        pr, ar = pick_commission_tier(tiers, Decimal("0"))
        p = quantize(goods_net * pr, decimals)
        a = quantize(goods_net * ar, decimals)
    for row in conn.execute(
        "SELECT platform_comm_claw, agent_comm_claw FROM refunds "
        "WHERE order_id = ? AND status = 'APPLIED'", (order["order_id"],)
    ).fetchall():
        p -= parse_decimal(row["platform_comm_claw"] or "0")
        a -= parse_decimal(row["agent_comm_claw"] or "0")
    return p, a


def _booked_adjustments(conn: sqlite3.Connection, merchant_id: str, currency: str,
                        year: int) -> tuple[Decimal, Decimal, Decimal]:
    """历史调整项：#25 月度阶梯回补（落在年内期间）+ 以往年度重算（ref_tag year:YYYY）。"""
    dp = da = dm = Decimal("0")
    for row in conn.execute(
        """SELECT merchant_delta, platform_delta, agent_delta, period, ref_tag, entry_type
           FROM ledger_entries
           WHERE merchant_id = ? AND currency = ? AND entry_type = 'ADJUSTMENT'""",
        (merchant_id, currency),
    ).fetchall():
        tag_match = row["ref_tag"] == f"year:{year}"
        period_match = row["period"] and row["period"].startswith(f"{year:04d}-")
        if tag_match or (row["ref_tag"] is None and period_match):
            dm += parse_decimal(row["merchant_delta"])
            dp += parse_decimal(row["platform_delta"])
            da += parse_decimal(row["agent_delta"])
    return dm, dp, da


def _booked_rebate(conn: sqlite3.Connection, merchant_id: str, currency: str,
                   year: int) -> Decimal:
    total = Decimal("0")
    for row in conn.execute(
        """SELECT merchant_delta FROM ledger_entries
           WHERE merchant_id = ? AND currency = ? AND entry_type = 'REBATE' AND ref_tag = ?""",
        (merchant_id, currency, f"year:{year}"),
    ).fetchall():
        total += parse_decimal(row["merchant_delta"])
    return total


def recalculate_rebates(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    recalc_id = payload.get("recalc_id")
    country = payload.get("country")
    year = payload.get("year")
    if not recalc_id or not country or not year:
        return 400, {"ok": False, "error": "MISSING_FIELD",
                     "detail": "recalc_id/country/year 必填"}
    year = int(year)
    existing = conn.execute(
        "SELECT resolved_period, adjustments_json FROM rebate_recalcs WHERE recalc_id = ?",
        (recalc_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "recalc_id": recalc_id,
                     "resolved_period": existing["resolved_period"],
                     "adjustments": json.loads(existing["adjustments_json"]),
                     "duplicate": True}

    recalculated_at = payload.get("recalculated_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or recalculated_at
    rule = active_rule(conn, country, recalculated_at)
    if rule is None:
        return 400, {"ok": False, "error": "RULE_NOT_FOUND", "country": country}
    decimals = rule.currency_decimals
    currency = rule.settlement_currency

    # 归集年度内有效订单（按过户模式裁定归属商家）
    by_merchant: dict[str, list[sqlite3.Row]] = defaultdict(list)
    rows = conn.execute(
        """SELECT * FROM orders
           WHERE country = ? AND status = 'COMPLETED' AND substr(settled_at, 1, 4) = ?
           ORDER BY settled_at""",
        (country, f"{year:04d}"),
    ).fetchall()
    for order in rows:
        merchant_id = transfers.merchant_for_year_recalc(conn, order, recalculated_at)
        if merchant_id:
            by_merchant[merchant_id].append(order)

    natural = f"{year:04d}-12"
    resolved_period = periods_mod.resolve_open_period(conn, country, natural, recorded_at)

    adjustments: list[dict] = []
    for merchant_id, orders in sorted(by_merchant.items()):
        contract = resolve_contract(conn, None, merchant_id, recalculated_at)
        tiers = (contract.commission_tiers if contract and contract.commission_tiers
                 else rule.commission_tiers)

        # 逐月超额累进重算（月度清零，月内自年初无关，跨单按月累计推进）
        due_p_total = Decimal("0")
        due_a_total = Decimal("0")
        collected_p = Decimal("0")
        collected_a = Decimal("0")
        year_net = Decimal("0")
        by_month: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for order in orders:
            by_month[order["settled_at"][:7]].append(order)
        for month, month_orders in sorted(by_month.items()):
            gmv = Decimal("0")
            for order in month_orders:
                base = parse_decimal(order["commission_base"] or order["goods_net"] or "0")
                refunded = parse_decimal(order["refunded_net_total"] or "0")
                effective = base - refunded
                if effective < 0:
                    effective = Decimal("0")
                dp, da = progressive_commission(tiers, gmv, effective, decimals)
                due_p_total += dp
                due_a_total += da
                gmv += effective
                year_net += effective
                cp, ca = _collected(conn, order, tiers, decimals)
                collected_p += cp
                collected_a += ca

        bm, bp, ba = _booked_adjustments(conn, merchant_id, currency, year)
        delta_p = due_p_total - collected_p - bp
        delta_a = due_a_total - collected_a - ba
        delta_m = -(delta_p + delta_a)

        # 年度返点：全年有效净成交额达标最高档，平台返还商家
        rebate_rate = Decimal("0")
        for tier in sorted(rule.annual_rebate_tiers or [],
                           key=lambda t: parse_decimal(t.get("min_annual_gmv") or "0")):
            if year_net >= parse_decimal(tier.get("min_annual_gmv") or "0"):
                rebate_rate = parse_decimal(tier.get("rebate_rate") or "0")
        rebate_due = quantize(year_net * rebate_rate, decimals)
        rebate_booked = _booked_rebate(conn, merchant_id, currency, year)
        delta_rebate = rebate_due - rebate_booked

        agent_id = None
        mnode = current_org(conn, merchant_id)
        if mnode:
            agent_id = mnode["parent_id"]

        if delta_p or delta_a:
            splits = _zero_splits(merchant_net=delta_m, platform_net=delta_p,
                                  agent_net=delta_a)
            entry_id = write_entry(
                conn, order=None, entry_type="ADJUSTMENT", splits=splits,
                currency=currency, decimals=decimals, occurred_at=recalculated_at,
                recorded_at=recorded_at,
                explanation=f"Annual progressive commission recalculation ({year})",
                ref_id=recalc_id, period=resolved_period, merchant_id=merchant_id,
                agent_id=agent_id, country=country, post_pending=False,
                ref_tag=f"year:{year}",
            )
            for entity, amount in accounts.party_entities(get_entry(conn, entry_id)):
                if amount:
                    accounts.apply_settled_delta(conn, entity, currency, amount,
                                                 "ADJUSTMENT", entry_id, recorded_at,
                                                 debt_allowed=(entity == merchant_id))
        if delta_rebate:
            splits = _zero_splits(merchant_net=delta_rebate, platform_net=-delta_rebate)
            entry_id = write_entry(
                conn, order=None, entry_type="REBATE", splits=splits,
                currency=currency, decimals=decimals, occurred_at=recalculated_at,
                recorded_at=recorded_at,
                explanation=f"Annual rebate recalculation ({year})",
                ref_id=recalc_id, period=resolved_period, merchant_id=merchant_id,
                agent_id=agent_id, country=country, post_pending=False,
                ref_tag=f"year:{year}",
            )
            for entity, amount in accounts.party_entities(get_entry(conn, entry_id)):
                if amount:
                    accounts.apply_settled_delta(conn, entity, currency, amount,
                                                 "REBATE", entry_id, recorded_at,
                                                 debt_allowed=(entity == merchant_id))

        total_dm = delta_m + delta_rebate
        total_dp = delta_p - delta_rebate
        if total_dm or total_dp or delta_a:
            adjustments.append({
                "merchant_id": merchant_id,
                "currency": currency,
                "delta_merchant_net": fmt_money(total_dm, decimals),
                "delta_platform_net": fmt_money(total_dp, decimals),
                "delta_agent_net": fmt_money(delta_a, decimals),
            })

    conn.execute(
        """INSERT INTO rebate_recalcs (recalc_id, country, year, resolved_period, adjustments_json, recalculated_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (recalc_id, country, year, resolved_period, json.dumps(adjustments), recalculated_at),
    )
    return 200, {"ok": True, "recalc_id": recalc_id, "resolved_period": resolved_period,
                 "adjustments": adjustments}
