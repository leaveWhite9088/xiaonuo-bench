# -*- coding: utf-8 -*-
"""多币种官方牌价、换汇点差与折后提现牌价。"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

from money import AmountError, parse_decimal

_BPS = Decimal(10000)


def currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    return 0 if str(currency).upper() == "JPY" else 2


def upsert_fx(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    base = payload.get("base_currency")
    quote = payload.get("quote_currency")
    date = payload.get("effective_date")
    if not base or not quote or not date:
        return 400, {"ok": False, "error": "INVALID_FX_RATE"}
    try:
        rate = parse_decimal(payload.get("rate"), "rate")
        spread = int(payload.get("spread_bps", 0) or 0)
    except (AmountError, TypeError, ValueError) as exc:
        return 400, {"ok": False, "error": "INVALID_FX_RATE", "detail": str(exc)}
    if rate <= 0 or spread < 0 or spread >= 10000:
        return 400, {"ok": False, "error": "INVALID_FX_RATE"}
    conn.execute(
        "INSERT INTO fx_rates(base_currency, quote_currency, effective_date, rate, spread_bps, decimals, "
        "recorded_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(base_currency, quote_currency, effective_date) "
        "DO UPDATE SET rate=excluded.rate, spread_bps=excluded.spread_bps, "
        "recorded_at=excluded.recorded_at",
        (base, quote, date, format(rate, "f"), spread, 6, payload.get("recorded_at")),
    )
    return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": date}


def _latest(conn: sqlite3.Connection, base: str, quote: str, date: str | None, as_of: str | None):
    sql = (
        "SELECT * FROM fx_rates WHERE base_currency = ? AND quote_currency = ? "
    )
    params: list = [base, quote]
    if date:
        sql += "AND effective_date <= ? "
        params.append(date)
    if as_of:
        sql += "AND (recorded_at IS NULL OR recorded_at <= ?) "
        params.append(as_of)
    sql += "ORDER BY effective_date DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def resolve_rate(conn: sqlite3.Connection, base: str, quote: str, date: str | None) -> Decimal | None:
    row = _latest(conn, base, quote, date, None)
    if row is None:
        return None
    return parse_decimal(row["rate"], "rate")


def fx_quote(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    base = query.get("base")
    quote = query.get("quote")
    if not base or not quote:
        return 400, {"ok": False, "error": "INVALID_FX_QUERY"}
    if base == quote:
        return 200, {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": query.get("date"),
            "rate": "1.0000",
            "spread_bps": 0,
            "effective_rate_after_spread": "1.0000",
        }
    row = _latest(conn, base, quote, query.get("date"), query.get("as_of"))
    if row is None:
        return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND", "base": base, "quote": quote}
    rate = parse_decimal(row["rate"], "rate")
    spread = int(row["spread_bps"])
    effective = rate * (Decimal(1) - Decimal(spread) / _BPS)
    return 200, {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": row["effective_date"],
        "rate": format(rate, ".4f"),
        "spread_bps": spread,
        "effective_rate_after_spread": format(effective, ".4f"),
    }


def payout_conversion(
    conn: sqlite3.Connection, currency: str, payout_currency: str, date: str | None, amount_minor: int, decimals: int
):
    """同币种不扣点差；异币种按最新牌价扣点差折算，返回 (payout_minor, payout_decimals, rate_str)。"""
    payout_decimals = currency_decimals(conn, payout_currency)
    if payout_currency == currency:
        return amount_minor, payout_decimals, "1.0000"
    row = _latest(conn, currency, payout_currency, date, None)
    if row is None:
        return None, payout_decimals, None
    rate = parse_decimal(row["rate"], "rate")
    spread = int(row["spread_bps"])
    effective = rate * (Decimal(1) - Decimal(spread) / _BPS)
    major = Decimal(int(amount_minor)).scaleb(-int(decimals))
    converted = major * effective
    scaled = converted * (Decimal(10) ** payout_decimals)
    return int(scaled.to_integral_value(rounding="ROUND_HALF_UP")), payout_decimals, format(effective, "f")
