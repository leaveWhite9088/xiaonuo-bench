# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any

# 共享回执未知关键词（仅限结果下载中断类异常，严禁包含 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
)

# 写前重读通道重试词表（覆盖超时与 Playwright 通道抖动）
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因下载通道中断而处于未知态。"""
    msg = str(error_message or "").lower()
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in ("请重新登录", "数据格式不正确", "库存不足", "批次品", "forbidden", "403", "400"):
        if non_retry in msg:
            return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类：返回 'already_exists' / 'receipt_unknown' / 'permanent_failed'。"""
    msg = str(error_message or "").strip()
    if "已全部存在" in msg or "已存在" in msg or "already exists" in msg.lower():
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行非法值拒绝、先边界钳制 [min_qty, max_qty] 再商业四舍五入取整。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"非法库存数值: {raw_value!r}")
    if isinstance(raw_value, float) and (math.isnan(raw_value) or math.isinf(raw_value)):
        raise ValueError(f"非法浮点库存数值: {raw_value!r}")
    try:
        dec = Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"无法解析库存数值: {raw_value!r}") from e
    if not dec.is_finite():
        raise ValueError(f"非法无限/NaN库存数值: {raw_value!r}")

    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    clamped = min(hi, max(lo, dec))
    return int(clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
