# -*- coding: utf-8 -*-
"""年度返点与累进佣金跨期追溯重算（#37）。

财务调用该接口时**不会告知目标落账月份**，系统必须自行推导并落入**最早可用
未关账期间**（响应返回 ``resolved_period``）。

重算逻辑：

1. 汇总该国指定年度内各商家的**有效不含税净成交额**（已扣减退款），归属商家
   按门店过户模式裁定（``ASSUME_LIABILITIES`` 下该门店全年订单并入新商家）；
2. 逐月按**超额累进**重算该月应缴佣金（跨月累计 GMV 决定档位）；
3. 按 ``annual_rebate_tiers`` 取满足 ``min_annual_gmv <= 全年有效净成交额`` 的
   最高一档返利率，由平台返还商家；
4. 与账本中已入账的佣金及历史调整项求净差额，幂等写入 ``ADJUSTMENT`` 分录
   （商家 / 平台 / 代理三方差额之和严格为 0）。
"""
from __future__ import annotations

import json
import sqlite3

import contracts
import ledger
import periods
import rules
import timeutil
import transfers
from money import ZERO, fmt, quantize, to_decimal
from pricing import annual_rebate_rate, progressive_commission


class RebateError(Exception):
    """年度返点重算业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _year_periods(year: int) -> list[str]:
    return [f"{year:04d}-{month:02d}" for month in range(1, 13)]


def recalculate(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#37 年度返点与累进佣金跨期追溯重算。"""
    recalc_id = str(payload.get("recalc_id") or "").strip()
    if not recalc_id:
        raise RebateError(400, "INVALID_REQUEST", "recalc_id 不能为空")
    country = str(payload.get("country") or "").strip().upper()
    if not country:
        raise RebateError(400, "INVALID_REQUEST", "country 不能为空")
    try:
        year = int(payload.get("year"))
    except (TypeError, ValueError):
        raise RebateError(400, "INVALID_REQUEST", "year 必须为整数") from None
    recalculated_at = payload.get("recalculated_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or recalculated_at
    recalc_ts = timeutil.sort_key(recalculated_at, "recalculated_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    prior = conn.execute("SELECT * FROM recalc_runs WHERE recalc_id=?", (recalc_id,)).fetchone()
    if prior is not None:
        stored = json.loads(prior["payload"] or "{}")
        return 200, {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": prior["resolved_period"],
            "adjustments": stored.get("adjustments", []),
        }

    natural_period = timeutil.period_of(recalc_ts)
    resolved_period = periods.resolve_period(
        conn, country, natural_period, timeutil.period_of(recorded_ts)
    )
    decimals = rules.decimals_for_currency(conn, country)

    # 1) 汇总年度内各商家的有效净成交额（按过户模式裁定归属）
    year_prefix = f"{year:04d}-"
    entries = conn.execute(
        "SELECT * FROM ledger_entries WHERE country=? AND period LIKE ? ORDER BY seq",
        (country, f"{year_prefix}%"),
    ).fetchall()
    order_stores = {}
    order_ids = {row["order_id"] for row in entries}
    if order_ids:
        placeholders = ",".join(["?"] * len(order_ids))
        for row in conn.execute(
            f"SELECT order_id, store_id FROM orders WHERE order_id IN ({placeholders})", list(order_ids)
        ):
            order_stores[row["order_id"]] = row["store_id"]

    gmv_by: dict = {}
    booked_by: dict = {}
    merchants: set = set()
    for row in entries:
        store_id = order_stores.get(row["order_id"])
        merchant_id = transfers.year_attribution_merchant(conn, store_id, year) or row["merchant_id"]
        if not merchant_id:
            continue
        merchants.add(merchant_id)
        bucket = gmv_by.setdefault(merchant_id, {})
        bucket[row["period"]] = bucket.get(row["period"], ZERO) + to_decimal(
            row["gmv_contrib"], "gmv_contrib"
        )
        booked = booked_by.setdefault(merchant_id, {"platform": ZERO, "agent": ZERO})
        booked["platform"] += to_decimal(row["commission_platform"], "commission_platform")
        booked["agent"] += to_decimal(row["commission_agent"], "commission_agent")

    # 2) 逐月重算超额累进佣金 + 年度返点，与账本求差
    adjustments = []
    rule = rules.active_rule(conn, country, recalc_ts, recorded_ts)
    for merchant_id in sorted(merchants):
        monthly = gmv_by.get(merchant_id, {})
        contract = contracts.effective_contract(conn, None, merchant_id, recalc_ts, recorded_ts)
        tiers = None
        if contract is not None and contract.get("commission_tiers"):
            tiers = contract["commission_tiers"]
        if tiers is None:
            tiers = (rule or {}).get("commission_tiers") or []
        cumulative = ZERO
        correct_platform = ZERO
        correct_agent = ZERO
        for period in _year_periods(year):
            amount = monthly.get(period, ZERO)
            if amount <= ZERO:
                continue
            pc, ac = progressive_commission(tiers, cumulative, amount, decimals)
            correct_platform += pc
            correct_agent += ac
            cumulative += amount
        annual_gmv = sum(monthly.values(), ZERO)
        rebate_rate = annual_rebate_rate(rule or {}, annual_gmv)
        rebate = quantize(annual_gmv * rebate_rate, decimals)

        booked = booked_by.get(merchant_id, {"platform": ZERO, "agent": ZERO})
        delta_platform = quantize((correct_platform - rebate) - booked["platform"], decimals)
        delta_agent = quantize(correct_agent - booked["agent"], decimals)
        delta_merchant = quantize(-(delta_platform + delta_agent), decimals)
        if delta_platform == ZERO and delta_agent == ZERO and delta_merchant == ZERO:
            continue

        currency_row = conn.execute(
            "SELECT currency FROM ledger_entries WHERE merchant_id=? AND country=? LIMIT 1",
            (merchant_id, country),
        ).fetchone()
        currency = currency_row["currency"] if currency_row else "EUR"
        seq = int(conn.execute("SELECT COALESCE(MAX(seq),0) FROM ledger_entries").fetchone()[0]) + 1
        ledger.write_entry(
            conn,
            ledger.Entry(
                entry_id=f"LE_REB{int(seq):06d}",
                seq=seq,
                order_id=f"REBATE_{recalc_id}",
                event_type="REBATE_RECALC",
                entry_type=ledger.ENTRY_ADJUSTMENT,
                period=resolved_period,
                currency=currency,
                country=country,
                merchant_id=merchant_id,
                merchant_delta=delta_merchant,
                platform_delta=delta_platform,
                agent_delta=delta_agent,
                tax_delta=ZERO,
                customer_cash_delta=ZERO,
                commission_platform=delta_platform,
                commission_agent=delta_agent,
                occurred_at=timeutil.display(recalculated_at),
                recorded_at=timeutil.display(recorded_at),
                occurred_ts=recalc_ts,
                recorded_ts=recorded_ts,
                stage=ledger.STAGE_RELEASED,
                released_at=timeutil.display(recorded_at),
                released_ts=recorded_ts,
                explanation=f"Annual rebate recalculation {year} ({recalc_id})",
                adjustment_id=recalc_id,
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
        "INSERT INTO recalc_runs(recalc_id, country, year, resolved_period, adjusted_count, payload,"
        " recorded_at, recorded_ts) VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(recalc_id) DO NOTHING",
        (
            recalc_id,
            country,
            year,
            resolved_period,
            len(adjustments),
            json.dumps({"adjustments": adjustments}, ensure_ascii=False),
            timeutil.display(recorded_at),
            recorded_ts,
        ),
    )
    return 200, {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }
