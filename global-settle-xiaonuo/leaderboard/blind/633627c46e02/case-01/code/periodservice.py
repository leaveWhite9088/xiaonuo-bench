# -*- coding: utf-8 -*-
"""会计期间域服务（#35–#37）：守恒校验封账、期间状态查询与年度返点跨期追溯重算。

封账铁律：关账前逐分录校验五方守恒（m+p+a+r+t == customer_cash，分毫不差）；
已关账期间经由 ledger.resolve_open_period 自动顺延，任何迟到的钱都落不进封账月。
年度返点：全年有效净成交额匹配最高达标档，由平台返还商家；目标落账月由系统自行
推导为最早未关账期间（响应 resolved_period），重复执行不重复记账。
"""
from __future__ import annotations

import json
from decimal import Decimal

from db import DatabaseManager, check_stage_fault
from errors import bad_request, conflict, not_found
from money import ZERO, dec_str, fmt, parse_dec, q
from timeutil import ts
import calc
import ledger


class PeriodService:
    def __init__(self, dbm: DatabaseManager, rules, org) -> None:
        self.dbm = dbm
        self.rules = rules
        self.org = org

    # ---------------- #35 会计期间守恒校验与封账 ----------------
    def close_period(self, payload: dict) -> tuple[int, dict]:
        country = payload.get("country")
        period = payload.get("period")
        closed_at = payload.get("closed_at")
        if not country or not period:
            raise bad_request("MISSING_FIELD", "country and period are required")

        with self.dbm.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM closed_periods WHERE country = ? AND period = ?", (country, period)
            ).fetchone()
            rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE country = ? AND period = ?", (country, period)
            ).fetchall()
            if existing is not None:
                return 200, {"ok": True, "country": country, "period": period, "closed": True,
                             "entry_count": len(rows), "closed_at": existing["closed_at"],
                             "duplicate": True}
            for row in rows:
                total = sum(parse_dec(row[k] or "0", k) for k in
                            ("merchant_delta", "platform_delta", "agent_delta",
                             "rider_delta", "tax_delta"))
                cash = parse_dec(row["customer_cash_delta"] or "0", "c")
                if total != cash:
                    raise conflict("CONSERVATION_VIOLATION",
                                   f"entry {row['entry_id']} violates five-party conservation: "
                                   f"{dec_str(total)} != {dec_str(cash)}")
            conn.execute(
                "INSERT INTO closed_periods(country, period, closed_at) VALUES (?, ?, ?)",
                (country, period, closed_at),
            )
        return 200, {"ok": True, "country": country, "period": period, "closed": True,
                     "entry_count": len(rows)}

    # ---------------- #36 查询国家各会计期间状态 ----------------
    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        country = query.get("country")
        if not country:
            raise bad_request("MISSING_COUNTRY", "query parameter country is required")
        with self.dbm.transaction(immediate=False) as conn:
            closed = {r["period"]: r["closed_at"] for r in conn.execute(
                "SELECT * FROM closed_periods WHERE country = ?", (country,)).fetchall()}
            counts: dict[str, int] = {}
            for row in conn.execute(
                    "SELECT period, COUNT(*) AS n FROM ledger_entries "
                    "WHERE country = ? AND period IS NOT NULL GROUP BY period", (country,)).fetchall():
                counts[row["period"]] = int(row["n"])
            periods = sorted(set(counts) | set(closed))
            return 200, {"ok": True, "country": country,
                         "periods": [{"period": p, "closed": p in closed,
                                      "closed_at": closed.get(p), "entry_count": counts.get(p, 0)}
                                     for p in periods]}

    # ---------------- #37 年度返点与累进佣金跨期追溯重算 ----------------
    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        recalc_id = payload.get("recalc_id")
        country = payload.get("country")
        year = payload.get("year")
        recalculated_at = payload.get("recalculated_at")
        if not recalc_id or not country:
            raise bad_request("MISSING_FIELD", "recalc_id and country are required")
        try:
            year = int(year)
        except (TypeError, ValueError):
            raise bad_request("INVALID_YEAR", "year must be an integer")

        with self.dbm.transaction() as conn:
            dup = conn.execute(
                "SELECT result_json FROM processed_events WHERE event_id = ?", (str(recalc_id),)
            ).fetchone()
            if dup is not None:
                body = json.loads(dup["result_json"])
                body["duplicate"] = True
                return 200, body

            check_stage_fault("FAIL_MID_REBATE")
            # 目标落账月：自行推导为最早未关账期间
            natural = f"{year}-12"
            if recalculated_at and recalculated_at[:7] > natural:
                natural = recalculated_at[:7]
            resolved = ledger.resolve_open_period(conn, country, natural, recalculated_at)

            rule = self.rules.find_active(conn, country, at=recalculated_at)
            if rule is None:
                rule = self.rules.find_active(conn, country, at=None)
            if rule is None:
                raise not_found("RULE_NOT_FOUND", f"no rule for country {country}")

            merchants = self._year_merchants(conn, country, year)
            adjustments = []
            for merchant_id in merchants:
                months = [f"{year}-{m:02d}" for m in range(1, 13)]
                orders = conn.execute(
                    """SELECT order_id, store_id, period, COALESCE(effective_gmv, gmv_net) AS gmv,
                              plat_commission, agent_commission
                       FROM orders WHERE country = ? AND merchant_id_at = ? AND period IN (
                           SELECT period FROM orders WHERE merchant_id_at = ?)""",
                    (country, merchant_id, merchant_id),
                ).fetchall()
                my_orders = [o for o in orders if o["period"] in months]
                annual_gmv = sum((parse_dec(o["gmv"] or "0", "gmv") for o in my_orders), ZERO)

                # 最新规则 + 最新协议覆盖重算各月超额累进
                should_plat = should_agent = ZERO
                for month in months:
                    month_gmv = sum((parse_dec(o["gmv"] or "0", "g") for o in my_orders
                                     if o["period"] == month), ZERO)
                    if month_gmv == 0:
                        continue
                    override = self.rules.resolve_effective(
                        conn, country, self._store_of_first(conn, my_orders, month), merchant_id,
                        recalculated_at)
                    tiers = (override or rule)["commission_tiers"]
                    p, a = calc.progressive_commission(ZERO, month_gmv, tiers,
                                                       (override or rule)["currency_decimals"])
                    should_plat += p
                    should_agent += a
                paid_plat = sum((parse_dec(o["plat_commission"] or "0", "p") for o in my_orders), ZERO)
                paid_agent = sum((parse_dec(o["agent_commission"] or "0", "a") for o in my_orders), ZERO)
                # 月度阶梯清算（#25）已入账的调整量并入基准，避免两套重算互相重复记账
                for br in conn.execute(
                        "SELECT applied_plat, applied_agent FROM bracket_state WHERE merchant_id = ?",
                        (merchant_id,)).fetchall():
                    paid_plat += parse_dec(br["applied_plat"] or "0", "p")
                    paid_agent += parse_dec(br["applied_agent"] or "0", "a")

                # 年度返点：全年有效净成交额匹配最高达标档，平台返还商家
                rebate = ZERO
                for tier in sorted(rule["annual_rebate_tiers"], key=lambda t: t["min_annual_gmv"]):
                    if annual_gmv >= tier["min_annual_gmv"]:
                        rebate = q(annual_gmv * tier["rebate_rate"], rule["currency_decimals"])

                st = conn.execute(
                    "SELECT * FROM rebate_state WHERE merchant_id = ? AND year = ?",
                    (merchant_id, year),
                ).fetchone()
                # applied_* 为"历次重算累计已入账的平台/代理净调整"，重算收敛于目标净额
                prev_p = parse_dec(st["applied_plat"], "p") if st else ZERO
                prev_a = parse_dec(st["applied_agent"], "a") if st else ZERO

                # 平台年度目标净留存 = 应收累进佣金 - 返点；delta = 目标 - 已收 - 历史调整
                delta_p = q((should_plat - rebate) - paid_plat - prev_p, rule["currency_decimals"])
                delta_a = q(should_agent - paid_agent - prev_a, rule["currency_decimals"])
                if delta_p == 0 and delta_a == 0:
                    continue
                delta_m = -(delta_p + delta_a)
                currency = rule["settlement_currency"]

                ledger.append_entry(
                    conn, order_id=str(recalc_id), entry_type="ADJUSTMENT",
                    period=resolved, currency=currency, merchant_id=merchant_id,
                    agent_id=self._agent_of(conn, merchant_id), rider_id=None,
                    deltas={"merchant": delta_m, "platform": delta_p, "agent": delta_a,
                            "rider": ZERO, "tax": ZERO},
                    customer_cash=ZERO, occurred_at=recalculated_at,
                    recorded_at=recalculated_at,
                    explanation=f"Annual rebate & commission recalc year={year} "
                                f"gmv={dec_str(annual_gmv)} rebate={dec_str(rebate)}",
                    country=country,
                )
                if delta_m < 0:
                    ledger.take_from_entity(conn, merchant_id, currency, -delta_m,
                                            ref_kind="REBATE_ADJUST", ref_id=str(recalc_id),
                                            recorded_at=recalculated_at)
                elif delta_m > 0:
                    ledger.credit_settled(conn, merchant_id, currency, delta_m,
                                          ref_kind="REBATE_ADJUST", ref_id=str(recalc_id),
                                          recorded_at=recalculated_at)
                if delta_a < 0:
                    agent_id = self._agent_of(conn, merchant_id)
                    if agent_id:
                        ledger.take_from_entity(conn, agent_id, currency, -delta_a,
                                                ref_kind="REBATE_ADJUST", ref_id=str(recalc_id),
                                                recorded_at=recalculated_at)
                elif delta_a > 0:
                    agent_id = self._agent_of(conn, merchant_id)
                    if agent_id:
                        ledger.credit_settled(conn, agent_id, currency, delta_a,
                                              ref_kind="REBATE_ADJUST", ref_id=str(recalc_id),
                                              recorded_at=recalculated_at)

                conn.execute(
                    """INSERT OR REPLACE INTO rebate_state
                       (merchant_id, year, applied_plat, applied_agent, applied_rebate)
                       VALUES (?, ?, ?, ?, ?)""",
                    (merchant_id, year, dec_str(prev_p + delta_p), dec_str(prev_a + delta_a),
                     dec_str(rebate)),
                )
                adjustments.append({
                    "merchant_id": merchant_id, "currency": currency,
                    "delta_merchant_net": fmt(delta_m, rule["currency_decimals"]),
                    "delta_platform_net": fmt(delta_p, rule["currency_decimals"]),
                    "delta_agent_net": fmt(delta_a, rule["currency_decimals"]),
                })

            result = {"ok": True, "recalc_id": str(recalc_id), "resolved_period": resolved,
                      "adjustments": adjustments}
            conn.execute(
                """INSERT INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
                   VALUES (?, 'REBATE', NULL, ?, ?)""",
                (str(recalc_id), json.dumps(result, ensure_ascii=False), recalculated_at),
            )
        return 200, result

    # ---------------- 辅助：年度商家寻址（含过户归属） ----------------
    def _year_merchants(self, conn, country: str, year: int) -> list[str]:
        merchants = set()
        for row in conn.execute(
                """SELECT DISTINCT merchant_id_at FROM orders
                   WHERE country = ? AND period LIKE ? AND merchant_id_at IS NOT NULL""",
                (country, f"{year}-%")).fetchall():
            merchants.add(row["merchant_id_at"])
        # ASSUME 过户：门店全年订单整体并入新商家核算
        for tr in conn.execute(
                "SELECT * FROM store_transfers WHERE transfer_mode = 'ASSUME_LIABILITIES'"
        ).fetchall():
            for row in conn.execute(
                    """SELECT DISTINCT merchant_id_at FROM orders
                       WHERE store_id = ? AND period LIKE ? AND merchant_id_at IS NOT NULL""",
                    (tr["store_id"], f"{year}-%")).fetchall():
                if row["merchant_id_at"] != tr["new_merchant_id"]:
                    merchants.discard(row["merchant_id_at"])
                    merchants.add(tr["new_merchant_id"])
        return sorted(merchants)

    @staticmethod
    def _store_of_first(conn, orders, month: str):
        for o in orders:
            if o["period"] == month and o["store_id"]:
                return o["store_id"]
        return None

    def _agent_of(self, conn, merchant_id: str) -> str | None:
        chain = self.org.ancestor_chain(conn, merchant_id)
        for nid in chain[1:]:
            state = self.org.node_state(conn, nid)
            if state and state["node_type"] == "AGENT":
                return nid
        return None
