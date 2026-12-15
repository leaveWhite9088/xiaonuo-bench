# -*- coding: utf-8 -*-
"""会计期间守恒校验封账、跨期未关账期间自动顺延路由与双时间线乱序暂存日志。"""
from __future__ import annotations

from decimal import Decimal
import re
from typing import Any

from core.utils import BizError, parse_iso_ts, ts_to_period
from db import TrackedConnection

_PERIOD_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def validate_period_str(period: str) -> tuple[int, int]:
    m = _PERIOD_RE.match((period or "").strip())
    if not m:
        raise BizError(400, "INVALID_PERIOD", f"会计期间格式必须为 YYYY-MM: {period}")
    return int(m.group(1)), int(m.group(2))


def next_period(period: str) -> str:
    y, m = validate_period_str(period)
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


def is_period_closed(conn: TrackedConnection, country: str, period: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        (country.upper(), period),
    ).fetchone()
    return row is not None


def resolve_posting_period(
    conn: TrackedConnection,
    country: str,
    natural_period: str,
    recorded_at_iso: str,
) -> str:
    """若自然归属月未关账则原月入账；若已关账，顺延至 max(自然归属月, 系统记录月) 起第一个未关账会计月。"""
    cc = (country or "GLOBAL").strip().upper()
    validate_period_str(natural_period)
    if not is_period_closed(conn, cc, natural_period):
        return natural_period

    rec_period = ts_to_period(recorded_at_iso)
    candidate = rec_period if rec_period > natural_period else natural_period
    for _ in range(240):
        if not is_period_closed(conn, cc, candidate):
            return candidate
        candidate = next_period(candidate)
    raise BizError(500, "NO_OPEN_PERIOD", f"国家 {cc} 找不到可用开放会计期间")


def close_period(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    closed_at = str(payload.get("closed_at") or "").strip()

    if not country or not period or not closed_at:
        raise BizError(400, "INVALID_PERIOD_CLOSE", "country, period, closed_at 不能为空")
    validate_period_str(period)
    closed_ts = parse_iso_ts(closed_at, "closed_at")

    existing = conn.execute(
        "SELECT entry_count_at_close FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count_at_close"]),
        }

    # 关账前严格核验该国该期间内所有总账分录的五方守恒
    rows = conn.execute(
        """
        SELECT entry_id, merchant_delta, platform_delta, agent_delta,
               rider_delta, tax_delta, customer_cash_delta
        FROM ledger_entries
        WHERE country = ? AND period = ?
        """,
        (country, period),
    ).fetchall()

    for r in rows:
        lhs = (
            Decimal(r["merchant_delta"])
            + Decimal(r["platform_delta"])
            + Decimal(r["agent_delta"])
            + Decimal(r["rider_delta"])
            + Decimal(r["tax_delta"])
        )
        rhs = Decimal(r["customer_cash_delta"])
        if lhs != rhs:
            raise BizError(
                409,
                "LEDGER_IMBALANCE_ON_CLOSE",
                f"分录 {r['entry_id']} 五方不守恒 ({lhs} != {rhs})，拒绝关账",
            )

    cnt = len(rows)
    conn.execute(
        """
        INSERT INTO closed_periods (country, period, closed_at, closed_at_ts, entry_count_at_close)
        VALUES (?, ?, ?, ?, ?)
        """,
        (country, period, closed_at, closed_ts, cnt),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('PERIOD_CLOSE', ?, ?, '{}', ?)
        """,
        (f"{country}:{period}", country, closed_ts),
    )
    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": cnt,
    }


def get_periods_status(conn: TrackedConnection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    country = (query.get("country") or "").strip().upper()
    if not country:
        raise BizError(400, "MISSING_COUNTRY", "必须提供 country 查询参数")
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    if as_of_ts is not None:
        entry_rows = conn.execute(
            """
            SELECT period, COUNT(*) AS cnt
            FROM ledger_entries
            WHERE country = ? AND recorded_at_ts <= ?
            GROUP BY period
            """,
            (country, as_of_ts),
        ).fetchall()
        closed_rows = conn.execute(
            """
            SELECT period, closed_at
            FROM closed_periods
            WHERE country = ? AND closed_at_ts <= ?
            """,
            (country, as_of_ts),
        ).fetchall()
    else:
        entry_rows = conn.execute(
            """
            SELECT period, COUNT(*) AS cnt
            FROM ledger_entries
            WHERE country = ?
            GROUP BY period
            """,
            (country,),
        ).fetchall()
        closed_rows = conn.execute(
            "SELECT period, closed_at FROM closed_periods WHERE country = ?",
            (country,),
        ).fetchall()

    counts = {str(r["period"]): int(r["cnt"]) for r in entry_rows}
    closed_map = {str(r["period"]): str(r["closed_at"]) for r in closed_rows}
    all_periods = sorted(set(counts.keys()) | set(closed_map.keys()))

    periods_out = [
        {
            "period": p,
            "closed": p in closed_map,
            "closed_at": closed_map.get(p),
            "entry_count": counts.get(p, 0),
        }
        for p in all_periods
    ]
    return 200, {
        "ok": True,
        "country": country,
        "periods": periods_out,
    }


def log_ooo_arrival(
    conn: TrackedConnection,
    *,
    ooo_key: str,
    event_type: str,
    target_id: str,
    recorded_at: str,
    recorded_at_ts: int,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO out_of_order_log (
            ooo_key, event_type, target_id, recorded_at, recorded_at_ts, resolved_at_ts
        ) VALUES (?, ?, ?, ?, ?, NULL)
        """,
        (ooo_key, event_type, target_id, recorded_at, recorded_at_ts),
    )


def mark_ooo_resolved(conn: TrackedConnection, ooo_key: str, resolved_at_ts: int) -> None:
    conn.execute(
        "UPDATE out_of_order_log SET resolved_at_ts = ? WHERE ooo_key = ? AND resolved_at_ts IS NULL",
        (resolved_at_ts, ooo_key),
    )
