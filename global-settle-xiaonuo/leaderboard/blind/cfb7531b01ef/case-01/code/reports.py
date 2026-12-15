# -*- coding: utf-8 -*-
"""月度阶梯清算回补、多视角组织账本、骑手对账单、商家发票预览、年度返点重算与总部全量审计快照模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from ledger import post_settled_delta, query_balance_pools, record_ledger_entry
from money import ZERO, fmt_money, month_period, norm_ts, quantize, to_decimal
from orgs import (
    is_actor_allowed_for_entity,
    is_actor_allowed_for_org,
    is_actor_hq,
    load_org_snapshot,
    resolve_liability_owner,
    resolve_rider,
    resolve_store_attribution,
)
from periods import _infer_entry_country, resolve_open_period
from pricing import compute_total_progressive_commission
from refunds import extract_order_baseline
from rules import find_active_rule, get_currency_decimals, resolve_effective_rule


def settle_period_brackets(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#25 月度超额累进阶梯清算回补：重算当月真实有效净 GMV 应缴佣金，生成幂等 ADJUSTMENT 分录。"""
    settlement_id = (payload.get("settlement_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    period = (payload.get("period") or "").strip()
    if not settlement_id or not country or len(period) != 7:
        return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLEMENT_PAYLOAD"}

    existing = conn.execute(
        "SELECT settlement_id, period, adjusted_merchants_count, adjustments_json FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "settlement_id": existing["settlement_id"],
            "period": existing["period"],
            "adjusted_merchants_count": int(existing["adjusted_merchants_count"]),
            "adjustments": json.loads(existing["adjustments_json"] or "[]"),
        }

    try:
        settled_at = norm_ts(payload.get("settled_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("settled_at"))
        assert settled_at is not None and recorded_at is not None
    except (ValueError, AssertionError) as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    order_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ?
          AND settlement_period = ?
          AND status = 'COMPLETED'
          AND merchant_id_at_occurrence IS NOT NULL
        ORDER BY merchant_id_at_occurrence ASC, order_id ASC
        """,
        (country, period),
    ).fetchall()

    by_mc: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in order_rows:
        ccy = r["settlement_currency"] or r["order_currency"]
        by_mc.setdefault((r["merchant_id_at_occurrence"], ccy), []).append(r)

    adjustments: list[dict[str, Any]] = []
    for (merchant_id, ccy), orders in sorted(by_mc.items()):
        decimals = int(orders[0]["currency_decimals"])
        z = quantize(ZERO, decimals)
        agent_id = orders[0]["agent_id_at_occurrence"]

        net_gmv = ZERO
        actual_p_comm = ZERO
        actual_a_comm = ZERO
        store_ids: set[str] = set()
        for o in orders:
            store_ids.add(o["store_id"])
            base = extract_order_baseline(conn, o)
            ref_gmv = Decimal(o["refunded_goods_net_total"] or "0")
            ref_p = Decimal(o["refunded_p_comm_total"] or "0")
            ref_a = Decimal(o["refunded_a_comm_total"] or "0")
            net_gmv += max(ZERO, base["orig_comm_base"] - ref_gmv)
            actual_p_comm += (base["orig_p_comm"] - ref_p)
            actual_a_comm += (base["orig_a_comm"] - ref_a)

        # 计入此前已入账的当月阶梯调整分录（兼容已关账顺延路由的分录），确保重复清算业务幂等
        prior_adj = conn.execute(
            """
            SELECT platform_delta, agent_delta
            FROM ledger_entries
            WHERE merchant_id = ?
              AND COALESCE(source_period, period) = ?
              AND currency = ?
              AND entry_type = 'ADJUSTMENT'
            """,
            (merchant_id, period, ccy),
        ).fetchall()
        for pa in prior_adj:
            actual_p_comm += Decimal(pa["platform_delta"])
            actual_a_comm += Decimal(pa["agent_delta"])

        sole_store = next(iter(store_ids)) if len(store_ids) == 1 else None
        rule, _ = resolve_effective_rule(
            conn, country, merchant_id=merchant_id, store_id=sole_store, at=settled_at
        )
        if rule is None:
            continue

        expected_p_comm, expected_a_comm = compute_total_progressive_commission(
            rule.get("commission_tiers") or [],
            net_gmv,
            decimals,
        )
        delta_p = expected_p_comm - actual_p_comm
        delta_a = expected_a_comm - actual_a_comm
        delta_m = -(delta_p + delta_a)

        if delta_p == ZERO and delta_a == ZERO:
            continue

        entry_id = record_ledger_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=period,
            currency=ccy,
            decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=None,
            country=country,
            source_period=period,
            merchant_delta=delta_m,
            platform_delta=delta_p,
            agent_delta=delta_a,
            rider_delta=z,
            tax_delta=z,
            customer_cash_delta=z,
            comm_platform_delta=delta_p,
            comm_agent_delta=delta_a,
            occurred_at=settled_at,
            recorded_at=recorded_at,
            explanation=f"Monthly bracket true-up {settlement_id} ({period})",
        )
        post_settled_delta(
            conn, merchant_id, ccy, delta_m, decimals,
            order_id=None, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, "PLATFORM", ccy, delta_p, decimals,
            order_id=None, ref_id=entry_id, recorded_at=recorded_at,
        )
        post_settled_delta(
            conn, agent_id, ccy, delta_a, decimals,
            order_id=None, ref_id=entry_id, recorded_at=recorded_at,
        )
        adjustments.append({
            "merchant_id": merchant_id,
            "currency": ccy,
            "delta_merchant_net": fmt_money(delta_m, decimals),
            "delta_platform_net": fmt_money(delta_p, decimals),
            "delta_agent_net": fmt_money(delta_a, decimals),
        })

    conn.execute(
        """
        INSERT INTO bracket_settlements(
            settlement_id, country, period, settled_at, recorded_at,
            adjusted_merchants_count, adjustments_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            settlement_id,
            country,
            period,
            settled_at,
            recorded_at,
            len(adjustments),
            json.dumps(adjustments, ensure_ascii=False),
        ),
    )
    return 200, {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }


def _match_annual_rebate_rate(tiers: list[dict[str, Any]], annual_gmv: Decimal) -> Decimal:
    best_min = Decimal("-1")
    best_rate = ZERO
    for t in tiers:
        min_g = to_decimal(t.get("min_annual_gmv", "0")) or ZERO
        rate = to_decimal(t.get("rebate_rate", "0")) or ZERO
        if annual_gmv >= min_g and (min_g > best_min or (min_g == best_min and rate > best_rate)):
            best_min = min_g
            best_rate = rate
    return best_rate


def recalculate_rebates(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#37 年度返点与累进佣金跨期追溯重算（自动寻址最早未关账期间、支持过户模式与严格幂等）。"""
    recalc_id = (payload.get("recalc_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    year_raw = payload.get("year")
    if not recalc_id or not country or year_raw is None:
        return 400, {"ok": False, "error": "INVALID_REBATE_RECALC_PAYLOAD"}

    existing = conn.execute(
        "SELECT recalc_id, resolved_period, adjustments_json FROM rebate_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "recalc_id": existing["recalc_id"],
            "resolved_period": existing["resolved_period"],
            "adjustments": json.loads(existing["adjustments_json"] or "[]"),
        }

    try:
        year = int(year_raw)
        recalculated_at = norm_ts(payload.get("recalculated_at"))
        assert recalculated_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_REBATE_RECALC_VALUES", "detail": str(exc)}

    natural_p = month_period(recalculated_at)
    resolved_period = resolve_open_period(conn, country, natural_p, natural_p)
    year_prefix = f"{year:04d}-"

    order_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ?
          AND status = 'COMPLETED'
          AND substr(COALESCE(completed_at, ordered_at), 1, 5) = ?
        ORDER BY completed_at ASC, order_id ASC
        """,
        (country, year_prefix),
    ).fetchall()

    # 按过户交割模式归集每个 (merchant_id, currency) 全年分月订单
    by_mc: dict[tuple[str, str], dict[str, Any]] = {}
    for o in order_rows:
        owner_m, owner_a = resolve_liability_owner(
            conn,
            store_id=o["store_id"],
            order_occurred_at=o["ordered_at"],
            merchant_at_occurrence=o["merchant_id_at_occurrence"],
            agent_at_occurrence=o["agent_id_at_occurrence"],
            event_at=recalculated_at,
        )
        if not owner_m:
            continue
        ccy = o["settlement_currency"] or o["order_currency"]
        key = (owner_m, ccy)
        bucket = by_mc.setdefault(key, {
            "decimals": int(o["currency_decimals"]),
            "agent_id": owner_a,
            "by_month": {},
        })
        if bucket["agent_id"] is None and owner_a is not None:
            bucket["agent_id"] = owner_a
        m_str = (o["completed_at"] or o["ordered_at"])[:7]
        bucket["by_month"].setdefault(m_str, []).append(o)

    adjustments: list[dict[str, Any]] = []
    for (merchant_id, ccy), info in sorted(by_mc.items()):
        decimals = info["decimals"]
        z = quantize(ZERO, decimals)
        agent_id = info["agent_id"]

        expected_p_comm = ZERO
        expected_a_comm = ZERO
        actual_p_comm = ZERO
        actual_a_comm = ZERO
        annual_gmv = ZERO

        for m_str, m_orders in sorted(info["by_month"].items()):
            month_gmv = ZERO
            store_ids: set[str] = set()
            latest_ts = f"{m_str}-15T00:00:00Z"
            for o in m_orders:
                store_ids.add(o["store_id"])
                ts_o = o["completed_at"] or o["ordered_at"]
                if ts_o > latest_ts:
                    latest_ts = ts_o
                base = extract_order_baseline(conn, o)
                ref_gmv = Decimal(o["refunded_goods_net_total"] or "0")
                ref_p = Decimal(o["refunded_p_comm_total"] or "0")
                ref_a = Decimal(o["refunded_a_comm_total"] or "0")
                month_gmv += max(ZERO, base["orig_comm_base"] - ref_gmv)
                actual_p_comm += (base["orig_p_comm"] - ref_p)
                actual_a_comm += (base["orig_a_comm"] - ref_a)

            annual_gmv += month_gmv
            sole_store = next(iter(store_ids)) if len(store_ids) == 1 else None
            eff_rule, _ = resolve_effective_rule(
                conn, country, merchant_id=merchant_id, store_id=sole_store,
                at=latest_ts, as_of=recalculated_at,
            )
            if eff_rule is not None:
                ep, ea = compute_total_progressive_commission(
                    eff_rule.get("commission_tiers") or [], month_gmv, decimals
                )
                expected_p_comm += ep
                expected_a_comm += ea

        # 全年达标返点（按最新国家规则 annual_rebate_tiers）
        yr_rule = find_active_rule(conn, country, at=f"{year:04d}-12-31T23:59:59Z", as_of=recalculated_at)
        if yr_rule is None:
            yr_rule = find_active_rule(conn, country, at=f"{year:04d}-01-01T00:00:00Z", as_of=recalculated_at)
        rebate_rate = _match_annual_rebate_rate(
            (yr_rule.get("annual_rebate_tiers") or []) if yr_rule else [],
            annual_gmv,
        )
        expected_rebate = quantize(annual_gmv * rebate_rate, decimals)

        # 扣除此前已入账的月度阶梯调整（source_period = YYYY-MM）与本年度历史返点重算调整
        prior_brk = conn.execute(
            """
            SELECT platform_delta, agent_delta
            FROM ledger_entries
            WHERE merchant_id = ?
              AND currency = ?
              AND entry_type = 'ADJUSTMENT'
              AND COALESCE(source_period, period) LIKE ?
            """,
            (merchant_id, ccy, f"{year_prefix}%"),
        ).fetchall()
        for pb in prior_brk:
            actual_p_comm += Decimal(pb["platform_delta"])
            actual_a_comm += Decimal(pb["agent_delta"])

        prior_reb = conn.execute(
            """
            SELECT delta_platform, delta_agent
            FROM rebate_adjustment_history
            WHERE country = ? AND year = ? AND merchant_id = ? AND currency = ?
            """,
            (country, year, merchant_id, ccy),
        ).fetchall()
        for pr in prior_reb:
            actual_p_comm += Decimal(pr["delta_platform"])
            actual_a_comm += Decimal(pr["delta_agent"])

        target_p = expected_p_comm - expected_rebate
        target_a = expected_a_comm
        delta_p = target_p - actual_p_comm
        delta_a = target_a - actual_a_comm
        delta_m = -(delta_p + delta_a)

        if delta_p == ZERO and delta_a == ZERO and delta_m == ZERO:
            continue

        entry_id = record_ledger_entry(
            conn,
            order_id=None,
            entry_type="ADJUSTMENT",
            period=resolved_period,
            currency=ccy,
            decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=None,
            country=country,
            source_period=f"{year:04d}",
            merchant_delta=delta_m,
            platform_delta=delta_p,
            agent_delta=delta_a,
            rider_delta=z,
            tax_delta=z,
            customer_cash_delta=z,
            comm_platform_delta=delta_p,
            comm_agent_delta=delta_a,
            occurred_at=recalculated_at,
            recorded_at=recalculated_at,
            explanation=f"Annual rebate & commission recalculation {recalc_id} ({year})",
        )
        post_settled_delta(
            conn, merchant_id, ccy, delta_m, decimals,
            order_id=None, ref_id=entry_id, recorded_at=recalculated_at,
        )
        post_settled_delta(
            conn, "PLATFORM", ccy, delta_p, decimals,
            order_id=None, ref_id=entry_id, recorded_at=recalculated_at,
        )
        post_settled_delta(
            conn, agent_id, ccy, delta_a, decimals,
            order_id=None, ref_id=entry_id, recorded_at=recalculated_at,
        )
        conn.execute(
            """
            INSERT INTO rebate_adjustment_history(
                recalc_id, country, year, merchant_id, currency,
                delta_merchant, delta_platform, delta_agent, resolved_period, recorded_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recalc_id,
                country,
                year,
                merchant_id,
                ccy,
                fmt_money(delta_m, decimals),
                fmt_money(delta_p, decimals),
                fmt_money(delta_a, decimals),
                resolved_period,
                recalculated_at,
            ),
        )
        adjustments.append({
            "merchant_id": merchant_id,
            "currency": ccy,
            "delta_merchant_net": fmt_money(delta_m, decimals),
            "delta_platform_net": fmt_money(delta_p, decimals),
            "delta_agent_net": fmt_money(delta_a, decimals),
        })

    conn.execute(
        """
        INSERT INTO rebate_recalculations(recalc_id, country, year, recalculated_at, resolved_period, adjustments_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (recalc_id, country, year, recalculated_at, resolved_period, json.dumps(adjustments, ensure_ascii=False)),
    )
    return 200, {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }


def _collect_subtree_ids(snapshot: dict[str, dict[str, Any]], root_id: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for nid, node in snapshot.items():
        pid = node["parent_id"]
        if pid is not None:
            children.setdefault(pid, []).append(nid)
    res: set[str] = {root_id}
    stack = [root_id]
    while stack:
        cur = stack.pop()
        for ch in children.get(cur, []):
            if ch not in res:
                res.add(ch)
                stack.append(ch)
    return res


def get_org_ledger(
    conn: sqlite3.Connection,
    org_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    """#26 组织视角账本汇总查询（支持 OCCURRENCE / CURRENT 归属视角与 as_of 历史还原）。"""
    period = (query.get("period") or "").strip() or None
    mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
    if mode not in ("OCCURRENCE", "CURRENT"):
        return 400, {"ok": False, "error": "INVALID_ATTRIBUTION_MODE"}

    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    snapshot = load_org_snapshot(conn, as_of=as_of)
    root = snapshot.get(org_id)
    if root is None:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
    if not is_actor_allowed_for_org(snapshot, actor_id, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    subtree = _collect_subtree_ids(snapshot, org_id)
    is_hq = (root["node_type"] == "HQ")

    clauses: list[str] = []
    params: list[Any] = []
    if period is not None:
        clauses.append("l.period = ?")
        params.append(period)
    if as_of is not None:
        clauses.append("l.recorded_at <= ?")
        params.append(as_of)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    rows = conn.execute(
        f"""
        SELECT l.*, COALESCE(l.store_id, o.store_id) AS eff_store_id
        FROM ledger_entries l
        LEFT JOIN orders o ON o.order_id = l.order_id
        {where}
        ORDER BY l.recorded_at ASC, l.id ASC
        """,
        params,
    ).fetchall()

    decimals_cache: dict[str, int] = {}
    totals_raw: dict[str, dict[str, Decimal]] = {}
    matched_entries: list[dict[str, Any]] = []

    for r in rows:
        eff_store = r["eff_store_id"]
        if is_hq:
            matched = True
        elif mode == "OCCURRENCE":
            if root["node_type"] == "STORE":
                matched = (eff_store == org_id)
            else:
                matched = (
                    (r["merchant_id"] in subtree)
                    or (r["agent_id"] in subtree)
                    or (eff_store is not None and eff_store in subtree)
                )
        else:
            if eff_store:
                cur_m, cur_a = resolve_store_attribution(conn, eff_store, as_of=as_of, snapshot=snapshot)
                matched = (eff_store in subtree) or (cur_m in subtree) or (cur_a in subtree)
            else:
                cur_m = r["merchant_id"]
                cur_a = snapshot[cur_m]["parent_id"] if (cur_m and cur_m in snapshot) else r["agent_id"]
                matched = (cur_m in subtree) or (cur_a in subtree)

        if not matched:
            continue

        ccy = r["currency"]
        if ccy not in decimals_cache:
            decimals_cache[ccy] = get_currency_decimals(conn, ccy)
        dec = decimals_cache[ccy]

        bucket = totals_raw.setdefault(ccy, {
            "merchant_delta": ZERO,
            "platform_delta": ZERO,
            "agent_delta": ZERO,
            "rider_delta": ZERO,
            "tax_delta": ZERO,
            "customer_cash_delta": ZERO,
        })
        for k in bucket:
            bucket[k] += Decimal(r[k])

        matched_entries.append({
            "entry_id": r["entry_id"],
            "order_id": r["order_id"],
            "entry_type": r["entry_type"],
            "period": r["period"],
            "currency": ccy,
            "merchant_id": r["merchant_id"],
            "agent_id": r["agent_id"],
            "rider_id": r["rider_id"],
            "merchant_delta": fmt_money(r["merchant_delta"], dec),
            "platform_delta": fmt_money(r["platform_delta"], dec),
            "agent_delta": fmt_money(r["agent_delta"], dec),
            "rider_delta": fmt_money(r["rider_delta"], dec),
            "tax_delta": fmt_money(r["tax_delta"], dec),
            "customer_cash_delta": fmt_money(r["customer_cash_delta"], dec),
            "occurred_at": r["occurred_at"],
            "recorded_at": r["recorded_at"],
            "explanation": r["explanation"],
        })

    totals_by_currency = {
        ccy: {k: fmt_money(v, decimals_cache[ccy]) for k, v in vals.items()}
        for ccy, vals in totals_raw.items()
    }
    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": mode,
        "entry_count": len(matched_entries),
        "totals_by_currency": totals_by_currency,
        "entries": matched_entries,
    }


def get_rider_statement(
    conn: sqlite3.Connection,
    rider_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    """#27 骑手个人收入对账单查询。"""
    period = (query.get("period") or "").strip() or None
    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    if not is_actor_allowed_for_entity(conn, actor_id, rider_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    currency = (query.get("currency") or "").strip().upper()
    if not currency:
        r_info = resolve_rider(conn, rider_id, as_of=as_of)
        if r_info["country"]:
            row = conn.execute(
                "SELECT settlement_currency FROM rules WHERE country = ? ORDER BY id DESC LIMIT 1",
                (r_info["country"],),
            ).fetchone()
            currency = row["settlement_currency"] if row is not None else "EUR"
        else:
            row = conn.execute(
                "SELECT currency FROM account_balances WHERE entity_id = ? LIMIT 1",
                (rider_id,),
            ).fetchone()
            currency = row["currency"] if row is not None else "EUR"

    decimals = get_currency_decimals(conn, currency)
    pools = query_balance_pools(conn, rider_id, currency, as_of=as_of)

    clauses = ["rider_id = ?", "currency = ?"]
    params: list[Any] = [rider_id, currency]
    if period is not None:
        clauses.append("period = ?")
        params.append(period)
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)

    rows = conn.execute(
        f"SELECT order_id, entry_type, rider_delta FROM ledger_entries WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()

    total_earned = ZERO
    completed_orders: set[str] = set()
    cancelled_comp_orders: set[str] = set()
    for r in rows:
        d = Decimal(r["rider_delta"])
        total_earned += d
        oid = r["order_id"]
        if oid:
            if r["entry_type"] == "SETTLEMENT":
                completed_orders.add(oid)
            elif r["entry_type"] == "CANCEL_SETTLEMENT" and d > ZERO:
                cancelled_comp_orders.add(oid)

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": fmt_money(pools["PENDING"], decimals),
        "settled_balance": fmt_money(pools["SETTLED"], decimals),
        "total_earned": fmt_money(total_earned, decimals),
        "completed_orders_count": len(completed_orders),
        "cancelled_comp_count": len(cancelled_comp_orders),
    }


def get_merchant_invoice_preview(
    conn: sqlite3.Connection,
    merchant_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    """#28 商家月度分类税率与佣金发票预览单。"""
    period = (query.get("period") or "").strip()
    currency = (query.get("currency") or "").strip().upper()
    if not period:
        return 400, {"ok": False, "error": "MISSING_PERIOD"}

    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    if not is_actor_allowed_for_entity(conn, actor_id, merchant_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    if not currency:
        row = conn.execute(
            "SELECT currency FROM ledger_entries WHERE merchant_id = ? AND period = ? LIMIT 1",
            (merchant_id, period),
        ).fetchone()
        currency = row["currency"] if row is not None else "EUR"

    decimals = get_currency_decimals(conn, currency)

    clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
    params: list[Any] = [merchant_id, period, currency]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)

    entries = conn.execute(
        f"SELECT entry_type, merchant_delta, tax_delta, customer_cash_delta FROM ledger_entries WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()

    gross_customer_paid = ZERO
    net_merchant_revenue = ZERO
    order_sales_tax = ZERO
    for e in entries:
        gross_customer_paid += Decimal(e["customer_cash_delta"])
        net_merchant_revenue += Decimal(e["merchant_delta"])
        if e["entry_type"] != "VALUE_ADDED_CHARGE":
            order_sales_tax += Decimal(e["tax_delta"])

    tax_by_cat: dict[str, Decimal] = {}
    ord_clauses = [
        "merchant_id_at_occurrence = ?",
        "settlement_period = ?",
        "settlement_currency = ?",
        "status IN ('COMPLETED', 'CANCELLED')",
    ]
    ord_params: list[Any] = [merchant_id, period, currency]
    if as_of is not None:
        ord_clauses.append("COALESCE(completed_recorded_at, cancelled_recorded_at) <= ?")
        ord_params.append(as_of)

    ord_rows = conn.execute(
        f"SELECT tax_breakdown_json FROM orders WHERE {' AND '.join(ord_clauses)}",
        ord_params,
    ).fetchall()
    for r in ord_rows:
        bd = json.loads(r["tax_breakdown_json"] or "{}")
        for cat, val in bd.items():
            tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + Decimal(val)

    ref_clauses = [
        "o.merchant_id_at_occurrence = ?",
        "r.currency = ?",
        "substr(r.refunded_at, 1, 7) = ?",
    ]
    ref_params: list[Any] = [merchant_id, currency, period]
    if as_of is not None:
        ref_clauses.append("r.recorded_at <= ?")
        ref_params.append(as_of)

    ref_rows = conn.execute(
        f"""
        SELECT r.tax_breakdown_delta_json
        FROM order_refunds r
        JOIN orders o ON o.order_id = r.order_id
        WHERE {' AND '.join(ref_clauses)}
        """,
        ref_params,
    ).fetchall()
    for r in ref_rows:
        bd = json.loads(r["tax_breakdown_delta_json"] or "{}")
        for cat, val in bd.items():
            tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + Decimal(val)

    vas_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
    vas_params: list[Any] = [merchant_id, period, currency]
    if as_of is not None:
        vas_clauses.append("recorded_at <= ?")
        vas_params.append(as_of)

    vas_rows = conn.execute(
        f"SELECT amount_ex_tax, tax_amount FROM value_added_charges WHERE {' AND '.join(vas_clauses)}",
        vas_params,
    ).fetchall()
    vas_ex_tax = sum((Decimal(v["amount_ex_tax"]) for v in vas_rows), ZERO)
    vas_tax = sum((Decimal(v["tax_amount"]) for v in vas_rows), ZERO)

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_money(gross_customer_paid, decimals),
        "total_tax": fmt_money(order_sales_tax, decimals),
        "tax_by_category": {k: fmt_money(v, decimals) for k, v in sorted(tax_by_cat.items())},
        "value_added_fees_ex_tax": fmt_money(vas_ex_tax, decimals),
        "value_added_tax": fmt_money(vas_tax, decimals),
        "net_merchant_revenue": fmt_money(net_merchant_revenue, decimals),
    }


def get_audit_snapshot(
    conn: sqlite3.Connection,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    """#38 总部全量双时间线审计快照导出（仅限 HQ 访问，非 HQ 一律 403）。"""
    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    if not is_actor_hq(conn, actor_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals_cache: dict[str, int] = {}

    def _dec(ccy: str) -> int:
        if ccy not in decimals_cache:
            decimals_cache[ccy] = get_currency_decimals(conn, ccy)
        return decimals_cache[ccy]

    # 1. Orders
    if as_of is not None:
        ord_rows = conn.execute("SELECT * FROM orders WHERE recorded_at <= ? ORDER BY order_id ASC", (as_of,)).fetchall()
    else:
        ord_rows = conn.execute("SELECT * FROM orders ORDER BY order_id ASC").fetchall()
    orders_out: list[dict[str, Any]] = []
    for o in ord_rows:
        if as_of is None:
            st = o["status"]
            fs = o["funds_stage"]
        else:
            if o["completed_recorded_at"] and o["completed_recorded_at"] <= as_of:
                st = "COMPLETED"
            elif o["cancelled_recorded_at"] and o["cancelled_recorded_at"] <= as_of:
                st = "CANCELLED"
            else:
                st = "CREATED"
            if o["released_at"] and o["released_at"] <= as_of:
                fs = "RELEASED"
            elif st in ("COMPLETED", "CANCELLED") and o["funds_stage"] in ("PENDING", "RELEASED"):
                fs = "PENDING"
            else:
                fs = "NONE"
        orders_out.append({
            "order_id": o["order_id"],
            "country": o["country"],
            "store_id": o["store_id"],
            "status": st,
            "funds_stage": fs,
            "settlement_currency": o["settlement_currency"] or o["order_currency"],
        })

    # 2. Ledger entries
    if as_of is not None:
        le_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE recorded_at <= ? ORDER BY recorded_at ASC, id ASC", (as_of,)
        ).fetchall()
    else:
        le_rows = conn.execute("SELECT * FROM ledger_entries ORDER BY recorded_at ASC, id ASC").fetchall()
    ledger_out: list[dict[str, Any]] = []
    for r in le_rows:
        ccy = r["currency"]
        dec = _dec(ccy)
        cc = _infer_entry_country(conn, r["country"], r["order_id"], ccy)
        ledger_out.append({
            "entry_id": r["entry_id"],
            "order_id": r["order_id"],
            "entry_type": r["entry_type"],
            "country": cc,
            "period": r["period"],
            "currency": ccy,
            "merchant_id": r["merchant_id"],
            "agent_id": r["agent_id"],
            "rider_id": r["rider_id"],
            "merchant_delta": fmt_money(r["merchant_delta"], dec),
            "platform_delta": fmt_money(r["platform_delta"], dec),
            "agent_delta": fmt_money(r["agent_delta"], dec),
            "rider_delta": fmt_money(r["rider_delta"], dec),
            "tax_delta": fmt_money(r["tax_delta"], dec),
            "customer_cash_delta": fmt_money(r["customer_cash_delta"], dec),
            "occurred_at": r["occurred_at"],
            "recorded_at": r["recorded_at"],
        })

    # 3. Accounts
    if as_of is None:
        acct_keys = conn.execute(
            "SELECT entity_id, currency FROM account_balances ORDER BY entity_id ASC, currency ASC"
        ).fetchall()
    else:
        acct_keys = conn.execute(
            """
            SELECT DISTINCT entity_id, currency FROM account_movements
            WHERE recorded_at <= ?
            ORDER BY entity_id ASC, currency ASC
            """,
            (as_of,),
        ).fetchall()
    accounts_out: list[dict[str, Any]] = []
    for ak in acct_keys:
        eid, ccy = ak["entity_id"], ak["currency"]
        dec = _dec(ccy)
        pools = query_balance_pools(conn, eid, ccy, as_of=as_of)
        accounts_out.append({
            "entity_id": eid,
            "currency": ccy,
            "pending_balance": fmt_money(pools["PENDING"], dec),
            "settled_balance": fmt_money(pools["SETTLED"], dec),
            "frozen_balance": fmt_money(pools["FROZEN"], dec),
            "debt_balance": fmt_money(pools["DEBT"], dec),
            "withdrawn_total": fmt_money(pools["WITHDRAWN"], dec),
            "pending_withdrawal": fmt_money(pools["PENDING_WITHDRAWAL"], dec),
            "available_balance": fmt_money(pools["AVAILABLE"], dec),
        })

    # 4. Campaigns
    if as_of is not None:
        camp_rows = conn.execute(
            "SELECT * FROM campaigns WHERE recorded_at <= ? ORDER BY campaign_id ASC", (as_of,)
        ).fetchall()
    else:
        camp_rows = conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall()
    campaigns_out: list[dict[str, Any]] = []
    for c in camp_rows:
        dec = int(c["currency_decimals"])
        cap = Decimal(c["budget_cap"])
        if as_of is None:
            used = Decimal(c["budget_used"])
        else:
            evs = conn.execute(
                "SELECT budget_delta FROM campaign_budget_events WHERE campaign_id = ? AND recorded_at <= ?",
                (c["campaign_id"], as_of),
            ).fetchall()
            used = sum((Decimal(e["budget_delta"]) for e in evs), ZERO)
        campaigns_out.append({
            "campaign_id": c["campaign_id"],
            "currency": c["currency"],
            "budget_cap": fmt_money(cap, dec),
            "budget_used": fmt_money(used, dec),
            "budget_remaining": fmt_money(max(ZERO, cap - used), dec),
        })

    # 5. Closed periods
    if as_of is not None:
        cp_rows = conn.execute(
            "SELECT country, period, closed_at FROM closed_periods WHERE closed_at <= ? ORDER BY country ASC, period ASC",
            (as_of,),
        ).fetchall()
    else:
        cp_rows = conn.execute(
            "SELECT country, period, closed_at FROM closed_periods ORDER BY country ASC, period ASC"
        ).fetchall()
    closed_out = [
        {"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]}
        for r in cp_rows
    ]

    # 6. Withdrawals
    if as_of is not None:
        wd_rows = conn.execute(
            "SELECT * FROM withdrawals WHERE recorded_at <= ? ORDER BY withdrawal_id ASC", (as_of,)
        ).fetchall()
    else:
        wd_rows = conn.execute("SELECT * FROM withdrawals ORDER BY withdrawal_id ASC").fetchall()
    wd_out: list[dict[str, Any]] = []
    for w in wd_rows:
        if as_of is None:
            w_st = w["status"]
        else:
            if w["returned_at"] and w["returned_at"] <= as_of:
                w_st = "RETURNED"
            elif w["reconciled_at"] and w["reconciled_at"] <= as_of:
                w_st = "RECONCILED"
            else:
                w_st = "PENDING"
        wd_out.append({
            "withdrawal_id": w["withdrawal_id"],
            "entity_id": w["entity_id"],
            "amount": fmt_money(w["amount"], int(w["currency_decimals"])),
            "currency": w["currency"],
            "payout_currency": w["payout_currency"],
            "payout_amount": fmt_money(w["payout_amount"], int(w["payout_decimals"])),
            "status": w_st,
        })

    # 7. Bank statements
    if as_of is not None:
        bs_rows = conn.execute(
            "SELECT * FROM bank_statements WHERE recorded_at <= ? ORDER BY bank_txn_id ASC", (as_of,)
        ).fetchall()
    else:
        bs_rows = conn.execute("SELECT * FROM bank_statements ORDER BY bank_txn_id ASC").fetchall()
    bs_out: list[dict[str, Any]] = []
    unmatched_bs_pending: list[dict[str, Any]] = []
    for b in bs_rows:
        dec = int(b["currency_decimals"])
        if as_of is None:
            b_st = b["status"]
        else:
            if b["matched_at"] and b["matched_at"] <= as_of:
                b_st = "MATCHED"
            elif b["status"] == "MISMATCH":
                b_st = "MISMATCH"
            else:
                b_st = "UNMATCHED"
        bs_out.append({
            "bank_txn_id": b["bank_txn_id"],
            "entity_id": b["entity_id"],
            "currency": b["currency"],
            "paid_amount": fmt_money(b["paid_amount"], dec),
            "bank_fee": fmt_money(b["bank_fee"], dec),
            "status": b_st,
        })
        if b_st == "UNMATCHED":
            unmatched_bs_pending.append({
                "kind": "BANK_STATEMENT",
                "bank_txn_id": b["bank_txn_id"],
                "entity_id": b["entity_id"],
                "recorded_at": b["recorded_at"],
            })

    # 8. Pending out-of-order events
    pending_ooo: list[dict[str, Any]] = []
    po_rows = conn.execute(
        "SELECT event_id, order_id, event_type, recorded_at FROM pending_order_events ORDER BY id ASC"
    ).fetchall()
    for p in po_rows:
        if as_of is None or p["recorded_at"] <= as_of:
            pending_ooo.append({
                "kind": f"ORDER_{p['event_type']}",
                "event_id": p["event_id"],
                "order_id": p["order_id"],
                "recorded_at": p["recorded_at"],
            })
    pr_rows = conn.execute(
        "SELECT event_id, refund_id, order_id, recorded_at FROM pending_refund_events ORDER BY id ASC"
    ).fetchall()
    for p in pr_rows:
        if as_of is None or p["recorded_at"] <= as_of:
            pending_ooo.append({
                "kind": "ORDER_REFUND",
                "event_id": p["event_id"],
                "refund_id": p["refund_id"],
                "order_id": p["order_id"],
                "recorded_at": p["recorded_at"],
            })
    pending_ooo.extend(unmatched_bs_pending)

    return 200, {
        "ok": True,
        "as_of": as_of,
        "orders": orders_out,
        "ledger_entries": ledger_out,
        "accounts": accounts_out,
        "campaigns": campaigns_out,
        "closed_periods": closed_out,
        "withdrawals": wd_out,
        "bank_statements": bs_out,
        "pending_out_of_order": pending_ooo,
    }
