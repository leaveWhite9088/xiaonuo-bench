# -*- coding: utf-8 -*-
"""总账、担保释放与多资金池账户。

资金模型（每个"实体 x 币种"一组资金池）：

===========  ==========================================================
桶            含义
===========  ==========================================================
PENDING      已完单但尚未到担保期满的在途担保款
SETTLED      已释放的已入账结算款
FROZEN       争议冻结额度（对已入账资金的**占用**，可超额挂冻）
DEBT         实体欠平台的穿仓欠款（违约赔付、退款扣穿、罚没、增值扣费）
WITHDRAWN    历史累计提现
PENDING_WITHDRAWAL 提现在途
===========  ==========================================================

可用余额 ``available_balance = max(0, settled - frozen - debt)``。

**账本是唯一事实来源**：``ledger_entries`` 记录每一笔分录的六元组
（商家 / 平台 / 代理 / 骑手 / 税款 / 顾客现金），``balance_buckets``
只是它的聚合投影，用缩放整数做高频加减，保证并发下无浮点漂移。

**扣穿规则**：任何负向变动先在目标资金池（担保池或已入账池）内抵扣，
抵扣不足的部分自动转入 ``debt_balance``（穿仓欠款），绝不出现"负数可用
余额"。释放新结算款时优先自动冲抵欠款。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field

import periods
import timeutil
import transfers
from money import ZERO, fmt, from_scaled_int, quantize, to_decimal, to_scaled_int
from rules import decimals_for_currency

PLATFORM_ID = "PLATFORM"

BUCKET_PENDING = "PENDING"
BUCKET_SETTLED = "SETTLED"
BUCKET_FROZEN = "FROZEN"
BUCKET_DEBT = "DEBT"
BUCKET_WITHDRAWN = "WITHDRAWN"
BUCKET_PENDING_WITHDRAWAL = "PENDING_WITHDRAWAL"

ROLE_PLATFORM = "PLATFORM"
ROLE_MERCHANT = "MERCHANT"
ROLE_AGENT = "AGENT"
ROLE_RIDER = "RIDER"
ROLE_STORE = "STORE"
ROLE_NONE = "NONE"

STAGE_PENDING = "PENDING"
STAGE_RELEASED = "RELEASED"

ENTRY_SETTLEMENT = "SETTLEMENT"
ENTRY_REFUND = "REFUND"
ENTRY_DELIVERY_ADJUSTMENT = "DELIVERY_ADJUSTMENT"
ENTRY_DISPUTE = "DISPUTE_RESOLUTION"
ENTRY_VALUE_ADDED = "VALUE_ADDED_CHARGE"
ENTRY_ADJUSTMENT = "ADJUSTMENT"


class LedgerError(Exception):
    """账本/结算相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


@dataclass
class Entry:
    """一条总账分录（所有金额均为结算币种的定点金额）。"""

    entry_id: str
    seq: int
    order_id: str
    event_type: str
    entry_type: str
    period: str
    currency: str
    country: str
    merchant_id: str | None = None
    agent_id: str | None = None
    rider_id: str | None = None
    merchant_delta: object = ZERO
    platform_delta: object = ZERO
    agent_delta: object = ZERO
    rider_delta: object = ZERO
    tax_delta: object = ZERO
    customer_cash_delta: object = ZERO
    frozen_delta: object = ZERO
    commission_platform: object = ZERO
    commission_agent: object = ZERO
    delivery_paid: object = ZERO
    rider_income: object = ZERO
    occurred_at: str = ""
    recorded_at: str = ""
    occurred_ts: str = ""
    recorded_ts: str = ""
    delay_days: int = 0
    stage: str = STAGE_PENDING
    released_at: str | None = None
    released_ts: str | None = None
    mature_ts: str = ""
    explanation: str = ""
    net_goods: object = ZERO
    gmv_contrib: object = ZERO
    tax_breakdown: dict = field(default_factory=dict)
    settlement_kind: str = ""
    campaign_id: str | None = None
    refund_id: str | None = None
    dispute_id: str | None = None
    adjustment_id: str | None = None
    charge_id: str | None = None
    decimals: int = 2


# ------------------------------------------------------------ 资金桶 --------
def _bucket_row(conn: sqlite3.Connection, entity_id: str, currency: str, bucket: str):
    return conn.execute(
        "SELECT amount_scaled, decimals FROM balance_buckets WHERE entity_id=? AND currency=? AND bucket=?",
        (entity_id, currency, bucket),
    ).fetchone()


def bucket_amount(conn: sqlite3.Connection, entity_id: str, currency: str, bucket: str, decimals: int):
    row = _bucket_row(conn, entity_id, currency, bucket)
    if row is None:
        return ZERO
    return from_scaled_int(int(row["amount_scaled"]), int(row["decimals"]))


def apply_bucket_delta(
    conn: sqlite3.Connection,
    entity_id: str | None,
    currency: str,
    bucket: str,
    delta,
    decimals: int,
) -> None:
    """对某个资金池桶做增量更新（缩放整数，无浮点漂移）。"""
    if not entity_id:
        return
    delta = to_decimal(delta, "bucket_delta")
    if delta == ZERO:
        return
    row = _bucket_row(conn, entity_id, currency, bucket)
    current = int(row["amount_scaled"]) if row is not None else 0
    scale = int(row["decimals"]) if row is not None else int(decimals)
    new_value = current + to_scaled_int(delta, scale)
    conn.execute(
        "INSERT INTO balance_buckets(entity_id, currency, bucket, amount_scaled, decimals)"
        " VALUES(?,?,?,?,?) ON CONFLICT(entity_id, currency, bucket) DO UPDATE SET"
        " amount_scaled=excluded.amount_scaled, decimals=excluded.decimals",
        (entity_id, currency, bucket, new_value, scale),
    )


def apply_signed_delta(
    conn: sqlite3.Connection,
    entity_id: str | None,
    currency: str,
    bucket: str,
    delta,
    decimals: int,
    offset_debt: bool = False,
) -> None:
    """带"扣穿转欠款"语义的资金池变动。

    * 正向：若 ``offset_debt`` 为真，先冲抵欠款（释放结算款时自动追偿）；
    * 负向：先在目标池内抵扣，抵扣不足部分转入穿仓欠款池。
    """
    if not entity_id:
        return
    delta = to_decimal(delta, "delta")
    if delta == ZERO:
        return
    if delta > ZERO:
        if offset_debt:
            debt = bucket_amount(conn, entity_id, currency, BUCKET_DEBT, decimals)
            if debt > ZERO:
                offset = min(delta, debt)
                apply_bucket_delta(conn, entity_id, currency, BUCKET_DEBT, -offset, decimals)
                delta -= offset
        apply_bucket_delta(conn, entity_id, currency, bucket, delta, decimals)
        return
    current = bucket_amount(conn, entity_id, currency, bucket, decimals)
    absorb = min(-delta, current if current > ZERO else ZERO)
    if absorb > ZERO:
        apply_bucket_delta(conn, entity_id, currency, bucket, -absorb, decimals)
    rest = -delta - absorb
    if rest > ZERO:
        apply_bucket_delta(conn, entity_id, currency, BUCKET_DEBT, rest, decimals)


def apply_entry_buckets(conn: sqlite3.Connection, entry: Entry) -> None:
    """把一条分录的各方变动记入资金池。

    * **担保池（PENDING）**：直接冲减，允许出现负数（表示"退得比在途担保款还多"，
      待后续释放时与已入账池一并结算）；
    * **已入账池（SETTLED）**：扣穿成负数的部分自动转入穿仓欠款池
      （``debt_balance``），可用余额恒不为负。
    """
    decimals = entry.decimals
    settled = entry.stage == STAGE_RELEASED
    for entity_id, delta in (
        (entry.merchant_id, entry.merchant_delta),
        (PLATFORM_ID, entry.platform_delta),
        (entry.agent_id, entry.agent_delta),
        (entry.rider_id, entry.rider_delta),
    ):
        if not entity_id:
            continue
        if settled:
            apply_signed_delta(conn, entity_id, entry.currency, BUCKET_SETTLED, delta, decimals, offset_debt=True)
        else:
            apply_bucket_delta(conn, entity_id, entry.currency, BUCKET_PENDING, delta, decimals)
    if to_decimal(entry.frozen_delta, "frozen_delta") != ZERO and entry.merchant_id:
        apply_bucket_delta(
            conn, entry.merchant_id, entry.currency, BUCKET_FROZEN, entry.frozen_delta, decimals
        )


# ------------------------------------------------------------ 账本写入 ------
def entry_id_for(order_seq: int, suffix: str = "") -> str:
    return f"LE_{int(order_seq):04d}{suffix}"


def write_entry(conn: sqlite3.Connection, entry: Entry) -> str:
    """写入一条总账分录并同步各方资金池（同一事务内完成）。

    **会计期间路由**：自然归属期间若已封账，自动顺延到该国第一个未关账期间，
    保证"已关账期间严禁再插入历史分录"的红线。
    """
    decimals = entry.decimals
    mature_ts = entry.mature_ts or timeutil.plus_days(entry.occurred_ts, entry.delay_days)
    entry.period = periods.resolve_period(
        conn, entry.country, entry.period, timeutil.period_of(entry.recorded_ts)
    )
    zero_settlement = (
        to_decimal(entry.merchant_delta) == ZERO
        and to_decimal(entry.platform_delta) == ZERO
        and to_decimal(entry.agent_delta) == ZERO
        and to_decimal(entry.rider_delta) == ZERO
        and to_decimal(entry.tax_delta) == ZERO
        and to_decimal(entry.frozen_delta) == ZERO
    )
    if entry.stage == STAGE_PENDING and zero_settlement:
        # 全额退款等零额结清没有在途资金，直接视为已结清
        entry.stage = STAGE_RELEASED
        entry.released_at = entry.recorded_at
        entry.released_ts = entry.recorded_ts

    conn.execute(
        "INSERT INTO ledger_entries(entry_id, seq, order_id, event_type, entry_type, period, currency,"
        " country, merchant_id, agent_id, rider_id, merchant_delta, platform_delta, agent_delta,"
        " rider_delta, tax_delta, customer_cash_delta, occurred_at, occurred_ts, recorded_at,"
        " recorded_ts, released_at, released_ts, mature_ts, delay_days, stage, explanation,"
        " net_goods, gmv_contrib, tax_breakdown, settlement_kind, commission_platform, commission_agent,"
        " delivery_paid, rider_income, gross_goods, frozen_delta, campaign_id, refund_id, dispute_id,"
        " adjustment_id, charge_id)"
        " VALUES(" + ",".join(["?"] * 42) + ")",
        (
            entry.entry_id,
            int(entry.seq),
            entry.order_id,
            entry.event_type,
            entry.entry_type,
            entry.period,
            entry.currency,
            entry.country,
            entry.merchant_id,
            entry.agent_id,
            entry.rider_id,
            fmt(to_decimal(entry.merchant_delta), decimals),
            fmt(to_decimal(entry.platform_delta), decimals),
            fmt(to_decimal(entry.agent_delta), decimals),
            fmt(to_decimal(entry.rider_delta), decimals),
            fmt(to_decimal(entry.tax_delta), decimals),
            fmt(to_decimal(entry.customer_cash_delta), decimals),
            entry.occurred_at,
            entry.occurred_ts,
            entry.recorded_at,
            entry.recorded_ts,
            entry.released_at,
            entry.released_ts,
            mature_ts,
            int(entry.delay_days),
            entry.stage,
            entry.explanation,
            fmt(to_decimal(entry.net_goods), decimals),
            fmt(to_decimal(entry.gmv_contrib), decimals),
            json.dumps(
                {k: fmt(to_decimal(v), decimals) for k, v in (entry.tax_breakdown or {}).items()},
                ensure_ascii=False,
                sort_keys=True,
            ),
            entry.settlement_kind,
            fmt(to_decimal(entry.commission_platform), decimals),
            fmt(to_decimal(entry.commission_agent), decimals),
            fmt(to_decimal(entry.delivery_paid), decimals),
            fmt(to_decimal(entry.rider_income), decimals),
            fmt(to_decimal(entry.net_goods), decimals),
            fmt(to_decimal(entry.frozen_delta), decimals),
            entry.campaign_id,
            entry.refund_id,
            entry.dispute_id,
            entry.adjustment_id,
            entry.charge_id,
        ),
    )
    apply_entry_buckets(conn, entry)
    return entry.entry_id


def _orders_of(conn: sqlite3.Connection, order_ids) -> dict:
    """批量取订单行（避免逐条查询）。"""
    unique = {oid for oid in order_ids if oid}
    if not unique:
        return {}
    placeholders = ",".join(["?"] * len(unique))
    rows = conn.execute(
        f"SELECT order_id, store_id, merchant_id, agent_id, country FROM orders WHERE order_id IN ({placeholders})",
        list(unique),
    ).fetchall()
    return {row["order_id"]: row for row in rows}


# ------------------------------------------------------------ 担保释放 ------
def release_settlements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#10 批量释放到期担保款。同一 release_id 重复调用严格幂等。"""
    release_id = str(payload.get("release_id") or "").strip()
    if not release_id:
        raise LedgerError(400, "INVALID_REQUEST", "release_id 不能为空")
    country = str(payload.get("country") or "").strip().upper()
    release_until = payload.get("release_until") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    release_until_ts = timeutil.sort_key(release_until, "release_until")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    prior = conn.execute(
        "SELECT released_count FROM release_batches WHERE release_id=?", (release_id,)
    ).fetchone()
    if prior is not None:
        return 200, {"ok": True, "release_id": release_id, "released_orders_count": int(prior[0])}

    params: list = [STAGE_PENDING, release_until_ts]
    sql = ("SELECT entry_id, order_id, currency, merchant_id, agent_id, rider_id, merchant_delta,"
           " platform_delta, agent_delta, rider_delta FROM ledger_entries"
           " WHERE stage=? AND mature_ts<=?")
    if country:
        sql += " AND country=?"
        params.append(country)
    sql += " ORDER BY mature_ts, seq"
    rows = conn.execute(sql, params).fetchall()

    # 过户承债模式：在途担保款的实际收款方可能已切换到新商家
    order_map = _orders_of(conn, [row["order_id"] for row in rows])
    credited_map = {}
    for row in rows:
        order = order_map.get(row["order_id"])
        if order is not None:
            credited_map[row["entry_id"]] = transfers.credited_parties(conn, order, recorded_ts)

    decimals_cache: dict[str, int] = {}
    for row in rows:
        currency = row["currency"]
        decimals = decimals_cache.get(currency)
        if decimals is None:
            decimals = decimals_for_currency(conn, currency)
            decimals_cache[currency] = decimals
        credited = credited_map.get(row["entry_id"])
        merchant_id = credited[0] if credited else row["merchant_id"]
        agent_id = credited[1] if credited else row["agent_id"]
        for entity_id, delta_key in (
            (merchant_id, "merchant_delta"),
            (PLATFORM_ID, "platform_delta"),
            (agent_id, "agent_delta"),
            (row["rider_id"], "rider_delta"),
        ):
            if not entity_id:
                continue
            delta = to_decimal(row[delta_key], delta_key)
            if delta == ZERO:
                continue
            # 担保池中的该笔金额整体结转到已入账池（正负都一并搬过去，保持账实一致）
            apply_bucket_delta(conn, entity_id, currency, BUCKET_PENDING, -delta, decimals)
            # 释放入账时优先冲抵历史欠款（自动追偿）；负数则扣穿转欠款
            apply_signed_delta(conn, entity_id, currency, BUCKET_SETTLED, delta, decimals, offset_debt=True)
        conn.execute(
            "UPDATE ledger_entries SET stage=?, released_at=?, released_ts=? WHERE entry_id=?",
            (STAGE_RELEASED, timeutil.display(recorded_at), recorded_ts, row["entry_id"]),
        )

    conn.execute(
        "INSERT INTO release_batches(release_id, country, release_until, release_until_ts, released_at,"
        " released_ts, released_count) VALUES(?,?,?,?,?,?,?)"
        " ON CONFLICT(release_id) DO UPDATE SET released_count=excluded.released_count",
        (
            release_id,
            country,
            timeutil.display(release_until),
            release_until_ts,
            timeutil.display(recorded_at),
            recorded_ts,
            len(rows),
        ),
    )
    return 200, {"ok": True, "release_id": release_id, "released_orders_count": len(rows)}


# ------------------------------------------------------------ 账户余额 ------
def entity_role(conn: sqlite3.Connection, entity_id: str) -> str:
    """判断资金主体在账本中的角色（决定取哪一列分录）。"""
    if entity_id == PLATFORM_ID:
        return ROLE_PLATFORM
    row = conn.execute(
        "SELECT node_type FROM org_versions WHERE node_id=? ORDER BY effective_ts DESC, recorded_ts DESC LIMIT 1",
        (entity_id,),
    ).fetchone()
    if row is not None:
        node_type = row[0]
        if node_type == "MERCHANT":
            return ROLE_MERCHANT
        if node_type == "AGENT":
            return ROLE_AGENT
        if node_type == "STORE":
            return ROLE_STORE
        return ROLE_NONE
    row = conn.execute("SELECT 1 FROM rider_versions WHERE rider_id=? LIMIT 1", (entity_id,)).fetchone()
    return ROLE_RIDER if row is not None else ROLE_NONE


def _available(settled, frozen, debt):
    value = settled - frozen - debt
    return value if value > ZERO else ZERO


def _balance_from_buckets(conn: sqlite3.Connection, entity_id: str, currency: str, decimals: int) -> dict:
    pending = bucket_amount(conn, entity_id, currency, BUCKET_PENDING, decimals)
    settled = bucket_amount(conn, entity_id, currency, BUCKET_SETTLED, decimals)
    frozen = bucket_amount(conn, entity_id, currency, BUCKET_FROZEN, decimals)
    debt = bucket_amount(conn, entity_id, currency, BUCKET_DEBT, decimals)
    withdrawn = bucket_amount(conn, entity_id, currency, BUCKET_WITHDRAWN, decimals)
    pending_withdrawal = bucket_amount(conn, entity_id, currency, BUCKET_PENDING_WITHDRAWAL, decimals)
    return {
        "pending_balance": pending,
        "settled_balance": settled,
        "frozen_balance": frozen,
        "debt_balance": debt,
        "withdrawn_total": withdrawn,
        "pending_withdrawal": pending_withdrawal,
        "available_balance": _available(settled, frozen, debt),
    }


def _balance_as_of(conn: sqlite3.Connection, entity_id: str, role: str, currency: str, as_of_ts: str) -> dict:
    """时点视图：按账本重放（避免为 as_of 额外维护一份快照表）。"""
    if role == ROLE_PLATFORM:
        sql = ("SELECT merchant_delta, platform_delta, agent_delta, rider_delta, released_ts"
               " FROM ledger_entries WHERE currency=? AND occurred_ts<=?")
        params = [currency, as_of_ts]
    else:
        column = {ROLE_MERCHANT: "merchant_delta", ROLE_AGENT: "agent_delta", ROLE_RIDER: "rider_delta"}[role]
        key = {ROLE_MERCHANT: "merchant_id", ROLE_AGENT: "agent_id", ROLE_RIDER: "rider_id"}[role]
        sql = ("SELECT merchant_delta, platform_delta, agent_delta, rider_delta, released_ts"
               f" FROM ledger_entries WHERE currency=? AND occurred_ts<=? AND {key}=?")
        params = [currency, as_of_ts, entity_id]

    pending = ZERO
    settled = ZERO
    debt = ZERO
    for row in conn.execute(sql, params):
        delta = to_decimal(row[column], "delta")
        if delta == ZERO:
            continue
        released_ts = row["released_ts"]
        if delta < ZERO:
            debt += -delta
            continue
        if released_ts is not None and released_ts <= as_of_ts:
            settled += delta
        else:
            pending += delta
    return {
        "pending_balance": pending,
        "settled_balance": settled,
        "frozen_balance": ZERO,
        "debt_balance": debt,
        "withdrawn_total": ZERO,
        "pending_withdrawal": ZERO,
        "available_balance": _available(settled, ZERO, debt),
    }


def account_balance(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    decimals: int,
    as_of_ts: str | None = None,
) -> dict:
    """#11 实体多资金池账户查询。"""
    role = entity_role(conn, entity_id)
    if role in (ROLE_NONE, ROLE_STORE):
        data = {key: ZERO for key in (
            "pending_balance", "settled_balance", "frozen_balance", "debt_balance",
            "withdrawn_total", "pending_withdrawal", "available_balance")}
    elif as_of_ts:
        data = _balance_as_of(conn, entity_id, role, currency, as_of_ts)
    else:
        data = _balance_from_buckets(conn, entity_id, currency, decimals)
    return {key: fmt(value, decimals) for key, value in data.items()}


# ------------------------------------------------------- 商家月度 GMV --------
def merchant_gmv(conn: sqlite3.Connection, merchant_id: str | None, period: str):
    """商家当月累计**有效**不含税商品成交额（已扣减退款部分）。"""
    if not merchant_id:
        return ZERO
    total = ZERO
    for row in conn.execute(
        "SELECT gmv_contrib FROM ledger_entries WHERE merchant_id=? AND period=?", (merchant_id, period)
    ):
        total += to_decimal(row["gmv_contrib"], "gmv_contrib")
    return total


def merchant_period_commission(conn: sqlite3.Connection, merchant_id: str, period: str) -> tuple:
    """商家当月已入账的（平台佣金, 代理佣金）合计，用于月度阶梯清算求差。"""
    platform_total = ZERO
    agent_total = ZERO
    for row in conn.execute(
        "SELECT commission_platform, commission_agent FROM ledger_entries"
        " WHERE merchant_id=? AND period=? AND entry_type IN (?,?)",
        (merchant_id, period, ENTRY_SETTLEMENT, ENTRY_REFUND),
    ):
        platform_total += to_decimal(row["commission_platform"], "commission_platform")
        agent_total += to_decimal(row["commission_agent"], "commission_agent")
    return platform_total, agent_total


def period_merchants(conn: sqlite3.Connection, country: str, period: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT merchant_id FROM ledger_entries WHERE country=? AND period=? AND merchant_id IS NOT NULL",
        (country, period),
    ).fetchall()
    return [row[0] for row in rows]
