# -*- coding: utf-8 -*-
"""Round 3 会计期间守恒校验、封账与期间状态查询。"""
from __future__ import annotations

from decimal import Decimal
import re

from db import DatabaseManager
from money import (
    ApiError,
    now_iso,
    parse_decimal,
    quantize,
)
from org_service import norm_ts, norm_ts_or


_PERIOD_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def validate_period(period) -> str:
    s = str(period or "").strip()
    if not _PERIOD_RE.match(s):
        raise ApiError(400, "INVALID_PERIOD", f"invalid period {period}")
    return s


class PeriodService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def close_period(self, payload: dict) -> tuple[int, dict]:
        country = str(payload.get("country") or "").strip().upper()
        if not country:
            raise ApiError(400, "INVALID_BODY", "country is required")
        period = validate_period(payload.get("period"))
        closed_at = norm_ts(payload.get("closed_at"), "closed_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), closed_at, "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM closed_periods WHERE country=? AND period=?",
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
            rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE country=? AND period=? ORDER BY entry_id ASC",
                (country, period),
            ).fetchall()
            for r in rows:
                decimals = 2
                total = Decimal("0")
                for col in ("merchant_delta", "platform_delta", "agent_delta",
                            "rider_delta", "tax_delta"):
                    total += parse_decimal(r[col], col, allow_negative=True)
                cust = parse_decimal(r["customer_cash_delta"], "customer_cash_delta",
                                     allow_negative=True)
                if total != cust:
                    raise ApiError(
                        409, "LEDGER_NOT_BALANCED",
                        f"ledger entry {r['entry_id']} five-party sum {total} != customer {cust}",
                    )
            count = len(rows)
            conn.execute(
                "INSERT INTO closed_periods(country,period,closed_at,entry_count,recorded_at) "
                "VALUES (?,?,?,?,?)",
                (country, period, closed_at, count, recorded_at),
            )
            return 200, {
                "ok": True,
                "country": country,
                "period": period,
                "closed": True,
                "entry_count": count,
            }

    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        country = str(query.get("country") or "").strip().upper()
        if not country:
            raise ApiError(400, "INVALID_QUERY", "country is required")
        as_of_raw = query.get("as_of")
        as_of = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            sql = ("SELECT period, COUNT(*) AS cnt FROM ledger_entries WHERE country=?")
            params: list = [country]
            if as_of:
                sql += " AND recorded_at <= ?"
                params.append(as_of)
            sql += " GROUP BY period"
            counts = {r["period"]: int(r["cnt"]) for r in conn.execute(sql, params).fetchall()}
            crows = conn.execute(
                "SELECT * FROM closed_periods WHERE country=? ORDER BY period ASC", (country,)
            ).fetchall()
            closed_map = {}
            for c in crows:
                if as_of and c["closed_at"] > as_of:
                    continue
                closed_map[c["period"]] = c
            periods = sorted(set(counts.keys()) | set(closed_map.keys()))
            out = []
            for p in periods:
                c = closed_map.get(p)
                if c is not None:
                    out.append({
                        "period": p,
                        "closed": True,
                        "closed_at": c["closed_at"],
                        "entry_count": counts.get(p, int(c["entry_count"])),
                    })
                else:
                    out.append({
                        "period": p,
                        "closed": False,
                        "closed_at": None,
                        "entry_count": counts.get(p, 0),
                    })
            return 200, {"ok": True, "country": country, "periods": out}
