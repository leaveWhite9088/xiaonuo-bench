# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror", "readerror", "remoteprotocolerror", "结果文件无法下载",
)
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror", "readerror", "remoteprotocolerror", "timeout", "timed out",
    "超时", "playwright", "connectionreset", "badstatusline", "502", "503", "504",
)
ALREADY_EXISTS_KEYS: tuple[str, ...] = ("商品编码已全部存在", "SKU 已存在，无需重复创建", "sku 已存在，无需重复创建")


def is_write_receipt_unknown(error_message: str) -> bool:
    msg = str(error_message or "").lower()
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    msg = str(error_message or "").lower()
    for non_retry in ("请重新登录", "登录失效", "数据格式不正确", "库存不足", "批次品", "forbidden", "403", "400", "参数"):
        if non_retry in msg:
            return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    msg = str(error_message or "").strip()
    lowered = msg.lower()
    if any(key.lower() in lowered for key in ALREADY_EXISTS_KEYS):
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    if isinstance(raw_value, bool):
        raise ValueError("boolean is not a valid quantity")
    try:
        value = Decimal(str(raw_value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("invalid quantity") from exc
    if not value.is_finite():
        raise ValueError("quantity must be finite")
    low, high = Decimal(int(min_qty)), Decimal(int(max_qty))
    clamped = min(high, max(low, value))
    return int(clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
