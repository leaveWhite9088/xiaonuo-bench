# -*- coding: utf-8 -*-
"""会计期间工具：封账判定、自动顺延寻址与月份运算。"""
from __future__ import annotations

from money import period_of


def is_period_closed(conn, country: str, period: str) -> bool:
    if not country or not period:
        return False
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country=? AND period=?", (country, period)
    ).fetchone()
    return row is not None


def month_add(period: str, delta: int) -> str:
    year, month = int(period[:4]), int(period[5:7])
    total = year * 12 + (month - 1) + delta
    ny, nm = divmod(total, 12)
    return f"{ny:04d}-{nm + 1:02d}"


def resolve_posting_period(
    conn, country: str | None, natural_period: str | None, recorded_at: str | None
) -> str:
    """自然归属月未关账则保持自然月；已关账则从 max(自然月, 记录月) 起找首个未关账月。"""
    recorded_period = period_of(recorded_at) if recorded_at else ""
    natural = natural_period or recorded_period
    if not country or not natural:
        return natural
    if not is_period_closed(conn, country, natural):
        return natural
    start = natural
    if recorded_period and recorded_period > start:
        start = recorded_period
    cur = start
    for _ in range(600):
        if not is_period_closed(conn, country, cur):
            return cur
        cur = month_add(cur, 1)
    return cur
