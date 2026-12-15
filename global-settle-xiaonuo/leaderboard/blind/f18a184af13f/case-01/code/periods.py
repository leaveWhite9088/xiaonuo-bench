# -*- coding: utf-8 -*-
"""会计期间关账、状态查询与"关账后事件自动顺延"路由（#35–#36）。

**关账红线**：已关账期间严禁再插入或篡改任何历史总账分录。因此所有写账路径
在落账前都要经过 :func:`resolve_period`：

* 自然归属月未关账 → 落自然归属月；
* 自然归属月已关账 → 顺延到该国 ``max(自然归属月, 系统记录月)`` 起的**第一个
  未关账会计月**。

关账前会校验该期间所有分录严格满足五方守恒
（``商家 + 平台 + 代理 + 骑手 + 税款 == 顾客现金变动``），不守恒则拒绝关账。
"""
from __future__ import annotations

import sqlite3

import timeutil
from money import ZERO, fmt, to_decimal


class PeriodError(Exception):
    """会计期间业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _next_month(period: str) -> str:
    year, month = period.split("-")
    year, month = int(year), int(month)
    month += 1
    if month > 12:
        month = 1
        year += 1
    return f"{year:04d}-{month:02d}"


def is_closed(conn: sqlite3.Connection, country: str, period: str) -> bool:
    if not country:
        return False
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country=? AND period=?", (country.upper(), period)
    ).fetchone()
    return row is not None


def closed_periods_of(conn: sqlite3.Connection, country: str) -> set[str]:
    rows = conn.execute("SELECT period FROM closed_periods WHERE country=?", (country.upper(),)).fetchall()
    return {row[0] for row in rows}


def resolve_period(
    conn: sqlite3.Connection,
    country: str,
    natural_period: str,
    recorded_period: str | None = None,
) -> str:
    """把自然归属月解析为实际可落账的会计月（已关账则自动顺延）。"""
    if not country or not natural_period:
        return natural_period
    country = country.upper()
    if not is_closed(conn, country, natural_period):
        return natural_period
    start = natural_period
    if recorded_period and recorded_period > start:
        start = recorded_period
    closed = closed_periods_of(conn, country)
    candidate = start
    for _ in range(240):  # 最多向后顺延 20 年
        if candidate not in closed:
            return candidate
        candidate = _next_month(candidate)
    return start


def entry_conservation_ok(row) -> bool:
    """单条分录的五方守恒校验。"""
    total = (
        to_decimal(row["merchant_delta"], "merchant_delta")
        + to_decimal(row["platform_delta"], "platform_delta")
        + to_decimal(row["agent_delta"], "agent_delta")
        + to_decimal(row["rider_delta"], "rider_delta")
        + to_decimal(row["tax_delta"], "tax_delta")
    )
    return total == to_decimal(row["customer_cash_delta"], "customer_cash_delta")


def close_period(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#35 会计期间守恒校验与封账。"""
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    if not country or not period:
        raise PeriodError(400, "INVALID_REQUEST", "country / period 不能为空")
    closed_at = payload.get("closed_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or closed_at

    if is_closed(conn, country, period):
        row = conn.execute(
            "SELECT closed_at, entry_count FROM closed_periods WHERE country=? AND period=?",
            (country, period),
        ).fetchone()
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(row["entry_count"]),
        }

    rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE country=? AND period=?", (country, period)
    ).fetchall()
    for row in rows:
        if not entry_conservation_ok(row):
            raise PeriodError(
                409,
                "PERIOD_NOT_BALANCED",
                f"分录 {row['entry_id']} 五方不守恒，账期 {period} 不能封存",
            )
    conn.execute(
        "INSERT INTO closed_periods(country, period, closed_at, closed_ts, entry_count, recorded_at, recorded_ts)"
        " VALUES(?,?,?,?,?,?,?) ON CONFLICT(country, period) DO NOTHING",
        (
            country,
            period,
            timeutil.display(closed_at),
            timeutil.sort_key(closed_at, "closed_at"),
            len(rows),
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
        ),
    )
    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": len(rows),
    }


def period_status(conn: sqlite3.Connection, query: dict) -> tuple[int, dict]:
    """#36 查询国家各会计期间状态。"""
    country = str(query.get("country") or "").strip().upper()
    if not country:
        raise PeriodError(400, "INVALID_REQUEST", "country 不能为空")
    as_of = query.get("as_of")
    as_of_ts = timeutil.sort_key(as_of, "as_of") if as_of else timeutil.now_sort()
    closed = {
        row["period"]: row
        for row in conn.execute(
            "SELECT * FROM closed_periods WHERE country=? AND recorded_ts<=?", (country, as_of_ts)
        )
    }
    counts = {
        row["period"]: int(row["cnt"])
        for row in conn.execute(
            "SELECT period, COUNT(*) AS cnt FROM ledger_entries WHERE country=? GROUP BY period",
            (country,),
        )
    }
    periods = sorted(set(closed) | set(counts))
    out = []
    for period in periods:
        row = closed.get(period)
        out.append(
            {
                "period": period,
                "closed": row is not None,
                "closed_at": row["closed_at"] if row is not None else None,
                "entry_count": counts.get(period, 0),
            }
        )
    return 200, {"ok": True, "country": country, "periods": out}
