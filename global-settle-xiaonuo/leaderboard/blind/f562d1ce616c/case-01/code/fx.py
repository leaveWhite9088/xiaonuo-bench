# -*- coding: utf-8 -*-
"""多币种官方牌价、换汇点差（spread_bps）维护与查询模块（#29–#30）。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any

from money import ONE, fmt_rate, parse_decimal, ts_le


def upsert_fx_rate(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    base = str(payload.get("base_currency") or "").strip().upper()
    quote = str(payload.get("quote_currency") or "").strip().upper()
    effective_date = str(payload.get("effective_date") or "").strip()
    recorded_at = str(payload.get("recorded_at") or "").strip()
    spread_bps = int(payload.get("spread_bps", 0))
    try:
        rate = parse_decimal(payload.get("rate"), "rate")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_FX_RATE", "detail": str(exc)}

    if not base or not quote or not effective_date or rate <= Decimal("0") or spread_bps < 0:
        return 400, {"ok": False, "error": "INVALID_FX_PAYLOAD"}

    conn.execute(
        "INSERT INTO fx_rates (base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (base, quote, str(rate), spread_bps, effective_date, recorded_at or f"{effective_date}T00:00:00Z"),
    )
    return 200, {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": effective_date,
    }


def resolve_fx_rate(
    conn: sqlite3.Connection,
    base_currency: str,
    quote_currency: str,
    on_date: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """查询不晚于 on_date 最新生效的汇率牌价及折后提现汇率。"""
    base = base_currency.strip().upper()
    quote = quote_currency.strip().upper()
    if base == quote:
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": on_date,
            "rate": ONE,
            "spread_bps": 0,
            "effective_rate_after_spread": ONE,
        }

    rows = conn.execute(
        "SELECT id, rate, spread_bps, effective_date, recorded_at "
        "FROM fx_rates WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ? ORDER BY id ASC",
        (base, quote, on_date[:10]),
    ).fetchall()

    best_key = None
    best_row = None
    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        key = (r["effective_date"], r["recorded_at"], r["id"])
        if best_key is None or key > best_key:
            best_key = key
            best_row = r

    if best_row is None:
        return None

    rate = parse_decimal(best_row["rate"], "rate")
    bps = int(best_row["spread_bps"])
    eff = rate * (ONE - Decimal(bps) / Decimal("10000"))
    return {
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": best_row["effective_date"],
        "rate": rate,
        "spread_bps": bps,
        "effective_rate_after_spread": eff,
    }


def quote_fx_rate(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    base = (query.get("base") or "").strip().upper()
    quote = (query.get("quote") or "").strip().upper()
    date_str = (query.get("date") or "").strip()[:10]
    as_of = query.get("as_of")
    if not base or not quote or not date_str:
        return 400, {"ok": False, "error": "MISSING_FX_QUERY_PARAMS"}

    info = resolve_fx_rate(conn, base, quote, date_str, as_of=as_of)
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
