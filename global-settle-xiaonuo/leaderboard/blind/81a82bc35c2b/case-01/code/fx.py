# -*- coding: utf-8 -*-
"""FX rate registry, spread computation, and currency quote lookup."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from money import ONE, ZERO, fmt_rate, normalize_iso, parse_decimal


def upsert_fx_rate(conn, payload: dict) -> tuple[int, dict]:
    base = str(payload.get("base_currency") or "").strip().upper()
    quote = str(payload.get("quote_currency") or "").strip().upper()
    rate = parse_decimal(payload.get("rate"), None)
    eff_date = str(payload.get("effective_date") or "").strip()[:10]
    if not base or not quote or rate is None or rate <= ZERO or not eff_date:
        return 400, {"ok": False, "error": "INVALID_FX_RATE_PAYLOAD"}

    spread_bps = int(payload.get("spread_bps", 0))
    if spread_bps < 0 or spread_bps >= 10000:
        return 400, {"ok": False, "error": "INVALID_SPREAD_BPS"}
    rec = normalize_iso(payload.get("recorded_at")) or f"{eff_date}T00:00:00Z"

    conn.execute(
        """
        INSERT INTO fx_rates(base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (base, quote, fmt_rate(rate, 4), spread_bps, eff_date, rec),
    )
    return 200, {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": eff_date,
    }


def lookup_fx_rate(
    conn, base: str, quote: str, date_str: str, as_of: str | None = None
) -> dict[str, Any] | None:
    b = str(base or "").strip().upper()
    q = str(quote or "").strip().upper()
    d = str(date_str or "").strip()[:10]
    if b == q:
        return {
            "base_currency": b,
            "quote_currency": q,
            "effective_date": d,
            "rate": ONE,
            "spread_bps": 0,
            "effective_rate_after_spread": ONE,
        }
    norm_as_of = normalize_iso(as_of) if as_of else None
    if norm_as_of:
        row = conn.execute(
            """
            SELECT * FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ?
              AND effective_date <= ? AND recorded_at <= ?
            ORDER BY effective_date DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (b, q, d, norm_as_of),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ?
              AND effective_date <= ?
            ORDER BY effective_date DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (b, q, d),
        ).fetchone()
    if row is None:
        return None
    rate = parse_decimal(row["rate"], ONE) or ONE
    spread_bps = int(row["spread_bps"])
    eff_rate = rate * (ONE - Decimal(spread_bps) / Decimal("10000"))
    return {
        "base_currency": b,
        "quote_currency": q,
        "effective_date": row["effective_date"],
        "rate": rate,
        "spread_bps": spread_bps,
        "effective_rate_after_spread": eff_rate,
    }


def get_fx_quote(conn, query: dict[str, str]) -> tuple[int, dict]:
    base = query.get("base") or query.get("base_currency") or ""
    quote = query.get("quote") or query.get("quote_currency") or ""
    date_str = query.get("date") or query.get("effective_date") or "2099-12-31"
    as_of = query.get("as_of")
    if not base or not quote:
        return 400, {"ok": False, "error": "MISSING_CURRENCY_PAIR"}
    info = lookup_fx_rate(conn, base, quote, date_str, as_of=as_of)
    if info is None:
        return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
    return 200, {
        "ok": True,
        "base_currency": info["base_currency"],
        "quote_currency": info["quote_currency"],
        "effective_date": info["effective_date"],
        "rate": fmt_rate(info["rate"], 4),
        "spread_bps": info["spread_bps"],
        "effective_rate_after_spread": fmt_rate(info["effective_rate_after_spread"], 4),
    }
