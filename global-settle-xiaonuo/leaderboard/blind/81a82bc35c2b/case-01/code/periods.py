# -*- coding: utf-8 -*-
"""Accounting period conservation closing, status query, and open-period routing."""
from __future__ import annotations

from money import ZERO, normalize_iso, parse_decimal


def _next_period(period: str) -> str:
    y, m = int(period[:4]), int(period[5:7])
    m += 1
    if m > 12:
        m = 1
        y += 1
    return f"{y:04d}-{m:02d}"


def resolve_open_period(conn, country: str | None, natural_period: str, recorded_period: str | None = None) -> str:
    p = max(natural_period, recorded_period) if recorded_period else natural_period
    if not country:
        return p
    cc = str(country).strip().upper()
    for _ in range(120):
        row = conn.execute(
            "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
            (cc, p),
        ).fetchone()
        if row is None:
            return p
        p = _next_period(p)
    return p


def close_period(conn, payload: dict) -> tuple[int, dict]:
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    closed_at = normalize_iso(payload.get("closed_at")) or "2026-02-01T00:00:00Z"
    if not country or not period:
        return 400, {"ok": False, "error": "INVALID_PERIOD_PAYLOAD"}

    existing = conn.execute(
        "SELECT entry_count FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count"]),
            "duplicate": True,
        }

    # Verify conservation of all ledger entries in this country & period
    rows = conn.execute(
        """
        SELECT l.merchant_delta, l.platform_delta, l.agent_delta, l.rider_delta,
               l.tax_delta, l.customer_cash_delta
        FROM ledger_entries l
        LEFT JOIN orders o ON o.order_id = l.order_id
        WHERE l.period = ? AND (l.country = ? OR o.country = ? OR (l.country IS NULL AND o.country IS NULL))
        """,
        (period, country, country),
    ).fetchall()
    for r in rows:
        s5 = (
            (parse_decimal(r["merchant_delta"], ZERO) or ZERO)
            + (parse_decimal(r["platform_delta"], ZERO) or ZERO)
            + (parse_decimal(r["agent_delta"], ZERO) or ZERO)
            + (parse_decimal(r["rider_delta"], ZERO) or ZERO)
            + (parse_decimal(r["tax_delta"], ZERO) or ZERO)
        )
        cust = parse_decimal(r["customer_cash_delta"], ZERO) or ZERO
        if s5 != cust:
            return 409, {"ok": False, "error": "PERIOD_NOT_CONSERVED"}

    count = len(rows)
    conn.execute(
        "INSERT INTO closed_periods(country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
        (country, period, closed_at, count),
    )
    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": count,
    }


def get_periods_status(conn, query: dict[str, str]) -> tuple[int, dict]:
    country = str(query.get("country") or "").strip().upper()
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None
    if not country:
        return 400, {"ok": False, "error": "MISSING_COUNTRY"}

    if as_of:
        closed_rows = conn.execute(
            "SELECT period, closed_at, entry_count FROM closed_periods WHERE country = ? AND closed_at <= ?",
            (country, as_of),
        ).fetchall()
        entry_rows = conn.execute(
            """
            SELECT l.period, COUNT(*) AS cnt
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE l.recorded_at <= ? AND (l.country = ? OR o.country = ?)
            GROUP BY l.period
            """,
            (as_of, country, country),
        ).fetchall()
    else:
        closed_rows = conn.execute(
            "SELECT period, closed_at, entry_count FROM closed_periods WHERE country = ?",
            (country,),
        ).fetchall()
        entry_rows = conn.execute(
            """
            SELECT l.period, COUNT(*) AS cnt
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE l.country = ? OR o.country = ?
            GROUP BY l.period
            """,
            (country, country),
        ).fetchall()

    closed_map = {r["period"]: r["closed_at"] for r in closed_rows}
    cnt_map = {r["period"]: int(r["cnt"]) for r in entry_rows}
    all_periods = sorted(set(closed_map.keys()) | set(cnt_map.keys()))

    return 200, {
        "ok": True,
        "country": country,
        "periods": [
            {
                "period": p,
                "closed": p in closed_map,
                "closed_at": closed_map.get(p),
                "entry_count": cnt_map.get(p, 0),
            }
            for p in all_periods
        ],
    }
