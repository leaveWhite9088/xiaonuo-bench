# -*- coding: utf-8 -*-
"""货币对官方牌价与换汇点差（#29/#30）。"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal

from money import MoneyError, fmt_fx, parse_decimal


@dataclass
class FxRateView:
    base_currency: str
    quote_currency: str
    rate: Decimal
    spread_bps: int
    effective_date: str

    @property
    def effective_rate(self) -> Decimal:
        return self.rate * (Decimal(1) - Decimal(self.spread_bps) / Decimal(10000))


def upsert_fx_rate(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    base = payload.get("base_currency")
    quote = payload.get("quote_currency")
    effective_date = payload.get("effective_date")
    if not base or not quote or not effective_date:
        return 400, {"ok": False, "error": "MISSING_FIELD",
                     "detail": "base_currency/quote_currency/effective_date 必填"}
    try:
        rate = parse_decimal(payload.get("rate"), "rate")
        if rate <= 0:
            raise MoneyError("rate 必须为正数")
        spread = int(payload.get("spread_bps") or 0)
    except (MoneyError, TypeError, ValueError) as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    conn.execute(
        """INSERT INTO fx_rates (base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(base_currency, quote_currency, effective_date)
           DO UPDATE SET rate = excluded.rate, spread_bps = excluded.spread_bps,
                         recorded_at = excluded.recorded_at""",
        (base, quote, str(rate), spread, effective_date,
         payload.get("recorded_at") or f"{effective_date}T00:00:00Z"),
    )
    return 200, {"ok": True, "base_currency": base, "quote_currency": quote,
                 "effective_date": effective_date}


def find_rate(conn: sqlite3.Connection, base: str, quote: str, date: str,
              as_of: str | None = None) -> FxRateView | None:
    """不晚于 date 最新生效（且已记录）的牌价。"""
    if base == quote:
        return FxRateView(base, quote, Decimal("1"), 0, date)
    rows = conn.execute(
        """SELECT * FROM fx_rates
           WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ?
           ORDER BY effective_date DESC, recorded_at DESC""",
        (base, quote, date),
    ).fetchall()
    for row in rows:
        if as_of and row["recorded_at"] > as_of:
            continue
        return FxRateView(base, quote, parse_decimal(row["rate"]),
                          int(row["spread_bps"]), row["effective_date"])
    return None


def get_fx_quote(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    base = query.get("base")
    quote = query.get("quote")
    date = query.get("date")
    if not base or not quote or not date:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "base/quote/date 必填"}
    view = find_rate(conn, base, quote, date, query.get("as_of") or None)
    if view is None:
        return 404, {"ok": False, "error": "NOT_FOUND",
                     "detail": f"未配置 {base}->{quote} 牌价"}
    return 200, {
        "ok": True,
        "base_currency": view.base_currency,
        "quote_currency": view.quote_currency,
        "effective_date": view.effective_date,
        "rate": fmt_fx(view.rate),
        "spread_bps": view.spread_bps,
        "effective_rate_after_spread": fmt_fx(view.effective_rate),
    }
