# -*- coding: utf-8 -*-
"""年度返点与累进佣金跨期追溯重算（自动寻址最早未关账期间，幂等）。"""
from __future__ import annotations

import json
import sqlite3

import period_router
import transfers
from ledger import insert_ledger_entry, post_delta
from money import fmt_minor, parse_decimal
from rules_engine import progressive_commission, resolve_rule


class _RebateDelta:
    __slots__ = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")

    def __init__(self, m, p, a):
        self.merchant_net = m
        self.platform_net = p
        self.agent_net = a
        self.rider_net = 0
        self.tax_amount = 0
        self.customer_paid = m + p + a


def _rebate_rate(rule: dict, annual_gmv_minor: int, decimals: int):
    tiers = rule.get("annual_rebate_tiers") or []
    gmv = parse_decimal(str(annual_gmv_minor), "gmv").scaleb(-int(decimals))
    best = None
    for tier in tiers:
        try:
            floor = parse_decimal(tier.get("min_annual_gmv", "0"), "min_annual_gmv")
            rate = parse_decimal(tier.get("rebate_rate", "0"), "rebate_rate")
        except Exception:
            continue
        if gmv >= floor and (best is None or rate > best):
            best = rate
    return best or parse_decimal("0", "rate")


def recalculate(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    recalc_id = payload.get("recalc_id")
    country = payload.get("country")
    year = payload.get("year")
    if not recalc_id or not country or not year:
        return 400, {"ok": False, "error": "INVALID_RECALC"}
    year = int(year)
    stored = conn.execute(
        "SELECT payload_json FROM rebate_recalcs WHERE recalc_id = ?", (recalc_id,)
    ).fetchone()
    if stored is not None:
        body = json.loads(stored["payload_json"])
        body["ok"] = True
        body["idempotent"] = True
        return 200, body

    recalculated_at = payload.get("recalculated_at") or payload.get("recorded_at")
    rule = resolve_rule(conn, country, recalculated_at) or {}
    resolved_period = period_router.resolve_period(
        conn, country, f"{year:04d}-12", recalculated_at or f"{year + 1:04d}-01-01T00:00:00Z"
    )

    orders = conn.execute(
        "SELECT * FROM orders WHERE country = ? AND substr(period,1,4) = ? AND status = 'COMPLETED'",
        (country, f"{year:04d}"),
    ).fetchall()

    # 归属聚合：承债式过户后该门店全年订单整体并入新商家
    monthly_gmv: dict[tuple[str, str], int] = {}
    owner_meta: dict[str, dict] = {}
    order_owner: dict[str, str] = {}
    for row in orders:
        owner = transfers.rebate_owner(conn, row) or row["merchant_id"]
        if not owner:
            continue
        order_owner[str(row["order_id"])] = owner
        effective = max(int(row["gmv_net_minor"]) - int(row["gmv_refunded_minor"] or 0), 0)
        monthly_gmv[(owner, str(row["period"]))] = monthly_gmv.get((owner, str(row["period"])), 0) + effective
        owner_meta[owner] = {
            "currency": str(row["settlement_currency"]),
            "decimals": int(row["currency_decimals"]),
            "agent_id": row["agent_id"],
        }

    # 已入账佣金（含退款回冲与月度清算调整）
    collected: dict[tuple[str, str], int] = {}
    for row in conn.execute(
        "SELECT * FROM commission_ledger WHERE country = ? AND substr(period,1,4) = ?",
        (country, f"{year:04d}"),
    ).fetchall():
        owner = order_owner.get(str(row["order_id"]))
        if owner is None:
            owner = str(row["merchant_id"])
        key = (owner, str(row["period"]))
        collected[key] = collected.get(key, 0) + int(row["platform_minor"])
    collected_agent: dict[tuple[str, str], int] = {}
    for row in conn.execute(
        "SELECT * FROM commission_ledger WHERE country = ? AND substr(period,1,4) = ?",
        (country, f"{year:04d}"),
    ).fetchall():
        owner = order_owner.get(str(row["order_id"])) or str(row["merchant_id"])
        key = (owner, str(row["period"]))
        collected_agent[key] = collected_agent.get(key, 0) + int(row["agent_minor"])

    # 已入账年度返点（按自然归属月跟踪）
    paid_rebate: dict[str, int] = {}
    for row in conn.execute(
        "SELECT * FROM ledger_entries WHERE entry_type = 'ANNUAL_REBATE' AND country = ? "
        "AND natural_period LIKE ?",
        (country, f"{year:04d}-%"),
    ).fetchall():
        paid_rebate[str(row["merchant_id"])] = paid_rebate.get(str(row["merchant_id"]), 0) + int(
            row["merchant_net"]
        )

    adjustments = []
    for owner, meta in sorted(owner_meta.items()):
        decimals = int(meta["decimals"])
        currency = str(meta["currency"])
        months = sorted({period for (merchant, period) in monthly_gmv if merchant == owner})
        correct_pc = 0
        correct_ac = 0
        for month in months:
            gmv = monthly_gmv[(owner, month)]
            pc, ac = progressive_commission(rule, 0, gmv, decimals)
            correct_pc += pc
            correct_ac += ac
        got_pc = sum(collected.get((owner, month), 0) for month in months)
        got_ac = sum(collected_agent.get((owner, month), 0) for month in months)
        d_pc = correct_pc - got_pc
        d_ac = correct_ac - got_ac

        annual_gmv = sum(monthly_gmv[(owner, month)] for month in months)
        rate = _rebate_rate(rule, annual_gmv, decimals)
        target_rebate = int((parse_decimal(str(annual_gmv), "gmv").scaleb(-decimals) * rate)
                            .scaleb(decimals).to_integral_value(rounding="ROUND_HALF_UP"))
        d_rebate = target_rebate - paid_rebate.get(owner, 0)

        if d_pc == 0 and d_ac == 0 and d_rebate == 0:
            continue

        d_merchant = -(d_pc + d_ac) + d_rebate
        d_platform = d_pc - d_rebate
        agent_id = meta.get("agent_id")
        if d_pc or d_ac:
            insert_ledger_entry(
                conn,
                order_id=f"REBATE_{year}_{owner}",
                entry_type="ADJUSTMENT",
                period=f"{year:04d}-12",
                currency=currency,
                merchant_id=owner,
                agent_id=agent_id,
                rider_id=None,
                splits=_RebateDelta(-(d_pc + d_ac), d_pc, d_ac),
                occurred_at=recalculated_at,
                recorded_at=recalculated_at,
                explanation=f"Annual commission recalc {year}",
                country=country,
            )
            post_delta(conn, owner, "MERCHANT", currency, decimals, -(d_pc + d_ac),
                       order_id=f"REBATE_{year}_{owner}", entry_type="ADJUSTMENT",
                       occurred_at=recalculated_at, recorded_at=recalculated_at, funds_stage="RELEASED")
            if d_pc:
                post_delta(conn, "PLATFORM", "PLATFORM", currency, decimals, d_pc,
                           order_id=f"REBATE_{year}_{owner}", entry_type="ADJUSTMENT",
                           occurred_at=recalculated_at, recorded_at=recalculated_at, funds_stage="RELEASED")
            if d_ac and agent_id:
                post_delta(conn, agent_id, "AGENT", currency, decimals, d_ac,
                           order_id=f"REBATE_{year}_{owner}", entry_type="ADJUSTMENT",
                           occurred_at=recalculated_at, recorded_at=recalculated_at, funds_stage="RELEASED")
        if d_rebate:
            insert_ledger_entry(
                conn,
                order_id=f"REBATE_{year}_{owner}",
                entry_type="ANNUAL_REBATE",
                period=f"{year:04d}-12",
                currency=currency,
                merchant_id=owner,
                agent_id=agent_id,
                rider_id=None,
                splits=_RebateDelta(d_rebate, -d_rebate, 0),
                occurred_at=recalculated_at,
                recorded_at=recalculated_at,
                explanation=f"Annual rebate {year} ({rate})",
                country=country,
            )
            post_delta(conn, owner, "MERCHANT", currency, decimals, d_rebate,
                       order_id=f"REBATE_{year}_{owner}", entry_type="ANNUAL_REBATE",
                       occurred_at=recalculated_at, recorded_at=recalculated_at, funds_stage="RELEASED")
            post_delta(conn, "PLATFORM", "PLATFORM", currency, decimals, -d_rebate,
                       order_id=f"REBATE_{year}_{owner}", entry_type="ANNUAL_REBATE",
                       occurred_at=recalculated_at, recorded_at=recalculated_at, funds_stage="RELEASED")

        adjustments.append({
            "merchant_id": owner,
            "currency": currency,
            "delta_merchant_net": fmt_minor(d_merchant, decimals),
            "delta_platform_net": fmt_minor(d_platform, decimals),
            "delta_agent_net": fmt_minor(d_ac, decimals),
        })

    body = {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }
    conn.execute(
        "INSERT INTO rebate_recalcs(recalc_id, country, year, payload_json, recorded_at) "
        "VALUES(?,?,?,?,?)",
        (recalc_id, country, year, json.dumps(body, ensure_ascii=False), recalculated_at),
    )
    return 200, body
