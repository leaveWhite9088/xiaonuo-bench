# -*- coding: utf-8 -*-
"""五方分录总账：分录入账（担保池 / 即时生效两种模式）、担保释放、商家月度计佣累计、调整类分录的已入账金额。

每条分录的 merchant+platform+agent+rider+tax 恒等于 customer_cash_delta（入账前已由 FiveWaySplit 强制校验）。
资金池变动一律经 AccountService 落地并留下账户流水，本模块只负责分录本身与“谁进哪个池”的路由。

会计期间纪律：post() 是所有分录的唯一入口，入账前一律把“自然归属月”路由到该国未关账的会计月
（见 periods.py），已关账期间因此不可能再被写入。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from domain.parties import HOUSE_ENTITIES, PLATFORM_ENTITY, TAX_ENTITY
from domain.splits import FiveWaySplit
from services.accounts import AccountService
from services.periods import PeriodService
from services.transfers import owners_after_takeover

STAGE_PENDING = "PENDING"      # 在途：担保期内，不可提现
STAGE_RELEASED = "RELEASED"    # 已结转入账（即时生效的分录入账即为此状态）

# 入账模式
POST_PENDING = "PENDING"      # 各方金额进 pending 担保池（订单结算、在途单的退款冲减）
POST_DIRECT = "DIRECT"        # 即时生效：收款方直接入账（先还欠款），付款方从可用余额扣、不足转欠款

ENTRY_SETTLEMENT = "SETTLEMENT"
ENTRY_REFUND = "REFUND"
ENTRY_ADJUSTMENT = "ADJUSTMENT"
ENTRY_DISPUTE_PENALTY = "DISPUTE_PENALTY"
ENTRY_VALUE_ADDED_FEE = "VALUE_ADDED_FEE"
ENTRY_DELIVERY_ADJUSTMENT = "DELIVERY_ADJUSTMENT"
ENTRY_BANK_RETURN_FEE = "BANK_RETURN_FEE"

# 调整类分录的用途标记（写在 ref_type 上）：月度阶梯清算与年度重算据此区分“佣金调整”与“返点”
REF_BRACKET_SETTLEMENT = "BRACKET_SETTLEMENT"
REF_RECALC_COMMISSION = "RECALC_COMMISSION"
REF_REBATE = "REBATE"
# 计入“某月已调整佣金”的调整用途（第 2 轮的阶梯清算分录 ref_type 记为 ADJUSTMENT；返点不属于某一月的佣金口径）
COMMISSION_ADJUSTMENT_REFS = (ENTRY_ADJUSTMENT, REF_BRACKET_SETTLEMENT, REF_RECALC_COMMISSION)

_LEDGER_SEQ = "ledger_entry"

# 分录列清单是唯一事实源：占位符由它生成，避免手数 ? 导致列数漂移
_ENTRY_COLUMNS = (
    "entry_id", "order_id", "entry_type", "period", "country", "currency", "merchant_id", "agent_id", "rider_id",
    "merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta",
    "occurred_at", "recorded_at", "explanation", "funds_stage", "due_at", "release_id", "released_at",
    "store_id", "ref_type", "ref_id", "source_period",
)
_INSERT_ENTRY = (
    f"INSERT INTO ledger_entries({', '.join(_ENTRY_COLUMNS)})"
    f" VALUES ({', '.join('?' * len(_ENTRY_COLUMNS))})"
)
_SELECT_PARTIES = (
    "SELECT seq, order_id, merchant_id, agent_id, rider_id, currency, merchant_delta, platform_delta, agent_delta,"
    " rider_delta, tax_delta, customer_cash_delta FROM ledger_entries"
)


@dataclass(frozen=True)
class EntryDraft:
    """待入账的一条分录。"""

    order_id: str | None
    entry_type: str
    period: str                      # 自然归属月；入账时会被路由到未关账的会计月
    country: str
    currency: str
    merchant_id: str | None
    agent_id: str | None
    rider_id: str | None
    split: FiveWaySplit
    decimals: int                     # 结算币种小数位：金额落库前统一格式化（零值也要写成 "0.00"）
    occurred_at: dt.datetime
    recorded_at: dt.datetime
    explanation: str
    due_at: dt.datetime | None
    store_id: str | None = None
    ref: tuple[str, str] | None = None    # 引发分录的业务对象；(None) 时以分录号自身为溯源
    source_period: str | None = None      # 调整类分录所针对的月份（与它最终落在哪个会计月无关）


def party_deltas(split: FiveWaySplit, merchant_id: str | None, agent_id: str | None,
                 rider_id: str | None) -> list[tuple[str, Decimal]]:
    """五方金额 → [(实体, 变动额)]，跳过零变动与无主体的方。"""
    out = []
    for entity_id, delta in ((merchant_id, split.merchant), (PLATFORM_ENTITY, split.platform), (agent_id, split.agent),
                             (rider_id, split.rider), (TAX_ENTITY, split.tax)):
        if entity_id and delta != 0:
            out.append((entity_id, delta))
    return out


def party_moves(split: FiveWaySplit, currency: str, merchant_id: str | None, agent_id: str | None,
                rider_id: str | None) -> dict[tuple[str, str], Decimal]:
    """五方金额 → 「(实体, 币种) → 变动额」；同一实体身兼多角时合并。"""
    out: dict[tuple[str, str], Decimal] = {}
    for entity_id, delta in party_deltas(split, merchant_id, agent_id, rider_id):
        key = (entity_id, currency)
        out[key] = out.get(key, m.ZERO) + delta
    return out


class LedgerService:
    def __init__(self, accounts: AccountService, periods: PeriodService) -> None:
        self.accounts = accounts
        self.periods = periods

    # -------------------- 会计期间 --------------------
    def route_period(self, conn, country: str, natural_period: str, recorded_at: dt.datetime) -> str:
        """对外：业务方在写结算留痕 / 计佣累计之前，先问出这笔业务应落的会计月。"""
        return self.periods.route(conn, country, natural_period, recorded_at)

    def next_entry_id(self, conn) -> str:
        """全局单调递增的分录号 LE_0001…；取号与分录同事务，回滚时序号一并回退。

        以“序列表当前值”与“账本里已有最大编号”二者较大者为起点：历史数据被手工补录或从备份恢复、
        导致序列表落后于账本时也能自愈，绝不会撞号。
        """
        conn.execute("INSERT OR IGNORE INTO sequences(name, value) VALUES (?, 0)", (_LEDGER_SEQ,))
        highest = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger_entries").fetchone()[0]
        conn.execute("UPDATE sequences SET value = MAX(value, ?) + 1 WHERE name=?", (highest, _LEDGER_SEQ))
        row = conn.execute("SELECT value FROM sequences WHERE name=?", (_LEDGER_SEQ,)).fetchone()
        return f"LE_{row[0]:04d}"

    # -------------------- 入账 --------------------
    def post(self, conn, draft: EntryDraft, *, mode: str = POST_PENDING) -> str:
        """分录入账并按模式把各方金额路由到资金池。

        PENDING：金额进担保池，到期由 release_entries 整体结转；
        DIRECT ：即时生效——收款方直接入账（先还欠款），付款方从可用余额扣、不足转欠款。
        任何模式下入账前都把自然归属月路由到该国未关账的会计月。
        """
        draft = replace(draft, period=self.route_period(conn, draft.country, draft.period, draft.recorded_at))
        pending = mode == POST_PENDING
        entry_id = self.next_entry_id(conn)
        ref_type, ref_id = draft.ref if draft.ref else ("ENTRY", entry_id)
        conn.execute(
            _INSERT_ENTRY,
            (
                entry_id, draft.order_id, draft.entry_type, draft.period, draft.country, draft.currency,
                draft.merchant_id, draft.agent_id, draft.rider_id,
                *(m.fmt_money(delta, draft.decimals) for delta in draft.split.deltas().values()),   # 按 PARTIES 顺序
                m.fmt_money(draft.split.customer_paid, draft.decimals),
                tu.key(draft.occurred_at), tu.key(draft.recorded_at), draft.explanation,
                STAGE_PENDING if pending else STAGE_RELEASED,
                tu.key(draft.due_at) if pending and draft.due_at is not None else None,
                None, None if pending else tu.key(draft.recorded_at),            # release_id / released_at
                draft.store_id, ref_type, ref_id, draft.source_period,
            ),
        )
        parties = party_deltas(draft.split, draft.merchant_id, draft.agent_id, draft.rider_id)
        if pending:
            self.accounts.credit(
                conn, "pending", party_moves(draft.split, draft.currency, draft.merchant_id, draft.agent_id, draft.rider_id),
                ref=(ref_type, ref_id), recorded_at=draft.recorded_at,
            )
        else:
            for entity_id, delta in parties:
                if delta > 0:
                    self.receive_or_settle(conn, entity_id, draft.currency, delta, (ref_type, ref_id), draft.recorded_at)
                else:
                    self.accounts.collect(conn, entity_id, draft.currency, -delta, ref=(ref_type, ref_id),
                                          recorded_at=draft.recorded_at)
        return entry_id

    def receive_or_settle(self, conn, entity_id: str, currency: str, amount: Decimal,
                          ref: tuple[str, str], recorded_at: dt.datetime) -> None:
        """即时入账：平台 / 税款科目直接记入 settled，其余实体先还欠款。"""
        if entity_id in HOUSE_ENTITIES:
            self.accounts.record(conn, entity_id, currency, {"settled": amount}, ref=ref, recorded_at=recorded_at)
        else:
            self.accounts.receive(conn, entity_id, currency, amount, ref=ref, recorded_at=recorded_at)

    # -------------------- 担保释放 --------------------
    def find_releasable(self, conn, country: str | None, release_until_key: str,
                        merchant_id: str | None = None, currency: str | None = None) -> tuple[list[int], set[str]]:
        """归集某国（None = 全部）在 release_until 前到期的在途分录；可再按商家 / 币种收窄（用于追偿）。

        按商家收窄时认的是“商家份额当前归谁”：承接给该商家的在途分录算在内（承接记录见 entry_takeovers），
        已被承接走的则不算——它们在账面上仍写着原商家，但钱已是接手方的。
        """
        sql = _SELECT_PARTIES + " WHERE funds_stage=? AND due_at<=?"
        args: list[str] = [STAGE_PENDING, release_until_key]
        if country:
            sql += " AND country=?"
            args.append(country)
        if currency:
            sql += " AND currency=?"
            args.append(currency)
        if merchant_id:
            sql += (" AND ((merchant_id=? AND seq NOT IN (SELECT entry_seq FROM entry_takeovers))"
                    " OR seq IN (SELECT entry_seq FROM entry_takeovers WHERE to_merchant_id=?))")
            args += [merchant_id, merchant_id]
        seqs: list[int] = []
        order_ids: set[str] = set()
        for row in conn.execute(sql + " ORDER BY seq", args):
            seqs.append(row["seq"])
            if row["order_id"]:
                order_ids.add(row["order_id"])
        return seqs, order_ids

    def release_entries(self, conn, seqs: list[int], release_id: str, recorded_at: dt.datetime) -> None:
        """把一批在途分录整体结转：每个受影响账户的 pending 搬出，正数入账先还欠款、负数走扣款。

        承债收购中已被承接的分录，其商家 / 代理份额按承接后的归属入账；分录本身不改写。
        """
        if not seqs:
            return
        placeholders = ",".join("?" * len(seqs))
        takeovers = {row["entry_seq"]: row for row in conn.execute(
            "SELECT entry_seq, to_merchant_id, to_agent_id FROM entry_takeovers"
            f" WHERE entry_seq IN ({placeholders})", seqs
        )}
        moves: dict[tuple[str, str], Decimal] = {}
        for row in conn.execute(_SELECT_PARTIES + f" WHERE seq IN ({placeholders}) ORDER BY seq", seqs):
            merchant_id, agent_id = owners_after_takeover(row["merchant_id"], row["agent_id"], takeovers.get(row["seq"]))
            split = FiveWaySplit.from_row(row)
            for key, delta in party_moves(split, row["currency"], merchant_id, agent_id, row["rider_id"]).items():
                moves[key] = moves.get(key, m.ZERO) + delta
        for (entity_id, currency), delta in moves.items():
            self.accounts.settle_release(conn, entity_id, currency, delta, ref=("RELEASE", release_id), recorded_at=recorded_at)
        recorded_key = tu.key(recorded_at)
        conn.executemany(
            "UPDATE ledger_entries SET funds_stage=?, release_id=?, released_at=? WHERE seq=?",
            [(STAGE_RELEASED, release_id, recorded_key, seq) for seq in seqs],
        )

    # -------------------- 调整类分录的已入账金额 --------------------
    def commission_adjusted(self, conn, merchant_id: str, source_period: str, currency: str) -> tuple[Decimal, Decimal]:
        """某商家某月的佣金已调整金额（平台, 代理）：含月度阶梯清算与年度重算的佣金调整，不含返点。"""
        placeholders = ",".join("?" * len(COMMISSION_ADJUSTMENT_REFS))
        platform = agent = Decimal(0)
        for row in conn.execute(
            "SELECT platform_delta, agent_delta FROM ledger_entries"
            f" WHERE entry_type=? AND merchant_id=? AND source_period=? AND currency=?"
            f" AND (ref_type IS NULL OR ref_type IN ({placeholders}))",
            [ENTRY_ADJUSTMENT, merchant_id, source_period, currency, *COMMISSION_ADJUSTMENT_REFS],
        ):
            platform += Decimal(row["platform_delta"])
            agent += Decimal(row["agent_delta"])
        return platform, agent

    def adjustment_posted(self, conn, merchant_id: str, ref_type: str, ref_id: str,
                         currency: str) -> tuple[Decimal, Decimal]:
        """某商家某用途、某关联键下已入账的调整额（商家方, 代理方）。"""
        merchant = agent = Decimal(0)
        for row in conn.execute(
            "SELECT merchant_delta, agent_delta FROM ledger_entries WHERE entry_type=? AND merchant_id=? AND ref_type=?"
            " AND ref_id=? AND currency=?",
            (ENTRY_ADJUSTMENT, merchant_id, ref_type, ref_id, currency),
        ):
            merchant += Decimal(row["merchant_delta"])
            agent += Decimal(row["agent_delta"])
        return merchant, agent

    # -------------------- 商家月度计佣累计 --------------------
    def gmv_before(self, conn, merchant_id: str, period: str) -> Decimal:
        """商家当月截至当前的累计有效计佣基数（已完成且未退的订单之和）。"""
        row = conn.execute(
            "SELECT gmv FROM merchant_period_gmv WHERE merchant_id=? AND period=?", (merchant_id, period)
        ).fetchone()
        return Decimal(row["gmv"]) if row is not None else Decimal(0)

    def add_gmv(self, conn, merchant_id: str, period: str, delta: Decimal) -> None:
        if delta == 0:
            return
        conn.execute(
            "INSERT INTO merchant_period_gmv(merchant_id, period, gmv) VALUES (?, ?, ?)"
            " ON CONFLICT(merchant_id, period) DO UPDATE SET gmv = dec_add(merchant_period_gmv.gmv, excluded.gmv)",
            (merchant_id, period, str(delta)),
        )
