# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any

# 写侧回执未知关键词（遵循 v1.7：仅限下载/协议中断类，严禁包含 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
)

# 写前重读（只读）可重试通道词表（遵循 v1.7：覆盖 timeout / timed out / 超时 / playwright 等通道抖动）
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
    "temporarily unavailable",
)

ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "已全部存在",
    "已存在",
    "already exists",
    "无需重复创建",
    "duplicate",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因下载通道中断而处于未知态。"""
    msg = str(error_message or "").lower()
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in (
        "请重新登录",
        "数据格式不正确",
        "库存不足",
        "批次品",
        "forbidden",
        "unauthorized",
        "403",
        "401",
        "400",
    ):
        if non_retry in msg:
            return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类：返回 'already_exists' / 'receipt_unknown' / 'permanent_failed'。"""
    msg = str(error_message or "").strip()
    low = msg.lower()
    if any(k in low for k in ALREADY_EXISTS_KEYS):
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行非法值拒绝、先边界钳制 [min_qty, max_qty]、再商业四舍五入（ROUND_HALF_UP）取整。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"invalid quantity value: {raw_value!r}")
    if isinstance(raw_value, float) and (math.isnan(raw_value) or math.isinf(raw_value)):
        raise ValueError(f"non-finite quantity value: {raw_value!r}")
    try:
        dec = raw_value if isinstance(raw_value, Decimal) else Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"unparseable quantity value: {raw_value!r}") from e
    if dec.is_nan() or dec.is_infinite():
        raise ValueError(f"non-finite decimal quantity: {raw_value!r}")

    lo = Decimal(min_qty)
    hi = Decimal(max_qty)
    if dec < lo:
        dec = lo
    elif dec > hi:
        dec = hi
    return int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
