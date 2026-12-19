# -*- coding: utf-8 -*-
"""汇率牌价、换汇点差、跨币种提现折算。"""
from __future__ import annotations

from decimal import Decimal

from money import ONE, ApiError, dec, parse_ts, quant, require_str


def _places(rate: Decimal) -> int:
    return max(4, -rate.as_tuple().exponent if rate.as_tuple().exponent < 0 else 0)


def fmt_fx(rate: Decimal) -> str:
    return format(quant(rate, _places(rate)), "f")


def upsert_rate(db, payload: dict) -> tuple[int, dict]:
    base = require_str(payload, "base_currency")
    quote = require_str(payload, "quote_currency")
    rate = dec(payload.get("rate"), "rate")
    if rate <= 0:
        raise ApiError(400, "INVALID_RATE", "rate 必须 > 0")
    bps = payload.get("spread_bps", 0)
    if isinstance(bps, bool) or not isinstance(bps, (int, str)) or int(bps) < 0:
        raise ApiError(400, "INVALID_SPREAD", "spread_bps 非法")
    eff = str(payload.get("effective_date") or "")[:10]
    if len(eff) != 10:
        raise ApiError(400, "INVALID_DATE", "effective_date 必须为 YYYY-MM-DD")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or f"{eff}T00:00:00Z"
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO fx_rates(base_currency,quote_currency,effective_date,rate,spread_bps,recorded_at)"
            " VALUES (?,?,?,?,?,?)", (base, quote, eff, str(rate), int(bps), rec))
    return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": eff}


def lookup(conn, base: str, quote: str, date: str, as_of: str | None = None):
    sql = "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date<=?"
    args: list = [base, quote, date]
    if as_of:
        sql += " AND recorded_at<=?"
        args.append(as_of)
    sql += " ORDER BY effective_date DESC, recorded_at DESC LIMIT 1"
    return conn.execute(sql, args).fetchone()


def effective_rate(row) -> Decimal:
    return Decimal(row["rate"]) * (ONE - Decimal(row["spread_bps"]) / Decimal(10000))


def quote(db, query: dict) -> tuple[int, dict]:
    base, quote_ccy, date = query.get("base"), query.get("quote"), query.get("date")
    if not base or not quote_ccy or not date:
        raise ApiError(400, "INVALID_REQUEST", "base/quote/date 必填")
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        row = lookup(conn, base, quote_ccy, date[:10], as_of)
        if row is None:
            if base == quote_ccy:
                return 200, {"ok": True, "base_currency": base, "quote_currency": quote_ccy, "effective_date": date[:10],
                             "rate": "1.0000", "spread_bps": 0, "effective_rate_after_spread": "1.0000"}
            raise ApiError(404, "FX_RATE_NOT_FOUND", f"{base}/{quote_ccy}")
        rate = Decimal(row["rate"])
        return 200, {"ok": True, "base_currency": base, "quote_currency": quote_ccy, "effective_date": row["effective_date"],
                     "rate": fmt_fx(rate), "spread_bps": row["spread_bps"],
                     "effective_rate_after_spread": format(quant(effective_rate(row), max(4, _places(rate))), "f")}
    finally:
        conn.close()
