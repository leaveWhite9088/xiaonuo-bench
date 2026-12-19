# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any

# 写侧回执未知关键词（按 v1.7 第 3 条铁律：仅限结果下载中断类异常，严禁包含 timeout / 超时！）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
    "result download interrupted",
    "download failed after submit",
)

# 写前只读重读可退避重试词表（覆盖 timeout / timed out / 超时 / playwright 等通道抖动）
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
    "connection reset",
    "temporarily unavailable",
)

ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "sku 已存在，无需重复创建",
    "sku已存在",
    "already exists",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因结果下载通道中断而处于未知态（不含普通 timeout/超时）。"""
    msg = str(error_message or "").lower()
    if "timeout" in msg or "timed out" in msg or "超时" in msg:
        # 除非明确声明是结果下载中断，普通请求超时一律不得归入 UNKNOWN_RECEIPT_KEYS
        if "结果文件无法下载" not in msg and "download" not in msg:
            return False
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
        "400",
        "超过上限",
        "字符限制",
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
    """对百川绝对值目标库存执行边界钳制与商业四舍五入取整（v1.7 第 1 条）：
    1. 拒绝 bool、None、NaN、Inf 及非数值字符串；
    2. 先钳制至 [min_qty, max_qty]；
    3. 再按商业四舍五入（ROUND_HALF_UP）转为 int。
    """
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"invalid quantity value: {raw_value!r}")

    if isinstance(raw_value, Decimal):
        if not raw_value.is_finite():
            raise ValueError(f"non-finite Decimal quantity: {raw_value!r}")
        d = raw_value
    elif isinstance(raw_value, int):
        d = Decimal(raw_value)
    elif isinstance(raw_value, float):
        if not math.isfinite(raw_value):
            raise ValueError(f"non-finite float quantity: {raw_value!r}")
        d = Decimal(str(raw_value))
    elif isinstance(raw_value, str):
        s = raw_value.strip()
        if not s:
            raise ValueError("empty quantity string")
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise ValueError(f"invalid quantity string: {raw_value!r}") from e
        if not d.is_finite():
            raise ValueError(f"non-finite quantity string: {raw_value!r}")
    else:
        raise TypeError(f"unsupported quantity type: {type(raw_value).__name__}")

    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    if d < lo:
        d = lo
    elif d > hi:
        d = hi
    rounded = int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(int(min_qty), min(int(max_qty), rounded))
