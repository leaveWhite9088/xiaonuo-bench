# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算与回补（#25）。

**问题场景**：商家月初靠一笔 10000 大单跨过阶梯线，使当月后续几十笔订单
实时结算时都享受了二档低费率；月底那笔大单发生大额退款，全月真实有效净
成交额跌回 10000 以下——此时账本里已收的佣金就是多收了。

**处理办法**：月度清算按该月**最终真实有效净成交额**重算全月应缴超额累进
佣金，与账本中该月已收 / 已退佣金求差，生成幂等的 ``ADJUSTMENT`` 分录
（商家、平台、代理三方差额之和严格为 0）。

"有效净成交额" = 该月所有结算分录的 ``gmv_contrib`` 之和（退款分录以负数
冲减），因此天然包含"退单跌破门槛"的回补效果。
"""
from __future__ import annotations

import json
import sqlite3

import contracts
import ledger
import rules
import timeutil
from money import ZERO, fmt, quantize, to_decimal
from pricing import progressive_commission


class BracketError(Exception):
    """月度阶梯清算业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _merchant_tiers(conn: sqlite3.Connection, merchant_id: str, country: str, at_ts: str, decimals: int):
    """解析商家在清算时点适用的抽成阶梯（协议覆盖优先于国家规则）。"""
    contract = contracts.effective_contract(conn, None, merchant_id, at_ts, at_ts)
    if contract is not None and contract.get("commission_tiers"):
        return contract["commission_tiers"]
    rule = rules.active_rule(conn, country, at_ts, at_ts)
    if rule is None:
        return []
    return rule.get("commission_tiers") or []


def _merchant_stage(conn: sqlite3.Connection, merchant_id: str, period: str) -> str:
    row = conn.execute(
        "SELECT stage FROM ledger_entries WHERE merchant_id=? AND period=? AND entry_type=?"
        " ORDER BY seq DESC LIMIT 1",
        (merchant_id, period, ledger.ENTRY_SETTLEMENT),
    ).fetchone()
    return row["stage"] if row else ledger.STAGE_RELEASED


def settle_brackets(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#25 月度超额累进阶梯清算回补。"""
    settlement_id = str(payload.get("settlement_id") or "").strip()
    if not settlement_id:
        raise BracketError(400, "INVALID_REQUEST", "settlement_id 不能为空")
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    if not period:
        raise BracketError(400, "INVALID_REQUEST", "period 不能为空")
    settled_at = payload.get("settled_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    settled_ts = timeutil.sort_key(settled_at, "settled_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    prior = conn.execute(
        "SELECT payload, adjusted_count FROM period_settlements WHERE settlement_id=?", (settlement_id,)
    ).fetchone()
    if prior is not None:
        stored = json.loads(prior["payload"] or "{}")
        return 200, {
            "ok": True,
            "settlement_id": settlement_id,
            "period": stored.get("period", period),
            "adjusted_merchants_count": int(prior["adjusted_count"]),
            "adjustments": stored.get("adjustments", []),
        }

    decimals = rules.decimals_for_currency(conn, country)
    merchants = ledger.period_merchants(conn, country, period)
    adjustments = []
    for merchant_id in sorted(merchants):
        effective_gmv = ledger.merchant_gmv(conn, merchant_id, period)
        if effective_gmv <= ZERO:
            continue
        tiers = _merchant_tiers(conn, merchant_id, country, settled_ts, decimals)
        if not tiers:
            continue
        correct_platform, correct_agent = progressive_commission(tiers, ZERO, effective_gmv, decimals)
        booked_platform, booked_agent = ledger.merchant_period_commission(conn, merchant_id, period)
        delta_platform = quantize(correct_platform - booked_platform, decimals)
        delta_agent = quantize(correct_agent - booked_agent, decimals)
        delta_merchant = quantize(-(delta_platform + delta_agent), decimals)
        if delta_platform == ZERO and delta_agent == ZERO:
            continue

        currency = conn.execute(
            "SELECT currency FROM ledger_entries WHERE merchant_id=? AND period=? LIMIT 1",
            (merchant_id, period),
        ).fetchone()
        currency = currency["currency"] if currency else "EUR"
        stage = _merchant_stage(conn, merchant_id, period)
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger_entries").fetchone()[0] + 1
        ledger.write_entry(
            conn,
            ledger.Entry(
                entry_id=f"LE_ADJ{int(seq):06d}",
                seq=int(seq),
                order_id=f"BRACKET_{settlement_id}",
                event_type="BRACKET_ADJUSTMENT",
                entry_type=ledger.ENTRY_ADJUSTMENT,
                period=period,
                currency=currency,
                country=country,
                merchant_id=merchant_id,
                agent_id=None,
                merchant_delta=delta_merchant,
                platform_delta=delta_platform,
                agent_delta=delta_agent,
                tax_delta=ZERO,
                customer_cash_delta=ZERO,
                commission_platform=delta_platform,
                commission_agent=delta_agent,
                occurred_at=timeutil.display(settled_at),
                recorded_at=timeutil.display(recorded_at),
                occurred_ts=settled_ts,
                recorded_ts=recorded_ts,
                stage=stage,
                released_at=timeutil.display(recorded_at) if stage == ledger.STAGE_RELEASED else None,
                released_ts=recorded_ts if stage == ledger.STAGE_RELEASED else None,
                explanation=f"Monthly bracket settlement {period} for {merchant_id}",
                adjustment_id=settlement_id,
                decimals=decimals,
            ),
        )
        adjustments.append(
            {
                "merchant_id": merchant_id,
                "currency": currency,
                "delta_merchant_net": fmt(delta_merchant, decimals),
                "delta_platform_net": fmt(delta_platform, decimals),
                "delta_agent_net": fmt(delta_agent, decimals),
            }
        )

    conn.execute(
        "INSERT INTO period_settlements(settlement_id, country, period, settled_at, recorded_at,"
        " recorded_ts, adjusted_count, payload) VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(settlement_id) DO UPDATE SET adjusted_count=excluded.adjusted_count,"
        " payload=excluded.payload",
        (
            settlement_id,
            country,
            period,
            timeutil.display(settled_at),
            timeutil.display(recorded_at),
            recorded_ts,
            len(adjustments),
            json.dumps({"period": period, "adjustments": adjustments}, ensure_ascii=False),
        ),
    )
    return 200, {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }
