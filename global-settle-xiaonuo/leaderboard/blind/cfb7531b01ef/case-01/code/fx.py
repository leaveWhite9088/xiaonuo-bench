# -*- coding: utf-8 -*-
"""多币种官方牌价、换汇点差（spread_bps）维护与报价查询模块（#29–#30）。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any

from money import ONE, ZERO, fmt_money, fmt_rate, norm_ts, quantize, to_decimal
from rules import get_currency_decimals


def upsert_fx_rate(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    base_ccy = (payload.get("base_currency") or "").strip().upper()
    quote_ccy = (payload.get("quote_currency") or "").strip().upper()
    eff_date = (payload.get("effective_date") or "").strip()
    if not base_ccy or not quote_ccy or len(eff_date) != 10:
        return 400, {"ok": False, "error": "INVALID_FX_RATE_PAYLOAD"}

    try:
        rate = to_decimal(payload.get("rate"), field_name="rate")
        assert rate is not None and rate > ZERO
        spread_bps = int(payload.get("spread_bps", 0))
        if spread_bps < 0 or spread_bps >= 10000:
            raise ValueError("spread_bps out of range [0, 10000)")
        recorded_at = norm_ts(payload.get("recorded_at") or f"{eff_date}T00:00:00Z")
        assert recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_FX_RATE_VALUES", "detail": str(exc)}

    conn.execute(
        """
        INSERT INTO fx_rates(base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(base_currency, quote_currency, effective_date, recorded_at)
        DO UPDATE SET rate=excluded.rate, spread_bps=excluded.spread_bps
        """,
        (base_ccy, quote_ccy, fmt_rate(rate), spread_bps, eff_date, recorded_at),
    )
    return 200, {
        "ok": True,
        "base_currency": base_ccy,
        "quote_currency": quote_ccy,
        "effective_date": eff_date,
    }


def find_fx_rate(
    conn: sqlite3.Connection,
    base_currency: str,
    quote_currency: str,
    *,
    date: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """按不晚于 date 的最新生效牌价与 as_of 知晓时间检索货币对牌价。"""
    base_u = base_currency.strip().upper()
    quote_u = quote_currency.strip().upper()
    eff_date = date[:10]
    if base_u == quote_u:
        return {
            "base_currency": base_u,
            "quote_currency": quote_u,
            "effective_date": eff_date,
            "rate": ONE,
            "spread_bps": 0,
            "effective_rate_after_spread": ONE,
        }

    if as_of is not None:
        row = conn.execute(
            """
            SELECT base_currency, quote_currency, rate, spread_bps, effective_date
            FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ?
              AND effective_date <= ? AND recorded_at <= ?
            ORDER BY effective_date DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (base_u, quote_u, eff_date, as_of),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT base_currency, quote_currency, rate, spread_bps, effective_date
            FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ?
              AND effective_date <= ?
            ORDER BY effective_date DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (base_u, quote_u, eff_date),
        ).fetchone()

    if row is None:
        return None
    rate = Decimal(row["rate"])
    spread_bps = int(row["spread_bps"])
    eff_rate = rate * (ONE - Decimal(spread_bps) / Decimal("10000"))
    return {
        "base_currency": row["base_currency"],
        "quote_currency": row["quote_currency"],
        "effective_date": row["effective_date"],
        "rate": rate,
        "spread_bps": spread_bps,
        "effective_rate_after_spread": eff_rate,
    }


def get_fx_quote_http(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    base_ccy = (query.get("base") or "").strip().upper()
    quote_ccy = (query.get("quote") or "").strip().upper()
    date_str = (query.get("date") or "").strip()
    if not base_ccy or not quote_ccy or len(date_str) < 10:
        return 400, {"ok": False, "error": "MISSING_FX_QUERY_PARAMS"}

    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    fx = find_fx_rate(conn, base_ccy, quote_ccy, date=date_str, as_of=as_of)
    if fx is None:
        return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}

    return 200, {
        "ok": True,
        "base_currency": fx["base_currency"],
        "quote_currency": fx["quote_currency"],
        "effective_date": fx["effective_date"],
        "rate": fmt_rate(fx["rate"]),
        "spread_bps": fx["spread_bps"],
        "effective_rate_after_spread": fmt_rate(fx["effective_rate_after_spread"]),
    }


def compute_payout_conversion(
    conn: sqlite3.Connection,
    *,
    amount: Decimal,
    currency: str,
    payout_currency: str,
    date: str,
    as_of: str | None = None,
) -> tuple[Decimal | None, Decimal | None, int, int]:
    """计算跨境提现换汇后的实付金额与有效汇率：(payout_amount, eff_rate, spread_bps, payout_decimals)。"""
    p_dec = get_currency_decimals(conn, payout_currency)
    if currency.upper() == payout_currency.upper():
        return quantize(amount, p_dec), ONE, 0, p_dec
    fx = find_fx_rate(conn, currency, payout_currency, date=date, as_of=as_of)
    if fx is None:
        return None, None, 0, p_dec
    eff_rate = fx["effective_rate_after_spread"]
    payout_amt = quantize(amount * eff_rate, p_dec)
    return payout_amt, eff_rate, fx["spread_bps"], p_dec
