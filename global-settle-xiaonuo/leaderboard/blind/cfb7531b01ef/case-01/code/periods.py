# -*- coding: utf-8 -*-
"""会计期间守恒封账、期间状态查询与跨期自动寻址落账模块（#35–#36）。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any

from money import next_month, norm_ts


def _infer_entry_country(conn: sqlite3.Connection, country_col: str | None, order_id: str | None, currency: str) -> str:
    if country_col:
        return country_col
    if order_id:
        row = conn.execute("SELECT country FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is not None and row["country"]:
            return row["country"]
    row = conn.execute(
        "SELECT country FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
        (currency,),
    ).fetchone()
    return row["country"] if row is not None else ""


def resolve_open_period(
    conn: sqlite3.Connection,
    country: str | None,
    natural_period: str,
    recorded_period: str | None = None,
) -> str:
    """若自然归属月已关账，自动顺延路由至该国从 max(自然月, 记录月) 起的第一个未关账会计月。"""
    if not country:
        return natural_period
    cc = country.strip().upper()
    rows = conn.execute("SELECT period FROM closed_periods WHERE country = ?", (cc,)).fetchall()
    closed_set = {r["period"] for r in rows}
    if natural_period not in closed_set:
        return natural_period
    candidate = max(natural_period, recorded_period or natural_period)
    while candidate in closed_set:
        candidate = next_month(candidate)
    return candidate


def close_period(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    country = (payload.get("country") or "").strip().upper()
    period = (payload.get("period") or "").strip()
    if not country or len(period) != 7:
        return 400, {"ok": False, "error": "INVALID_PERIOD_CLOSE_PAYLOAD"}

    try:
        closed_at = norm_ts(payload.get("closed_at"))
        assert closed_at is not None
    except (ValueError, AssertionError) as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    existing = conn.execute(
        "SELECT closed_at, entry_count FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count"]),
        }

    # 拉取该会计月全部分录，兼容第 1/2 轮未填 country 的老分录
    rows = conn.execute(
        """
        SELECT l.country, l.order_id, l.currency,
               l.merchant_delta, l.platform_delta, l.agent_delta,
               l.rider_delta, l.tax_delta, l.customer_cash_delta
        FROM ledger_entries l
        WHERE l.period = ?
        """,
        (period,),
    ).fetchall()

    matched_count = 0
    for r in rows:
        cc = _infer_entry_country(conn, r["country"], r["order_id"], r["currency"])
        if cc != country:
            continue
        matched_count += 1
        five_sum = (
            Decimal(r["merchant_delta"])
            + Decimal(r["platform_delta"])
            + Decimal(r["agent_delta"])
            + Decimal(r["rider_delta"])
            + Decimal(r["tax_delta"])
        )
        if five_sum != Decimal(r["customer_cash_delta"]):
            return 409, {
                "ok": False,
                "error": "LEDGER_NOT_CONSERVED",
                "country": country,
                "period": period,
            }

    conn.execute(
        "INSERT INTO closed_periods(country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
        (country, period, closed_at, matched_count),
    )
    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": matched_count,
    }


def get_periods_status(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = (query.get("country") or "").strip().upper()
    if not country:
        return 400, {"ok": False, "error": "MISSING_COUNTRY"}

    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    if as_of is not None:
        cp_rows = conn.execute(
            "SELECT period, closed_at FROM closed_periods WHERE country = ? AND closed_at <= ?",
            (country, as_of),
        ).fetchall()
        le_rows = conn.execute(
            "SELECT period, country, order_id, currency FROM ledger_entries WHERE recorded_at <= ?",
            (as_of,),
        ).fetchall()
    else:
        cp_rows = conn.execute(
            "SELECT period, closed_at FROM closed_periods WHERE country = ?",
            (country,),
        ).fetchall()
        le_rows = conn.execute(
            "SELECT period, country, order_id, currency FROM ledger_entries"
        ).fetchall()

    closed_map = {r["period"]: r["closed_at"] for r in cp_rows}
    counts: dict[str, int] = {}
    for r in le_rows:
        cc = _infer_entry_country(conn, r["country"], r["order_id"], r["currency"])
        if cc == country:
            counts[r["period"]] = counts.get(r["period"], 0) + 1

    all_periods = sorted(set(closed_map.keys()) | set(counts.keys()))
    periods_out = [
        {
            "period": p,
            "closed": p in closed_map,
            "closed_at": closed_map.get(p),
            "entry_count": counts.get(p, 0),
        }
        for p in all_periods
    ]
    return 200, {"ok": True, "country": country, "periods": periods_out}
