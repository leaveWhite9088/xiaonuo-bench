# -*- coding: utf-8 -*-
"""多币种官方牌价与换汇点差。

- 跨境订单结算用**中间牌价**锁定折算（不扣点差）；
- 跨币种提现打款用**扣点差后的牌价**：effective_rate = rate * (1 - spread_bps / 10000)。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from errors import bad_request, not_found
from money import ONE, ZERO, divide, fmt, multiply, parse_amount, quantize

RATE_DECIMALS = 4
BPS_DIVISOR = Decimal("10000")


def upsert_rate(conn, payload: dict) -> dict:
    base = (payload.get("base_currency") or "").strip().upper()
    quote = (payload.get("quote_currency") or "").strip().upper()
    if not base or not quote:
        raise bad_request("base_currency / quote_currency 缺失")
    rate = parse_amount(payload.get("rate"), "rate")
    if rate <= ZERO:
        raise bad_request("rate 必须为正")
    try:
        spread_bps = int(payload.get("spread_bps", 0) or 0)
    except (TypeError, ValueError):
        raise bad_request("spread_bps 必须是整数")
    if spread_bps < 0:
        raise bad_request("spread_bps 不能为负")
    effective_date = payload["_effective_date"]
    conn.execute(
        """INSERT INTO fx_rates (base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(base_currency, quote_currency, effective_date) DO UPDATE SET
             rate = excluded.rate, spread_bps = excluded.spread_bps, recorded_at = excluded.recorded_at""",
        (base, quote, str(rate), spread_bps, effective_date, payload["_recorded_at"]),
    )
    return {"ok": True, "base_currency": base, "quote_currency": quote,
            "effective_date": effective_date}


def latest_rate(conn, base: str, quote: str, date: str, as_of: str | None = None):
    """返回 effective_date <= date 的最新生效（且已记录）牌价。"""
    sql = ("SELECT * FROM fx_rates WHERE base_currency = ? AND quote_currency = ?"
           " AND effective_date <= ?")
    params: list[Any] = [base.upper(), quote.upper(), date]
    if as_of:
        sql += " AND recorded_at <= ?"
        params.append(as_of)
    sql += " ORDER BY effective_date DESC, recorded_at DESC, id DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def effective_rate(rate: Decimal, spread_bps: int) -> Decimal:
    return multiply(rate, ONE - divide(Decimal(spread_bps), BPS_DIVISOR))


def quote(conn, base: str, quote_ccy: str, date: str, as_of: str | None) -> dict:
    row = latest_rate(conn, base, quote_ccy, date, as_of)
    if row is None:
        raise not_found(f"未配置 {base}/{quote_ccy} 在 {date} 的牌价", "FX_RATE_NOT_FOUND")
    rate = parse_amount(row["rate"], "rate")
    spread = int(row["spread_bps"])
    return {
        "ok": True,
        "base_currency": row["base_currency"],
        "quote_currency": row["quote_currency"],
        "effective_date": row["effective_date"],
        "rate": fmt(rate, RATE_DECIMALS),
        "spread_bps": spread,
        "effective_rate_after_spread": fmt(effective_rate(rate, spread), RATE_DECIMALS),
    }


def conversion_rate(conn, from_ccy: str, to_ccy: str, date: str,
                    as_of: str | None = None) -> Decimal | None:
    """from → to 的中间牌价；只配了反向货币对时按倒数折算。"""
    if from_ccy.upper() == to_ccy.upper():
        return ONE
    row = latest_rate(conn, from_ccy, to_ccy, date, as_of)
    if row is not None:
        return parse_amount(row["rate"], "rate")
    inverse = latest_rate(conn, to_ccy, from_ccy, date, as_of)
    if inverse is not None:
        return divide(ONE, parse_amount(inverse["rate"], "rate"))
    return None


def payout_rate(conn, from_ccy: str, to_ccy: str, date: str,
                as_of: str | None = None) -> Decimal | None:
    """提现打款牌价：取中间牌价后扣除点差；同币种不扣点差。"""
    if from_ccy.upper() == to_ccy.upper():
        return ONE
    row = latest_rate(conn, from_ccy, to_ccy, date, as_of)
    if row is not None:
        return effective_rate(parse_amount(row["rate"], "rate"), int(row["spread_bps"]))
    inverse = latest_rate(conn, to_ccy, from_ccy, date, as_of)
    if inverse is not None:
        base_rate = divide(ONE, parse_amount(inverse["rate"], "rate"))
        return effective_rate(base_rate, int(inverse["spread_bps"]))
    return None
