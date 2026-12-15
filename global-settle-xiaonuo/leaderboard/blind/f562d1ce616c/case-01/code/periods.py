# -*- coding: utf-8 -*-
"""会计期间守恒封账、跨期自动寻址路由、年度返点追溯重算与全量审计快照模块（#35–#38）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import get_actor_id
from money import ZERO, fmt_amount, parse_decimal, quantize_amount, ts_le
from orgs import resolve_org_snapshot
from rules import calc_total_progressive_commission, get_currency_decimals, resolve_effective_terms, resolve_rule


def _next_month(period: str) -> str:
    y, m = int(period[:4]), int(period[5:7])
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


def resolve_open_period(
    conn: sqlite3.Connection,
    country: str,
    natural_period: str,
    recorded_at: str,
) -> str:
    """若自然归属月已关账，自动顺延路由至 max(natural_period, recorded_at[:7]) 起的第一个未关账期间。"""
    rec_period = recorded_at[:7] if recorded_at and len(recorded_at) >= 7 else natural_period
    candidate = max(natural_period, rec_period)
    closed = {
        r["period"]
        for r in conn.execute("SELECT period FROM closed_periods WHERE country = ?", (country.upper(),)).fetchall()
    }
    while candidate in closed:
        candidate = _next_month(candidate)
    return candidate


def _get_country_for_entry(conn: sqlite3.Connection, order_id: str) -> str | None:
    row = conn.execute("SELECT country FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row:
        return row["country"]
    return None


def close_period(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    closed_at = str(payload.get("closed_at") or "").strip()
    if not country or not period or not closed_at:
        return 400, {"ok": False, "error": "INVALID_CLOSE_PERIOD_PAYLOAD"}

    existing = conn.execute(
        "SELECT closed_at, entry_count FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count"]),
        }

    # 校验该国该期间内所有总账分录严格满足五方守恒
    rows = conn.execute(
        """
        SELECT le.*, o.country AS ord_country
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        WHERE le.period = ?
        """,
        (period,),
    ).fetchall()

    country_entries = []
    for r in rows:
        ec = r["ord_country"]
        if ec is None:
            # 可能是 VAS / BRK / REB / RET 分录，通过 currency 或 merchant 反查国家
            m_row = conn.execute(
                "SELECT country FROM org_versions WHERE node_id = ? ORDER BY id DESC LIMIT 1",
                (r["merchant_id"] or r["agent_id"] or "",),
            ).fetchone()
            ec = m_row["country"] if m_row else country
        if ec == country:
            country_entries.append(r)
            s5 = (
                parse_decimal(r["merchant_delta"], "m")
                + parse_decimal(r["platform_delta"], "p")
                + parse_decimal(r["agent_delta"], "a")
                + parse_decimal(r["rider_delta"], "r")
                + parse_decimal(r["tax_delta"], "t")
            )
            cc = parse_decimal(r["customer_cash_delta"], "c")
            if s5 != cc:
                return 409, {
                    "ok": False,
                    "error": "LEDGER_IMBALANCE",
                    "entry_id": r["entry_id"],
                }

    conn.execute(
        "INSERT INTO closed_periods (country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
        (country, period, closed_at, len(country_entries)),
    )
    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": len(country_entries),
    }


def get_periods_status(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = (query.get("country") or "").strip().upper()
    as_of = query.get("as_of")
    if not country:
        return 400, {"ok": False, "error": "MISSING_COUNTRY"}

    closed_map: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT period, closed_at, entry_count FROM closed_periods WHERE country = ?", (country,)).fetchall():
        if as_of is not None and not ts_le(r["closed_at"], as_of):
            continue
        closed_map[r["period"]] = {"closed_at": r["closed_at"], "entry_count": int(r["entry_count"])}

    entry_counts: dict[str, int] = {}
    rows = conn.execute(
        """
        SELECT le.period, le.recorded_at, o.country AS ord_country
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        """
    ).fetchall()
    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        if r["ord_country"] is not None and r["ord_country"] != country:
            continue
        p = r["period"]
        entry_counts[p] = entry_counts.get(p, 0) + 1

    all_periods = sorted(set(closed_map.keys()) | set(entry_counts.keys()))
    periods_out = []
    for p in all_periods:
        cinfo = closed_map.get(p)
        periods_out.append({
            "period": p,
            "closed": cinfo is not None,
            "closed_at": cinfo["closed_at"] if cinfo else None,
            "entry_count": cinfo["entry_count"] if cinfo else entry_counts.get(p, 0),
        })

    return 200, {"ok": True, "country": country, "periods": periods_out}


def _resolve_annual_owner(
    conn: sqlite3.Connection,
    store_id: str,
    occ_merchant_id: str | None,
    occ_agent_id: str | None,
    year_end_iso: str,
) -> tuple[str | None, str | None]:
    """根据门店是否发生 ASSUME_LIABILITIES 并购过户，确定年度返点与佣金重算归属商家。"""
    trf = conn.execute(
        "SELECT new_merchant_id, new_agent_id, transfer_mode FROM store_transfers "
        "WHERE store_id = ? AND effective_from <= ? ORDER BY effective_from DESC LIMIT 1",
        (store_id, year_end_iso),
    ).fetchone()
    if trf and trf["transfer_mode"] == "ASSUME_LIABILITIES":
        return trf["new_merchant_id"], trf["new_agent_id"]
    return occ_merchant_id, occ_agent_id


def recalculate_rebates(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#37 年度返点与累进佣金跨期追溯重算（自动寻址未关账期间）。"""
    from orders import insert_ledger_entry

    recalc_id = str(payload.get("recalc_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    year = int(payload.get("year", 0))
    recalculated_at = str(payload.get("recalculated_at") or "").strip()
    if not recalc_id or not country or year <= 0 or not recalculated_at:
        return 400, {"ok": False, "error": "INVALID_RECALCULATE_PAYLOAD"}

    existing = conn.execute(
        "SELECT response_json FROM rebate_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if existing:
        return 200, json.loads(existing["response_json"])

    resolved_period = resolve_open_period(conn, country, f"{year:04d}-12", recalculated_at)
    year_prefix = f"{year:04d}-"
    year_end_iso = f"{year:04d}-12-31T23:59:59Z"

    latest_rule = resolve_rule(conn, country=country, at=year_end_iso, as_of=recalculated_at)
    if latest_rule is None:
        latest_rule = resolve_rule(conn, country=country, at=f"{year:04d}-01-01T00:00:00Z", as_of=recalculated_at)
    if latest_rule is None:
        return 404, {"ok": False, "error": "RULE_NOT_FOUND"}

    ord_rows = conn.execute(
        """
        SELECT order_id, store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
               settlement_currency, currency_decimals, ordered_at, occurred_at,
               commission_base_gmv, item_net_gmv, refunded_effective_gmv,
               commission_platform_charged, commission_agent_charged,
               splits_json, delivery_pricing_json
        FROM orders
        WHERE country = ? AND status = 'COMPLETED' AND substr(occurred_at, 1, 4) = ?
        ORDER BY occurred_at ASC
        """,
        (country, f"{year:04d}"),
    ).fetchall()

    by_merchant: dict[str, list[tuple[sqlite3.Row, str | None]]] = {}
    for r in ord_rows:
        eff_m, eff_a = _resolve_annual_owner(
            conn, r["store_id"], r["merchant_id_at_occurrence"], r["agent_id_at_occurrence"], year_end_iso
        )
        if eff_m:
            by_merchant.setdefault(eff_m, []).append((r, eff_a))

    adjustments: list[dict[str, Any]] = []
    for mid, items in sorted(by_merchant.items()):
        last_ord, eff_a = items[-1]
        ccy = last_ord["settlement_currency"] or latest_rule["settlement_currency"]
        decimals = int(last_ord["currency_decimals"] or latest_rule["currency_decimals"])

        # 按月汇总有效 GMV，用最新规则/协议重算月度超额累进佣金
        monthly_gmv: dict[str, Decimal] = {}
        actual_p_comm = ZERO
        actual_a_comm = ZERO
        annual_gmv = ZERO
        for o, _ in items:
            m_period = o["occurred_at"][:7]
            base_gmv = parse_decimal(o["commission_base_gmv"] or o["item_net_gmv"] or "0", "gmv")
            ref_gmv = parse_decimal(o["refunded_effective_gmv"] or "0", "ref_gmv")
            net_gmv = max(ZERO, base_gmv - ref_gmv)
            monthly_gmv[m_period] = monthly_gmv.get(m_period, ZERO) + net_gmv
            annual_gmv += net_gmv

            p_chg = parse_decimal(o["commission_platform_charged"] or "0", "pc")
            a_chg = parse_decimal(o["commission_agent_charged"] or "0", "ac")
            if p_chg == ZERO and a_chg == ZERO:
                sp = json.loads(o["splits_json"] or "{}")
                dp = json.loads(o["delivery_pricing_json"] or "{}")
                cd = parse_decimal(dp.get("customer_delivery_fee", "0"), "cd")
                p_chg = parse_decimal(sp.get("platform_net", "0"), "pn") - (cd - parse_decimal(sp.get("rider_net", "0"), "rn"))
                a_chg = parse_decimal(sp.get("agent_net", "0"), "an")

            ref_rows = conn.execute(
                "SELECT commission_p_reversed, commission_a_reversed FROM order_refunds WHERE order_id = ?",
                (o["order_id"],),
            ).fetchall()
            p_rev = sum((parse_decimal(rr["commission_p_reversed"] or "0", "pr") for rr in ref_rows), ZERO)
            a_rev = sum((parse_decimal(rr["commission_a_reversed"] or "0", "ar") for rr in ref_rows), ZERO)
            actual_p_comm += p_chg - p_rev
            actual_a_comm += a_chg - a_rev

        tiers, _ = resolve_effective_terms(conn, latest_rule, last_ord["store_id"], mid, at=year_end_iso, as_of=recalculated_at)
        expected_p_comm = ZERO
        expected_a_comm = ZERO
        for _, m_gmv in monthly_gmv.items():
            mp, ma = calc_total_progressive_commission(tiers, m_gmv, decimals)
            expected_p_comm += mp
            expected_a_comm += ma

        # 年度达标返点（取满足 min_annual_gmv <= annual_gmv 的最高一档）
        rebate_rate = ZERO
        for rt in latest_rule.get("annual_rebate_tiers") or []:
            min_ann = parse_decimal(rt.get("min_annual_gmv", "0"), "min_annual_gmv")
            if annual_gmv >= min_ann:
                r_rate = parse_decimal(rt.get("rebate_rate", "0"), "rebate_rate")
                if r_rate > rebate_rate:
                    rebate_rate = r_rate
        expected_rebate = quantize_amount(annual_gmv * rebate_rate, decimals)

        # 计入该商家在该年度/重算单已发生的 ADJUSTMENT
        adj_rows = conn.execute(
            "SELECT platform_delta, agent_delta FROM ledger_entries "
            "WHERE merchant_id = ? AND entry_type = 'ADJUSTMENT' AND (substr(period, 1, 5) = ? OR order_id LIKE 'REB_%')",
            (mid, year_prefix),
        ).fetchall()
        for ar in adj_rows:
            actual_p_comm += parse_decimal(ar["platform_delta"], "pd")
            actual_a_comm += parse_decimal(ar["agent_delta"], "ad")

        # 平台净应收 = expected_p_comm - expected_rebate
        delta_p = (expected_p_comm - expected_rebate) - actual_p_comm
        delta_a = expected_a_comm - actual_a_comm
        delta_m = -(delta_p + delta_a)

        if delta_p != ZERO or delta_a != ZERO:
            insert_ledger_entry(
                conn,
                order_id=f"REB_{recalc_id}_{mid}",
                entry_type="ADJUSTMENT",
                period=resolved_period,
                currency=ccy,
                decimals=decimals,
                merchant_id=mid,
                agent_id=eff_a,
                rider_id=None,
                merchant_delta=delta_m,
                platform_delta=delta_p,
                agent_delta=delta_a,
                rider_delta=ZERO,
                tax_delta=ZERO,
                customer_cash_delta=ZERO,
                occurred_at=recalculated_at,
                recorded_at=recalculated_at,
                explanation=f"Annual rebate & commission recalculation ({year})",
            )
            adjustments.append({
                "merchant_id": mid,
                "currency": ccy,
                "delta_merchant_net": fmt_amount(delta_m, decimals),
                "delta_platform_net": fmt_amount(delta_p, decimals),
                "delta_agent_net": fmt_amount(delta_a, decimals),
            })

    resp = {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }
    conn.execute(
        "INSERT INTO rebate_recalculations (recalc_id, country, year, resolved_period, recalculated_at, response_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (recalc_id, country, year, resolved_period, recalculated_at, json.dumps(resp, ensure_ascii=False)),
    )
    return 200, resp


def get_audit_snapshot(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """#38 总部全量双时间线审计快照导出（仅限 HQ）。"""
    from settlements import _compute_entity_balances

    actor_id = get_actor_id()
    if actor_id != "HQ":
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of = query.get("as_of")

    orders_out = []
    for o in conn.execute("SELECT * FROM orders ORDER BY order_id ASC").fetchall():
        if as_of is not None and not ts_le(o["recorded_at"], as_of):
            continue
        fs = o["funds_stage"]
        if fs == "RELEASED" and as_of is not None and o["release_recorded_at"]:
            if not ts_le(o["release_recorded_at"], as_of):
                fs = "PENDING"
        orders_out.append({
            "order_id": o["order_id"],
            "country": o["country"],
            "store_id": o["store_id"],
            "status": o["status"],
            "funds_stage": fs,
            "settlement_currency": o["settlement_currency"] or o["order_currency"],
        })

    ledger_out = []
    entity_currencies: set[tuple[str, str]] = set()
    for le in conn.execute(
        "SELECT le.*, o.country AS ord_country FROM ledger_entries le LEFT JOIN orders o ON o.order_id = le.order_id ORDER BY le.id ASC"
    ).fetchall():
        if as_of is not None and not ts_le(le["recorded_at"], as_of):
            continue
        ccy = le["currency"]
        for eid in (le["merchant_id"], le["agent_id"], le["rider_id"]):
            if eid:
                entity_currencies.add((eid, ccy))
        ledger_out.append({
            "entry_id": le["entry_id"],
            "order_id": le["order_id"],
            "entry_type": le["entry_type"],
            "country": le["ord_country"],
            "period": le["period"],
            "currency": ccy,
            "merchant_id": le["merchant_id"],
            "agent_id": le["agent_id"],
            "rider_id": le["rider_id"],
            "merchant_delta": le["merchant_delta"],
            "platform_delta": le["platform_delta"],
            "agent_delta": le["agent_delta"],
            "rider_delta": le["rider_delta"],
            "tax_delta": le["tax_delta"],
            "customer_cash_delta": le["customer_cash_delta"],
            "occurred_at": le["occurred_at"],
            "recorded_at": le["recorded_at"],
        })

    accounts_out = []
    for eid, ccy in sorted(entity_currencies):
        dec = get_currency_decimals(conn, ccy)
        bal = _compute_entity_balances(conn, eid, ccy, as_of=as_of)
        accounts_out.append({
            "entity_id": eid,
            "currency": ccy,
            "pending_balance": fmt_amount(bal["pending"], dec),
            "settled_balance": fmt_amount(bal["settled"], dec),
            "frozen_balance": fmt_amount(bal["frozen"], dec),
            "debt_balance": fmt_amount(bal["debt"], dec),
            "withdrawn_total": fmt_amount(bal["withdrawn"], dec),
            "pending_withdrawal": fmt_amount(bal["pending_wd"], dec),
            "available_balance": fmt_amount(bal["available"], dec),
        })

    campaigns_out = []
    for c in conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall():
        if as_of is not None and not ts_le(c["recorded_at"], as_of):
            continue
        dec = get_currency_decimals(conn, c["currency"])
        cap = parse_decimal(c["budget_cap"], "cap")
        used = ZERO
        for u in conn.execute(
            "SELECT amount_used, status, recorded_at FROM campaign_usages WHERE campaign_id = ?",
            (c["campaign_id"],),
        ).fetchall():
            if as_of is not None and not ts_le(u["recorded_at"], as_of):
                continue
            if u["status"] == "USED":
                used += parse_decimal(u["amount_used"], "u")
        campaigns_out.append({
            "campaign_id": c["campaign_id"],
            "currency": c["currency"],
            "budget_cap": fmt_amount(cap, dec),
            "budget_used": fmt_amount(used, dec),
            "budget_remaining": fmt_amount(cap - used, dec),
        })

    closed_out = []
    for cp in conn.execute("SELECT * FROM closed_periods ORDER BY country ASC, period ASC").fetchall():
        if as_of is not None and not ts_le(cp["closed_at"], as_of):
            continue
        closed_out.append({
            "country": cp["country"],
            "period": cp["period"],
            "closed_at": cp["closed_at"],
        })

    withdrawals_out = []
    for w in conn.execute("SELECT * FROM withdrawals ORDER BY withdrawal_id ASC").fetchall():
        if as_of is not None and not ts_le(w["recorded_at"], as_of):
            continue
        withdrawals_out.append({
            "withdrawal_id": w["withdrawal_id"],
            "entity_id": w["entity_id"],
            "amount": w["amount"],
            "currency": w["currency"],
            "payout_currency": w["payout_currency"],
            "payout_amount": w["payout_amount"],
            "status": w["status"],
        })

    bs_out = []
    for b in conn.execute("SELECT * FROM bank_statements ORDER BY bank_txn_id ASC").fetchall():
        if as_of is not None and not ts_le(b["recorded_at"], as_of):
            continue
        bs_out.append({
            "bank_txn_id": b["bank_txn_id"],
            "entity_id": b["entity_id"],
            "currency": b["currency"],
            "paid_amount": b["paid_amount"],
            "bank_fee": b["bank_fee"],
            "status": b["status"],
        })

    pending_ooo = []
    for p in conn.execute("SELECT order_id, event_id, event_type, recorded_at FROM pending_order_events WHERE processed = 0").fetchall():
        if as_of is not None and not ts_le(p["recorded_at"], as_of):
            continue
        pending_ooo.append({"type": p["event_type"], "order_id": p["order_id"], "event_id": p["event_id"]})
    for p in conn.execute("SELECT order_id, event_id, recorded_at FROM pending_refunds WHERE processed = 0").fetchall():
        if as_of is not None and not ts_le(p["recorded_at"], as_of):
            continue
        pending_ooo.append({"type": "REFUND", "order_id": p["order_id"], "event_id": p["event_id"]})

    return 200, {
        "ok": True,
        "as_of": as_of,
        "orders": orders_out,
        "ledger_entries": ledger_out,
        "accounts": accounts_out,
        "campaigns": campaigns_out,
        "closed_periods": closed_out,
        "withdrawals": withdrawals_out,
        "bank_statements": bs_out,
        "pending_out_of_order": pending_ooo,
    }
