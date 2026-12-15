# -*- coding: utf-8 -*-
"""查询读模型：单笔订单拆解与账本解释（#12）、实体多资金池余额（#11）。

as_of 是“知晓时间”切片：只看 recorded_at <= as_of 的事件与分录，资金阶段也按当时的 released_at 判定。
net_splits 是订单的**当前净额**（结算 + 退款 + 各类调整分录的累计），退款退满 100% 时五方恰好归零。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core.errors import bad_request, not_found
from db import get_actor_id
from domain import pricing
from domain.order import EVENT_CREATE, EVENT_STATUS, STATUS_CREATED, parse_create_payload
from domain.org import TYPE_AGENT, TYPE_MERCHANT
from domain.parties import PARTIES
from domain.rules import Rule
from domain.splits import OUTPUT_KEYS, FiveWaySplit
from services import access
from services.accounts import AccountService
from services.ledger import STAGE_PENDING, STAGE_RELEASED
from services.ledger_view import entry_json
from services.orgs import OrgService
from services.order_repo import load_events, load_order
from services.refunds import RefundService
from services.riders import RiderService
from services.rules import RuleService

STAGE_UNSETTLED = "UNSETTLED"    # 订单尚未完单/取消，没有资金流动


class QueryService:
    def __init__(
        self, orgs: OrgService, riders: RiderService, rules: RuleService, accounts: AccountService, refunds: RefundService,
    ) -> None:
        self.orgs = orgs
        self.riders = riders
        self.rules = rules
        self.accounts = accounts
        self.refunds = refunds

    # -------------------- #12 单笔订单拆解与账本解释 --------------------
    def explain(self, conn: sqlite3.Connection, order_id: str, as_of: dt.datetime | None) -> dict:
        actor = get_actor_id()
        order = load_order(conn, order_id)
        if order is None:
            raise not_found("ORDER_NOT_FOUND", f"订单 {order_id} 不存在")      # 不存在 404 先于越权 403
        access.ensure_order_visible(conn, self.orgs, actor, order)

        rule = self.rules.by_seq(conn, order["rule_seq"])
        decimals = rule.currency_decimals
        as_of_key = tu.key(as_of) if as_of is not None else None

        events = load_events(conn, order_id, as_of_key=as_of_key)
        if as_of_key is not None and not any(event["event_type"] == EVENT_CREATE for event in events):
            raise not_found("ORDER_NOT_FOUND", f"{tu.fmt(as_of)} 时点尚未知晓订单 {order_id}")
        status = STATUS_CREATED
        for event in events:
            if event["event_type"] in EVENT_STATUS and event["response"]:
                status = EVENT_STATUS[event["event_type"]]

        settlement = conn.execute("SELECT * FROM settlements WHERE order_id=?", (order_id,)).fetchone()
        if settlement is not None and as_of_key is not None and settlement["recorded_at"] > as_of_key:
            settlement = None
        detail = json.loads(settlement["detail"]) if settlement is not None else None

        sql = "SELECT * FROM ledger_entries WHERE order_id=?"
        args: list[str] = [order_id]
        if as_of_key is not None:
            sql += " AND recorded_at<=?"
            args.append(as_of_key)
        rows = conn.execute(sql + " ORDER BY seq", args).fetchall()
        ledger = [entry_json(row, as_of_key) for row in rows]
        if settlement is None:
            funds_stage = STAGE_UNSETTLED
        elif ledger and all(entry["funds_stage"] == STAGE_RELEASED for entry in ledger):
            funds_stage = STAGE_RELEASED
        else:
            funds_stage = STAGE_PENDING

        # 当前净额 = 全部分录的累计（结算 + 退款 + 骑手补贴调整等）
        totals = dict.fromkeys(PARTIES, Decimal(0))
        cash = Decimal(0)
        for row in rows:
            for party in PARTIES:
                totals[party] += Decimal(row[f"{party}_delta"])
            cash += Decimal(row["customer_cash_delta"])
        net_splits = (
            {key: m.fmt_money(cash if party == "customer_paid" else totals[party], decimals)
             for key, party in OUTPUT_KEYS}
            if rows else FiveWaySplit.zero_json(decimals)
        )

        # 归属：发生时的商家/代理固化在订单上；当前归属按组织树现值（或 as_of 时点认知）重新解析
        chain = self.orgs.lineage(conn, order["store_id"], as_of=as_of)
        current_merchant = next((node.node_id for node in chain if node.node_type == TYPE_MERCHANT), None)
        current_agent = next((node.node_id for node in chain if node.node_type == TYPE_AGENT), None)

        return {
            "ok": True,
            "order_id": order_id,
            "status": status,
            "funds_stage": funds_stage,
            "as_of": None if as_of is None else tu.fmt(as_of),
            "settlement_currency": order["currency"],
            "fx_rate_used": m.fmt_rate(Decimal(order["fx_rate"])),
            "rule_id_used": rule.rule_id,
            "attribution": {
                "store_id": order["store_id"],
                "merchant_id_at_occurrence": order["merchant_id"],
                "agent_id_at_occurrence": order["agent_id"],
                "current_merchant_id": current_merchant,
                "current_agent_id": current_agent,
            },
            "tax_breakdown": self._tax_breakdown(conn, order, rule, settlement, as_of_key),
            "net_splits": net_splits,
            "ledger_entries": ledger,
        }

    def _tax_breakdown(self, conn, order: sqlite3.Row, rule: Rule, settlement: sqlite3.Row | None,
                       as_of_key: str | None) -> dict[str, str]:
        """按品类的剩余税额（与 net_splits.tax_amount 对得上）。"""
        if settlement is not None:
            by_category = self.refunds.remaining_tax_by_category(conn, order, settlement, as_of_key)
            return {key: m.fmt_money(value, rule.currency_decimals) for key, value in by_category.items()}
        # 订单尚未结算时，按下单金额给出应计税拆分，便于对账
        money = pricing.to_settlement_money(
            parse_create_payload(json.loads(order["payload"])), rule, Decimal(order["fx_rate"])
        )
        return {
            category: m.fmt_money(tax, money.decimals)
            for category, tax in pricing.build_goods(money, rule).by_category().items()
        }

    # -------------------- #11 实体多资金池账户查询 --------------------
    def balance(
        self, conn: sqlite3.Connection, entity_id: str, currency: str | None, as_of: dt.datetime | None,
    ) -> dict:
        actor = get_actor_id()
        if not access.is_hq(conn, self.orgs, actor) and actor != entity_id:
            access.ensure_entity_visible(conn, self.orgs, self.riders, actor, entity_id)

        currency = (currency or "").strip().upper() or None
        if currency is None:
            options = self.accounts.currencies_of(conn, entity_id)
            if len(options) != 1:
                raise bad_request("INVALID_REQUEST", "该实体没有唯一的资金币种，必须显式指定 currency")
            currency = options[0]

        balances = (
            self.accounts.as_of(conn, entity_id, currency, as_of) if as_of is not None
            else self.accounts.current(conn, entity_id, currency)
        )
        return {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": None if as_of is None else tu.fmt(as_of),
            **balances.to_json(self.rules.decimals_for(conn, currency)),
        }
