# -*- coding: utf-8 -*-
"""总账分录的对外表示（订单拆解与组织账本共用同一套字段）。"""
from __future__ import annotations

import sqlite3

from core import timeutil as tu
from services.ledger import STAGE_PENDING, STAGE_RELEASED


def entry_stage(row: sqlite3.Row, as_of_key: str | None) -> str:
    """分录在 as_of 时点的资金阶段：released_at 为空或晚于 as_of 都算仍在途。"""
    released = row["released_at"] is not None and (as_of_key is None or row["released_at"] <= as_of_key)
    return STAGE_RELEASED if released else STAGE_PENDING


def entry_json(row: sqlite3.Row, as_of_key: str | None = None) -> dict:
    stage = entry_stage(row, as_of_key)
    return {
        "entry_id": row["entry_id"],
        "order_id": row["order_id"],
        "entry_type": row["entry_type"],
        "period": row["period"],
        "currency": row["currency"],
        "merchant_id": row["merchant_id"],
        "agent_id": row["agent_id"],
        "rider_id": row["rider_id"],
        "store_id": row["store_id"],
        "merchant_delta": row["merchant_delta"],
        "platform_delta": row["platform_delta"],
        "agent_delta": row["agent_delta"],
        "rider_delta": row["rider_delta"],
        "tax_delta": row["tax_delta"],
        "customer_cash_delta": row["customer_cash_delta"],
        "occurred_at": tu.fmt_key(row["occurred_at"]),
        "recorded_at": tu.fmt_key(row["recorded_at"]),
        "explanation": row["explanation"],
        "funds_stage": stage,
        "due_at": tu.fmt_key(row["due_at"]),
        "release_id": row["release_id"] if stage == STAGE_RELEASED else None,
    }
