# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算回补（#25）。

问题：商家月初靠一笔大单跨过阶梯线，后续订单实时结算时都享受了低档费率；月底大单被退掉，
全月真实有效成交额跌回阶梯线以下——此前少收的佣金必须补回来。
做法：对每个商家，按完单时间序把当月所有已完成订单的**当前有效计佣基数**重新走一遍超额累进，
得到“全月应缴佣金”；再与账上该月已收 / 已退佣金（原结算佣金 − 退款回冲 + 该月历次佣金调整）求差，
差额生成一条即时生效的 ADJUSTMENT 分录：商家、平台、代理三方之和严格为 0。

幂等与收敛：settlement_id 幂等；“已调整佣金”按 source_period（所针对的月份）累计、与年度重算共用同一口径，
所以没有新变化时再清算差额恒为 0，年度重算之后再来清算也不会来回翻转。
订单归属也与年度重算一致（按清算时点、含承债过户）：订单整体并入别家之后，原商家名下留下的历史调整在这里冲平。
规则基准与年度重算一致：截至清算时点最新已发布的国家规则与最新专属协议。
若所针对的月份已关账，调整分录自动顺延落到该国第一个未关账的会计月（source_period 仍记原月份）。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import bad_request, conflict
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain.commission import progressive_commission
from domain.pricing import KIND_COMPLETE
from domain.splits import FiveWaySplit
from services.contracts import ContractService
from services.ledger import ENTRY_ADJUSTMENT, POST_DIRECT, REF_BRACKET_SETTLEMENT, EntryDraft, LedgerService
from services.order_repo import load_order
from services.rules import RuleService
from services.transfers import TransferService


class BracketService:
    def __init__(
        self, rules: RuleService, contracts: ContractService, ledger: LedgerService, transfers: TransferService,
    ) -> None:
        self.rules = rules
        self.contracts = contracts
        self.ledger = ledger
        self.transfers = transfers

    def settle(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        settlement_id = v.require_str(payload, "settlement_id")
        country = v.optional_code(payload, "country", required=False)
        period = v.require_str(payload, "period", max_len=7)
        settled_at = v.require_time(payload, "settled_at")
        recorded_at = v.optional_time(payload, "recorded_at") or settled_at
        chash = content_hash(payload, exclude=("recorded_at",))
        if len(period) != 7 or period[4] != "-" or not period[:4].isdigit() or not period[5:].isdigit():
            raise bad_request("INVALID_REQUEST", "period 必须是 YYYY-MM")

        existing = conn.execute("SELECT * FROM bracket_settlements WHERE settlement_id=?", (settlement_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("BRACKET_SETTLEMENT_CONFLICT", f"阶梯清算 {settlement_id} 已存在且内容不同")
            return 200, {**json.loads(existing["response"]), "duplicate": True}

        adjustments = []
        # 分组键取“清算时点的归属商家”；下单时的原商家也各占一组（可能为空）：承债过户把某商家的订单整体并入
        # 别家之后，留在它名下的历史调整要在这里冲平——与年度重算同一口径，两个接口不会来回翻转。
        # 每组的调整分录带上订单所在国家：关账与跨期路由都按国家认期间，不因请求没带 country 就落成无国籍分录。
        groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
        countries: dict[tuple[str, str], str] = {}
        for settlement in conn.execute(
            "SELECT * FROM settlements WHERE kind=? AND period=?" + (" AND country=?" if country else ""),
            [KIND_COMPLETE, period, *([country] if country else [])],
        ).fetchall():
            owner = self.transfers.merchant_of(conn, load_order(conn, settlement["order_id"]), settled_at)
            for merchant_id in (owner, settlement["merchant_id"]):
                groups.setdefault((merchant_id, settlement["currency"]), [])
                countries.setdefault((merchant_id, settlement["currency"]), settlement["country"])
            groups[(owner, settlement["currency"])].append(settlement)
        for key, group in sorted(groups.items()):
            adjustment = self._settle_merchant(conn, key[0], key[1], period, countries[key], group, settled_at, recorded_at)
            if adjustment is not None:
                adjustments.append(adjustment)
        fault_checkpoint("BRACKET_SETTLEMENT_POSTED")
        body = {"ok": True, "settlement_id": settlement_id, "period": period,
                "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}
        conn.execute(
            "INSERT INTO bracket_settlements(settlement_id, country, period, settled_at, recorded_at, response, content_hash)"
            " VALUES (?,?,?,?,?,?,?)",
            (settlement_id, country or "", period, tu.key(settled_at), tu.key(recorded_at), canonical_json(body), chash),
        )
        return 200, body

    def _settle_merchant(self, conn, merchant_id: str, currency: str, period: str, country: str,
                         orders: list[sqlite3.Row], settled_at, recorded_at) -> dict | None:
        """重走一个商家当月的超额累进（orders 是归属到它名下的当月订单，可以为空）并与已收佣金求差；无差额返回 None。"""
        decimals = self.rules.decimals_for(conn, currency)
        start = should_platform = should_agent = charged_platform = charged_agent = Decimal(0)
        for settlement in sorted(orders, key=lambda row: (row["occurred_at"], row["entry_id"])):
            order = load_order(conn, settlement["order_id"])
            reversed_base = reversed_platform = reversed_agent = Decimal(0)
            state_row = conn.execute("SELECT state FROM order_refund_state WHERE order_id=?",
                                     (settlement["order_id"],)).fetchone()
            if state_row is not None:
                state = json.loads(state_row["state"])
                reversed_base = Decimal(state["base_reversed"])
                reversed_platform = Decimal(state["platform_commission_reversed"])
                reversed_agent = Decimal(state["agent_commission_reversed"])
            base = Decimal(settlement["commission_base"]) - reversed_base
            rule = self.rules.latest_effective(conn, order["country"], settled_at) or self.rules.by_seq(conn, order["rule_seq"])
            contract = self.contracts.resolve_for_order_as_of(conn, order["store_id"], merchant_id, settled_at)
            charge = progressive_commission(base, start, contract.commission_tiers if contract is not None
                                            else rule.commission_tiers, decimals)
            start += base
            should_platform += charge.platform
            should_agent += charge.agent
            charged_platform += Decimal(settlement["platform_commission"]) - reversed_platform
            charged_agent += Decimal(settlement["agent_commission"]) - reversed_agent
        adjusted_platform, adjusted_agent = self.ledger.commission_adjusted(conn, merchant_id, period, currency)
        delta_platform = should_platform - charged_platform - adjusted_platform
        delta_agent = should_agent - charged_agent - adjusted_agent
        if delta_platform == 0 and delta_agent == 0:
            return None

        agent_id = self.transfers.agent_of(conn, merchant_id, settled_at)
        if agent_id is None and delta_agent != 0:            # 代理无法归属：其份额并入平台，保证账目对得上
            delta_platform, delta_agent = delta_platform + delta_agent, Decimal(0)
        self.ledger.post(conn, EntryDraft(
            order_id=None, entry_type=ENTRY_ADJUSTMENT, period=period, country=country, currency=currency,
            merchant_id=merchant_id, agent_id=agent_id if delta_agent != 0 else None, rider_id=None,
            split=FiveWaySplit.balance(merchant=-(delta_platform + delta_agent), platform=delta_platform,
                                       agent=delta_agent, rider=Decimal(0), tax=Decimal(0), customer_paid=Decimal(0)),
            decimals=decimals, occurred_at=settled_at, recorded_at=recorded_at,
            explanation=f"Bracket adjustment {period} for {merchant_id}", due_at=None,
            ref=(REF_BRACKET_SETTLEMENT, f"{period}:{merchant_id}"), source_period=period,
        ), mode=POST_DIRECT)
        return {
            "merchant_id": merchant_id, "currency": currency,
            "delta_merchant_net": m.fmt_money(-(delta_platform + delta_agent), decimals),
            "delta_platform_net": m.fmt_money(delta_platform, decimals),
            "delta_agent_net": m.fmt_money(delta_agent, decimals),
        }
