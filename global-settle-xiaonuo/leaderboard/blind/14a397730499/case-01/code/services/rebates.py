# -*- coding: utf-8 -*-
"""年度返点与累进佣金跨期追溯重算（#37）。

落账期间由系统自行推导：从 max(自然归属月, 系统记录月) 起该国第一个未关账的会计月（返回 resolved_period）。

核算口径：
- 订单归属：按门店过户模式——承债收购（ASSUME_LIABILITIES）的门店全年订单整体并入新商家名下，
  净资产切割（CLEAN_CUTOFF）的门店仍归发生时商家；
- 规则基准：截至 recalculated_at 最新已发布的国家规则与最新专属协议（门店协议 > 商家协议 > 国家规则）；
- 佣金：各月按当前有效计佣基数重新走一遍超额累进得到“应缴”，与“已入账”（原结算佣金 − 退款回冲 + 该月历次
  佣金调整）求差，差额按月写 ADJUSTMENT 分录（source_period = 所针对的月份，落账在 resolved_period）；
- 返点：全年有效不含税净成交额所达到的最高一档 rebate_rate × 全年成交额 = 应返，与已返还金额求差；
- 幂等：recalc_id 重放返回原结果；规则未变再跑一遍，各项差额恰为 0，不会重复记账。

与月度阶梯清算（periods/settle-brackets）共用“某月已调整佣金”口径，两者互相幂等。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import conflict
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain.commission import CommissionTier, progressive_commission
from domain.rules import Rule
from domain.splits import FiveWaySplit
from services.contracts import ContractService
from services.ledger import ENTRY_ADJUSTMENT, POST_DIRECT, REF_REBATE, REF_RECALC_COMMISSION, EntryDraft, LedgerService
from services.orgs import OrgService
from services.periods import PeriodService
from services.rules import RuleService
from services.transfers import TransferService

SETTLEMENT_COMPLETE = "COMPLETE"


@dataclass(frozen=True)
class _OrderLine:
    """一个已完成订单在重算视角下的全部要素。"""

    settlement: sqlite3.Row
    merchant_id: str              # 重算口径下的归属商家
    base: Decimal                 # 当前有效计佣基数（已扣退款回冲）
    charged_platform: Decimal     # 已入账平台佣金（原结算 − 退款回冲）
    charged_agent: Decimal        # 已入账代理佣金
    tiers: tuple[CommissionTier, ...]


@dataclass
class _MerchantDelta:
    """某商家某币种本次重算累计的三方差额。"""

    merchant_id: str
    currency: str
    merchant: Decimal = m.ZERO
    platform: Decimal = m.ZERO
    agent: Decimal = m.ZERO
    agent_id: str | None = None
    decimals: int = 2


def agent_of_group(group: list[_OrderLine]) -> str | None:
    """一组订单在结算时的代理（空组没有代理，由调用方按商家组织链解析）。"""
    return group[0].settlement["agent_id"] if group else None


class RebateService:
    def __init__(
        self, rules: RuleService, contracts: ContractService, ledger: LedgerService, periods: PeriodService,
        orgs: OrgService, transfers: TransferService,
    ) -> None:
        self.rules = rules
        self.contracts = contracts
        self.ledger = ledger
        self.periods = periods
        self.orgs = orgs
        self.transfers = transfers

    # -------------------- #37 年度返点与累进佣金跨期追溯重算 --------------------
    def recalculate(self, conn: sqlite3.Connection, payload: dict) -> dict:
        recalc_id = v.require_str(payload, "recalc_id")
        country = v.optional_code(payload, "country")
        year = v.require_int(payload, "year", min_value=1900, max_value=9999)
        recalculated_at = v.require_time(payload, "recalculated_at")
        recorded_at = v.optional_time(payload, "recorded_at") or recalculated_at
        chash = content_hash(payload, exclude=("recorded_at",))

        existing = conn.execute("SELECT * FROM recalculations WHERE recalc_id=?", (recalc_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("RECALC_CONFLICT", f"重算单 {recalc_id} 已存在且内容不同")
            return {**json.loads(existing["response"]), "duplicate": True}

        # 财务不指定落账月份：从重算时点所在月起，取该国第一个未关账的会计月
        resolved_period = self.periods.route(conn, country, tu.period(recalculated_at), recorded_at)
        adjustments = self._recalculate(conn, country, year, recalculated_at, recorded_at, resolved_period)
        fault_checkpoint("RECALCULATION_POSTED")
        body = {"ok": True, "recalc_id": recalc_id, "resolved_period": resolved_period, "adjustments": adjustments}
        conn.execute(
            "INSERT INTO recalculations(recalc_id, country, year, resolved_period, recalculated_at, recorded_at,"
            " response, content_hash) VALUES (?,?,?,?,?,?,?,?)",
            (recalc_id, country, year, resolved_period, tu.key(recalculated_at), tu.key(recorded_at),
             canonical_json(body), chash),
        )
        return body

    # -------------------- 内部 --------------------
    def _recalculate(self, conn, country: str, year: int, recalculated_at, recorded_at, resolved_period) -> list[dict]:
        lines = self._order_lines(conn, country, year, recalculated_at)
        totals: dict[tuple[str, str], _MerchantDelta] = {}
        context = dict(country=country, resolved_period=resolved_period, recorded_at=recorded_at,
                       occurred_at=recalculated_at)

        # ---- 各月超额累进佣金 ----
        # 分组键取“重算口径下的归属商家”；下单时的原商家也各占一组（可能为空）：订单整体并入别家之后，
        # 留在原商家名下的历史调整必须冲平，否则同一笔补差会在原商家与新商家名下各记一遍。
        months: dict[tuple[str, str, str], list[_OrderLine]] = {}
        for line in lines:
            months.setdefault((line.merchant_id, line.settlement["currency"], line.settlement["period"]), []).append(line)
            months.setdefault((line.settlement["merchant_id"], line.settlement["currency"], line.settlement["period"]), [])
        for (merchant_id, currency, month), group in sorted(months.items()):
            should_platform = should_agent = charged_platform = charged_agent = start = Decimal(0)
            for line in sorted(group, key=lambda item: (item.settlement["occurred_at"], item.settlement["entry_id"])):
                charge = progressive_commission(line.base, start, line.tiers, self.rules.decimals_for(conn, currency))
                start += line.base
                should_platform += charge.platform
                should_agent += charge.agent
                charged_platform += line.charged_platform
                charged_agent += line.charged_agent
            adjusted_platform, adjusted_agent = self.ledger.commission_adjusted(conn, merchant_id, month, currency)
            platform_delta = should_platform - charged_platform - adjusted_platform
            agent_delta = should_agent - charged_agent - adjusted_agent
            if platform_delta == 0 and agent_delta == 0:
                continue
            total = self._total(totals, conn, merchant_id, currency, agent_of_group(group), recalculated_at)
            self._post(conn, total, context, merchant=-(platform_delta + agent_delta), platform=platform_delta,
                       agent=agent_delta, ref=(REF_RECALC_COMMISSION, f"{year}:{month}"), source_period=month,
                       explanation=f"Commission recalculation {month} for {merchant_id}")

        # ---- 全年达标返点（原商家同样各占一组，理由同上）----
        by_merchant: dict[tuple[str, str], list[_OrderLine]] = {}
        for line in lines:
            by_merchant.setdefault((line.merchant_id, line.settlement["currency"]), []).append(line)
            by_merchant.setdefault((line.settlement["merchant_id"], line.settlement["currency"]), [])
        rule = self.rules.latest_effective(conn, country, recalculated_at)
        if rule is None:
            return self._response(totals)                 # 该时点没有任何已生效规则：没有计价基准，不动账
        for (merchant_id, currency), group in sorted(by_merchant.items()):
            annual_gmv = sum((line.base for line in group), Decimal(0))
            rate = self._rebate_rate(rule, annual_gmv)
            due = m.quantize(annual_gmv * rate, self.rules.decimals_for(conn, currency)) if rate is not None else m.ZERO
            granted = self.ledger.adjustment_posted(conn, merchant_id, REF_REBATE, str(year), currency)[0]
            rebate_delta = due - granted                                   # 一档都够不着时应返为 0：已返的同样冲回
            if rebate_delta == 0:
                continue
            total = self._total(totals, conn, merchant_id, currency, agent_of_group(group), recalculated_at)
            self._post(conn, total, context, merchant=rebate_delta, platform=-rebate_delta, agent=m.ZERO,
                       ref=(REF_REBATE, str(year)), source_period=None,
                       explanation=f"Annual rebate {year} for {merchant_id}")
        return self._response(totals)

    @staticmethod
    def _response(totals: dict[tuple[str, str], _MerchantDelta]) -> list[dict]:
        return [{
            "merchant_id": merchant_id, "currency": currency,
            "delta_merchant_net": m.fmt_money(total.merchant, total.decimals),
            "delta_platform_net": m.fmt_money(total.platform, total.decimals),
            "delta_agent_net": m.fmt_money(total.agent, total.decimals),
        } for (merchant_id, currency), total in sorted(totals.items())
            if total.merchant != 0 or total.platform != 0 or total.agent != 0]

    def _order_lines(self, conn, country: str, year: int, recalculated_at) -> list[_OrderLine]:
        """该国该年度全部已完成订单在重算口径下的要素。"""
        lines: list[_OrderLine] = []
        for settlement in conn.execute(
            "SELECT * FROM settlements WHERE kind=? AND country=? AND period LIKE ? ORDER BY occurred_at, entry_id",
            (SETTLEMENT_COMPLETE, country, f"{year:04d}-%"),
        ).fetchall():
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (settlement["order_id"],)).fetchone()
            if order is None:
                continue
            reversed_base = reversed_platform = reversed_agent = Decimal(0)
            state_row = conn.execute("SELECT state FROM order_refund_state WHERE order_id=?", (order["order_id"],)).fetchone()
            if state_row is not None:
                state = json.loads(state_row["state"])
                reversed_base = Decimal(state["base_reversed"])
                reversed_platform = Decimal(state["platform_commission_reversed"])
                reversed_agent = Decimal(state["agent_commission_reversed"])
            rule = self.rules.latest_effective(conn, order["country"], recalculated_at) or self.rules.by_seq(conn, order["rule_seq"])
            merchant_id = self.transfers.merchant_of(conn, order, recalculated_at)      # 承债收购：门店全年订单并入新商家
            contract = self.contracts.resolve_for_order_as_of(conn, order["store_id"], merchant_id, recalculated_at)
            lines.append(_OrderLine(
                settlement=settlement, merchant_id=merchant_id,
                base=Decimal(settlement["commission_base"]) - reversed_base,
                charged_platform=Decimal(settlement["platform_commission"]) - reversed_platform,
                charged_agent=Decimal(settlement["agent_commission"]) - reversed_agent,
                tiers=contract.commission_tiers if contract is not None else rule.commission_tiers,
            ))
        return lines

    @staticmethod
    def _rebate_rate(rule: Rule | None, annual_gmv: Decimal) -> Decimal | None:
        """全年有效净成交额所达到的最高一档返点比例；没有规则或一档都未达到为 None。"""
        if rule is None:
            return None
        best_min, best_rate = None, None
        for tier in rule.annual_rebate_tiers:
            minimum = Decimal(str(tier.get("min_annual_gmv", "0")))
            if minimum <= annual_gmv and (best_min is None or minimum > best_min):
                best_min, best_rate = minimum, Decimal(str(tier["rebate_rate"]))
        return best_rate

    def _total(self, totals: dict, conn, merchant_id: str, currency: str, fallback_agent: str | None,
               at) -> _MerchantDelta:
        if (merchant_id, currency) not in totals:
            totals[(merchant_id, currency)] = _MerchantDelta(
                merchant_id=merchant_id, currency=currency,
                agent_id=self.transfers.agent_of(conn, merchant_id, at, fallback_agent),
                decimals=self.rules.decimals_for(conn, currency),
            )
        return totals[(merchant_id, currency)]

    def _post(self, conn, total: _MerchantDelta, context: dict, *, merchant: Decimal, platform: Decimal, agent: Decimal,
              ref: tuple[str, str], source_period: str | None, explanation: str) -> None:
        """写一条即时生效的 ADJUSTMENT 分录并累计三方差额；代理无法归属时其份额并入平台（不让账对不上）。"""
        if total.agent_id is None and agent != 0:
            platform, agent = platform + agent, m.ZERO
        self.ledger.post(conn, EntryDraft(
            order_id=None, entry_type=ENTRY_ADJUSTMENT, period=context["resolved_period"], country=context["country"],
            currency=total.currency, merchant_id=total.merchant_id,
            agent_id=total.agent_id if agent != 0 else None, rider_id=None,
            split=FiveWaySplit.balance(merchant=merchant, platform=platform, agent=agent, rider=m.ZERO, tax=m.ZERO,
                                       customer_paid=m.ZERO),
            decimals=total.decimals, occurred_at=context["occurred_at"], recorded_at=context["recorded_at"],
            explanation=explanation, due_at=None, ref=ref, source_period=source_period,
        ), mode=POST_DIRECT)
        total.merchant += merchant
        total.platform += platform
        total.agent += agent
