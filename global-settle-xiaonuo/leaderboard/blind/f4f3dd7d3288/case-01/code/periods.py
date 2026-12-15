# -*- coding: utf-8 -*-
"""会计期间守恒关账（#35/#36）与跨期自动寻址落账。

任何已关账期间严禁再插入历史分录：新业务事件若自然归属月已关账，
自动顺延路由至该国从 max(自然归属月, 系统记录月) 起的第一个未关账会计月。
"""
from __future__ import annotations

import sqlite3

from money import parse_decimal
from timeutil import parse_ts


def is_closed(conn: sqlite3.Connection, country: str | None, period: str) -> bool:
    if not country:
        return False
    return conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone() is not None


def next_month(period: str) -> str:
    year, month = int(period[:4]), int(period[5:7])
    month += 1
    if month > 12:
        year, month = year + 1, 1
    return f"{year:04d}-{month:02d}"


def resolve_open_period(conn: sqlite3.Connection, country: str | None,
                        natural_period: str, recorded_at: str | None) -> str:
    """跨期自动寻址：max(自然归属月, 记录月) 起第一个未关账期间。"""
    candidate = natural_period
    if recorded_at:
        rec_dt = parse_ts(recorded_at)
        if rec_dt is not None:
            rec_period = f"{rec_dt.year:04d}-{rec_dt.month:02d}"
            if rec_period > candidate:
                candidate = rec_period
    while is_closed(conn, country, candidate):
        candidate = next_month(candidate)
    return candidate


# ---------------------------------------------------------------- #35 关账

def close_period(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    country = payload.get("country")
    period = payload.get("period")
    closed_at = payload.get("closed_at") or payload.get("recorded_at")
    if not country or not period:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "country/period 必填"}
    existing = conn.execute(
        "SELECT entry_count, closed_at FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "country": country, "period": period, "closed": True,
                     "entry_count": int(existing["entry_count"]), "duplicate": True}

    # 守恒校验：该期间全部总账分录五方和必须等于顾客现金流
    rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE country = ? AND period = ?",
        (country, period),
    ).fetchall()
    for row in rows:
        parties = (parse_decimal(row["merchant_delta"]) + parse_decimal(row["platform_delta"])
                   + parse_decimal(row["agent_delta"]) + parse_decimal(row["rider_delta"])
                   + parse_decimal(row["tax_delta"]))
        if parties != parse_decimal(row["customer_cash_delta"]):
            return 409, {"ok": False, "error": "CONSERVATION_VIOLATION",
                         "entry_id": row["entry_id"],
                         "detail": f"五方和 {parties} != 顾客现金流 {row['customer_cash_delta']}"}

    conn.execute(
        "INSERT INTO closed_periods (country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
        (country, period, closed_at, len(rows)),
    )
    return 200, {"ok": True, "country": country, "period": period,
                 "closed": True, "entry_count": len(rows)}


# ---------------------------------------------------------------- #36 期间状态

def periods_status(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    country = query.get("country")
    if not country:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "country 必填"}
    as_of = query.get("as_of") or None
    counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT period, COUNT(*) AS c FROM ledger_entries WHERE country = ? GROUP BY period",
        (country,),
    ).fetchall():
        counts[row["period"]] = int(row["c"])
    closed: dict[str, str] = {}
    for row in conn.execute(
        "SELECT * FROM closed_periods WHERE country = ?", (country,),
    ).fetchall():
        if as_of and row["closed_at"] > as_of:
            continue
        closed[row["period"]] = row["closed_at"]

    periods = []
    for period in sorted(set(counts) | set(closed)):
        periods.append({
            "period": period,
            "closed": period in closed,
            "closed_at": closed.get(period),
            "entry_count": counts.get(period, 0),
        })
    return 200, {"ok": True, "country": country, "periods": periods}
