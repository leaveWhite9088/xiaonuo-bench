# -*- coding: utf-8 -*-
"""会计期间关账、状态查询、年度返点/佣金跨期追溯重算与总部全量双时间线审计快照服务模块（#35–#38）。"""
from __future__ import annotations

from decimal import Decimal
import json
import re
import sqlite3

from db import DatabaseManager, check_stage_fault, get_actor_id
from ledger_service import POOL_TO_COL, LedgerService, PoolMovement, resolve_open_period
from money import (
    ZERO,
    ConflictError,
    ForbiddenError,
    ValidationError,
    canonical_ts,
    fmt_money,
    month_period,
    now_iso,
    quantize_money,
    to_decimal,
    to_non_negative_decimal,
    to_positive_decimal,
)
from org_service import OrgService
from pricing import progressive_commission_cumulative_exact
from rule_service import RuleService

_PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")


class ClosingService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgService,
        rule_service: RuleService,
        ledger_service: LedgerService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.rule_service = rule_service
        self.ledger_service = ledger_service

    # -------------------- #35 会计期间守恒校验与封账 --------------------

    def close_period(self, payload: dict) -> tuple[int, dict]:
        country = (payload.get("country") or "").strip().upper()
        period = (payload.get("period") or "").strip()
        if not country or not period or not _PERIOD_RE.match(period):
            raise ValidationError("country and valid period (YYYY-MM) are required")

        closed_raw = payload.get("closed_at") or now_iso()
        closed_ts = canonical_ts(closed_raw, "closed_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT country, period, entry_count FROM closed_periods WHERE country = ? AND period = ?",
                (country, period),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "country": existing["country"],
                    "period": existing["period"],
                    "closed": True,
                    "entry_count": int(existing["entry_count"]),
                }

            entries = conn.execute(
                """
                SELECT entry_id, currency, merchant_delta, platform_delta,
                       agent_delta, rider_delta, tax_delta, customer_cash_delta
                FROM ledger_entries
                WHERE country = ? AND period = ?
                """,
                (country, period),
            ).fetchall()

            # 关账前逐笔与按币种汇总双重核验五方守恒
            totals_by_ccy: dict[str, tuple[Decimal, Decimal]] = {}
            for e in entries:
                s5 = (
                    to_decimal(e["merchant_delta"])
                    + to_decimal(e["platform_delta"])
                    + to_decimal(e["agent_delta"])
                    + to_decimal(e["rider_delta"])
                    + to_decimal(e["tax_delta"])
                )
                cc = to_decimal(e["customer_cash_delta"])
                if s5 != cc:
                    raise ConflictError(
                        f"Ledger entry {e['entry_id']} in {country} {period} violates conservation: {s5} != {cc}"
                    )
                prev_5, prev_c = totals_by_ccy.get(e["currency"], (ZERO, ZERO))
                totals_by_ccy[e["currency"]] = (prev_5 + s5, prev_c + cc)

            for ccy, (t5, tc) in totals_by_ccy.items():
                if t5 != tc:
                    raise ConflictError(f"Period {country} {period} {ccy} totals violate conservation: {t5} != {tc}")

            entry_count = len(entries)
            conn.execute(
                """
                INSERT INTO closed_periods(country, period, closed_at, closed_at_raw, entry_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                (country, period, closed_ts, closed_raw, entry_count),
            )

        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": entry_count,
        }

    # -------------------- #36 查询国家各会计期间状态 --------------------

    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        country = (query.get("country") or "").strip().upper()
        if not country:
            raise ValidationError("country query parameter is required")
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            le_clauses = ["country = ?"]
            le_params: list[str] = [country]
            if as_of_ts is not None:
                le_clauses.append("recorded_at <= ?")
                le_params.append(as_of_ts)

            le_counts = {
                r["period"]: int(r["cnt"])
                for r in conn.execute(
                    f"SELECT period, COUNT(*) AS cnt FROM ledger_entries WHERE {' AND '.join(le_clauses)} GROUP BY period",
                    le_params,
                ).fetchall()
            }

            cp_clauses = ["country = ?"]
            cp_params: list[str] = [country]
            if as_of_ts is not None:
                cp_clauses.append("closed_at <= ?")
                cp_params.append(as_of_ts)
            closed_map = {
                r["period"]: r["closed_at_raw"]
                for r in conn.execute(
                    f"SELECT period, closed_at_raw FROM closed_periods WHERE {' AND '.join(cp_clauses)}",
                    cp_params,
                ).fetchall()
            }

            all_periods = sorted(set(le_counts.keys()) | set(closed_map.keys()))
            periods_out = [
                {
                    "period": p,
                    "closed": p in closed_map,
                    "closed_at": closed_map.get(p),
                    "entry_count": le_counts.get(p, 0),
                }
                for p in all_periods
            ]

            return 200, {
                "ok": True,
                "country": country,
                "periods": periods_out,
            }

    # -------------------- #37 年度返点与累进佣金跨期追溯重算 --------------------

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        recalc_id = (payload.get("recalc_id") or "").strip()
        country = (payload.get("country") or "").strip().upper()
        year_raw = payload.get("year")
        if not recalc_id or not country or year_raw is None:
            raise ValidationError("recalc_id, country, year are required")
        try:
            year = int(year_raw)
        except (TypeError, ValueError) as exc:
            raise ValidationError("year must be an integer") from exc

        recalc_raw = payload.get("recalculated_at") or now_iso()
        recalc_ts = canonical_ts(recalc_raw, "recalculated_at")
        rec_raw = payload.get("recorded_at") or recalc_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT recalc_id, resolved_period, adjustments_json FROM rebate_recalculations WHERE recalc_id = ?",
                (recalc_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "recalc_id": existing["recalc_id"],
                    "resolved_period": existing["resolved_period"],
                    "adjustments": json.loads(existing["adjustments_json"] or "[]"),
                }

            # 自动推导最早可用未关账落账期间（严禁写入已关账期间）
            natural_period = month_period(recalc_raw)
            rec_period = month_period(rec_raw)
            resolved_period = resolve_open_period(conn, country, natural_period, rec_period)

            # 拉取该国该年度截至重算时刻的全部 COMPLETED 订单
            orders = conn.execute(
                """
                SELECT order_id, store_id, country, period, ordered_at, settled_at,
                       merchant_id_at_occurrence, agent_id_at_occurrence,
                       settlement_currency, currency_decimals, rule_id_used,
                       goods_net_settled, commission_base_settled,
                       platform_comm_settled, agent_comm_settled,
                       platform_coupon_settled, agent_coupon_settled,
                       refunded_comm_base, refunded_platform_comm, refunded_agent_comm,
                       splits_json, delivery_pricing_json, fx_rate_used
                FROM orders
                WHERE country = ? AND period LIKE ? AND status = 'COMPLETED'
                  AND (settled_recorded_at IS NULL OR settled_recorded_at <= ?)
                ORDER BY settled_at ASC, order_id ASC
                """,
                (country, f"{year:04d}-%", recalc_ts),
            ).fetchall()

            # 解析年度返点阶梯（取截至 recalc_ts 在该年度末有效的最新国家规则）
            year_end_ts = canonical_ts(f"{year:04d}-12-31T23:59:59Z")
            year_rule = self.rule_service.resolve_active_rule(
                conn, country=country, at_ts=year_end_ts, as_of_ts=recalc_ts
            )
            if year_rule is None:
                year_rule = self.rule_service.resolve_active_rule(
                    conn, country=country, at_ts=recalc_ts, as_of_ts=recalc_ts
                )
            annual_rebate_tiers = year_rule["annual_rebate_tiers"] if year_rule else []

            # 按 (年终归属商家, 币种) 聚合各月订单与已入账佣金（结合 CLEAN_CUTOFF vs ASSUME_LIABILITIES）
            # merch_groups[(owner_m, ccy)] -> {decimals, agent_id, months: {month: list[(o, net_base, eff_tiers)]}, booked_plat, booked_agent, orig_months_by_src}
            merch_groups: dict[tuple[str, str], dict] = {}
            # 记录原商家在某月发生转移后的接收方，方便把历史上已落账的 bracket_merchant_adjustments 正确归拢
            transfer_month_map: dict[tuple[str, str, str], str] = {}

            for o in orders:
                orig_m = o["merchant_id_at_occurrence"]
                orig_a = o["agent_id_at_occurrence"]
                ccy = o["settlement_currency"]
                if not orig_m or not ccy:
                    continue

                owner_m, owner_a = self.org_service.resolve_liability_owner(
                    conn,
                    store_id=o["store_id"],
                    orig_merchant_id=orig_m,
                    orig_agent_id=orig_a,
                    order_ordered_at=o["ordered_at"],
                    event_occurred_at=recalc_ts,
                    as_of_ts=recalc_ts,
                )
                if not owner_m:
                    continue
                transfer_month_map[(orig_m, o["period"], ccy)] = owner_m

                dec = int(o["currency_decimals"]) if o["currency_decimals"] is not None else 2
                fx = to_positive_decimal(o["fx_rate_used"] or "1", "fx_rate_used")
                orig_base = (
                    to_decimal(o["commission_base_settled"])
                    if o["commission_base_settled"] is not None
                    else to_decimal(o["goods_net_settled"])
                )
                if o["platform_comm_settled"] is not None:
                    orig_p_comm = to_decimal(o["platform_comm_settled"])
                else:
                    sp = json.loads(o["splits_json"] or "{}")
                    dp = json.loads(o["delivery_pricing_json"] or "{}")
                    cust_deliv = quantize_money(
                        to_non_negative_decimal(dp.get("customer_delivery_fee", "0")) * fx, dec
                    )
                    orig_p_comm = quantize_money(
                        to_decimal(sp.get("platform_net", "0"))
                        + to_decimal(o["platform_coupon_settled"] or "0")
                        - cust_deliv
                        + to_decimal(sp.get("rider_net", "0")),
                        dec,
                    )
                if o["agent_comm_settled"] is not None:
                    orig_a_comm = to_decimal(o["agent_comm_settled"])
                else:
                    sp = json.loads(o["splits_json"] or "{}")
                    orig_a_comm = quantize_money(
                        to_decimal(sp.get("agent_net", "0")) + to_decimal(o["agent_coupon_settled"] or "0"),
                        dec,
                    )

                net_base = max(ZERO, orig_base - to_decimal(o["refunded_comm_base"] or "0"))
                net_booked_p = orig_p_comm - to_decimal(o["refunded_platform_comm"] or "0")
                net_booked_a = orig_a_comm - to_decimal(o["refunded_agent_comm"] or "0")

                # 按截至 recalc_ts 的最新国家规则 + 最新专属协议解析该单应适用阶梯
                eff_rule = self.rule_service.resolve_effective_rule(
                    conn,
                    country=country,
                    store_id=o["store_id"],
                    merchant_id=owner_m,
                    at_ts=o["settled_at"] or o["ordered_at"],
                    as_of_ts=recalc_ts,
                )
                if eff_rule is None:
                    eff_rule = self.rule_service.resolve_rule_by_id(conn, o["rule_id_used"])
                tiers = eff_rule["commission_tiers"] if eff_rule else []

                grp = merch_groups.setdefault(
                    (owner_m, ccy),
                    {
                        "decimals": dec,
                        "agent_id": owner_a,
                        "months": {},
                        "booked_plat": ZERO,
                        "booked_agent": ZERO,
                        "annual_gmv": ZERO,
                    },
                )
                if owner_a:
                    grp["agent_id"] = owner_a
                grp["booked_plat"] += net_booked_p
                grp["booked_agent"] += net_booked_a
                grp["annual_gmv"] += net_base

                m_bucket = grp["months"].setdefault(o["period"], {})
                t_key = json.dumps(tiers, sort_keys=True)
                prev_t, prev_g = m_bucket.get(t_key, (tiers, ZERO))
                m_bucket[t_key] = (prev_t, prev_g + net_base)

            # 合并该年度已落账的月度阶梯调整（bracket_merchant_adjustments）
            brk_rows = conn.execute(
                """
                SELECT merchant_id, period, currency, delta_platform_net, delta_agent_net
                FROM bracket_merchant_adjustments
                WHERE period LIKE ?
                """,
                (f"{year:04d}-%",),
            ).fetchall()
            for br in brk_rows:
                target_m = transfer_month_map.get((br["merchant_id"], br["period"], br["currency"]), br["merchant_id"])
                grp = merch_groups.get((target_m, br["currency"]))
                if grp is not None:
                    grp["booked_plat"] += to_decimal(br["delta_platform_net"])
                    grp["booked_agent"] += to_decimal(br["delta_agent_net"])

            # 合并该年度此前已落账的年度追溯调整（rebate_merchant_adjustments，保障重复重算幂等）
            prior_reb_rows = conn.execute(
                """
                SELECT merchant_id, currency, delta_platform_net, delta_agent_net
                FROM rebate_merchant_adjustments
                WHERE country = ? AND year = ?
                """,
                (country, year),
            ).fetchall()
            for pr in prior_reb_rows:
                grp = merch_groups.get((pr["merchant_id"], pr["currency"]))
                if grp is not None:
                    grp["booked_plat"] += to_decimal(pr["delta_platform_net"])
                    grp["booked_agent"] += to_decimal(pr["delta_agent_net"])

            planned: list[tuple[str, str | None, str, int, Decimal, Decimal, Decimal]] = []
            affected_keys: set[tuple[str, str]] = set()

            for (mid, ccy), grp in sorted(merch_groups.items()):
                dec = grp["decimals"]
                agent_id = grp["agent_id"]

                # 1) 逐月重算超额累进佣金
                owed_plat_total = ZERO
                owed_agent_total = ZERO
                for _m_period, tier_buckets in sorted(grp["months"].items()):
                    m_p_ex = ZERO
                    m_a_ex = ZERO
                    for tiers, bucket_gmv in tier_buckets.values():
                        p_ex, a_ex = progressive_commission_cumulative_exact(tiers, bucket_gmv)
                        m_p_ex += p_ex
                        m_a_ex += a_ex
                    owed_plat_total += quantize_money(m_p_ex, dec)
                    owed_agent_total += quantize_money(m_a_ex, dec)

                # 2) 计算年度达标返点（取满足 min_annual_gmv <= annual_gmv 的最高档）
                annual_gmv = grp["annual_gmv"]
                best_rebate_rate = ZERO
                best_min = Decimal("-1")
                for rt in annual_rebate_tiers or []:
                    min_g = to_non_negative_decimal(rt.get("min_annual_gmv", "0"), "min_annual_gmv")
                    r_rate = to_non_negative_decimal(rt.get("rebate_rate", "0"), "rebate_rate")
                    if annual_gmv >= min_g and (min_g > best_min or (min_g == best_min and r_rate > best_rebate_rate)):
                        best_min = min_g
                        best_rebate_rate = r_rate

                annual_rebate = quantize_money(annual_gmv * best_rebate_rate, dec)

                # 平台净应收 = 应缴累进平台佣金 - 平台返还商家的年度返点
                target_plat = quantize_money(owed_plat_total - annual_rebate, dec)
                target_agent = quantize_money(owed_agent_total, dec)

                delta_plat = quantize_money(target_plat - grp["booked_plat"], dec)
                delta_agent = quantize_money(target_agent - grp["booked_agent"], dec)
                delta_merch = quantize_money(-(delta_plat + delta_agent), dec)

                if delta_plat == ZERO and delta_agent == ZERO:
                    continue

                planned.append((mid, agent_id, ccy, dec, delta_merch, delta_plat, delta_agent))
                affected_keys.add((mid, ccy))
                affected_keys.add(("PLATFORM", ccy))
                if agent_id:
                    affected_keys.add((agent_id, ccy))

            running = self.ledger_service.load_balance_rows(conn, affected_keys)
            movements: list[PoolMovement] = []
            adjustments_out: list[dict] = []

            for mid, agent_id, ccy, dec, d_merch, d_plat, d_agent in planned:
                z = quantize_money(ZERO, dec)
                ref_id = f"{recalc_id}:{mid}"

                self.ledger_service.append_ledger_entry(
                    conn,
                    order_id=f"REB:{recalc_id}:{mid}",
                    entry_type="ADJUSTMENT",
                    period=resolved_period,
                    country=country,
                    currency=ccy,
                    decimals=dec,
                    store_id="",
                    merchant_id=mid,
                    agent_id=agent_id,
                    rider_id=None,
                    merchant_delta=d_merch,
                    platform_delta=d_plat,
                    agent_delta=d_agent,
                    rider_delta=z,
                    tax_delta=z,
                    customer_cash_delta=z,
                    occurred_at=recalc_ts,
                    occurred_at_raw=recalc_raw,
                    recorded_at=rec_ts,
                    recorded_at_raw=rec_raw,
                    explanation=f"Annual rebate & retroactive commission recalculation ({recalc_id}, year={year})",
                )

                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id=mid,
                        currency=ccy,
                        amount=d_merch,
                        ref_type="ANNUAL_REBATE_RECALC",
                        ref_id=ref_id,
                        occurred_at=recalc_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )
                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id="PLATFORM",
                        currency=ccy,
                        amount=d_plat,
                        ref_type="ANNUAL_REBATE_RECALC",
                        ref_id=ref_id,
                        occurred_at=recalc_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )
                if agent_id and d_agent != ZERO:
                    movements.extend(
                        self.ledger_service.plan_settled_delta(
                            entity_id=agent_id,
                            currency=ccy,
                            amount=d_agent,
                            ref_type="ANNUAL_REBATE_RECALC",
                            ref_id=ref_id,
                            occurred_at=recalc_ts,
                            recorded_at=rec_ts,
                            running_balances=running,
                        )
                    )

                conn.execute(
                    """
                    INSERT INTO rebate_merchant_adjustments(
                        recalc_id, country, year, merchant_id, currency,
                        delta_merchant_net, delta_platform_net, delta_agent_net,
                        resolved_period, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        recalc_id,
                        country,
                        year,
                        mid,
                        ccy,
                        fmt_money(d_merch, dec),
                        fmt_money(d_plat, dec),
                        fmt_money(d_agent, dec),
                        resolved_period,
                        rec_ts,
                    ),
                )
                adjustments_out.append(
                    {
                        "merchant_id": mid,
                        "currency": ccy,
                        "delta_merchant_net": fmt_money(d_merch, dec),
                        "delta_platform_net": fmt_money(d_plat, dec),
                        "delta_agent_net": fmt_money(d_agent, dec),
                    }
                )

            check_stage_fault("FAIL_MID_RECALC")

            if movements:
                self.ledger_service.apply_movements_batch(
                    conn, movements, preloaded_balances=running, already_updated_in_memory=True
                )

            conn.execute(
                """
                INSERT INTO rebate_recalculations(
                    recalc_id, country, year, resolved_period, adjustments_json,
                    recalculated_at, recalculated_at_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    recalc_id,
                    country,
                    year,
                    resolved_period,
                    json.dumps(adjustments_out, ensure_ascii=False),
                    recalc_ts,
                    recalc_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

        return 200, {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": resolved_period,
            "adjustments": adjustments_out,
        }

    # -------------------- #38 总部全量双时间线审计快照导出 --------------------

    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            nodes = self.org_service.load_org_snapshot(conn, as_of_ts=as_of_ts)
            if not self.org_service._is_hq_actor(actor_id, nodes):
                raise ForbiddenError(f"Only HQ may export audit snapshot (actor={actor_id})")

            # 一次性拉取币种小数位映射，避免循环查库
            ccy_dec_map: dict[str, int] = {}
            for r in conn.execute("SELECT settlement_currency, currency_decimals FROM rules ORDER BY id ASC").fetchall():
                ccy_dec_map[r["settlement_currency"]] = int(r["currency_decimals"])

            def _dec(ccy: str) -> int:
                if ccy in ccy_dec_map:
                    return ccy_dec_map[ccy]
                from money import default_currency_decimals
                return default_currency_decimals(ccy)

            # 1) Orders
            if as_of_ts is not None:
                ord_rows = conn.execute(
                    "SELECT * FROM orders WHERE created_recorded_at <= ? ORDER BY ordered_at ASC, order_id ASC",
                    (as_of_ts,),
                ).fetchall()
            else:
                ord_rows = conn.execute("SELECT * FROM orders ORDER BY ordered_at ASC, order_id ASC").fetchall()

            orders_out = []
            for o in ord_rows:
                settled_vis = o["settled_recorded_at"] is not None and (
                    as_of_ts is None or o["settled_recorded_at"] <= as_of_ts
                )
                if settled_vis:
                    st_val = o["status"]
                    if o["funds_stage"] == "RELEASED":
                        if o["released_recorded_at"] is None or as_of_ts is None or o["released_recorded_at"] <= as_of_ts:
                            fs_val = "RELEASED"
                        else:
                            fs_val = "PENDING"
                    else:
                        fs_val = o["funds_stage"]
                    ccy_val = o["settlement_currency"] or o["order_currency"]
                else:
                    st_val = "CREATED"
                    fs_val = "UNSETTLED"
                    ccy_val = o["order_currency"]
                orders_out.append(
                    {
                        "order_id": o["order_id"],
                        "country": o["country"],
                        "store_id": o["store_id"],
                        "status": st_val,
                        "funds_stage": fs_val,
                        "settlement_currency": ccy_val,
                    }
                )

            # 2) Ledger entries
            if as_of_ts is not None:
                le_rows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE recorded_at <= ? ORDER BY seq ASC", (as_of_ts,)
                ).fetchall()
            else:
                le_rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq ASC").fetchall()

            ledger_out = [
                {
                    "entry_id": e["entry_id"],
                    "order_id": e["order_id"],
                    "entry_type": e["entry_type"],
                    "country": e["country"],
                    "period": e["period"],
                    "currency": e["currency"],
                    "merchant_id": e["merchant_id"],
                    "agent_id": e["agent_id"],
                    "rider_id": e["rider_id"],
                    "merchant_delta": e["merchant_delta"],
                    "platform_delta": e["platform_delta"],
                    "agent_delta": e["agent_delta"],
                    "rider_delta": e["rider_delta"],
                    "tax_delta": e["tax_delta"],
                    "customer_cash_delta": e["customer_cash_delta"],
                    "occurred_at": e["occurred_at_raw"],
                    "recorded_at": e["recorded_at_raw"],
                }
                for e in le_rows
            ]

            # 3) Accounts (单条 SQL 聚合，零 N+1)
            accounts_out = []
            if as_of_ts is None:
                ab_rows = conn.execute(
                    "SELECT * FROM account_balances ORDER BY entity_id ASC, currency ASC"
                ).fetchall()
                for ab in ab_rows:
                    ccy = ab["currency"]
                    dec = _dec(ccy)
                    bals = {
                        "pending_balance": to_decimal(ab["pending_balance"]),
                        "settled_balance": to_decimal(ab["settled_balance"]),
                        "frozen_balance": to_decimal(ab["frozen_balance"]),
                        "debt_balance": to_decimal(ab["debt_balance"]),
                        "withdrawn_total": to_decimal(ab["withdrawn_total"]),
                        "pending_withdrawal": to_decimal(ab["pending_withdrawal"]),
                    }
                    avail = self.ledger_service.compute_available_balance(bals)
                    accounts_out.append(
                        {
                            "entity_id": ab["entity_id"],
                            "currency": ccy,
                            "pending_balance": fmt_money(bals["pending_balance"], dec),
                            "settled_balance": fmt_money(bals["settled_balance"], dec),
                            "frozen_balance": fmt_money(bals["frozen_balance"], dec),
                            "debt_balance": fmt_money(bals["debt_balance"], dec),
                            "withdrawn_total": fmt_money(bals["withdrawn_total"], dec),
                            "pending_withdrawal": fmt_money(bals["pending_withdrawal"], dec),
                            "available_balance": fmt_money(avail, dec),
                        }
                    )
            else:
                mov_rows = conn.execute(
                    "SELECT entity_id, currency, pool, delta FROM account_movements WHERE recorded_at <= ? ORDER BY id ASC",
                    (as_of_ts,),
                ).fetchall()
                acc_map: dict[tuple[str, str], dict[str, Decimal]] = {}
                for m in mov_rows:
                    key = (m["entity_id"], m["currency"])
                    bals = acc_map.setdefault(key, {col: ZERO for col in POOL_TO_COL.values()})
                    col = POOL_TO_COL.get(m["pool"])
                    if col:
                        bals[col] += to_decimal(m["delta"])
                for (eid, ccy), bals in sorted(acc_map.items()):
                    dec = _dec(ccy)
                    avail = self.ledger_service.compute_available_balance(bals)
                    accounts_out.append(
                        {
                            "entity_id": eid,
                            "currency": ccy,
                            "pending_balance": fmt_money(bals["pending_balance"], dec),
                            "settled_balance": fmt_money(bals["settled_balance"], dec),
                            "frozen_balance": fmt_money(bals["frozen_balance"], dec),
                            "debt_balance": fmt_money(bals["debt_balance"], dec),
                            "withdrawn_total": fmt_money(bals["withdrawn_total"], dec),
                            "pending_withdrawal": fmt_money(bals["pending_withdrawal"], dec),
                            "available_balance": fmt_money(avail, dec),
                        }
                    )

            # 4) Campaigns
            if as_of_ts is not None:
                camp_rows = conn.execute(
                    "SELECT * FROM campaigns WHERE recorded_at <= ? ORDER BY campaign_id ASC", (as_of_ts,)
                ).fetchall()
                ce_rows = conn.execute(
                    "SELECT campaign_id, delta FROM campaign_budget_events WHERE recorded_at <= ?", (as_of_ts,)
                ).fetchall()
                used_map: dict[str, Decimal] = {}
                for ce in ce_rows:
                    used_map[ce["campaign_id"]] = used_map.get(ce["campaign_id"], ZERO) + to_decimal(ce["delta"])
            else:
                camp_rows = conn.execute("SELECT * FROM campaigns ORDER BY campaign_id ASC").fetchall()
                used_map = None

            campaigns_out = []
            for c in camp_rows:
                dec = int(c["currency_decimals"])
                cap = to_decimal(c["budget_cap"])
                used = max(ZERO, used_map.get(c["campaign_id"], ZERO)) if used_map is not None else to_decimal(c["budget_used"])
                rem = max(ZERO, cap - used)
                campaigns_out.append(
                    {
                        "campaign_id": c["campaign_id"],
                        "currency": c["currency"],
                        "budget_cap": fmt_money(cap, dec),
                        "budget_used": fmt_money(used, dec),
                        "budget_remaining": fmt_money(rem, dec),
                    }
                )

            # 5) Closed periods
            if as_of_ts is not None:
                cp_rows = conn.execute(
                    "SELECT country, period, closed_at_raw FROM closed_periods WHERE closed_at <= ? ORDER BY country ASC, period ASC",
                    (as_of_ts,),
                ).fetchall()
            else:
                cp_rows = conn.execute(
                    "SELECT country, period, closed_at_raw FROM closed_periods ORDER BY country ASC, period ASC"
                ).fetchall()
            closed_out = [
                {"country": r["country"], "period": r["period"], "closed_at": r["closed_at_raw"]} for r in cp_rows
            ]

            # 6) Withdrawals
            if as_of_ts is not None:
                wd_rows = conn.execute(
                    "SELECT * FROM withdrawals WHERE recorded_at <= ? ORDER BY id ASC", (as_of_ts,)
                ).fetchall()
            else:
                wd_rows = conn.execute("SELECT * FROM withdrawals ORDER BY id ASC").fetchall()
            withdrawals_out = []
            for w in wd_rows:
                if as_of_ts is None:
                    w_st = w["status"]
                else:
                    if w["returned_recorded_at"] and w["returned_recorded_at"] <= as_of_ts:
                        w_st = "RETURNED"
                    elif w["reconciled_recorded_at"] and w["reconciled_recorded_at"] <= as_of_ts:
                        w_st = "RECONCILED"
                    else:
                        w_st = "PENDING"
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

            # 7) Bank statements
            if as_of_ts is not None:
                bs_rows = conn.execute(
                    "SELECT * FROM bank_statements WHERE recorded_at <= ? ORDER BY id ASC", (as_of_ts,)
                ).fetchall()
            else:
                bs_rows = conn.execute("SELECT * FROM bank_statements ORDER BY id ASC").fetchall()
            bank_stmts_out = []
            for b in bs_rows:
                if as_of_ts is None:
                    b_st = b["status"]
                else:
                    if b["status"] == "MATCHED" and b["matched_recorded_at"] and b["matched_recorded_at"] > as_of_ts:
                        b_st = "UNMATCHED"
                    else:
                        b_st = b["status"]
                bank_stmts_out.append(
                    {
                        "bank_txn_id": b["bank_txn_id"],
                        "entity_id": b["entity_id"],
                        "currency": b["currency"],
                        "paid_amount": b["paid_amount"],
                        "bank_fee": b["bank_fee"],
                        "status": b_st,
                    }
                )

            # 8) Pending out-of-order pool
            pending_ooo = []
            for pe in conn.execute(
                "SELECT order_id, event_type, event_id FROM pending_order_events WHERE consumed = 0 ORDER BY id ASC"
            ).fetchall():
                pending_ooo.append(
                    {"type": f"ORDER_{pe['event_type']}", "order_id": pe["order_id"], "event_id": pe["event_id"]}
                )
            for pr in conn.execute(
                "SELECT order_id, refund_id, event_id FROM pending_refund_events WHERE consumed = 0 ORDER BY id ASC"
            ).fetchall():
                pending_ooo.append(
                    {"type": "REFUND", "order_id": pr["order_id"], "refund_id": pr["refund_id"], "event_id": pr["event_id"]}
                )
            for b in bank_stmts_out:
                if b["status"] == "UNMATCHED":
                    pending_ooo.append({"type": "BANK_STATEMENT", "bank_txn_id": b["bank_txn_id"], "entity_id": b["entity_id"]})

            return 200, {
                "ok": True,
                "as_of": as_of_raw if as_of_raw else None,
                "orders": orders_out,
                "ledger_entries": ledger_out,
                "accounts": accounts_out,
                "campaigns": campaigns_out,
                "closed_periods": closed_out,
                "withdrawals": withdrawals_out,
                "bank_statements": bank_stmts_out,
                "pending_out_of_order": pending_ooo,
            }
