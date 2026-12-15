# -*- coding: utf-8 -*-
"""年度返点与累进佣金跨期自动寻址追溯重算（#37）及 HQ 全量双时间线审计快照导出（#38）。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.accounts import (
    apply_settled_credit_repaying_debt,
    apply_settled_deduction_with_debt,
    compute_available_from_pools,
)
from core.campaigns import get_campaign
from core.contracts_brackets import (
    compute_marginal_progressive_commission,
    extract_r1_compatible_order_commissions,
    resolve_effective_rule_with_contracts,
)
from core.fx_transfer import resolve_post_event_liability_owners
from core.org_rider import get_hq_id, resolve_org_snapshot
from core.periods import resolve_posting_period
from core.rules import find_active_rule, get_currency_decimals
from core.utils import BizError, fmt_money, parse_iso_ts, quantize_money, ts_to_period
from db import TrackedConnection


def recalculate_annual_rebates(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    recalc_id = str(payload.get("recalc_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    raw_year = payload.get("year")
    recalculated_at = str(payload.get("recalculated_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or recalculated_at).strip()

    if not recalc_id or not country or not recalculated_at:
        raise BizError(400, "INVALID_RECALC", "recalc_id, country, recalculated_at 不能为空")
    if not isinstance(raw_year, int) or isinstance(raw_year, bool) or raw_year < 2000 or raw_year > 2100:
        raise BizError(400, "INVALID_YEAR", f"非法年度 year: {raw_year}")

    year = int(raw_year)
    recalc_ts = parse_iso_ts(recalculated_at, "recalculated_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT response_json FROM rebate_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if existing is not None:
        return 200, json.loads(existing["response_json"])

    # 自动推导未关账目标落账会计期间（绝不触碰已封账月份）
    rec_month = ts_to_period(recalculated_at)
    base_month = f"{year:04d}-01"
    natural_start = rec_month if rec_month >= base_month else base_month
    resolved_period = resolve_posting_period(conn, country, natural_start, recorded_at)

    year_prefix = f"{year:04d}-"
    orders_in_year = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND status = 'COMPLETED'
          AND period LIKE ? AND settled_recorded_at_ts <= ?
        ORDER BY occurred_at_ts ASC, order_id ASC
        """,
        (country, f"{year_prefix}%", recalc_ts),
    ).fetchall()

    orgs = resolve_org_snapshot(conn, valid_at_ts=recalc_ts, as_of_ts=rec_ts)
    if not orgs:
        orgs = resolve_org_snapshot(conn)
    hq_id = get_hq_id(orgs)

    # 按门店过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）将订单归入对应重算责任商家
    grouped: dict[tuple[str, str], list[tuple[Any, str]]] = {}
    for ord_row in orders_in_year:
        owner_merch, owner_agent = resolve_post_event_liability_owners(
            conn, ord_row, recalc_ts, rec_ts
        )
        ccy = str(ord_row["settlement_currency"])
        grouped.setdefault((owner_merch, ccy), []).append((ord_row, owner_agent))

    # 查询该年度最新生效的国家规则以读取年度返点阶梯 annual_rebate_tiers
    year_end_ts = parse_iso_ts(f"{year:04d}-12-31T23:59:59Z")
    latest_country_rule = find_active_rule(conn, country, year_end_ts, recalc_ts)
    if latest_country_rule is None and orders_in_year:
        latest_country_rule = find_active_rule(
            conn, country, int(orders_in_year[-1]["occurred_at_ts"]), recalc_ts
        )

    adjustments_out: list[dict[str, Any]] = []

    for (owner_merch, ccy), ord_tuples in sorted(grouped.items()):
        decimals = int(ord_tuples[0][0]["currency_decimals"])
        owner_agent = ord_tuples[-1][1]
        if owner_merch in orgs and orgs[owner_merch]["parent_id"]:
            owner_agent = str(orgs[owner_merch]["parent_id"])

        # 1) 按月分组重算最新规则与协议下的全年超额累进应缴佣金
        by_month: dict[str, list[Any]] = {}
        actual_plat_comm_sum = Decimal("0")
        actual_agent_comm_sum = Decimal("0")
        annual_net_gmv = Decimal("0")

        for ord_row, _ in ord_tuples:
            m_per = str(ord_row["period"])
            by_month.setdefault(m_per, []).append(ord_row)
            c_base, p_act, a_act = extract_r1_compatible_order_commissions(ord_row)
            actual_plat_comm_sum = quantize_money(actual_plat_comm_sum + p_act, decimals)
            actual_agent_comm_sum = quantize_money(actual_agent_comm_sum + a_act, decimals)
            annual_net_gmv = quantize_money(annual_net_gmv + c_base, decimals)

        target_plat_comm_sum = Decimal("0")
        target_agent_comm_sum = Decimal("0")
        for m_per, m_ords in sorted(by_month.items()):
            cum_m_gmv = Decimal("0")
            for ord_row in m_ords:
                c_base, _, _ = extract_r1_compatible_order_commissions(ord_row)
                if c_base <= Decimal("0"):
                    continue
                eff_rule = resolve_effective_rule_with_contracts(
                    conn,
                    country=country,
                    store_id=str(ord_row["store_id"]),
                    merchant_id=owner_merch,
                    at_ts=int(ord_row["occurred_at_ts"]),
                    as_of_ts=recalc_ts,
                )
                tiers = eff_rule["commission_tiers"] if eff_rule else []
                p_sh, a_sh = compute_marginal_progressive_commission(
                    cum_m_gmv, c_base, tiers, decimals
                )
                target_plat_comm_sum = quantize_money(target_plat_comm_sum + p_sh, decimals)
                target_agent_comm_sum = quantize_money(target_agent_comm_sum + a_sh, decimals)
                cum_m_gmv = quantize_money(cum_m_gmv + c_base, decimals)

        # 加上归属该批订单的月度阶梯回补差额（兼容 ASSUME_LIABILITIES 过户前在原商家名下已入账的阶梯回补）
        occ_merch_month_bases: dict[tuple[str, str], Decimal] = {}
        for ord_row, _ in ord_tuples:
            c_b, _, _ = extract_r1_compatible_order_commissions(ord_row)
            key_om = (str(ord_row["merchant_id_occ"]), str(ord_row["period"]))
            occ_merch_month_bases[key_om] = occ_merch_month_bases.get(key_om, Decimal("0")) + c_b

        mpa_plat_total = Decimal("0")
        mpa_agent_total = Decimal("0")
        checked_om_keys = set(occ_merch_month_bases.keys()) | {(owner_merch, m_p) for m_p in by_month}
        for om_id, m_per in checked_om_keys:
            mpa_rows = conn.execute(
                """
                SELECT delta_platform_net, delta_agent_net
                FROM merchant_period_adjustments
                WHERE merchant_id = ? AND period = ? AND currency = ? AND recorded_at_ts <= ?
                """,
                (om_id, m_per, ccy, rec_ts),
            ).fetchall()
            if not mpa_rows:
                continue
            raw_mp = sum((Decimal(r["delta_platform_net"]) for r in mpa_rows), Decimal("0"))
            raw_ma = sum((Decimal(r["delta_agent_net"]) for r in mpa_rows), Decimal("0"))
            if om_id == owner_merch:
                # 若原商家自身有部分门店已通过 ASSUME_LIABILITIES 转出，按留存基数占比切分
                all_om_ords = conn.execute(
                    "SELECT * FROM orders WHERE merchant_id_occ = ? AND period = ? AND status = 'COMPLETED' AND settled_recorded_at_ts <= ?",
                    (om_id, m_per, recalc_ts),
                ).fetchall()
                tot_om_base = sum((extract_r1_compatible_order_commissions(x)[0] for x in all_om_ords), Decimal("0"))
                kept_base = occ_merch_month_bases.get((om_id, m_per), Decimal("0"))
                share = (kept_base / tot_om_base) if tot_om_base > Decimal("0") else Decimal("1")
            else:
                all_om_ords = conn.execute(
                    "SELECT * FROM orders WHERE merchant_id_occ = ? AND period = ? AND status = 'COMPLETED' AND settled_recorded_at_ts <= ?",
                    (om_id, m_per, recalc_ts),
                ).fetchall()
                tot_om_base = sum((extract_r1_compatible_order_commissions(x)[0] for x in all_om_ords), Decimal("0"))
                trans_base = occ_merch_month_bases.get((om_id, m_per), Decimal("0"))
                share = (trans_base / tot_om_base) if tot_om_base > Decimal("0") else Decimal("0")
            mpa_plat_total = quantize_money(mpa_plat_total + raw_mp * share, decimals)
            mpa_agent_total = quantize_money(mpa_agent_total + raw_ma * share, decimals)

        booked_plat_comm = quantize_money(actual_plat_comm_sum + mpa_plat_total, decimals)
        booked_agent_comm = quantize_money(actual_agent_comm_sum + mpa_agent_total, decimals)

        # 佣金差额（平台/代理应收 - 已收；若费率下调则为负，对应退还商家为正）
        total_desired_plat_from_comm = quantize_money(target_plat_comm_sum - booked_plat_comm, decimals)
        total_desired_agent_from_comm = quantize_money(target_agent_comm_sum - booked_agent_comm, decimals)

        # 2) 计算全年有效净成交额命中的最高一档年度返点（平台返还商家）
        rebate_tiers = (latest_country_rule.get("annual_rebate_tiers") or []) if latest_country_rule else []
        best_rebate_rate = Decimal("0")
        best_min_gmv = Decimal("-1")
        for rt in rebate_tiers:
            min_ag = Decimal(str(rt.get("min_annual_gmv", "0")))
            r_rate = Decimal(str(rt.get("rebate_rate", "0")))
            if annual_net_gmv >= min_ag and min_ag >= best_min_gmv:
                best_min_gmv = min_ag
                best_rebate_rate = r_rate

        annual_rebate_amt = quantize_money(annual_net_gmv * best_rebate_rate, decimals)
        # 年度返点：商家 +annual_rebate_amt，平台 -annual_rebate_amt
        desired_cum_plat = quantize_money(total_desired_plat_from_comm - annual_rebate_amt, decimals)
        desired_cum_agent = total_desired_agent_from_comm
        desired_cum_merch = quantize_money(-(desired_cum_plat + desired_cum_agent), decimals)

        # 3) 扣除历史年度重算已入账的调整量，确保重复重算或规则增量演进严格幂等不重记
        prev_ara = conn.execute(
            """
            SELECT delta_merchant_net, delta_platform_net, delta_agent_net
            FROM annual_recalc_adjustments
            WHERE country = ? AND year = ? AND merchant_id = ? AND currency = ?
            """,
            (country, year, owner_merch, ccy),
        ).fetchall()
        already_m = sum((Decimal(r["delta_merchant_net"]) for r in prev_ara), Decimal("0"))
        already_p = sum((Decimal(r["delta_platform_net"]) for r in prev_ara), Decimal("0"))
        already_a = sum((Decimal(r["delta_agent_net"]) for r in prev_ara), Decimal("0"))

        delta_merch = quantize_money(desired_cum_merch - already_m, decimals)
        delta_plat = quantize_money(desired_cum_plat - already_p, decimals)
        delta_agent = quantize_money(desired_cum_agent - already_a, decimals)

        if delta_merch == Decimal("0") and delta_plat == Decimal("0") and delta_agent == Decimal("0"):
            continue

        zero_q = quantize_money(Decimal("0"), decimals)
        cur = conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
                merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
            ) VALUES (NULL, ?, 'ADJUSTMENT', ?, ?, ?, ?, NULL, ?, ?, '', ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
            """,
            (
                f"RECALC_{year}_{owner_merch}",
                country,
                resolved_period,
                ccy,
                decimals,
                owner_merch,
                owner_agent,
                fmt_money(delta_merch, decimals),
                fmt_money(delta_plat, decimals),
                fmt_money(delta_agent, decimals),
                fmt_money(zero_q, decimals),
                fmt_money(zero_q, decimals),
                fmt_money(zero_q, decimals),
                recalculated_at,
                recalc_ts,
                recorded_at,
                rec_ts,
                f"Annual rebate & commission recalculation ({recalc_id})",
            ),
        )
        seq = int(cur.lastrowid)
        conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (f"LE_{seq:04d}", seq))

        for ent_id, d_val in ((owner_merch, delta_merch), (hq_id, delta_plat), (owner_agent, delta_agent)):
            if not ent_id or d_val == Decimal("0"):
                continue
            if d_val > Decimal("0"):
                apply_settled_credit_repaying_debt(
                    conn,
                    entity_id=ent_id,
                    currency=ccy,
                    decimals=decimals,
                    credit_amount=d_val,
                    ref_type="ANNUAL_RECALC",
                    ref_id=recalc_id,
                    recorded_at=recorded_at,
                    recorded_at_ts=rec_ts,
                    from_pending=False,
                )
            else:
                apply_settled_deduction_with_debt(
                    conn,
                    entity_id=ent_id,
                    currency=ccy,
                    decimals=decimals,
                    deduction_abs=abs(d_val),
                    ref_type="ANNUAL_RECALC",
                    ref_id=recalc_id,
                    recorded_at=recorded_at,
                    recorded_at_ts=rec_ts,
                )

        conn.execute(
            """
            INSERT INTO annual_recalc_adjustments (
                recalc_id, country, year, merchant_id, currency,
                delta_merchant_net, delta_platform_net, delta_agent_net, recorded_at_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recalc_id,
                country,
                year,
                owner_merch,
                ccy,
                fmt_money(delta_merch, decimals),
                fmt_money(delta_plat, decimals),
                fmt_money(delta_agent, decimals),
                rec_ts,
            ),
        )
        adjustments_out.append({
            "merchant_id": owner_merch,
            "currency": ccy,
            "delta_merchant_net": fmt_money(delta_merch, decimals),
            "delta_platform_net": fmt_money(delta_plat, decimals),
            "delta_agent_net": fmt_money(delta_agent, decimals),
        })

    resp = {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments_out,
    }
    conn.execute(
        """
        INSERT INTO rebate_recalculations (
            recalc_id, country, year, resolved_period, recalculated_at, recalculated_at_ts, response_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (recalc_id, country, year, resolved_period, recalculated_at, recalc_ts, json.dumps(resp, ensure_ascii=False)),
    )
    return 200, resp


def export_audit_snapshot(
    conn: TrackedConnection,
    actor_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    # 严格仅限 HQ 访问
    if actor_id != "HQ":
        orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
        node = orgs.get(actor_id)
        if node is None or node["node_type"] != "HQ":
            raise BizError(403, "FORBIDDEN", "全量审计快照仅允许 HQ 调用")

    # 预加载币种小数位映射，消除账户与活动快照导出中的 N+1 查询
    ccy_dec_map: dict[str, int] = {}
    for sr in conn.execute("SELECT settlement_currency, currency_decimals FROM settlement_rules").fetchall():
        ccy_dec_map[str(sr["settlement_currency"])] = int(sr["currency_decimals"])

    def _dec_for(ccy_code: str) -> int:
        if ccy_code in ccy_dec_map:
            return ccy_dec_map[ccy_code]
        d = get_currency_decimals(conn, ccy_code)
        ccy_dec_map[ccy_code] = d
        return d

    # 1) Orders
    if as_of_ts is None:
        o_rows = conn.execute("SELECT * FROM orders ORDER BY ordered_at_ts ASC, order_id ASC").fetchall()
        orders_out = [
            {
                "order_id": r["order_id"],
                "country": r["country"],
                "store_id": r["store_id"],
                "status": r["status"],
                "funds_stage": r["funds_stage"],
                "settlement_currency": r["settlement_currency"] or r["order_currency"],
            }
            for r in o_rows
        ]
    else:
        o_rows = conn.execute(
            "SELECT * FROM orders WHERE created_recorded_at_ts <= ? ORDER BY ordered_at_ts ASC, order_id ASC",
            (as_of_ts,),
        ).fetchall()
        st_all = conn.execute(
            "SELECT order_id, status, funds_stage, settlement_currency FROM order_state_events WHERE recorded_at_ts <= ? ORDER BY order_id ASC, recorded_at_ts DESC, seq DESC",
            (as_of_ts,),
        ).fetchall()
        latest_st_by_ord: dict[str, Any] = {}
        for sr in st_all:
            oid_k = str(sr["order_id"])
            if oid_k not in latest_st_by_ord:
                latest_st_by_ord[oid_k] = sr
        orders_out = []
        for r in o_rows:
            st_row = latest_st_by_ord.get(str(r["order_id"]))
            orders_out.append({
                "order_id": r["order_id"],
                "country": r["country"],
                "store_id": r["store_id"],
                "status": st_row["status"] if st_row else r["status"],
                "funds_stage": st_row["funds_stage"] if st_row else r["funds_stage"],
                "settlement_currency": (st_row["settlement_currency"] if st_row and st_row["settlement_currency"] else None) or r["order_currency"],
            })

    # 2) Ledger Entries
    if as_of_ts is None:
        l_rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq ASC").fetchall()
    else:
        l_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE recorded_at_ts <= ? ORDER BY seq ASC",
            (as_of_ts,),
        ).fetchall()
    ledger_out = [
        {
            "entry_id": r["entry_id"],
            "order_id": r["order_id"],
            "entry_type": r["entry_type"],
            "country": r["country"] or "GLOBAL",
            "period": r["period"],
            "currency": r["currency"],
            "merchant_id": r["merchant_id"],
            "agent_id": r["agent_id"],
            "rider_id": r["rider_id"],
            "merchant_delta": r["merchant_delta"],
            "platform_delta": r["platform_delta"],
            "agent_delta": r["agent_delta"],
            "rider_delta": r["rider_delta"],
            "tax_delta": r["tax_delta"],
            "customer_cash_delta": r["customer_cash_delta"],
            "occurred_at": r["occurred_at"],
            "recorded_at": r["recorded_at"],
        }
        for r in l_rows
    ]

    # 3) Accounts
    if as_of_ts is None:
        a_rows = conn.execute("SELECT * FROM accounts ORDER BY entity_id ASC, currency ASC").fetchall()
        accounts_out = []
        for r in a_rows:
            dec = _dec_for(str(r["currency"]))
            pools = {
                "pending_balance": Decimal(r["pending_balance"]),
                "settled_balance": Decimal(r["settled_balance"]),
                "frozen_balance": Decimal(r["frozen_balance"]),
                "debt_balance": Decimal(r["debt_balance"]),
                "withdrawn_total": Decimal(r["withdrawn_total"]),
                "pending_withdrawal": Decimal(r["pending_withdrawal"]),
            }
            avail = compute_available_from_pools(pools)
            accounts_out.append({
                "entity_id": r["entity_id"],
                "currency": r["currency"],
                "pending_balance": fmt_money(pools["pending_balance"], dec),
                "settled_balance": fmt_money(pools["settled_balance"], dec),
                "frozen_balance": fmt_money(pools["frozen_balance"], dec),
                "debt_balance": fmt_money(pools["debt_balance"], dec),
                "withdrawn_total": fmt_money(pools["withdrawn_total"], dec),
                "pending_withdrawal": fmt_money(pools["pending_withdrawal"], dec),
                "available_balance": fmt_money(avail, dec),
            })
    else:
        ae_rows = conn.execute(
            """
            SELECT entity_id, currency,
                   pending_delta, settled_delta, frozen_delta,
                   debt_delta, withdrawn_delta, pending_withdrawal_delta
            FROM account_events
            WHERE recorded_at_ts <= ?
            ORDER BY seq ASC
            """,
            (as_of_ts,),
        ).fetchall()
        acc_map: dict[tuple[str, str], dict[str, Decimal]] = {}
        for r in ae_rows:
            key = (str(r["entity_id"]), str(r["currency"]))
            p = acc_map.setdefault(
                key,
                {
                    "pending_balance": Decimal("0"),
                    "settled_balance": Decimal("0"),
                    "frozen_balance": Decimal("0"),
                    "debt_balance": Decimal("0"),
                    "withdrawn_total": Decimal("0"),
                    "pending_withdrawal": Decimal("0"),
                },
            )
            p["pending_balance"] += Decimal(r["pending_delta"])
            p["settled_balance"] += Decimal(r["settled_delta"])
            p["frozen_balance"] += Decimal(r["frozen_delta"])
            p["debt_balance"] += Decimal(r["debt_delta"])
            p["withdrawn_total"] += Decimal(r["withdrawn_delta"])
            p["pending_withdrawal"] += Decimal(r["pending_withdrawal_delta"])

        accounts_out = []
        for (ent_id, ccy), pools in sorted(acc_map.items()):
            dec = _dec_for(ccy)
            avail = compute_available_from_pools(pools)
            accounts_out.append({
                "entity_id": ent_id,
                "currency": ccy,
                "pending_balance": fmt_money(pools["pending_balance"], dec),
                "settled_balance": fmt_money(pools["settled_balance"], dec),
                "frozen_balance": fmt_money(pools["frozen_balance"], dec),
                "debt_balance": fmt_money(pools["debt_balance"], dec),
                "withdrawn_total": fmt_money(pools["withdrawn_total"], dec),
                "pending_withdrawal": fmt_money(pools["pending_withdrawal"], dec),
                "available_balance": fmt_money(avail, dec),
            })

    # 4) Campaigns
    campaigns_out = []
    if as_of_ts is None:
        c_rows = conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall()
        for r in c_rows:
            dec = _dec_for(str(r["currency"]))
            cap = Decimal(r["budget_cap"])
            used = Decimal(r["budget_used"])
            campaigns_out.append({
                "campaign_id": r["campaign_id"],
                "currency": r["currency"],
                "budget_cap": fmt_money(cap, dec),
                "budget_used": fmt_money(used, dec),
                "budget_remaining": fmt_money(cap - used, dec),
            })
    else:
        c_ids = [
            str(r["campaign_id"])
            for r in conn.execute(
                "SELECT DISTINCT campaign_id FROM campaign_versions WHERE recorded_at_ts <= ? ORDER BY campaign_id ASC",
                (as_of_ts,),
            ).fetchall()
        ]
        for cid in c_ids:
            _, c_data = get_campaign(conn, cid, {"as_of": as_of_raw} if as_of_raw else {})
            campaigns_out.append({
                "campaign_id": c_data["campaign_id"],
                "currency": c_data["currency"],
                "budget_cap": c_data["budget_cap"],
                "budget_used": c_data["budget_used"],
                "budget_remaining": c_data["budget_remaining"],
            })

    # 5) Closed Periods
    if as_of_ts is None:
        cp_rows = conn.execute("SELECT country, period, closed_at FROM closed_periods ORDER BY country ASC, period ASC").fetchall()
    else:
        cp_rows = conn.execute(
            "SELECT country, period, closed_at FROM closed_periods WHERE closed_at_ts <= ? ORDER BY country ASC, period ASC",
            (as_of_ts,),
        ).fetchall()
    closed_out = [
        {"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]}
        for r in cp_rows
    ]

    # 6) Withdrawals
    if as_of_ts is None:
        w_rows = conn.execute("SELECT * FROM withdrawals ORDER BY seq ASC").fetchall()
    else:
        w_rows = conn.execute(
            "SELECT * FROM withdrawals WHERE requested_recorded_at_ts <= ? ORDER BY seq ASC",
            (as_of_ts,),
        ).fetchall()
    withdrawals_out = []
    for w in w_rows:
        if as_of_ts is None:
            w_st = str(w["status"])
        else:
            if w["returned_recorded_at_ts"] is not None and int(w["returned_recorded_at_ts"]) <= as_of_ts:
                w_st = "RETURNED"
            elif w["reconciled_recorded_at_ts"] is not None and int(w["reconciled_recorded_at_ts"]) <= as_of_ts:
                w_st = "RECONCILED"
            else:
                w_st = "PENDING"
        withdrawals_out.append({
            "withdrawal_id": w["withdrawal_id"],
            "entity_id": w["entity_id"],
            "amount": w["amount"],
            "currency": w["currency"],
            "payout_currency": w["payout_currency"],
            "payout_amount": w["payout_amount"],
            "status": w_st,
        })

    # 7) Bank Statements
    if as_of_ts is None:
        bs_rows = conn.execute("SELECT * FROM bank_statements ORDER BY seq ASC").fetchall()
    else:
        bs_rows = conn.execute(
            "SELECT * FROM bank_statements WHERE recorded_at_ts <= ? ORDER BY seq ASC",
            (as_of_ts,),
        ).fetchall()
    bs_out = []
    for bs in bs_rows:
        if as_of_ts is None:
            bs_st = str(bs["status"])
        else:
            if bs["matched_recorded_at_ts"] is not None and int(bs["matched_recorded_at_ts"]) > as_of_ts:
                bs_st = "UNMATCHED"
            else:
                bs_st = str(bs["status"])
        bs_out.append({
            "bank_txn_id": bs["bank_txn_id"],
            "entity_id": bs["entity_id"],
            "currency": bs["currency"],
            "paid_amount": bs["paid_amount"],
            "bank_fee": bs["bank_fee"],
            "status": bs_st,
        })

    # 8) Pending Out-of-Order Events
    if as_of_ts is None:
        ooo_rows = conn.execute(
            "SELECT event_type, target_id, recorded_at FROM out_of_order_log WHERE resolved_at_ts IS NULL ORDER BY seq ASC"
        ).fetchall()
    else:
        ooo_rows = conn.execute(
            """
            SELECT event_type, target_id, recorded_at
            FROM out_of_order_log
            WHERE recorded_at_ts <= ? AND (resolved_at_ts IS NULL OR resolved_at_ts > ?)
            ORDER BY seq ASC
            """,
            (as_of_ts, as_of_ts),
        ).fetchall()
    ooo_out = [
        {"event_type": r["event_type"], "target_id": r["target_id"], "recorded_at": r["recorded_at"]}
        for r in ooo_rows
    ]

    return 200, {
        "ok": True,
        "as_of": as_of_raw if as_of_raw else None,
        "orders": orders_out,
        "ledger_entries": ledger_out,
        "accounts": accounts_out,
        "campaigns": campaigns_out,
        "closed_periods": closed_out,
        "withdrawals": withdrawals_out,
        "bank_statements": bs_out,
        "pending_out_of_order": ooo_out,
    }
