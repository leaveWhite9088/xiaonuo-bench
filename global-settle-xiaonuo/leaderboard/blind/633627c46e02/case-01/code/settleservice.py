# -*- coding: utf-8 -*-
"""结算域服务：担保期满释放（#10）、多资金池余额（#11）与订单账本解释（#12）。"""
from __future__ import annotations

import json
from decimal import Decimal

from db import DatabaseManager, get_actor_id
from errors import bad_request, forbidden, not_found
from money import ZERO, fmt, parse_dec
from orgservice import OrgService
from ruleservice import RuleService
from timeutil import plus_days, ts
import ledger


class SettleService:
    def __init__(self, dbm: DatabaseManager, org: OrgService, rules: RuleService) -> None:
        self.dbm = dbm
        self.org = org
        self.rules = rules

    # ---------------- #10 担保期满待结算资金释放 ----------------
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = payload.get("release_id")
        country = payload.get("country")
        release_until = payload.get("release_until")
        recorded_at = payload.get("recorded_at")
        if not release_id:
            raise bad_request("MISSING_FIELD", "missing field: release_id")
        if not country:
            raise bad_request("MISSING_FIELD", "missing field: country")
        if not release_until or ts(release_until) is None:
            raise bad_request("INVALID_RELEASE_UNTIL", "release_until must be a valid ISO datetime")

        with self.dbm.transaction() as conn:
            row = conn.execute(
                "SELECT result_json FROM processed_events WHERE event_id = ?", (release_id,)
            ).fetchone()
            if row is not None:
                stored = json.loads(row["result_json"])
                stored["duplicate"] = True
                return 200, stored

            from db import check_stage_fault
            check_stage_fault("FAIL_MID_RELEASE")

            until = ts(release_until)
            pendings = conn.execute(
                """SELECT order_id, completed_at, cancelled_at, settlement_delay_days
                   FROM orders WHERE country = ? AND funds_stage = 'PENDING'""",
                (country,),
            ).fetchall()
            released: list[str] = []
            for row2 in pendings:
                business_at = ts(row2["completed_at"] or row2["cancelled_at"] or "")
                delay = int(row2["settlement_delay_days"] or 0)
                if business_at is None or plus_days(business_at, delay) > until:
                    continue
                order_id = row2["order_id"]
                ledger.release_order_funds(conn, order_id, release_id, recorded_at)
                conn.execute(
                    "UPDATE orders SET funds_stage = 'RELEASED' WHERE order_id = ?", (order_id,)
                )
                released.append(order_id)

            result = {"ok": True, "release_id": release_id,
                      "released_orders_count": len(released)}
            conn.execute(
                """INSERT INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
                   VALUES (?, 'RELEASE', NULL, ?, ?)""",
                (release_id, json.dumps(result, ensure_ascii=False), recorded_at),
            )
        return 200, result

    # ---------------- #11 实体多资金池账户查询 ----------------
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        currency = query.get("currency")
        as_of = query.get("as_of")
        if not currency:
            raise bad_request("MISSING_CURRENCY", "query parameter currency is required")

        with self.dbm.transaction(immediate=False) as conn:
            decimals = self._decimals_for(conn, entity_id, currency)
            known = self._entity_exists(conn, entity_id)
            if not known:
                raise not_found("ENTITY_NOT_FOUND")
            self._ensure_readable(conn, entity_id)

            if as_of:
                pools = self._pools_as_of(conn, entity_id, currency, as_of)
            else:
                row = conn.execute(
                    "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
                    (entity_id, currency),
                ).fetchone()
                pools = {p: parse_dec(row[p], p) if row and row[p] is not None else ZERO
                         for p in ("pending", "settled", "frozen", "debt",
                                   "withdrawn", "pending_withdrawal")}
            available = pools["settled"] - pools["frozen"] - pools["pending_withdrawal"]
            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": currency,
                "as_of": as_of,
                "pending_balance": fmt(pools["pending"], decimals),
                "settled_balance": fmt(pools["settled"], decimals),
                "frozen_balance": fmt(pools["frozen"], decimals),
                "debt_balance": fmt(pools["debt"], decimals),
                "withdrawn_total": fmt(pools["withdrawn"], decimals),
                "pending_withdrawal": fmt(pools["pending_withdrawal"], decimals),
                "available_balance": fmt(available, decimals),
            }

    # ---------------- #12 单笔订单拆解与账本解释 ----------------
    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.dbm.transaction(immediate=False) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                raise not_found("ORDER_NOT_FOUND")

            # 越权裁定：当前归属链或下单时点归属链任一包含 actor 即放行（含骑手本人及其代理）
            chains = [self.org.ancestor_chain(conn, order["store_id"])]
            if order["merchant_id_at"]:
                chains.append(self.org.ancestor_chain(conn, order["merchant_id_at"]))
            actor = get_actor_id()
            if actor != "HQ" and all(actor not in c for c in chains):
                if actor != order["rider_id"]:
                    raise forbidden()

            splits = json.loads(order["splits_json"] or "null")
            tax_breakdown = json.loads(order["tax_breakdown_json"] or "{}")
            decimals = order["currency_decimals"] or 2
            fx_used = order["fx_rate"] if order["fx_rate"] else "1.0000"

            cur_merchant, cur_agent = self.org.store_owners_at(conn, order["store_id"], None)

            entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq", (order_id,)
            ).fetchall()
            # 剩余净额视图：初始结算 ± 后续退款/补贴等全部分录累计（退满 100% 即精确归零）
            if entries:
                party = {"merchant": ZERO, "platform": ZERO, "agent": ZERO,
                         "rider": ZERO, "tax": ZERO}
                cash = ZERO
                for e in entries:
                    party["merchant"] += parse_dec(e["merchant_delta"] or "0", "m")
                    party["platform"] += parse_dec(e["platform_delta"] or "0", "p")
                    party["agent"] += parse_dec(e["agent_delta"] or "0", "a")
                    party["rider"] += parse_dec(e["rider_delta"] or "0", "r")
                    party["tax"] += parse_dec(e["tax_delta"] or "0", "t")
                    cash += parse_dec(e["customer_cash_delta"] or "0", "c")
                splits = {
                    "customer_paid": fmt(cash, decimals),
                    "merchant_net": fmt(party["merchant"], decimals),
                    "platform_net": fmt(party["platform"], decimals),
                    "agent_net": fmt(party["agent"], decimals),
                    "rider_net": fmt(party["rider"], decimals),
                    "tax_amount": fmt(party["tax"], decimals),
                }
            ledger_view = [{
                "entry_id": e["entry_id"],
                "order_id": e["order_id"],
                "entry_type": e["entry_type"],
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
                "occurred_at": e["occurred_at"],
                "recorded_at": e["recorded_at"],
                "explanation": e["explanation"],
            } for e in entries]

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": order["status"],
                "funds_stage": order["funds_stage"],
                "as_of": as_of,
                "settlement_currency": order["settlement_currency"],
                "fx_rate_used": fx_used,
                "rule_id_used": order["rule_id_used"],
                "attribution": {
                    "store_id": order["store_id"],
                    "merchant_id_at_occurrence": order["merchant_id_at"],
                    "agent_id_at_occurrence": order["agent_id_at"],
                    "current_merchant_id": cur_merchant or order["merchant_id_at"],
                    "current_agent_id": cur_agent or order["agent_id_at"],
                },
                "tax_breakdown": tax_breakdown,
                "net_splits": splits,
                "ledger_entries": ledger_view,
            }

    # ---------------- 辅助 ----------------
    def _decimals_for(self, conn, entity_id: str, currency: str) -> int:
        state = self.org.node_state(conn, entity_id)
        country = state["country"] if state else None
        if country:
            rule = self.rules.find_active(conn, country, at=None)
            if rule and rule["settlement_currency"] == currency:
                return rule["currency_decimals"]
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2

    def _entity_exists(self, conn, entity_id: str) -> bool:
        if self.org.node_state(conn, entity_id) is not None:
            return True
        if conn.execute("SELECT 1 FROM rider_events WHERE rider_id = ? LIMIT 1", (entity_id,)).fetchone():
            return True
        return conn.execute(
            "SELECT 1 FROM accounts WHERE entity_id = ? LIMIT 1", (entity_id,)
        ).fetchone() is not None

    def _ensure_readable(self, conn, entity_id: str) -> None:
        actor = get_actor_id()
        if actor == "HQ":
            return
        if actor == entity_id:
            return
        chain = self.org.ancestor_chain(conn, entity_id)
        if actor in chain:
            return
        rider = conn.execute(
            "SELECT agent_id FROM rider_events WHERE rider_id = ? ORDER BY seq DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if rider and rider["agent_id"]:
            if actor == rider["agent_id"]:
                return
            if actor in self.org.ancestor_chain(conn, rider["agent_id"]):
                return
        raise forbidden()

    @staticmethod
    def _pools_as_of(conn, entity_id: str, currency: str, as_of: str) -> dict[str, Decimal]:
        cutoff = ts(as_of)
        pools = {p: ZERO for p in ("pending", "settled", "frozen", "debt", "withdrawn", "pending_withdrawal")}
        rows = conn.execute(
            "SELECT pool, delta, recorded_at FROM account_movements WHERE entity_id = ? AND currency = ?",
            (entity_id, currency),
        ).fetchall()
        for row in rows:
            rat = ts(row["recorded_at"] or "")
            if cutoff is not None and (rat is None or rat > cutoff):
                continue
            pools[row["pool"]] += parse_dec(row["delta"], "delta")
        return pools
