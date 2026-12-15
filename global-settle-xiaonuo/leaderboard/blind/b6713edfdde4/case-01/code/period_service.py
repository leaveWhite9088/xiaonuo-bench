# -*- coding: utf-8 -*-
"""会计期间守恒封账、跨期自动寻址落账、年度返点追溯重算与总部全量审计快照（#35–#38）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from campaign_service import get_campaign_status
from contract_service import (
    _infer_r1_order_commissions,
    compute_progressive_commission,
    resolve_effective_terms,
)
from ledger_service import compute_entity_balance_raw, record_ledger_entry
from money import (
    ConflictError,
    ForbiddenError,
    ValidationError,
    ZERO,
    extract_period,
    fmt_amount,
    quantize_amount,
    to_decimal,
    to_sortable_ts,
)
from org_service import get_assumed_transfer_for_store, get_org_snapshot
from rule_service import get_active_rule, get_currency_decimals


def next_period(period: str) -> str:
    year_s, mon_s = period.split("-")
    year = int(year_s)
    mon = int(mon_s)
    if mon == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{mon + 1:02d}"


def is_period_closed(conn: sqlite3.Connection, country: str, period: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        (country.upper(), period),
    ).fetchone()
    return row is not None


def resolve_open_period(
    conn: sqlite3.Connection,
    country: str | None,
    natural_period: str,
    recorded_at_raw: str,
) -> str:
    """若自然归属月已关账，则自动顺延至 max(自然归属月, 系统记录月) 起的第一个未关账会计月。"""
    if not country:
        return natural_period
    cc = country.upper()
    if not is_period_closed(conn, cc, natural_period):
        return natural_period
    rec_period = extract_period(recorded_at_raw)
    cand = max(natural_period, rec_period)
    while is_period_closed(conn, cc, cand):
        cand = next_period(cand)
    return cand


def close_period(conn: sqlite3.Connection, payload: dict) -> dict:
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    closed_at_raw = str(payload.get("closed_at") or "").strip()

    if not country or not period or not closed_at_raw:
        raise ValidationError("Missing required period close fields")

    existing = conn.execute(
        "SELECT country, period, entry_count FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "country": existing["country"],
            "period": existing["period"],
            "closed": True,
            "entry_count": int(existing["entry_count"]),
        }

    # 关账前严格校验该国该会计月所有总账分录五方守恒
    rows = conn.execute(
        """
        SELECT le.entry_id, le.merchant_delta, le.platform_delta, le.agent_delta,
               le.rider_delta, le.tax_delta, le.customer_cash_delta
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        WHERE le.period = ? AND COALESCE(le.country, o.country) = ?
        """,
        (period, country),
    ).fetchall()

    for r in rows:
        lhs = (
            Decimal(r["merchant_delta"])
            + Decimal(r["platform_delta"])
            + Decimal(r["agent_delta"])
            + Decimal(r["rider_delta"])
            + Decimal(r["tax_delta"])
        )
        rhs = Decimal(r["customer_cash_delta"])
        if lhs != rhs:
            raise ConflictError(f"PERIOD_NOT_CONSERVED:{r['entry_id']}")

    conn.execute(
        """
        INSERT INTO closed_periods (country, period, closed_at, closed_at_raw, entry_count)
        VALUES (?, ?, ?, ?, ?)
        """,
        (country, period, to_sortable_ts(closed_at_raw), closed_at_raw, len(rows)),
    )
    return {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": len(rows),
    }


def get_periods_status(
    conn: sqlite3.Connection,
    country: str,
    as_of: str | None = None,
) -> dict:
    cc = (country or "").strip().upper()
    if not cc:
        raise ValidationError("country is required")

    as_of_ts = to_sortable_ts(as_of) if as_of else None
    le_params: list[str] = [cc]
    as_of_le = ""
    if as_of_ts:
        as_of_le = "AND le.recorded_at <= ?"
        le_params.append(as_of_ts)

    le_rows = conn.execute(
        f"""
        SELECT le.period, COUNT(*) AS cnt
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        WHERE COALESCE(le.country, o.country) = ? {as_of_le}
        GROUP BY le.period
        """,
        le_params,
    ).fetchall()
    counts: dict[str, int] = {r["period"]: int(r["cnt"]) for r in le_rows}

    cp_params: list[str] = [cc]
    as_of_cp = ""
    if as_of_ts:
        as_of_cp = "AND closed_at <= ?"
        cp_params.append(as_of_ts)

    cp_rows = conn.execute(
        f"SELECT period, closed_at_raw, entry_count FROM closed_periods WHERE country = ? {as_of_cp}",
        cp_params,
    ).fetchall()
    closed_map: dict[str, tuple[str, int]] = {
        r["period"]: (r["closed_at_raw"], int(r["entry_count"])) for r in cp_rows
    }

    all_periods = sorted(set(counts.keys()) | set(closed_map.keys()))
    periods_out = []
    for p in all_periods:
        if p in closed_map:
            closed_at_raw, cp_cnt = closed_map[p]
            periods_out.append(
                {
                    "period": p,
                    "closed": True,
                    "closed_at": closed_at_raw,
                    "entry_count": counts.get(p, cp_cnt),
                }
            )
        else:
            periods_out.append(
                {
                    "period": p,
                    "closed": False,
                    "closed_at": None,
                    "entry_count": counts.get(p, 0),
                }
            )

    return {"ok": True, "country": cc, "periods": periods_out}


def _match_annual_rebate_rate(rule: dict, annual_gmv: Decimal) -> Decimal:
    tiers = rule.get("annual_rebate_tiers") or []
    best_rate = ZERO
    best_min = Decimal("-1")
    for t in tiers:
        min_gmv = to_decimal(t.get("min_annual_gmv", "0"), "min_annual_gmv")
        rate = to_decimal(t.get("rebate_rate", "0"), "rebate_rate")
        if annual_gmv >= min_gmv and min_gmv >= best_min:
            best_min = min_gmv
            best_rate = rate
    return best_rate


def recalculate_rebates(conn: sqlite3.Connection, payload: dict) -> dict:
    """#37 年度返点与超额累进佣金跨期追溯重算（自动寻址最早可用未关账期间）。"""
    recalc_id = str(payload.get("recalc_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    year_raw = payload.get("year")
    recalculated_at_raw = str(payload.get("recalculated_at") or "").strip()

    if not recalc_id or not country or year_raw is None or not recalculated_at_raw:
        raise ValidationError("Missing required rebates recalculate fields")
    year = int(year_raw)

    existing = conn.execute(
        "SELECT * FROM rebate_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "recalc_id": existing["recalc_id"],
            "resolved_period": existing["resolved_period"],
            "adjustments": json.loads(existing["adjustments_json"] or "[]"),
        }

    # 自动寻址未关账会计期间（从 recalculated_at 所在月份起寻找第一个未关账期间）
    cand_period = extract_period(recalculated_at_raw)
    while is_period_closed(conn, country, cand_period):
        cand_period = next_period(cand_period)
    resolved_period = cand_period

    # 获取截至 recalculated_at 最新生效且已发布的国家规则（先尝试年末时点，再回退 recalculated_at）
    try:
        rule = get_active_rule(conn, country, at=f"{year}-12-31T23:59:59Z", as_of=recalculated_at_raw)
    except Exception:
        rule = get_active_rule(conn, country, at=recalculated_at_raw, as_of=recalculated_at_raw)

    decimals = int(rule["currency_decimals"])
    currency = rule["settlement_currency"]
    year_prefix = f"{year:04d}-"

    orders = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND status = 'COMPLETED'
          AND settle_period LIKE ?
        ORDER BY settled_at ASC, order_id ASC
        """,
        (country, f"{year_prefix}%"),
    ).fetchall()

    # 按过户模式（ASSUME_LIABILITIES 整体并入新商家；CLEAN_CUTOFF 归原商家）归集各商家各月订单
    merch_month_orders: dict[str, dict[str, list[sqlite3.Row]]] = {}
    merch_agent_map: dict[str, str] = {}
    merch_booked_p: dict[str, Decimal] = {}
    merch_booked_a: dict[str, Decimal] = {}
    merch_stores: dict[str, set[str]] = {}

    for o in orders:
        assumed = get_assumed_transfer_for_store(conn, o["store_id"], at=None, as_of=recalculated_at_raw)
        if assumed:
            eff_merch = assumed["new_merchant_id"]
            eff_agent = assumed["new_agent_id"]
        else:
            eff_merch = o["merchant_id_at_occurrence"]
            eff_agent = o["agent_id_at_occurrence"]

        month = o["settle_period"]
        merch_month_orders.setdefault(eff_merch, {}).setdefault(month, []).append(o)
        merch_agent_map[eff_merch] = eff_agent
        merch_stores.setdefault(eff_merch, set()).add(o["store_id"])

        # 统计该订单已入账的佣金（SETTLEMENT + REFUND）
        if o["platform_comm_settled"] is not None:
            p_c = Decimal(o["platform_comm_settled"])
            a_c = Decimal(o["agent_comm_settled"])
        else:
            p_c, a_c = _infer_r1_order_commissions(conn, o)

        ref_les = conn.execute(
            "SELECT comm_platform_delta, comm_agent_delta FROM ledger_entries WHERE order_id = ? AND entry_type = 'REFUND'",
            (o["order_id"],),
        ).fetchall()
        for rle in ref_les:
            p_c += Decimal(rle["comm_platform_delta"])
            a_c += Decimal(rle["comm_agent_delta"])

        merch_booked_p[eff_merch] = merch_booked_p.get(eff_merch, ZERO) + p_c
        merch_booked_a[eff_merch] = merch_booked_a.get(eff_merch, ZERO) + a_c

    snap = get_org_snapshot(conn, as_of=recalculated_at_raw)
    adjustments: list[dict] = []

    for merch_id in sorted(merch_month_orders.keys()):
        month_map = merch_month_orders[merch_id]
        year_gmv = ZERO
        year_true_p = ZERO
        year_true_a = ZERO

        store_set = merch_stores.get(merch_id, set())
        single_store = next(iter(store_set)) if len(store_set) == 1 else None

        for month, m_orders in sorted(month_map.items()):
            month_gmv = ZERO
            for o in m_orders:
                orig_gmv = Decimal(
                    o["commission_base_settled"]
                    if o["commission_base_settled"] is not None
                    else o["item_net_settled"]
                )
                ref_rows = conn.execute(
                    "SELECT gmv_reversed FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
                    (o["order_id"],),
                ).fetchall()
                rev_gmv = sum((Decimal(rr["gmv_reversed"]) for rr in ref_rows), ZERO)
                month_gmv += max(ZERO, orig_gmv - rev_gmv)

            year_gmv += month_gmv
            # 使用截至 recalculated_at 最新生效的国家规则与协议覆盖重算该月超额累进佣金
            month_at = f"{month}-28T23:59:59Z"
            try:
                m_rule = get_active_rule(conn, country, at=month_at, as_of=recalculated_at_raw)
            except Exception:
                m_rule = rule
            tiers, _ = resolve_effective_terms(
                conn, m_rule, merch_id, single_store, at=month_at, as_of=recalculated_at_raw
            )
            tp, ta = compute_progressive_commission(tiers, ZERO, month_gmv, decimals)
            year_true_p += tp
            year_true_a += ta

        # 年度返点计算
        rebate_rate = _match_annual_rebate_rate(rule, year_gmv)
        true_rebate = quantize_amount(year_gmv * rebate_rate, decimals)

        # 汇总该商家该年度此前所有 ADJUSTMENT（月度阶梯清算 + 历史年度重算）已入账的佣金与返点
        prev_adjs = conn.execute(
            """
            SELECT comm_platform_delta, comm_agent_delta, rebate_delta
            FROM ledger_entries
            WHERE merchant_id = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
              AND (
                  rebate_year = ?
                  OR COALESCE(natural_period, period) LIKE ?
              )
            """,
            (merch_id, currency, year, f"{year_prefix}%"),
        ).fetchall()
        booked_p = merch_booked_p.get(merch_id, ZERO) + sum((Decimal(r["comm_platform_delta"]) for r in prev_adjs), ZERO)
        booked_a = merch_booked_a.get(merch_id, ZERO) + sum((Decimal(r["comm_agent_delta"]) for r in prev_adjs), ZERO)
        booked_reb = sum((Decimal(r["rebate_delta"]) for r in prev_adjs), ZERO)

        delta_p_comm = year_true_p - booked_p
        delta_a_comm = year_true_a - booked_a
        delta_reb = true_rebate - booked_reb

        # 平台净变动 = 佣金追补 - 返点发放；代理净变动 = 代理佣金追补；商家净变动 = -(平台 + 代理)
        delta_platform = delta_p_comm - delta_reb
        delta_agent = delta_a_comm
        delta_merchant = -(delta_platform + delta_agent)

        if delta_platform != ZERO or delta_agent != ZERO or delta_merchant != ZERO:
            agent_id = merch_agent_map.get(merch_id)
            if not agent_id:
                m_node = snap.get(merch_id)
                agent_id = (m_node.get("parent_id") if m_node else None) or "HQ"

            record_ledger_entry(
                conn,
                entry_id=f"LE_REB_{recalc_id}_{merch_id}",
                order_id=f"REB_{year}_{merch_id}",
                entry_type="ADJUSTMENT",
                period=resolved_period,
                currency=currency,
                decimals=decimals,
                merchant_id=merch_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=delta_merchant,
                platform_delta=delta_platform,
                agent_delta=delta_agent,
                rider_delta=ZERO,
                tax_delta=ZERO,
                customer_cash_delta=ZERO,
                occurred_at_raw=recalculated_at_raw,
                recorded_at_raw=recalculated_at_raw,
                explanation=f"Annual rebate & retroactive commission recalculation ({year})",
                comm_platform_delta=delta_p_comm,
                comm_agent_delta=delta_a_comm,
                rebate_delta=delta_reb,
                rebate_year=year,
                natural_period=f"{year:04d}-12",
                is_released_direct=1,
                country=country,
            )
            adjustments.append(
                {
                    "merchant_id": merch_id,
                    "currency": currency,
                    "delta_merchant_net": fmt_amount(delta_merchant, decimals),
                    "delta_platform_net": fmt_amount(delta_platform, decimals),
                    "delta_agent_net": fmt_amount(delta_agent, decimals),
                }
            )

    conn.execute(
        """
        INSERT INTO rebate_recalculations (
            recalc_id, country, year, recalculated_at, resolved_period, adjustments_json
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            recalc_id,
            country,
            year,
            to_sortable_ts(recalculated_at_raw),
            resolved_period,
            json.dumps(adjustments, ensure_ascii=False),
        ),
    )

    return {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }


def get_audit_snapshot(
    conn: sqlite3.Connection,
    actor_id: str,
    as_of: str | None = None,
) -> dict:
    """#38 总部全量双时间线审计快照导出（仅限 HQ 访问）。"""
    snap_orgs = get_org_snapshot(conn, as_of=as_of)
    actor_node = snap_orgs.get(actor_id)
    if actor_id != "HQ" and not (actor_node and actor_node["node_type"] == "HQ"):
        raise ForbiddenError("FORBIDDEN")

    as_of_ts = to_sortable_ts(as_of) if as_of else None

    # 1. Orders
    o_rows = conn.execute(
        "SELECT * FROM orders " + ("WHERE created_recorded_at <= ? " if as_of_ts else "") + "ORDER BY order_id ASC",
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    orders_out = []
    for o in o_rows:
        if as_of_ts:
            if o["settled_recorded_at"] and o["settled_recorded_at"] <= as_of_ts:
                st = o["status"]
                fs = (
                    "RELEASED"
                    if o["funds_stage"] == "RELEASED"
                    and o["released_recorded_at"]
                    and o["released_recorded_at"] <= as_of_ts
                    else "PENDING"
                )
            else:
                st = "CREATED"
                fs = "NONE"
        else:
            st = o["status"]
            fs = o["funds_stage"]
        orders_out.append(
            {
                "order_id": o["order_id"],
                "country": o["country"],
                "store_id": o["store_id"],
                "status": st,
                "funds_stage": fs,
                "settlement_currency": o["settlement_currency"],
            }
        )

    # 2. Ledger entries
    le_rows = conn.execute(
        """
        SELECT le.*, o.country AS order_country
        FROM ledger_entries le
        LEFT JOIN orders o ON o.order_id = le.order_id
        """
        + ("WHERE le.recorded_at <= ? " if as_of_ts else "")
        + "ORDER BY le.seq ASC",
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    ledger_out = []
    entity_currencies: set[tuple[str, str]] = set()
    for r in le_rows:
        ccy = r["currency"]
        if r["merchant_id"]:
            entity_currencies.add((r["merchant_id"], ccy))
        if r["agent_id"]:
            entity_currencies.add((r["agent_id"], ccy))
        if r["rider_id"]:
            entity_currencies.add((r["rider_id"], ccy))
        ledger_out.append(
            {
                "entry_id": r["entry_id"],
                "order_id": r["order_id"],
                "entry_type": r["entry_type"],
                "country": r["country"] or r["order_country"],
                "period": r["period"],
                "currency": ccy,
                "merchant_id": r["merchant_id"],
                "agent_id": r["agent_id"],
                "rider_id": r["rider_id"],
                "merchant_delta": r["merchant_delta"],
                "platform_delta": r["platform_delta"],
                "agent_delta": r["agent_delta"],
                "rider_delta": r["rider_delta"],
                "tax_delta": r["tax_delta"],
                "customer_cash_delta": r["customer_cash_delta"],
                "occurred_at": r["occurred_at_raw"],
                "recorded_at": r["recorded_at_raw"],
            }
        )

    # 3. Accounts
    accounts_out = []
    for eid, ccy in sorted(entity_currencies):
        dec = get_currency_decimals(conn, ccy)
        pools = compute_entity_balance_raw(conn, eid, ccy, as_of=as_of)
        accounts_out.append(
            {
                "entity_id": eid,
                "currency": ccy,
                "pending_balance": fmt_amount(pools["pending_balance"], dec),
                "settled_balance": fmt_amount(pools["settled_balance"], dec),
                "frozen_balance": fmt_amount(pools["frozen_balance"], dec),
                "debt_balance": fmt_amount(pools["debt_balance"], dec),
                "withdrawn_total": fmt_amount(pools["withdrawn_total"], dec),
                "pending_withdrawal": fmt_amount(pools["pending_withdrawal"], dec),
                "available_balance": fmt_amount(pools["available_balance"], dec),
            }
        )

    # 4. Campaigns
    camp_rows = conn.execute(
        "SELECT campaign_id FROM campaigns " + ("WHERE recorded_at <= ? " if as_of_ts else "") + "ORDER BY campaign_id ASC",
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    campaigns_out = []
    for cr in camp_rows:
        st_c = get_campaign_status(conn, cr["campaign_id"], as_of=as_of)
        campaigns_out.append(
            {
                "campaign_id": st_c["campaign_id"],
                "currency": st_c["currency"],
                "budget_cap": st_c["budget_cap"],
                "budget_used": st_c["budget_used"],
                "budget_remaining": st_c["budget_remaining"],
            }
        )

    # 5. Closed periods
    cp_rows = conn.execute(
        "SELECT country, period, closed_at_raw FROM closed_periods "
        + ("WHERE closed_at <= ? " if as_of_ts else "")
        + "ORDER BY country ASC, period ASC",
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    closed_out = [
        {"country": r["country"], "period": r["period"], "closed_at": r["closed_at_raw"]}
        for r in cp_rows
    ]

    # 6. Withdrawals
    wd_rows = conn.execute(
        "SELECT * FROM withdrawals " + ("WHERE recorded_at <= ? " if as_of_ts else "") + "ORDER BY seq ASC",
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    withdrawals_out = []
    for w in wd_rows:
        if as_of_ts:
            if w["returned_recorded_at"] and w["returned_recorded_at"] <= as_of_ts:
                w_st = "RETURNED"
            elif w["reconciled_recorded_at"] and w["reconciled_recorded_at"] <= as_of_ts:
                w_st = "RECONCILED"
            else:
                w_st = "PENDING"
        else:
            w_st = w["status"]
        withdrawals_out.append(
            {
                "withdrawal_id": w["withdrawal_id"],
                "entity_id": w["entity_id"],
                "amount": w["amount"],
                "currency": w["currency"],
                "payout_currency": w["payout_currency"],
                "payout_amount": w["payout_amount"],
                "status": w_st,
            }
        )

    # 7. Bank statements
    bs_rows = conn.execute(
        "SELECT * FROM bank_statements " + ("WHERE recorded_at <= ? " if as_of_ts else "") + "ORDER BY seq ASC",
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    stmts_out = [
        {
            "bank_txn_id": s["bank_txn_id"],
            "entity_id": s["entity_id"],
            "currency": s["currency"],
            "paid_amount": s["paid_amount"],
            "bank_fee": s["bank_fee"],
            "status": s["status"],
        }
        for s in bs_rows
    ]

    # 8. Pending out-of-order events
    po_rows = conn.execute(
        "SELECT event_id, order_id, event_type FROM pending_order_events WHERE applied = 0"
        + (" AND recorded_at <= ?" if as_of_ts else ""),
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    pr_rows = conn.execute(
        "SELECT event_id, order_id, refund_id FROM pending_refund_events WHERE applied = 0"
        + (" AND recorded_at <= ?" if as_of_ts else ""),
        (as_of_ts,) if as_of_ts else (),
    ).fetchall()
    pending_out = [
        {"kind": "ORDER_EVENT", "event_id": r["event_id"], "order_id": r["order_id"], "event_type": r["event_type"]}
        for r in po_rows
    ] + [
        {"kind": "REFUND_EVENT", "event_id": r["event_id"], "order_id": r["order_id"], "refund_id": r["refund_id"]}
        for r in pr_rows
    ]

    return {
        "ok": True,
        "as_of": as_of,
        "orders": orders_out,
        "ledger_entries": ledger_out,
        "accounts": accounts_out,
        "campaigns": campaigns_out,
        "closed_periods": closed_out,
        "withdrawals": withdrawals_out,
        "bank_statements": stmts_out,
        "pending_out_of_order": pending_out,
    }
