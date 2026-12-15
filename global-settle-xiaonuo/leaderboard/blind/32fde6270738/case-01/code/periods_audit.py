# -*- coding: utf-8 -*-
"""会计期间守恒封账（#35–#36）、跨期年度返点与累进佣金追溯重算（#37）及 HQ 全量双时间线审计快照（#38）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from accounts import (
    append_ledger_entry,
    apply_settled_delta,
    compute_available_balance,
    resolve_posting_period,
)
from auth_org import build_org_snapshot, is_actor_hq
from db import check_any_stage_fault
from errors import ApiError
from orders import _get_or_reconstruct_snapshot
from rules import (
    compute_progressive_commission,
    find_active_rule,
    get_currency_decimals,
    get_rule_by_id,
    resolve_effective_terms,
)
from transfers import resolve_order_liability_owner
from utils import (
    allocate_proportional,
    fmt_amount,
    iso_epoch_ms,
    normalize_iso,
    quantize_amount,
    validate_period_ym,
)


def close_period_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    country = str(payload.get("country") or "").strip().upper()
    period = validate_period_ym(payload.get("period"), "period")
    closed_raw = payload.get("closed_at")
    rec_raw = payload.get("recorded_at") or closed_raw

    if not country or not closed_raw:
        raise ApiError(400, "INVALID_PAYLOAD", "country、period、closed_at 不能为空")

    closed_iso = normalize_iso(closed_raw, "closed_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    closed_ms = iso_epoch_ms(closed_iso, "closed_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    existing = conn.execute(
        "SELECT * FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing is not None:
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM ledger_entries WHERE country = ? AND period = ?",
            (country, period),
        ).fetchone()
        return {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(cnt_row["cnt"]),
            "duplicate": True,
        }

    # 封账前逐条及按币种汇总核验该国该期间总账五方严格守恒
    entries = conn.execute(
        """
        SELECT entry_id, currency, merchant_delta, platform_delta, agent_delta,
               rider_delta, tax_delta, customer_cash_delta
        FROM ledger_entries
        WHERE country = ? AND period = ?
        ORDER BY seq ASC
        """,
        (country, period),
    ).fetchall()

    agg_by_ccy: dict[str, tuple[Decimal, Decimal]] = {}
    for le in entries:
        five_sum = (
            Decimal(le["merchant_delta"])
            + Decimal(le["platform_delta"])
            + Decimal(le["agent_delta"])
            + Decimal(le["rider_delta"])
            + Decimal(le["tax_delta"])
        )
        cust_d = Decimal(le["customer_cash_delta"])
        if five_sum != cust_d:
            raise ApiError(
                409,
                "PERIOD_LEDGER_IMBALANCE",
                f"分录 {le['entry_id']} 五方不守恒: {five_sum} != {cust_d}",
            )
        ccy = le["currency"]
        prev_five, prev_cust = agg_by_ccy.get(ccy, (Decimal("0"), Decimal("0")))
        agg_by_ccy[ccy] = (prev_five + five_sum, prev_cust + cust_d)

    for ccy, (tot_five, tot_cust) in agg_by_ccy.items():
        if tot_five != tot_cust:
            raise ApiError(
                409,
                "PERIOD_LEDGER_IMBALANCE",
                f"币种 {ccy} 期间汇总不守恒: {tot_five} != {tot_cust}",
            )

    entry_count = len(entries)
    conn.execute(
        """
        INSERT INTO closed_periods (
            country, period, closed_at, closed_ms, recorded_at, recorded_ms, entry_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (country, period, closed_iso, closed_ms, rec_iso, rec_ms, entry_count),
    )
    check_any_stage_fault("PERIOD_CLOSE")
    return {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": entry_count,
    }


def get_periods_status_api(conn: sqlite3.Connection, query: dict[str, str]) -> dict[str, Any]:
    country = str(query.get("country") or "").strip().upper()
    if not country:
        raise ApiError(400, "MISSING_COUNTRY", "缺少查询参数 country")

    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    if as_of_ms is None:
        le_rows = conn.execute(
            "SELECT period, COUNT(*) AS cnt FROM ledger_entries WHERE country = ? GROUP BY period",
            (country,),
        ).fetchall()
        cp_rows = conn.execute(
            "SELECT period, closed_at FROM closed_periods WHERE country = ?",
            (country,),
        ).fetchall()
    else:
        le_rows = conn.execute(
            "SELECT period, COUNT(*) AS cnt FROM ledger_entries WHERE country = ? AND recorded_ms <= ? GROUP BY period",
            (country, as_of_ms),
        ).fetchall()
        cp_rows = conn.execute(
            "SELECT period, closed_at FROM closed_periods WHERE country = ? AND recorded_ms <= ?",
            (country, as_of_ms),
        ).fetchall()

    counts = {r["period"]: int(r["cnt"]) for r in le_rows}
    closed_map = {r["period"]: r["closed_at"] for r in cp_rows}
    all_periods = sorted(set(counts.keys()) | set(closed_map.keys()))

    periods_out = [
        {
            "period": p,
            "closed": p in closed_map,
            "closed_at": closed_map.get(p),
            "entry_count": counts.get(p, 0),
        }
        for p in all_periods
    ]
    return {
        "ok": True,
        "country": country,
        "periods": periods_out,
    }


def _find_latest_annual_rebate_tiers(
    conn: sqlite3.Connection,
    country: str,
    year: int,
    recalc_ms: int,
) -> list[dict[str, Any]]:
    year_start_ms = iso_epoch_ms(f"{year:04d}-01-01T00:00:00Z")
    year_end_ms = iso_epoch_ms(f"{year:04d}-12-31T23:59:59Z")

    row = conn.execute(
        """
        SELECT annual_rebate_tiers_json
        FROM settlement_rules
        WHERE country = ?
          AND published_ms <= ?
          AND effective_from_ms <= ?
          AND (effective_to_ms IS NULL OR effective_to_ms > ?)
        ORDER BY published_ms DESC, effective_from_ms DESC, seq DESC
        LIMIT 1
        """,
        (country, recalc_ms, year_end_ms, year_start_ms),
    ).fetchone()
    if row is None:
        return []
    return json.loads(row["annual_rebate_tiers_json"] or "[]")


def _compute_annual_rebate_rate(
    rebate_tiers: list[dict[str, Any]],
    annual_net_gmv: Decimal,
) -> Decimal:
    """取满足 min_annual_gmv <= annual_net_gmv 的最高一档 rebate_rate。"""
    if not rebate_tiers or annual_net_gmv <= Decimal("0"):
        return Decimal("0")
    valid_rates: list[tuple[Decimal, Decimal]] = []
    for t in rebate_tiers:
        min_g = Decimal(str(t.get("min_annual_gmv", "0")))
        rate = Decimal(str(t.get("rebate_rate", "0")))
        if annual_net_gmv >= min_g:
            valid_rates.append((min_g, rate))
    if not valid_rates:
        return Decimal("0")
    valid_rates.sort(key=lambda x: (x[0], x[1]))
    return valid_rates[-1][1]


def recalculate_rebates_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    recalc_id = str(payload.get("recalc_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    year_raw = payload.get("year")
    recalc_raw = payload.get("recalculated_at")
    rec_raw = payload.get("recorded_at") or recalc_raw

    if not recalc_id or not country or year_raw is None or not recalc_raw:
        raise ApiError(400, "INVALID_PAYLOAD", "recalc_id、country、year、recalculated_at 不能为空")
    if isinstance(year_raw, bool):
        raise ApiError(400, "INVALID_YEAR", "year 必须为四位年份整数")
    try:
        year = int(year_raw)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "INVALID_YEAR", "year 必须为整数") from exc
    if year < 1970 or year > 9999:
        raise ApiError(400, "INVALID_YEAR", "year 超出合法范围")

    dup = conn.execute(
        "SELECT response_json FROM annual_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if dup is not None:
        cached = json.loads(dup["response_json"])
        cached["duplicate"] = True
        return cached

    recalc_iso = normalize_iso(recalc_raw, "recalculated_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    recalc_ms = iso_epoch_ms(recalc_iso, "recalculated_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    # 自动推导最早可用未封账会计期间（禁止写入任何已关账期间）
    resolved_period = resolve_posting_period(conn, country, recalc_iso[:7], rec_iso[:7])

    p_start = f"{year:04d}-01"
    p_end = f"{year:04d}-12"
    ord_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ?
          AND status = 'COMPLETED'
          AND settled_period >= ?
          AND settled_period <= ?
          AND settled_ms <= ?
          AND (settled_recorded_ms IS NULL OR settled_recorded_ms <= ?)
        ORDER BY settled_ms ASC, order_id ASC
        """,
        (country, p_start, p_end, recalc_ms, rec_ms),
    ).fetchall()

    # 1. 先提取各笔订单净有效抽成基数与原单已入账净佣金，并按原月度发生商家分摊 #25 已调差额
    enriched_orders: list[dict[str, Any]] = []
    occ_month_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

    for r in ord_rows:
        od = dict(r)
        snap = _get_or_reconstruct_snapshot(conn, od)
        init_b = Decimal(str(snap["comm_base"]))
        ref_b = Decimal(od.get("refunded_comm_base_settle") or "0")
        net_b = max(Decimal("0"), init_b - ref_b)

        init_p = Decimal(str(snap["initial_p_comm"]))
        init_a = Decimal(str(snap["initial_a_comm"]))
        ref_p = Decimal(od.get("refunded_p_comm_settle") or "0")
        ref_a = Decimal(od.get("refunded_a_comm_settle") or "0")

        od["_net_comm_base"] = net_b
        od["_booked_ord_p"] = init_p - ref_p
        od["_booked_ord_a"] = init_a - ref_a
        od["_alloc_brk_p"] = Decimal("0")
        od["_alloc_brk_a"] = Decimal("0")
        enriched_orders.append(od)
        occ_key = (od["merchant_id_occ"], od["settled_period"], od["settlement_currency"])
        occ_month_groups.setdefault(occ_key, []).append(od)

    for (occ_m, per_m, ccy_m), grp in occ_month_groups.items():
        brk_row = conn.execute(
            "SELECT cum_p_comm_adj, cum_a_comm_adj FROM merchant_period_bracket_adj WHERE merchant_id = ? AND period = ? AND currency = ?",
            (occ_m, per_m, ccy_m),
        ).fetchone()
        if brk_row is None:
            continue
        dec_m = int(grp[0]["currency_decimals"])
        tot_bp = Decimal(brk_row["cum_p_comm_adj"])
        tot_ba = Decimal(brk_row["cum_a_comm_adj"])
        weights = [g["_net_comm_base"] for g in grp]
        ap_list = allocate_proportional(tot_bp, weights, dec_m)
        aa_list = allocate_proportional(tot_ba, weights, dec_m)
        for idx, g in enumerate(grp):
            g["_alloc_brk_p"] = ap_list[idx]
            g["_alloc_brk_a"] = aa_list[idx]

    # 2. 结合门店过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）归集至年度核算主体商家
    owner_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    owner_latest_agent: dict[tuple[str, str], str | None] = {}

    for od in enriched_orders:
        owner_m, owner_a = resolve_order_liability_owner(conn, od, at_ms=recalc_ms, as_of_ms=rec_ms)
        bkey = (owner_m, od["settlement_currency"])
        owner_buckets.setdefault(bkey, []).append(od)
        owner_latest_agent[bkey] = owner_a

    rebate_tiers = _find_latest_annual_rebate_tiers(conn, country, year, recalc_ms)
    adjustments_out: list[dict[str, Any]] = []

    # 3. 按商家与结算币种重算各月超额累进佣金 + 全年达标返点，幂等求差入账
    for (merch_id, ccy), m_orders in sorted(owner_buckets.items()):
        decimals = int(m_orders[0]["currency_decimals"])
        zero = quantize_amount(Decimal("0"), decimals)
        agent_id = owner_latest_agent.get((merch_id, ccy))

        by_month: dict[str, list[dict[str, Any]]] = {}
        for od in m_orders:
            by_month.setdefault(od["settled_period"], []).append(od)

        target_annual_p_comm = Decimal("0")
        target_annual_a_comm = Decimal("0")
        annual_net_gmv = Decimal("0")
        booked_orders_and_brk_p = Decimal("0")
        booked_orders_and_brk_a = Decimal("0")

        for per_m in sorted(by_month.keys()):
            mo_list = sorted(by_month[per_m], key=lambda x: (int(x["settled_ms"]), x["order_id"]))
            running_gmv = Decimal("0")
            mo_p_comm = Decimal("0")
            mo_a_comm = Decimal("0")
            tier_keys: list[str] = []
            last_tiers: list[dict[str, Any]] = []

            for od in mo_list:
                net_b = od["_net_comm_base"]
                booked_orders_and_brk_p += od["_booked_ord_p"] + od["_alloc_brk_p"]
                booked_orders_and_brk_a += od["_booked_ord_a"] + od["_alloc_brk_a"]

                settled_ms = int(od["settled_ms"])
                latest_rule = find_active_rule(conn, country, at_ms=settled_ms, as_of_ms=recalc_ms)
                if latest_rule is None:
                    latest_rule = get_rule_by_id(conn, od["rule_id_used"])
                tiers, _, _ = resolve_effective_terms(
                    conn,
                    rule=latest_rule,
                    store_id=od["store_id"],
                    merchant_id=merch_id,
                    at_ms=settled_ms,
                    as_of_ms=recalc_ms,
                )
                last_tiers = tiers
                tier_keys.append(json.dumps(tiers, sort_keys=True))

                op, oa = compute_progressive_commission(tiers, running_gmv, net_b, decimals)
                mo_p_comm += op
                mo_a_comm += oa
                running_gmv += net_b

            if len(set(tier_keys)) == 1 and last_tiers:
                mo_p_comm, mo_a_comm = compute_progressive_commission(
                    last_tiers, Decimal("0"), running_gmv, decimals
                )

            target_annual_p_comm += mo_p_comm
            target_annual_a_comm += mo_a_comm
            annual_net_gmv += running_gmv

        rebate_rate = _compute_annual_rebate_rate(rebate_tiers, annual_net_gmv)
        target_rebate = quantize_amount(annual_net_gmv * rebate_rate, decimals) if rebate_rate > Decimal("0") else zero

        prev_rec_row = conn.execute(
            """
            SELECT cum_p_adj, cum_a_adj
            FROM merchant_annual_recalc_adj
            WHERE country = ? AND year = ? AND merchant_id = ? AND currency = ?
            """,
            (country, year, merch_id, ccy),
        ).fetchone()
        prev_rec_p = Decimal(prev_rec_row["cum_p_adj"]) if prev_rec_row is not None else Decimal("0")
        prev_rec_a = Decimal(prev_rec_row["cum_a_adj"]) if prev_rec_row is not None else Decimal("0")

        desired_p_net = target_annual_p_comm - target_rebate
        desired_a_net = target_annual_a_comm

        already_p_net = booked_orders_and_brk_p + prev_rec_p
        already_a_net = booked_orders_and_brk_a + prev_rec_a

        delta_p = quantize_amount(desired_p_net - already_p_net, decimals)
        delta_a = quantize_amount(desired_a_net - already_a_net, decimals)
        delta_m = -(delta_p + delta_a)

        if delta_p == zero and delta_a == zero:
            continue

        apply_settled_delta(
            conn,
            entity_id=merch_id,
            currency=ccy,
            delta=delta_m,
            occurred_at=recalc_iso,
            recorded_at=rec_iso,
            reason="ANNUAL_REBATE_RECALC",
            ref_id=recalc_id,
        )
        if delta_a != zero and agent_id:
            apply_settled_delta(
                conn,
                entity_id=agent_id,
                currency=ccy,
                delta=delta_a,
                occurred_at=recalc_iso,
                recorded_at=rec_iso,
                reason="ANNUAL_REBATE_RECALC",
                ref_id=recalc_id,
            )
        if delta_p != zero:
            apply_settled_delta(
                conn,
                entity_id="PLATFORM",
                currency=ccy,
                delta=delta_p,
                occurred_at=recalc_iso,
                recorded_at=rec_iso,
                reason="ANNUAL_REBATE_RECALC",
                ref_id=recalc_id,
            )

        le_out = append_ledger_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=resolved_period,
            currency=ccy,
            currency_decimals=decimals,
            country=country,
            store_id=None,
            merchant_id=merch_id,
            agent_id=agent_id,
            rider_id=None,
            merchant_delta=delta_m,
            platform_delta=delta_p,
            agent_delta=delta_a,
            rider_delta=zero,
            tax_delta=zero,
            customer_cash_delta=zero,
            occurred_at=recalc_raw if isinstance(recalc_raw, str) else recalc_iso,
            recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
            explanation=f"Annual rebate & retroactive commission recalculation ({year})",
            ref_id=recalc_id,
        )
        resolved_period = le_out["period"]

        conn.execute(
            """
            INSERT INTO merchant_annual_recalc_adj (country, year, merchant_id, currency, cum_p_adj, cum_a_adj)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(country, year, merchant_id, currency) DO UPDATE SET
                cum_p_adj = ?,
                cum_a_adj = ?
            """,
            (
                country,
                year,
                merch_id,
                ccy,
                str(prev_rec_p + delta_p),
                str(prev_rec_a + delta_a),
                str(prev_rec_p + delta_p),
                str(prev_rec_a + delta_a),
            ),
        )

        adjustments_out.append(
            {
                "merchant_id": merch_id,
                "currency": ccy,
                "delta_merchant_net": fmt_amount(delta_m, decimals),
                "delta_platform_net": fmt_amount(delta_p, decimals),
                "delta_agent_net": fmt_amount(delta_a, decimals),
            }
        )

    resp = {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments_out,
    }
    conn.execute(
        """
        INSERT INTO annual_recalculations (recalc_id, country, year, recalculated_at, resolved_period, response_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (recalc_id, country, year, recalc_iso, resolved_period, json.dumps(resp, ensure_ascii=False)),
    )
    check_any_stage_fault("REBATE_RECALCULATE")
    return resp


def get_audit_snapshot_api(
    conn: sqlite3.Connection,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    nodes = build_org_snapshot(conn, at_ms=as_of_ms, as_of_ms=as_of_ms)
    if not is_actor_hq(actor_id, nodes):
        raise ApiError(403, "FORBIDDEN", "仅允许 HQ 导出全量双时间线审计快照")

    # 1. 订单全貌（支持 as_of 状态还原）
    if as_of_ms is None:
        ord_rows = conn.execute("SELECT * FROM orders ORDER BY order_id ASC").fetchall()
    else:
        ord_rows = conn.execute(
            "SELECT * FROM orders WHERE create_recorded_ms <= ? ORDER BY order_id ASC",
            (as_of_ms,),
        ).fetchall()

    orders_out: list[dict[str, Any]] = []
    for o in ord_rows:
        if as_of_ms is None:
            st_v = o["status"]
            fs_v = o["funds_stage"]
        else:
            s_rec = o["settled_recorded_ms"]
            if s_rec is None or int(s_rec) > as_of_ms:
                st_v = "CREATED"
                fs_v = "UNSETTLED"
            else:
                st_v = o["status"]
                r_rec = o["release_recorded_ms"]
                if r_rec is not None and int(r_rec) <= as_of_ms:
                    fs_v = "RELEASED"
                elif o["funds_stage"] == "NONE":
                    fs_v = "NONE"
                else:
                    fs_v = "PENDING"
        orders_out.append(
            {
                "order_id": o["order_id"],
                "country": o["country"],
                "store_id": o["store_id"],
                "status": st_v,
                "funds_stage": fs_v,
                "settlement_currency": o["settlement_currency"],
            }
        )

    # 2. 全科目总账分录
    if as_of_ms is None:
        le_rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq ASC").fetchall()
    else:
        le_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE recorded_ms <= ? ORDER BY seq ASC",
            (as_of_ms,),
        ).fetchall()

    ledger_out = [
        {
            "entry_id": le["entry_id"],
            "order_id": le["order_id"],
            "entry_type": le["entry_type"],
            "country": le["country"],
            "period": le["period"],
            "currency": le["currency"],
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
        }
        for le in le_rows
    ]

    # 3. 多资金池账户快照（实时物化或 as_of 流水重建）
    accounts_out: list[dict[str, Any]] = []
    if as_of_ms is None:
        acc_rows = conn.execute("SELECT * FROM accounts ORDER BY entity_id ASC, currency ASC").fetchall()
        for ar in acc_rows:
            ccy = ar["currency"]
            dec = get_currency_decimals(conn, ccy)
            pending = Decimal(ar["pending_balance"])
            settled = Decimal(ar["settled_balance"])
            frozen = Decimal(ar["frozen_balance"])
            debt = Decimal(ar["debt_balance"])
            withdrawn = Decimal(ar["withdrawn_total"])
            pw = Decimal(ar["pending_withdrawal"])
            avail = compute_available_balance(settled, frozen, debt)
            accounts_out.append(
                {
                    "entity_id": ar["entity_id"],
                    "currency": ccy,
                    "pending_balance": fmt_amount(pending, dec),
                    "settled_balance": fmt_amount(settled, dec),
                    "frozen_balance": fmt_amount(frozen, dec),
                    "debt_balance": fmt_amount(debt, dec),
                    "withdrawn_total": fmt_amount(withdrawn, dec),
                    "pending_withdrawal": fmt_amount(pw, dec),
                    "available_balance": fmt_amount(avail, dec),
                }
            )
    else:
        mov_rows = conn.execute(
            """
            SELECT entity_id, currency, pending_delta, settled_delta, frozen_delta,
                   debt_delta, withdrawn_delta, pending_withdrawal_delta
            FROM account_movements
            WHERE recorded_ms <= ?
            ORDER BY seq ASC
            """,
            (as_of_ms,),
        ).fetchall()
        agg_acc: dict[tuple[str, str], list[Decimal]] = {}
        for mr in mov_rows:
            k = (mr["entity_id"], mr["currency"])
            b = agg_acc.setdefault(k, [Decimal("0")] * 6)
            b[0] += Decimal(mr["pending_delta"])
            b[1] += Decimal(mr["settled_delta"])
            b[2] += Decimal(mr["frozen_delta"])
            b[3] += Decimal(mr["debt_delta"])
            b[4] += Decimal(mr["withdrawn_delta"])
            b[5] += Decimal(mr["pending_withdrawal_delta"])
        for (eid, ccy), b in sorted(agg_acc.items()):
            dec = get_currency_decimals(conn, ccy)
            avail = compute_available_balance(b[1], b[2], b[3])
            accounts_out.append(
                {
                    "entity_id": eid,
                    "currency": ccy,
                    "pending_balance": fmt_amount(b[0], dec),
                    "settled_balance": fmt_amount(b[1], dec),
                    "frozen_balance": fmt_amount(b[2], dec),
                    "debt_balance": fmt_amount(b[3], dec),
                    "withdrawn_total": fmt_amount(b[4], dec),
                    "pending_withdrawal": fmt_amount(b[5], dec),
                    "available_balance": fmt_amount(avail, dec),
                }
            )

    # 4. 联合营销活动池快照
    campaigns_out: list[dict[str, Any]] = []
    if as_of_ms is None:
        c_rows = conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall()
        for cr in c_rows:
            dec = int(cr["currency_decimals"])
            cap = Decimal(cr["budget_cap"])
            used = Decimal(cr["budget_used"])
            campaigns_out.append(
                {
                    "campaign_id": cr["campaign_id"],
                    "currency": cr["currency"],
                    "budget_cap": fmt_amount(cap, dec),
                    "budget_used": fmt_amount(used, dec),
                    "budget_remaining": fmt_amount(max(Decimal("0"), cap - used), dec),
                }
            )
    else:
        c_rows = conn.execute(
            "SELECT * FROM campaigns WHERE recorded_ms <= ? ORDER BY campaign_id ASC",
            (as_of_ms,),
        ).fetchall()
        for cr in c_rows:
            cid = cr["campaign_id"]
            dec = int(cr["currency_decimals"])
            cap = Decimal(cr["budget_cap"])
            u_rows = conn.execute(
                "SELECT budget_delta FROM campaign_usages WHERE campaign_id = ? AND recorded_ms <= ?",
                (cid, as_of_ms),
            ).fetchall()
            used = sum((Decimal(ur["budget_delta"]) for ur in u_rows), Decimal("0"))
            campaigns_out.append(
                {
                    "campaign_id": cid,
                    "currency": cr["currency"],
                    "budget_cap": fmt_amount(cap, dec),
                    "budget_used": fmt_amount(used, dec),
                    "budget_remaining": fmt_amount(max(Decimal("0"), cap - used), dec),
                }
            )

    # 5. 已封账会计期间列表
    if as_of_ms is None:
        cp_rows = conn.execute("SELECT * FROM closed_periods ORDER BY country ASC, period ASC").fetchall()
    else:
        cp_rows = conn.execute(
            "SELECT * FROM closed_periods WHERE recorded_ms <= ? ORDER BY country ASC, period ASC",
            (as_of_ms,),
        ).fetchall()
    closed_out = [
        {"country": cp["country"], "period": cp["period"], "closed_at": cp["closed_at"]}
        for cp in cp_rows
    ]

    # 6. 提现单快照
    if as_of_ms is None:
        w_rows = conn.execute("SELECT * FROM withdrawals ORDER BY seq ASC").fetchall()
    else:
        w_rows = conn.execute(
            "SELECT * FROM withdrawals WHERE recorded_ms <= ? ORDER BY seq ASC",
            (as_of_ms,),
        ).fetchall()
    withdrawals_out: list[dict[str, Any]] = []
    for wr in w_rows:
        if as_of_ms is None:
            wst = wr["status"]
        else:
            ret_ms = wr["return_recorded_ms"]
            rec_w_ms = wr["reconciled_recorded_ms"]
            if ret_ms is not None and int(ret_ms) <= as_of_ms:
                wst = "RETURNED"
            elif rec_w_ms is not None and int(rec_w_ms) <= as_of_ms:
                wst = "RECONCILED"
            else:
                wst = "PENDING"
        withdrawals_out.append(
            {
                "withdrawal_id": wr["withdrawal_id"],
                "entity_id": wr["entity_id"],
                "amount": fmt_amount(wr["amount"], int(wr["currency_decimals"])),
                "currency": wr["currency"],
                "payout_currency": wr["payout_currency"],
                "payout_amount": fmt_amount(wr["payout_amount"], int(wr["payout_decimals"])),
                "status": wst,
            }
        )

    # 7. 银行水单快照
    if as_of_ms is None:
        bs_rows = conn.execute("SELECT * FROM bank_statements ORDER BY seq ASC").fetchall()
    else:
        bs_rows = conn.execute(
            "SELECT * FROM bank_statements WHERE recorded_ms <= ? ORDER BY seq ASC",
            (as_of_ms,),
        ).fetchall()
    bstmts_out: list[dict[str, Any]] = []
    for bsr in bs_rows:
        if as_of_ms is None:
            bst = bsr["status"]
        else:
            m_ms = bsr["matched_recorded_ms"]
            if m_ms is not None and int(m_ms) > as_of_ms:
                bst = "UNMATCHED"
            else:
                bst = bsr["status"]
        bstmts_out.append(
            {
                "bank_txn_id": bsr["bank_txn_id"],
                "entity_id": bsr["entity_id"],
                "currency": bsr["currency"],
                "paid_amount": bsr["paid_amount"],
                "bank_fee": bsr["bank_fee"],
                "status": bst,
            }
        )

    # 8. 乱序暂存池快照（支持 as_of 还原在当时仍处于等待前序事件状态的记录）
    if as_of_ms is None:
        ooo_rows = conn.execute(
            "SELECT * FROM ooo_lifecycle_log WHERE resolved_recorded_ms IS NULL ORDER BY staged_recorded_ms ASC, item_key ASC"
        ).fetchall()
    else:
        ooo_rows = conn.execute(
            """
            SELECT * FROM ooo_lifecycle_log
            WHERE staged_recorded_ms <= ?
              AND (resolved_recorded_ms IS NULL OR resolved_recorded_ms > ?)
            ORDER BY staged_recorded_ms ASC, item_key ASC
            """,
            (as_of_ms, as_of_ms),
        ).fetchall()

    ooo_out = [
        {
            "kind": r["kind"],
            "ref_id": r["ref_id"],
            "target_id": r["target_id"],
            "recorded_at": r["staged_recorded_at"],
        }
        for r in ooo_rows
    ]

    return {
        "ok": True,
        "as_of": as_of_raw if as_of_raw else None,
        "orders": orders_out,
        "ledger_entries": ledger_out,
        "accounts": accounts_out,
        "campaigns": campaigns_out,
        "closed_periods": closed_out,
        "withdrawals": withdrawals_out,
        "bank_statements": bstmts_out,
        "pending_out_of_order": ooo_out,
    }
