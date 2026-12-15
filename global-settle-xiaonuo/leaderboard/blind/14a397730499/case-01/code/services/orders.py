# -*- coding: utf-8 -*-
"""订单生命周期服务：create / complete / cancel 三类事件的幂等入流与乱序汇合。

事件流口径（order_events 是事实源，orders 是派生状态）：
- 同一 (order_id, event_id) 只入流一次；重放返回首次结果并标记 duplicate=true。
- 同一 order_id 的重复 create：业务内容一致视为幂等重放，内容不同 409。
- 终态事件（complete / cancel）先于 create 到达时只暂存（202 PENDING_CREATE），create 到达后自动汇合结算；
  一个订单只接受一种终态，另一种终态事件一律 409。
- 完单落账后，先前暂存的售后退款（见 refunds.py）自动依序回冲；全额无责取消则退回已核销的券与活动预算。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core.errors import ApiError, bad_request, conflict
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain import pricing
from domain.coupons import CouponAllocation, CouponSpec
from domain.order import (
    EVENT_COMPLETE, EVENT_CREATE, RIVAL_EVENT, STATUS_CREATED, STATUS_COMPLETED, STATUS_PENDING_CREATE,
    TERMINAL_EVENTS, parse_cancel_payload, parse_complete_payload, parse_create_payload,
)
from domain.org import STORE_ACTIVE, TYPE_AGENT, TYPE_MERCHANT, TYPE_STORE
from domain.pricing import OrderMoney, line_discounts
from domain.rules import Rule
from services.campaigns import CampaignService
from services.contracts import Contract, ContractService
from services.fx import FxService
from services.orgs import OrgService
from services.order_repo import load_events, load_order
from services.refunds import RefundService
from services.rules import RuleService
from services.settlements import SettlementService

# 幂等键与系统知晓时间不参与业务内容指纹：换渠道重推、补发时这两个字段都可能不同
IDEMPOTENCY_EXCLUDED_FIELDS = ("event_id", "recorded_at")

_ORDER_COLUMNS = (
    "order_id", "country", "status", "channel", "store_id", "rider_id", "merchant_id", "agent_id", "order_currency",
    "currency", "rule_seq", "fx_rate", "customer_paid", "ordered_at", "recorded_at", "create_event_id", "payload",
    "content_hash", "contract_seq", "coupon_plan",
)
_INSERT_ORDER = f"INSERT INTO orders({', '.join(_ORDER_COLUMNS)}) VALUES ({', '.join('?' * len(_ORDER_COLUMNS))})"


@dataclass(frozen=True)
class _OrderContext:
    """下单时点解析出的结算上下文：规则、专属协议、汇率、归属链、折算金额与已解析的联合券。"""

    rule: Rule
    contract: Contract | None
    fx_rate: Decimal
    merchant_id: str
    agent_id: str
    money: OrderMoney
    coupons: list[tuple[CouponSpec, CouponAllocation]]


class OrderService:
    def __init__(
        self, rules: RuleService, orgs: OrgService, settlements: SettlementService, campaigns: CampaignService,
        contracts: ContractService, refunds: RefundService, fx: FxService,
    ) -> None:
        self.rules = rules
        self.orgs = orgs
        self.settlements = settlements
        self.campaigns = campaigns
        self.contracts = contracts
        self.refunds = refunds
        self.fx = fx

    # -------------------- #07 创建订单 --------------------
    def ingest_create(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        request = parse_create_payload(payload)
        chash = content_hash(payload, exclude=IDEMPOTENCY_EXCLUDED_FIELDS)
        order_id = request.order_id

        same = self._event_by_id(conn, order_id, request.event_id)
        if same is not None:
            if same["event_type"] != EVENT_CREATE or same["content_hash"] != chash:
                raise conflict("EVENT_CONFLICT", f"event_id {request.event_id} 已被其它事件占用")
            return 200, self._create_echo(conn, order_id, duplicate=True)
        order = load_order(conn, order_id)
        if order is not None:
            if order["content_hash"] != chash:
                raise conflict("ORDER_CONFLICT", f"订单 {order_id} 已存在且业务内容不同")
            return 200, self._create_echo(conn, order_id, duplicate=True)

        context = self._resolve_context(conn, request)
        self._record_event(
            conn, order_id, request.event_id, EVENT_CREATE, request.ordered_at, request.recorded_at, payload, chash,
        )
        fault_checkpoint("ORDER_CREATED")
        conn.execute(_INSERT_ORDER, (
            order_id, request.country, STATUS_CREATED, request.channel, request.store_id, request.rider_id,
            context.merchant_id, context.agent_id, request.order_currency, context.rule.settlement_currency,
            context.rule.seq, str(context.fx_rate), str(context.money.customer_paid),
            tu.key(request.ordered_at), tu.key(request.recorded_at), request.event_id, canonical_json(payload), chash,
            context.contract.seq if context.contract is not None else None,
            canonical_json([allocation.to_json() for _, allocation in context.coupons]) if context.coupons else None,
        ))
        if context.coupons:
            # 券核销与活动预算占用和订单落库同事务：预算不足时整单回滚
            self.campaigns.consume(conn, order_id, context.coupons, request.recorded_at)
        applied = self._drain_pending(conn, order_id)
        return 200, {
            "ok": True, "order_id": order_id, "duplicate": False, "status": STATUS_CREATED,
            "applied_pending_events": applied,
        }

    # -------------------- #08 完单 / #09 取消 --------------------
    def ingest_terminal(
        self, conn: sqlite3.Connection, order_id: str, payload: dict, event_type: str,
    ) -> tuple[int, dict]:
        if event_type == EVENT_COMPLETE:
            request = parse_complete_payload(payload)
        else:
            request = parse_cancel_payload(payload)
        chash = content_hash(payload, exclude=IDEMPOTENCY_EXCLUDED_FIELDS)

        same = self._event_by_id(conn, order_id, request.event_id)
        if same is not None and (same["event_type"] != event_type or same["content_hash"] != chash):
            raise conflict("EVENT_CONFLICT", f"event_id {request.event_id} 已被其它事件占用")
        if same is None:
            twin = next(iter(load_events(conn, order_id, (event_type,))), None)
            if twin is not None and twin["content_hash"] != chash:
                raise conflict("EVENT_CONFLICT", f"订单 {order_id} 已存在内容不同的 {event_type} 事件")
            same = twin
        if same is not None:
            return self._replay(order_id, same)

        rival = next(iter(load_events(conn, order_id, (RIVAL_EVENT[event_type],))), None)
        if rival is not None:
            raise ApiError(409, "INVALID_STATE_TRANSITION",
                           f"订单 {order_id} 已接受 {rival['event_type']} 事件，不能再接受 {event_type}")

        order = load_order(conn, order_id)
        self._record_event(
            conn, order_id, request.event_id, event_type, request.occurred_at, request.recorded_at, payload, chash,
        )
        if order is None:
            # 乱序：create 还没到，先暂存等汇合
            return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": STATUS_PENDING_CREATE}
        fault_checkpoint("TERMINAL_EVENT_RECORDED")
        event = self._event_by_id(conn, order_id, request.event_id)
        return 200, self._apply(conn, order, event)

    # -------------------- 内部：上下文解析与事件汇合 --------------------
    def _resolve_context(self, conn: sqlite3.Connection, request) -> _OrderContext:
        """按下单业务时间解析规则、专属协议、汇率、归属链、门店营业状态与联合券。

        业务时间取事件自己的 ordered_at（补录的历史订单按当时的规则与门店状态裁定），
        知晓时间取当前全部已知事实：乱序补录的状态变更只要已入流就必须被尊重。
        """
        rule = self.rules.active_at(conn, request.country, at=request.ordered_at)
        if rule is None:
            raise bad_request("RULE_NOT_FOUND", f"国家 {request.country} 在 {tu.fmt(request.ordered_at)} 没有生效的清结算规则")
        fx_rate = request.fx_rate
        if fx_rate is None:
            if request.order_currency == rule.settlement_currency:
                fx_rate = m.ONE
            else:
                # 跨境订单：取不晚于下单日期、且下单事件知晓时点已记录的最新中间牌价锁定折算（不扣点差）
                ordered_date = f"{request.ordered_at.year:04d}-{request.ordered_at.month:02d}-{request.ordered_at.day:02d}"
                fx_rate = self.fx.mid_rate(conn, request.order_currency, rule.settlement_currency, ordered_date,
                                           as_of=request.recorded_at)
                if fx_rate is None:
                    raise bad_request("FX_RATE_NOT_FOUND",
                                      f"{request.order_currency} → {rule.settlement_currency} 没有可用于下单日期的牌价，请传入 fx_rate")

        chain = self.orgs.lineage(conn, request.store_id, at=request.ordered_at)
        if not chain or chain[0].node_type != TYPE_STORE:
            raise bad_request("STORE_NOT_FOUND", f"门店 {request.store_id} 不存在")
        merchant = next((node for node in chain if node.node_type == TYPE_MERCHANT), None)
        agent = next((node for node in chain if node.node_type == TYPE_AGENT), None)
        if merchant is None or agent is None:
            raise bad_request("ORG_CHAIN_INCOMPLETE", f"门店 {request.store_id} 的组织链缺少商家或区域代理")

        status = self.orgs.store_status_at(conn, request.store_id, at=request.ordered_at)
        if status != STORE_ACTIVE:
            raise ApiError(409, "STORE_NOT_ACCEPTING_ORDERS", f"门店 {request.store_id} 在下单时点为 {status}，不能接新订单")

        money = pricing.to_settlement_money(request, rule, fx_rate)
        coupons = self.campaigns.resolve_for_order(conn, request, money, request.ordered_at) if request.coupons else []
        expected = pricing.expected_customer_paid(money, rule, line_discounts([allocation for _, allocation in coupons]))
        if fx_rate == m.ONE:
            # 同币种：顾客实付必须严格等于“商品价税合计 + 配送费 − 联合补贴”
            if money.customer_paid != expected:
                raise bad_request(
                    "INVALID_AMOUNT",
                    f"customer_paid={m.fmt_money(money.customer_paid, money.decimals)} 与"
                    f" 商品价税合计+配送费−联合补贴={m.fmt_money(expected, money.decimals)} 不一致",
                )
        else:
            # 跨境订单：金额分项折算后分别取整，其和与总额一次性折算可能相差一个最小单位；
            # 因此在订单币种下精确校验顾客实付，结算币种的顾客实付取各分项折算之和（保证五方守恒）
            expected_order = pricing.expected_paid_in_order_currency(
                request, rule, line_discounts([allocation for _, allocation in coupons]), fx_rate)
            if request.customer_paid != expected_order:
                raise bad_request(
                    "INVALID_AMOUNT",
                    f"customer_paid={request.customer_paid} 与订单币种下应付的"
                    f" 商品价税合计+配送费−联合补贴={expected_order} 不一致",
                )
            money = replace(money, customer_paid=expected)
        contract = self.contracts.resolve_for_order(conn, request.store_id, merchant.node_id, request.ordered_at)
        return _OrderContext(rule=rule, contract=contract, fx_rate=fx_rate, merchant_id=merchant.node_id,
                             agent_id=agent.node_id, money=money, coupons=coupons)

    def _record_event(
        self, conn: sqlite3.Connection, order_id: str, event_id: str, event_type: str,
        business_at, recorded_at, payload: dict, chash: str,
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO order_events(order_id, event_id, event_type, business_at, recorded_at, payload,"
            " content_hash, response) VALUES (?,?,?,?,?,?,?,NULL)",
            (order_id, event_id, event_type, tu.key(business_at), tu.key(recorded_at), canonical_json(payload), chash),
        )
        return cursor.lastrowid

    def _event_by_id(self, conn: sqlite3.Connection, order_id: str, event_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM order_events WHERE order_id=? AND event_id=?", (order_id, event_id)
        ).fetchone()

    def _drain_pending(self, conn: sqlite3.Connection, order_id: str) -> list[str]:
        """create 到达后，把先前暂存的终态事件按入流顺序汇合结算。"""
        applied = []
        for event in load_events(conn, order_id, TERMINAL_EVENTS):
            if event["response"] is None:
                self._apply(conn, load_order(conn, order_id), event)
                applied.append(event["event_id"])
        return applied

    def _apply(self, conn: sqlite3.Connection, order: sqlite3.Row, event: sqlite3.Row) -> dict:
        """用终态事件结算订单并推进订单状态；返回接口响应体（同时留作幂等重放结果）。"""
        outcome = self.settlements.settle(conn, order, event)
        conn.execute(
            "UPDATE orders SET status=?, rider_id=? WHERE order_id=?", (outcome.status, outcome.rider_id, order["order_id"])
        )
        conn.execute("UPDATE order_events SET response=? WHERE seq=?", (canonical_json(outcome.response), event["seq"]))
        if outcome.restores_coupons:
            self.campaigns.restore(conn, order["order_id"], tu.unkey(event["recorded_at"]))
        if outcome.status == STATUS_COMPLETED:
            self.refunds.drain_pending(conn, order["order_id"])
        return outcome.response

    def _create_echo(self, conn: sqlite3.Connection, order_id: str, *, duplicate: bool) -> dict:
        order = load_order(conn, order_id)
        return {"ok": True, "order_id": order_id, "duplicate": duplicate, "status": order["status"]}

    @staticmethod
    def _replay(order_id: str, event: sqlite3.Row) -> tuple[int, dict]:
        if event["response"] is None:
            return 202, {"ok": True, "order_id": order_id, "duplicate": True, "status": STATUS_PENDING_CREATE}
        return 200, {**json.loads(event["response"]), "duplicate": True}
