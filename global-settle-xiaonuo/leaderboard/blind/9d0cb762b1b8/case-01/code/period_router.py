# -*- coding: utf-8 -*-
"""会计期间自动寻址：已关账期间禁止落账，业务事件自动顺延到最早可用未关账期间。"""
from __future__ import annotations

import sqlite3

from timeutil import parse_iso, period_of


def _shift(period: str, months: int) -> str:
    year, month = (int(part) for part in period.split("-"))
    index = year * 12 + (month - 1) + months
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def is_closed(conn: sqlite3.Connection, country: str | None, period: str) -> bool:
    if not country:
        return False
    row = conn.execute(
        "SELECT closed FROM accounting_periods WHERE country = ? AND period = ?", (country, period)
    ).fetchone()
    return bool(row and int(row["closed"]) == 1)


def resolve_period(
    conn: sqlite3.Connection,
    country: str | None,
    natural_period: str | None,
    recorded_at: str | None,
) -> str:
    """返回最终落账期间：`max(自然归属月, 系统记录月)` 起第一个未关账月份。"""
    if not natural_period:
        natural_period = "1970-01"
    system_period = period_of(parse_iso(recorded_at)) if recorded_at else natural_period
    target = max(natural_period, system_period)
    if not country:
        return target
    for _ in range(240):  # 最多向前找 20 年，防御异常数据
        if not is_closed(conn, country, target):
            return target
        target = _shift(target, 1)
    return target


def close_period(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    country = payload.get("country")
    period = payload.get("period")
    if not country or not period:
        return 400, {"ok": False, "error": "INVALID_PERIOD"}
    rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE country = ? AND period = ?", (country, period)
    ).fetchall()
    for row in rows:
        total = (
            int(row["merchant_delta"]) + int(row["platform_delta"]) + int(row["agent_delta"])
            + int(row["rider_delta"]) + int(row["tax_delta"])
        )
        if total != int(row["customer_cash_delta"]):
            return 409, {
                "ok": False,
                "error": "LEDGER_NOT_BALANCED",
                "entry_id": f"LE_{int(row['seq']):04d}",
                "detail": f"{total} != {int(row['customer_cash_delta'])}",
            }
    existing = conn.execute(
        "SELECT * FROM accounting_periods WHERE country = ? AND period = ?", (country, period)
    ).fetchone()
    closed_at = payload.get("closed_at") or payload.get("recorded_at")
    if existing is not None and int(existing["closed"]) == 1:
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count"]),
            "idempotent": True,
        }
    conn.execute(
        "INSERT INTO accounting_periods(country, period, closed, closed_at, entry_count) "
        "VALUES(?,?,1,?,?) ON CONFLICT(country, period) DO UPDATE SET "
        "closed = 1, closed_at = excluded.closed_at, entry_count = excluded.entry_count",
        (country, period, closed_at, len(rows)),
    )
    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": len(rows),
    }


def period_status(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    country = query.get("country")
    if not country:
        return 400, {"ok": False, "error": "COUNTRY_REQUIRED"}
    counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT period, COUNT(*) AS c FROM ledger_entries WHERE country = ? GROUP BY period", (country,)
    ).fetchall():
        counts[str(row["period"])] = int(row["c"])
    closed: dict[str, str | None] = {}
    for row in conn.execute(
        "SELECT period, closed, closed_at FROM accounting_periods WHERE country = ?", (country,)
    ).fetchall():
        if int(row["closed"]) == 1:
            closed[str(row["period"])] = row["closed_at"]
    periods = sorted(set(counts) | set(closed))
    return 200, {
        "ok": True,
        "country": country,
        "periods": [
            {
                "period": period,
                "closed": period in closed,
                "closed_at": closed.get(period),
                "entry_count": counts.get(period, 0),
            }
            for period in periods
        ],
    }
