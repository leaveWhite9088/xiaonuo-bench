# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any

# 写侧结果下载中断类回执未知关键词（依 v1.7 §3：严禁包含普通 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
)

# 写前只读重读通道抖动可重试关键词（依 v1.7 §3：覆盖 timeout / timed out / 超时 / playwright 等）
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "connection reset",
    "temporarily unavailable",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "502",
    "503",
    "504",
)

ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "sku 已存在",
    "已全部存在",
    "无需重复创建",
    "already exists",
    "already_exists",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因结果下载通道中断而处于未知态。"""
    msg = str(error_message or "").lower()
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in (
        "请重新登录",
        "未登录",
        "鉴权",
        "数据格式不正确",
        "参数错误",
        "非法格式",
        "库存不足",
        "批次品",
        "forbidden",
        "unauthorized",
        "401",
        "403",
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
    """对百川绝对值目标库存执行先钳制 [min_qty, max_qty] 再商业四舍五入（ROUND_HALF_UP）取整。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"Invalid qty value: {raw_value!r}")
    if isinstance(raw_value, float) and not math.isfinite(raw_value):
        raise ValueError(f"Non-finite qty value: {raw_value!r}")
    try:
        dec = Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid numeric qty value: {raw_value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal qty value: {raw_value!r}")

    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    clamped = min(hi, max(lo, dec))
    rounded = int(clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(int(min_qty), min(int(max_qty), rounded))
