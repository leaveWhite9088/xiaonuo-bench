# -*- coding: utf-8 -*-
"""结算服务：把一个订单终态事件（完单 / 取消）落成「定价留痕 + 五方分录 + 计佣累计」。

完单与取消走同一条链路：还原订单定价上下文 → 取商家当月累计有效成交额 → 超额累进计佣 → 纯定价 → 入担保池。
费率与担保期优先取下单时命中的商家 / 门店专属协议，没有协议才用国家通用规则。

会计期间：迟到完单等业务的自然归属月若已关账，结算留痕、计佣累计与分录一起顺延落到该国第一个未关账月。
门店承债过户：过户生效后才完成结算的历史老订单，其新入账的在途分录即时由新商家（及其上级代理）承接。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core.hashing import canonical_json
from domain.commission import progressive_commission
from domain.order import EVENT_COMPLETE, STATUS_CANCELLED, STATUS_COMPLETED, parse_cancel_payload
from domain.pricing import cancellation_policy, price_cancellation, price_completion
from services.ledger import ENTRY_SETTLEMENT, POST_PENDING, EntryDraft, LedgerService
from services.pricing import PricingService
from services.riders import RiderService
from services.transfers import TransferService

EXPLANATION_COMPLETE = "Order completion settlement"
EXPLANATION_CANCEL = "Order cancellation settlement"

_SETTLEMENT_COLUMNS = (
    "order_id", "entry_id", "kind", "status", "country", "merchant_id", "agent_id", "rider_id", "currency", "period",
    "rule_seq", "rule_id", "fx_rate", "commission_base", "platform_rate", "agent_rate", "stage", "fault_party",
    "occurred_at", "recorded_at", "detail", "platform_commission", "agent_commission",
)
_INSERT_SETTLEMENT = (
    f"INSERT INTO settlements({', '.join(_SETTLEMENT_COLUMNS)})"
    f" VALUES ({', '.join('?' * len(_SETTLEMENT_COLUMNS))})"
)


def _effective_rate(commission: Decimal, base: Decimal) -> str:
    """超额累进下没有单一费率：留痕里记录本单的综合有效费率（佣金 ÷ 计佣基数）。"""
    if base <= 0:
        return "0"
    return str((commission / base).quantize(Decimal("0.000001")))


@dataclass(frozen=True)
class SettlementOutcome:
    response: dict                  # 接口响应体（幂等重放时原样返回）
    status: str                     # 订单终态：COMPLETED / CANCELLED
    rider_id: str | None            # 实际参与结算的骑手（完单请求可改派）
    restores_coupons: bool = False  # 全额无责取消：需要退回已核销的券与活动预算


class SettlementService:
    def __init__(
        self, pricing: PricingService, riders: RiderService, ledger: LedgerService, transfers: TransferService,
    ) -> None:
        self.pricing = pricing
        self.riders = riders
        self.ledger = ledger
        self.transfers = transfers

    def settle(self, conn: sqlite3.Connection, order: sqlite3.Row, event: sqlite3.Row) -> SettlementOutcome:
        """order 必须已 CREATED；event 必须是 COMPLETE 或 CANCEL。调用方负责事务与订单状态推进。"""
        pricing = self.pricing.for_order(conn, order)
        rule, money, goods = pricing.rule, pricing.money, pricing.goods
        body = json.loads(event["payload"])
        occurred_at = tu.unkey(event["business_at"])
        recorded_at = tu.unkey(event["recorded_at"])
        order_id, merchant_id, agent_id = order["order_id"], order["merchant_id"], order["agent_id"]
        # 自然归属月 = 业务完成时间所在月；若该国该月已关账，顺延到第一个未关账的会计月
        period = self.ledger.route_period(conn, order["country"], tu.period(occurred_at), recorded_at)
        # 阶梯起点 = 商家当月此前已完成且未退订单的有效计佣基数
        gmv_before = self.ledger.gmv_before(conn, merchant_id, period)
        restores_coupons = False

        if event["event_type"] == EVENT_COMPLETE:
            # 完单请求里的 rider_id 是实际配送人，缺省回落到下单时的骑手
            rider_id = body.get("rider_id") or order["rider_id"]
            tier = self.riders.tier_at(conn, rider_id, at=occurred_at)
            charge = progressive_commission(goods.base, gmv_before, pricing.tiers, money.decimals)
            plan = price_completion(money, rule, goods, charge, tier)
            status, explanation = STATUS_COMPLETED, EXPLANATION_COMPLETE
        else:
            cancel = parse_cancel_payload(body)
            rider_id = order["rider_id"]
            tier = self.riders.tier_at(conn, rider_id, at=occurred_at)
            terms = cancellation_policy(cancel.stage, cancel.fault_party)
            retained = goods.retained(terms.goods_retention_ratio, money.decimals)
            charge = progressive_commission(retained.base, gmv_before, pricing.tiers, money.decimals)
            plan = price_cancellation(money, rule, goods, charge, tier, cancel.stage, cancel.fault_party)
            status = STATUS_CANCELLED
            restores_coupons = terms.restores_coupons
            explanation = f"{EXPLANATION_CANCEL} (stage={cancel.stage}, fault_party={cancel.fault_party})"

        entry_id = self.ledger.post(conn, EntryDraft(
            order_id=order_id, entry_type=ENTRY_SETTLEMENT, period=period, country=order["country"],
            currency=order["currency"], merchant_id=merchant_id, agent_id=agent_id, rider_id=rider_id,
            split=plan.splits, decimals=money.decimals, occurred_at=occurred_at, recorded_at=recorded_at,
            explanation=explanation, due_at=tu.add_days(occurred_at, pricing.delay_days),
            store_id=order["store_id"], ref=(ENTRY_SETTLEMENT, order_id),
        ), mode=POST_PENDING)
        conn.execute(
            _INSERT_SETTLEMENT,
            (
                order_id, entry_id, plan.kind, status, order["country"], merchant_id, agent_id, rider_id,
                order["currency"], period, rule.seq, rule.rule_id, order["fx_rate"],
                m.fmt_money(plan.base.base, money.decimals),
                _effective_rate(plan.charge.platform, plan.base.base),
                _effective_rate(plan.charge.agent, plan.base.base),
                plan.stage, plan.fault_party, tu.key(occurred_at), tu.key(recorded_at),
                canonical_json(plan.to_detail()),
                m.fmt_money(plan.charge.platform, money.decimals), m.fmt_money(plan.charge.agent, money.decimals),
            ),
        )
        if status == STATUS_COMPLETED:
            # 阶梯按“当月已完成订单”的累计有效成交额推进：完单后把本单计入，之后的订单从新的累计额起算
            self.ledger.add_gmv(conn, merchant_id, period, plan.base.base)

        # 承债过户生效后才结算的历史老订单：在途担保款改由新商家承接（净资产切割则不动）
        transfer = self.transfers.assuming_transfer(conn, order["store_id"], occurred_at)
        if transfer is not None and order["ordered_at"] < transfer["effective_from"]:
            self.transfers.takeover_entry(conn, entry_id, transfer, recorded_at)

        return SettlementOutcome(
            response={
                "ok": True, "order_id": order_id, "duplicate": False, "status": status,
                "settlement_currency": order["currency"], "splits": plan.splits.to_json(money.decimals),
            },
            status=status, rider_id=rider_id, restores_coupons=restores_coupons,
        )
