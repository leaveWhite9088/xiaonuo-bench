# -*- coding: utf-8 -*-
"""官方中间牌价、换汇点差与折后报价（#29–#30）。

牌价方向约定：``rate`` 表示 1 单位 ``base_currency`` 可兑换多少 ``quote_currency``
（例如 EUR→USD rate=1.1000 表示 1 EUR = 1.10 USD）。

跨境打款时还要扣银行换汇点差::

    effective_rate = rate * (1 - spread_bps / 10000)

跨境订单结算时按**下单日不晚于**的最新牌价锁定汇率；后续退款沿用原单锁定的
汇率，避免汇兑损益错配。
"""
from __future__ import annotations

import sqlite3

import timeutil
from money import ZERO, fmt, quantize, to_decimal

DEFAULT_SPREAD_BPS = 0


class FxError(Exception):
    """汇率相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()
    return int(row[0]) + 1


def upsert_rate(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#29 维护汇率牌价与换汇点差。"""
    base = str(payload.get("base_currency") or "").strip().upper()
    quote = str(payload.get("quote_currency") or "").strip().upper()
    if not base or not quote:
        raise FxError(400, "INVALID_REQUEST", "base_currency / quote_currency 不能为空")
    if base == quote:
        raise FxError(400, "INVALID_REQUEST", "基准币种与报价币种不能相同")
    rate = to_decimal(payload.get("rate", "0"), "rate")
    if rate <= ZERO:
        raise FxError(400, "INVALID_AMOUNT", "rate 必须为正")
    try:
        spread = int(payload.get("spread_bps", 0))
    except (TypeError, ValueError):
        raise FxError(400, "INVALID_REQUEST", "spread_bps 必须为整数") from None
    if spread < 0:
        raise FxError(400, "INVALID_REQUEST", "spread_bps 不能为负")
    effective_date = str(payload.get("effective_date") or "").strip()[:10]
    if not effective_date:
        raise FxError(400, "INVALID_REQUEST", "effective_date 不能为空")
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    conn.execute(
        "INSERT INTO fx_rates(base_currency, quote_currency, effective_date, rate, spread_bps,"
        " recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(base_currency, quote_currency, effective_date) DO UPDATE SET rate=excluded.rate,"
        " spread_bps=excluded.spread_bps, recorded_at=excluded.recorded_at, recorded_ts=excluded.recorded_ts",
        (
            base,
            quote,
            effective_date,
            fmt(rate, 8),
            spread,
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            _next_seq(conn, "fx_rates"),
        ),
    )
    return 200, {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": effective_date,
    }


def lookup_rate(
    conn: sqlite3.Connection,
    base: str,
    quote: str,
    date: str,
    as_of_ts: str | None = None,
):
    """取不晚于 date 的最新已记录牌价。"""
    as_of = as_of_ts or timeutil.now_sort()
    row = conn.execute(
        "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date<=?"
        " AND recorded_ts<=? ORDER BY effective_date DESC, seq DESC LIMIT 1",
        (base.upper(), quote.upper(), date, as_of),
    ).fetchone()
    if row is None:
        # 反向牌价：若维护的是 quote->base，则取倒数
        row = conn.execute(
            "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date<=?"
            " AND recorded_ts<=? ORDER BY effective_date DESC, seq DESC LIMIT 1",
            (quote.upper(), base.upper(), date, as_of),
        ).fetchone()
        if row is None:
            return None
        return {
            "rate": ONE_OVER(to_decimal(row["rate"], "rate")),
            "spread_bps": int(row["spread_bps"]),
            "effective_date": row["effective_date"],
        }
    return {
        "rate": to_decimal(row["rate"], "rate"),
        "spread_bps": int(row["spread_bps"]),
        "effective_date": row["effective_date"],
    }


def ONE_OVER(value):
    from money import ONE

    return ONE / value


def effective_rate(rate, spread_bps: int):
    """扣除点差后的实际折算汇率。"""
    from money import ONE

    return rate * (ONE - (to_decimal(spread_bps, "spread_bps") / 10000))


def quote_rate(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    """#30 查询汇率与折后提现牌价。"""
    base = str(query.get("base") or "").strip().upper()
    quote = str(query.get("quote") or "").strip().upper()
    if not base or not quote:
        raise FxError(400, "INVALID_REQUEST", "base / quote 不能为空")
    date = str(query.get("date") or timeutil.now().strftime("%Y-%m-%d")).strip()[:10]
    as_of = query.get("as_of")
    as_of_ts = timeutil.sort_key(as_of, "as_of") if as_of else timeutil.now_sort()
    found = lookup_rate(conn, base, quote, date, as_of_ts)
    if found is None:
        raise FxError(404, "FX_RATE_NOT_FOUND", f"未配置 {base}/{quote} 在 {date} 的牌价")
    rate = found["rate"]
    spread = found["spread_bps"]
    after = effective_rate(rate, spread)
    return 200, {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": found["effective_date"],
        "rate": fmt(rate, 8),
        "spread_bps": spread,
        "effective_rate_after_spread": fmt(after, 8),
    }
