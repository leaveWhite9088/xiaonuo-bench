# -*- coding: utf-8 -*-
"""会计期间关账与跨期自动寻址落账。

铁律：**已关账期间严禁再插入或篡改任何历史总账分录**。
因此所有分录统一在 ledger.post_entry 里过一遍 resolve_period：
自然归属月已关账时，顺延到该国从 max(自然归属月, 系统记录月) 起的第一个未关账期间。
"""
from __future__ import annotations

MAX_SCAN_MONTHS = 240


def next_period(period: str) -> str:
    year = int(period[:4])
    month = int(period[5:7]) + 1
    if month > 12:
        year += 1
        month = 1
    return f"{year:04d}-{month:02d}"


def is_closed(conn, country: str | None, period: str) -> bool:
    if not country or not period:
        return False
    row = conn.execute(
        "SELECT 1 FROM period_closures WHERE country = ? AND period = ?", (country, period)
    ).fetchone()
    return row is not None


def resolve_period(conn, country: str | None, natural_period: str, recorded_at: str | None) -> str:
    """返回该分录实际应落入的会计月：自然归属月已封账则顺延到首个未关账期间。"""
    start = natural_period
    recorded_period = (recorded_at or "")[:7]
    if len(recorded_period) == 7 and recorded_period > start:
        start = recorded_period
    if not country:
        return start
    period = start
    for _ in range(MAX_SCAN_MONTHS):
        if not is_closed(conn, country, period):
            return period
        period = next_period(period)
    return period


def resolve_target_period(conn, country: str | None, natural_period: str,
                          recorded_at: str | None) -> str:
    """同 resolve_period，语义上用于「接口不告诉你目标月、由系统自行推导」的场景。"""
    return resolve_period(conn, country, natural_period, recorded_at)
