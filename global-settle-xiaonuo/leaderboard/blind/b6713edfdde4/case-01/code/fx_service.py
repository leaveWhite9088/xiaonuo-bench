# -*- coding: utf-8 -*-
"""多币种官方中间牌价与跨境提现换汇点差（spread_bps）报价服务（#29–#30）。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3

from money import (
    NotFoundError,
    ONE,
    ValidationError,
    ZERO,
    fmt_rate,
    to_decimal,
    to_sortable_ts,
)

BPS_DENOM = Decimal("10000")


def upsert_fx_rate(conn: sqlite3.Connection, payload: dict) -> dict:
    base_ccy = str(payload.get("base_currency") or "").strip().upper()
    quote_ccy = str(payload.get("quote_currency") or "").strip().upper()
    rate = to_decimal(payload.get("rate"), "rate")
    spread_bps = int(payload.get("spread_bps") or 0)
    effective_date = str(payload.get("effective_date") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or "").strip()

    if not base_ccy or not quote_ccy or not effective_date or not recorded_at_raw:
        raise ValidationError("Missing required fx-rate fields")
    if rate <= ZERO:
        raise ValidationError("rate must be positive")
    if spread_bps < 0 or spread_bps >= 10000:
        raise ValidationError("spread_bps must be in [0, 10000)")

    rec_ts = to_sortable_ts(recorded_at_raw)
    conn.execute(
        """
        INSERT INTO fx_rates (
            base_currency, quote_currency, rate, spread_bps,
            effective_date, recorded_at, recorded_at_raw
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (base_ccy, quote_ccy, fmt_rate(rate, 4), spread_bps, effective_date, rec_ts, recorded_at_raw),
    )
    return {
        "ok": True,
        "base_currency": base_ccy,
        "quote_currency": quote_ccy,
        "effective_date": effective_date,
    }


def get_fx_quote(
    conn: sqlite3.Connection,
    base: str,
    quote: str,
    date_str: str,
    as_of: str | None = None,
) -> dict:
    base_ccy = (base or "").strip().upper()
    quote_ccy = (quote or "").strip().upper()
    eff_date = (date_str or "").strip()[:10]
    if not base_ccy or not quote_ccy or not eff_date:
        raise ValidationError("base, quote and date are required")

    if base_ccy == quote_ccy:
        return {
            "ok": True,
            "base_currency": base_ccy,
            "quote_currency": quote_ccy,
            "effective_date": eff_date,
            "rate": "1.0000",
            "spread_bps": 0,
            "effective_rate_after_spread": "1.0000",
        }

    clauses = ["base_currency = ?", "quote_currency = ?", "effective_date <= ?"]
    params: list[str] = [base_ccy, quote_ccy, eff_date]
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(to_sortable_ts(as_of))

    row = conn.execute(
        f"""
        SELECT * FROM fx_rates
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_date DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if not row:
        raise NotFoundError(f"FX rate not found for {base_ccy}/{quote_ccy} on {eff_date}")

    rate = Decimal(row["rate"])
    spread_bps = int(row["spread_bps"])
    eff_rate = rate * (ONE - Decimal(spread_bps) / BPS_DENOM)

    return {
        "ok": True,
        "base_currency": base_ccy,
        "quote_currency": quote_ccy,
        "effective_date": row["effective_date"],
        "rate": fmt_rate(rate, 4),
        "spread_bps": spread_bps,
        "effective_rate_after_spread": fmt_rate(eff_rate, 4),
    }


def lookup_mid_rate(
    conn: sqlite3.Connection,
    base: str,
    quote: str,
    date_str: str,
    as_of: str | None = None,
) -> Decimal:
    q = get_fx_quote(conn, base, quote, date_str, as_of=as_of)
    return Decimal(q["rate"])


def lookup_payout_rate(
    conn: sqlite3.Connection,
    base: str,
    quote: str,
    date_str: str,
    as_of: str | None = None,
) -> Decimal:
    q = get_fx_quote(conn, base, quote, date_str, as_of=as_of)
    rate = Decimal(q["rate"])
    spread_bps = int(q["spread_bps"])
    return rate * (ONE - Decimal(spread_bps) / BPS_DENOM)
