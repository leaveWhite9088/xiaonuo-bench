# -*- coding: utf-8 -*-
"""会计期间：自动顺延路由、守恒关账、状态查询。

路由规则：业务事件自然归属月若已关账，则从 max(自然月, 系统记录月) 起顺延到该国第一个未关账月落账；
已关账月绝不再被插入任何总账分录（所有分录写入统一经 ledger.insert_entry -> route_period）。
"""
from __future__ import annotations

from decimal import Decimal

from money import ApiError, jdump, parse_ts, require_str


def next_month(p: str) -> str:
    y, m = int(p[:4]), int(p[5:7])
    m += 1
    if m > 12:
        y, m = y + 1, 1
    return f"{y:04d}-{m:02d}"


def closed_set(conn, country: str | None) -> set[str]:
    if not country:
        return set()
    return {r["period"] for r in conn.execute("SELECT period FROM period_closures WHERE country=?", (country,)).fetchall()}


def route_period(conn, country: str | None, natural: str, recorded_month: str | None = None) -> str:
    closed = closed_set(conn, country)
    if natural not in closed:
        return natural
    p = max(natural, recorded_month or natural)
    while p in closed:
        p = next_month(p)
    return p


def close_period(db, payload: dict) -> tuple[int, dict]:
    country = require_str(payload, "country")
    period = require_str(payload, "period")
    if len(period) != 7 or period[4] != "-":
        raise ApiError(400, "INVALID_PERIOD", "period 必须为 YYYY-MM")
    closed_at = parse_ts(payload.get("closed_at"), "closed_at", allow_none=True) or f"{next_month(period)}-01T00:00:00Z"
    with db.transaction() as conn:
        prev = conn.execute("SELECT * FROM period_closures WHERE country=? AND period=?", (country, period)).fetchone()
        if prev is not None:
            return 200, {"ok": True, "country": country, "period": period, "closed": True, "entry_count": prev["entry_count"]}
        rows = conn.execute("SELECT * FROM ledger_entries WHERE country=? AND period=?", (country, period)).fetchall()
        for e in rows:
            total = sum((Decimal(e[k]) for k in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta")),
                        Decimal("0"))
            if total != Decimal(e["customer_cash_delta"]):
                raise ApiError(409, "LEDGER_NOT_CONSERVED", f"分录 {e['seq']} 五方不守恒")
        conn.execute("INSERT INTO period_closures(country,period,closed_at,entry_count,recorded_at) VALUES (?,?,?,?,?)",
                     (country, period, closed_at, len(rows), closed_at))
        return 200, {"ok": True, "country": country, "period": period, "closed": True, "entry_count": len(rows)}


def period_status(db, query: dict) -> tuple[int, dict]:
    country = query.get("country")
    if not country:
        raise ApiError(400, "INVALID_REQUEST", "country 缺失")
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        sql = "SELECT period, COUNT(*) AS n FROM ledger_entries WHERE country=?"
        args: list = [country]
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(as_of)
        counts = {r["period"]: r["n"] for r in conn.execute(sql + " GROUP BY period", args).fetchall()}
        closures = {}
        for r in conn.execute("SELECT * FROM period_closures WHERE country=?", (country,)).fetchall():
            if as_of and r["closed_at"] and r["closed_at"] > as_of:
                continue
            closures[r["period"]] = r
        out = []
        for p in sorted(set(counts) | set(closures)):
            c = closures.get(p)
            out.append({"period": p, "closed": c is not None, "closed_at": c["closed_at"] if c else None,
                        "entry_count": counts.get(p, 0)})
        return 200, {"ok": True, "country": country, "periods": out}
    finally:
        conn.close()
