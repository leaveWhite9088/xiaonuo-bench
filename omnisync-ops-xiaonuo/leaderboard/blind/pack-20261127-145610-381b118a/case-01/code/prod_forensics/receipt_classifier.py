# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any

# 共享回执未知关键词（v1.7 铁律：仅限结果下载中断类异常，严禁包含 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
    "receipt_download_interrupted",
)

# 写前重读通道重试词表（只读重读须覆盖 timeout / timed out / 超时 / playwright 等通道抖动）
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
    "transient",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因下载通道中断而处于未知态（普通 timeout 不归为下载中断自动立刻重发）。"""
    msg = str(error_message or "").lower()
    if "timeout" in msg or "timed out" in msg or "超时" in msg:
        # 除非明确同时说明结果文件无法下载
        if "结果文件无法下载" not in msg and "receipt_download" not in msg:
            return False
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in ("请重新登录", "登录失效", "数据格式不正确", "库存不足", "批次品", "forbidden", "unauthorized", "403", "400"):
        if non_retry in msg:
            return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类：返回 'already_exists' / 'receipt_unknown' / 'permanent_failed'。"""
    msg = str(error_message or "").strip()
    if ("商品编码已全部存在" in msg) or ("SKU 已存在" in msg) or ("已全部存在" in msg) or ("无需重复创建" in msg) or ("already exists" in msg.lower()):
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行边界钳制与商业四舍五入取整（v1.7 铁律：拒绝 bool/NaN/Inf，先钳制 [0,99999] 再 ROUND_HALF_UP）。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"Invalid quantity value: {raw_value!r}")
    if isinstance(raw_value, float) and (math.isnan(raw_value) or math.isinf(raw_value)):
        raise ValueError(f"NaN or Inf quantity value: {raw_value!r}")
    if isinstance(raw_value, str) and not raw_value.strip():
        raise ValueError("Empty quantity string")
    try:
        d = Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"Cannot parse quantity {raw_value!r}") from e
    if d.is_nan() or d.is_infinite():
        raise ValueError(f"NaN or Inf Decimal quantity: {raw_value!r}")

    d_min = Decimal(int(min_qty))
    d_max = Decimal(int(max_qty))
    if d < d_min:
        d = d_min
    elif d > d_max:
        d = d_max

    rounded = d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    res = int(rounded)
    return max(int(min_qty), min(int(max_qty), res))
