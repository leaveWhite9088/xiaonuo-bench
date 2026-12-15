# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算（#25）：退单跌破门槛后的全月佣金重算与多退少补。

算法：按该月最终真实有效净成交额（退款后）重算超额累进佣金，
与账本已收佣金（含退款回冲与前次回补）求差，生成幂等 ADJUSTMENT 分录，
商家 + 平台 + 代理三方差额之和严格为 0。
"""
from __future__ import annotations

import json

from db import DatabaseManager, check_stage_fault
from errors import bad_request
from money import ZERO, dec_str, fmt, parse_dec, q
import calc
import ledger


class BracketService:
    def __init__(self, dbm: DatabaseManager, rules, org) -> None:
        self.dbm = dbm
        self.rules = rules
        self.org = org

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        settlement_id = payload.get("settlement_id")
        country = payload.get("country")
        period = payload.get("period")
        settled_at = payload.get("settled_at")
        recorded_at = payload.get("recorded_at")
        if not settlement_id or not country or not period:
            raise bad_request("MISSING_FIELD", "settlement_id, country and period are required")

        with self.dbm.transaction() as conn:
            dup = conn.execute(
                "SELECT result_json FROM processed_events WHERE event_id = ?", (str(settlement_id),)
            ).fetchone()
            if dup is not None:
                body = json.loads(dup["result_json"])
                body["duplicate"] = True
                return 200, body

            check_stage_fault("FAIL_MID_BRACKET")
            merchants = [r["merchant_id_at"] for r in conn.execute(
                """SELECT DISTINCT merchant_id_at FROM orders
                   WHERE country = ? AND period = ? AND merchant_id_at IS NOT NULL
                     AND status IN ('COMPLETED', 'CANCELLED')""",
                (country, period),
            ).fetchall()]

            adjustments = []
            for merchant_id in merchants:
                rows = conn.execute(
                    """SELECT COALESCE(effective_gmv, gmv_net) AS gmv, plat_commission, agent_commission
                       FROM orders
                       WHERE merchant_id_at = ? AND period = ?
                         AND status IN ('COMPLETED', 'CANCELLED')""",
                    (merchant_id, period),
                ).fetchall()
                final_gmv = sum((parse_dec(r["gmv"] or "0", "gmv") for r in rows), ZERO)
                paid_plat = sum((parse_dec(r["plat_commission"] or "0", "p") for r in rows), ZERO)
                paid_agent = sum((parse_dec(r["agent_commission"] or "0", "a") for r in rows), ZERO)

                rule = self.rules.find_active(conn, country, at=settled_at)
                if rule is None:
                    rule = self.rules.find_active(conn, country, at=None)
                if rule is None:
                    continue
                override = self.rules.resolve_effective(conn, country, None, merchant_id, settled_at)
                tiers = (override or rule)["commission_tiers"]
                decimals = (override or rule)["currency_decimals"]
                currency = (override or rule)["settlement_currency"]
                should_plat, should_agent = calc.progressive_commission(
                    ZERO, final_gmv, tiers, decimals)

                st = conn.execute(
                    "SELECT * FROM bracket_state WHERE merchant_id = ? AND period = ?",
                    (merchant_id, period),
                ).fetchone()
                prev_p = parse_dec(st["applied_plat"], "p") if st else ZERO
                prev_a = parse_dec(st["applied_agent"], "a") if st else ZERO

                delta_p = q(should_plat - paid_plat - prev_p, decimals)
                delta_a = q(should_agent - paid_agent - prev_a, decimals)
                if delta_p == 0 and delta_a == 0:
                    continue
                delta_m = -(delta_p + delta_a)

                ledger.append_entry(
                    conn, order_id=str(settlement_id), entry_type="ADJUSTMENT",
                    period=period, currency=currency, country=country, merchant_id=merchant_id,
                    agent_id=self._agent_of(conn, merchant_id), rider_id=None,
                    deltas={"merchant": delta_m, "platform": delta_p, "agent": delta_a,
                            "rider": ZERO, "tax": ZERO},
                    customer_cash=ZERO, occurred_at=settled_at, recorded_at=recorded_at,
                    explanation=f"Monthly progressive bracket settlement gmv={dec_str(final_gmv)}",
                )
                if delta_m < 0:
                    ledger.take_from_entity(conn, merchant_id, currency, -delta_m,
                                            ref_kind="BRACKET_ADJUST", ref_id=str(settlement_id),
                                            recorded_at=recorded_at)
                elif delta_m > 0:
                    ledger.credit_settled(conn, merchant_id, currency, delta_m,
                                          ref_kind="BRACKET_ADJUST", ref_id=str(settlement_id),
                                          recorded_at=recorded_at)
                if delta_a < 0:
                    agent_id = self._agent_of(conn, merchant_id)
                    if agent_id:
                        ledger.take_from_entity(conn, agent_id, currency, -delta_a,
                                                ref_kind="BRACKET_ADJUST", ref_id=str(settlement_id),
                                                recorded_at=recorded_at)
                elif delta_a > 0:
                    agent_id = self._agent_of(conn, merchant_id)
                    if agent_id:
                        ledger.credit_settled(conn, agent_id, currency, delta_a,
                                              ref_kind="BRACKET_ADJUST", ref_id=str(settlement_id),
                                              recorded_at=recorded_at)

                conn.execute(
                    """INSERT OR REPLACE INTO bracket_state(merchant_id, period, applied_plat, applied_agent)
                       VALUES (?, ?, ?, ?)""",
                    (merchant_id, period,
                     dec_str(prev_p + delta_p), dec_str(prev_a + delta_a)),
                )
                adjustments.append({
                    "merchant_id": merchant_id, "currency": currency,
                    "delta_merchant_net": fmt(delta_m, decimals),
                    "delta_platform_net": fmt(delta_p, decimals),
                    "delta_agent_net": fmt(delta_a, decimals),
                })

            result = {"ok": True, "settlement_id": str(settlement_id), "period": period,
                      "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}
            conn.execute(
                """INSERT INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
                   VALUES (?, 'BRACKET', NULL, ?, ?)""",
                (str(settlement_id), json.dumps(result, ensure_ascii=False), recorded_at),
            )
        return 200, result

    def _agent_of(self, conn, merchant_id: str) -> str | None:
        chain = self.org.ancestor_chain(conn, merchant_id)
        for nid in chain[1:]:
            state = self.org.node_state(conn, nid)
            if state and state["node_type"] == "AGENT":
                return nid
        return None
