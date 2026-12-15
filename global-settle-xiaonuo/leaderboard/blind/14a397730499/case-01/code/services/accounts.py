# -*- coding: utf-8 -*-
"""多资金池账户：实体 × 币种 一行，pending / settled / frozen / debt / withdrawn_total / pending_withdrawal。

- ``record()`` 是资金池的唯一写入口：物化余额（UPSERT）与账户流水（pool_movements）在同一事务内一起写，
  当前余额查询走 O(1)，带 as_of 的历史余额按流水回放。
- 入账（receive）：先冲抵欠款，余下进 settled —— 释放、调整、追偿等一切入账都自动优先还债。
- 扣款（collect）：从“未被冻结占用”的 settled 扣，不足部分转入欠款池，available 永不为负；
  平台与税款是自有科目，允许记负。
- 冻结（freeze）：只增加 frozen，允许超额挂冻，用来锁定后续入账；解冻只是反向搬移。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from domain.parties import HOUSE_ENTITIES

POOLS = ("pending", "settled", "frozen", "debt", "withdrawn_total", "pending_withdrawal")

Ref = tuple[str, str]          # (业务对象类型, 编号)：流水的溯源信息

_SELECT_ALL = f"SELECT {', '.join(POOLS)} FROM accounts WHERE entity_id=? AND currency=?"

# 一条 UPSERT 完成账户开立与各池增减：不存在则按变动额开立，存在则逐池做定点加法
_UPSERT = (
    "INSERT INTO accounts(entity_id, currency, " + ", ".join(POOLS) + ")"
    " VALUES (" + ", ".join("?" * (2 + len(POOLS))) + ")"
    " ON CONFLICT(entity_id, currency) DO UPDATE SET "
    + ", ".join(f"{pool} = dec_add(accounts.{pool}, excluded.{pool})" for pool in POOLS)
)
_INSERT_MOVEMENT = (
    "INSERT INTO pool_movements(entity_id, currency, " + ", ".join(POOLS) + ", ref_type, ref_id, recorded_at)"
    " VALUES (" + ", ".join("?" * (2 + len(POOLS) + 3)) + ")"
)


@dataclass(frozen=True)
class Balances:
    pending: Decimal = m.ZERO
    settled: Decimal = m.ZERO
    frozen: Decimal = m.ZERO
    debt: Decimal = m.ZERO
    withdrawn_total: Decimal = m.ZERO
    pending_withdrawal: Decimal = m.ZERO

    @property
    def free_settled(self) -> Decimal:
        """未被冻结占用的已入账资金。"""
        return max(m.ZERO, self.settled - self.frozen)

    @property
    def available(self) -> Decimal:
        """可提现 = 已入账 − 冻结 − 欠款，永不为负（提现发起时即从 settled 划入 pending_withdrawal 单独成池）。"""
        return max(m.ZERO, self.settled - self.frozen - self.debt)

    def to_json(self, decimals: int) -> dict[str, str]:
        return {
            "pending_balance": m.fmt_money(self.pending, decimals),
            "settled_balance": m.fmt_money(self.settled, decimals),
            "frozen_balance": m.fmt_money(self.frozen, decimals),
            "debt_balance": m.fmt_money(self.debt, decimals),
            "withdrawn_total": m.fmt_money(self.withdrawn_total, decimals),
            "pending_withdrawal": m.fmt_money(self.pending_withdrawal, decimals),
            "available_balance": m.fmt_money(self.available, decimals),
        }


class AccountService:
    # -------------------- 基础写入口 --------------------
    def record(self, conn, entity_id: str, currency: str, deltas: dict[str, Decimal], *,
               ref: Ref, recorded_at: dt.datetime) -> None:
        """按 {资金池: 变动额} 调整一个账户并留下流水；全零变动不落库。"""
        if not any(deltas.values()):
            return
        values = [str(deltas.get(pool, m.ZERO)) for pool in POOLS]
        conn.execute(_UPSERT, (entity_id, currency, *values))
        conn.execute(_INSERT_MOVEMENT, (entity_id, currency, *values, ref[0], ref[1], tu.key(recorded_at)))

    def apply(self, conn, changes: dict[tuple[str, str], dict[str, Decimal]], *,
              ref: Ref, recorded_at: dt.datetime) -> None:
        """按「(实体, 币种) → {资金池: 变动额}」批量调整。"""
        for (entity_id, currency), deltas in changes.items():
            self.record(conn, entity_id, currency, deltas, ref=ref, recorded_at=recorded_at)

    def credit(self, conn, pool: str, moves: dict[tuple[str, str], Decimal], *,
               ref: Ref, recorded_at: dt.datetime) -> None:
        """把一批变动额直接记入某个资金池（可正可负），用于担保池的入账与冲减。"""
        self.apply(conn, {key: {pool: delta} for key, delta in moves.items() if delta != 0}, ref=ref, recorded_at=recorded_at)

    # -------------------- 语义化操作 --------------------
    def receive(self, conn, entity_id: str, currency: str, amount: Decimal, *,
                ref: Ref, recorded_at: dt.datetime) -> Decimal:
        """入账：先冲抵欠款，余下进 settled；返回本次偿还的欠款额。"""
        repaid = min(amount, self.current(conn, entity_id, currency).debt)
        self.record(conn, entity_id, currency, {"debt": -repaid, "settled": amount - repaid}, ref=ref, recorded_at=recorded_at)
        return repaid

    def collect(self, conn, entity_id: str, currency: str, amount: Decimal, *,
                ref: Ref, recorded_at: dt.datetime) -> Decimal:
        """扣款：从可用已入账资金扣，不足部分转入欠款池；平台 / 税款科目直接记负。返回新增欠款。"""
        balance = self.current(conn, entity_id, currency)
        if entity_id in HOUSE_ENTITIES:
            self.record(conn, entity_id, currency, {"settled": -amount}, ref=ref, recorded_at=recorded_at)
            return m.ZERO
        taken = min(amount, balance.free_settled)
        shortfall = amount - taken
        self.record(conn, entity_id, currency, {"settled": -taken, "debt": shortfall}, ref=ref, recorded_at=recorded_at)
        return shortfall

    def settle_release(self, conn, entity_id: str, currency: str, released: Decimal, *,
                       ref: Ref, recorded_at: dt.datetime) -> Decimal:
        """担保释放：把 released 从 pending 搬出。正数入账先还欠款；负数（如商家赔付骑手的空跑费）走扣款。"""
        balance = self.current(conn, entity_id, currency)
        deltas: dict[str, Decimal] = {"pending": -released}
        shortfall = m.ZERO
        if released > 0:
            repaid = min(released, balance.debt)
            deltas.update(debt=-repaid, settled=released - repaid)
        elif released < 0:
            if entity_id in HOUSE_ENTITIES:
                deltas["settled"] = released
            else:
                taken = min(-released, balance.free_settled)
                shortfall = -released - taken
                deltas.update(settled=-taken, debt=shortfall)
        self.record(conn, entity_id, currency, deltas, ref=ref, recorded_at=recorded_at)
        return shortfall

    def freeze(self, conn, entity_id: str, currency: str, amount: Decimal, *,
               ref: Ref, recorded_at: dt.datetime) -> None:
        """挂冻：只增加 frozen（允许超过当前可用额度，以锁定后续入账）。"""
        self.record(conn, entity_id, currency, {"frozen": amount}, ref=ref, recorded_at=recorded_at)

    def unfreeze(self, conn, entity_id: str, currency: str, amount: Decimal, *,
                 ref: Ref, recorded_at: dt.datetime) -> None:
        self.record(conn, entity_id, currency, {"frozen": -amount}, ref=ref, recorded_at=recorded_at)

    def repay(self, conn, entity_id: str, currency: str, amount: Decimal, *,
              ref: Ref, recorded_at: dt.datetime) -> Decimal:
        """主动追偿：用可用已入账资金偿还欠款；返回实际偿还额。"""
        balance = self.current(conn, entity_id, currency)
        repaid = min(amount, balance.debt, balance.free_settled)
        self.record(conn, entity_id, currency, {"settled": -repaid, "debt": -repaid}, ref=ref, recorded_at=recorded_at)
        return repaid

    # -------------------- 查询 --------------------
    def current(self, conn, entity_id: str, currency: str) -> Balances:
        row = conn.execute(_SELECT_ALL, (entity_id, currency)).fetchone()
        return Balances(**{name: Decimal(row[name]) for name in POOLS}) if row is not None else Balances()

    def currencies_of(self, conn, entity_id: str) -> list[str]:
        return [row[0] for row in conn.execute(
            "SELECT DISTINCT currency FROM pool_movements WHERE entity_id=? ORDER BY currency", (entity_id,)
        )]

    def as_of(self, conn, entity_id: str, currency: str, as_of: dt.datetime) -> Balances:
        """按知晓时间回放账户流水：只累计 recorded_at <= as_of 的变动。"""
        rows = conn.execute(
            f"SELECT {', '.join(POOLS)} FROM pool_movements"
            " WHERE entity_id=? AND currency=? AND recorded_at<=? ORDER BY seq",
            (entity_id, currency, tu.key(as_of)),
        )
        totals = dict.fromkeys(POOLS, m.ZERO)
        for row in rows:
            for pool in POOLS:
                totals[pool] += Decimal(row[pool])
        return Balances(**totals)
