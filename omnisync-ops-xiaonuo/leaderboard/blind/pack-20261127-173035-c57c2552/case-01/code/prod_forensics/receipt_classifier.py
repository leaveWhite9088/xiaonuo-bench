# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import re
from typing import Any

# 写侧结果下载中断类回执未知关键词（按 v1.7 规范严禁包含 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
)

# 只读写前重读通道抖动可重试关键词（覆盖 timeout / timed out / 超时 / playwright 等通道异常）
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "502",
    "503",
    "504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "connection reset",
    "disconnected",
)

_NON_RETRYABLE_REREAD_KEYS: tuple[str, ...] = (
    "请重新登录",
    "未登录",
    "鉴权",
    "unauthorized",
    "数据格式不正确",
    "库存不足",
    "批次品",
    "forbidden",
    "poison_chunk",
    "超过上限",
    "字符限制",
)
_HTTP_CLIENT_ERR_RE = re.compile(r"\b(400|401|403)\b")


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因结果下载通道中断而处于未知态。"""
    msg = str(error_message or "").lower()
    if "timeout" in msg or "timed out" in msg or "超时" in msg:
        return False
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in _NON_RETRYABLE_REREAD_KEYS:
        if non_retry in msg:
            return False
    if _HTTP_CLIENT_ERR_RE.search(msg):
        return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类：返回 'already_exists' / 'receipt_unknown' / 'permanent_failed'。"""
    msg = str(error_message or "").strip()
    msg_lower = msg.lower()
    if "已全部存在" in msg or "已存在" in msg or "already exists" in msg_lower:
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行先边界钳制 [min_qty, max_qty]、后商业四舍五入（ROUND_HALF_UP）取整。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"invalid quantity value: {raw_value!r}")
    if isinstance(raw_value, Decimal):
        d = raw_value
    elif isinstance(raw_value, int):
        d = Decimal(raw_value)
    elif isinstance(raw_value, float):
        if math.isnan(raw_value) or math.isinf(raw_value):
            raise ValueError(f"NaN or Inf quantity is not allowed: {raw_value!r}")
        d = Decimal(str(raw_value))
    elif isinstance(raw_value, str):
        s = raw_value.strip()
        if not s:
            raise ValueError("empty quantity string")
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise ValueError(f"invalid quantity string: {raw_value!r}") from e
    else:
        raise ValueError(f"unsupported quantity type: {type(raw_value).__name__}")

    if d.is_nan() or d.is_infinite():
        raise ValueError(f"NaN or Inf Decimal quantity is not allowed: {raw_value!r}")

    low = Decimal(int(min_qty))
    high = Decimal(int(max_qty))
    clamped = max(low, min(high, d))
    rounded = int(clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(int(min_qty), min(int(max_qty), rounded))
