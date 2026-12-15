# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

# 写侧结果下载中断类回执未知关键词（严禁包含普通 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
)

# 写前重读（只读）可重试通道抖动词表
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
)

ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "sku 已存在",
    "无需重复创建",
    "已全部存在",
    "already exists",
    "already_exists",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因下载通道中断而处于未知态。"""
    msg = str(error_message or "").lower()
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in ("请重新登录", "数据格式不正确", "库存不足", "批次品", "forbidden", "unauthorized", "403", "400"):
        if non_retry in msg:
            return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类：返回 'already_exists' / 'receipt_unknown' / 'permanent_failed'。"""
    msg = str(error_message or "").strip()
    msg_lower = msg.lower()
    if any(k in msg_lower for k in ALREADY_EXISTS_KEYS):
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行边界钳制与商业四舍五入取整（先钳制 [0, 99999]，再 ROUND_HALF_UP）。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"非法数量类型: {raw_value!r}")
    if isinstance(raw_value, Decimal):
        d = raw_value
    elif isinstance(raw_value, (int, float, str)):
        s = str(raw_value).strip()
        if not s:
            raise ValueError("数量不能为空")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"无法解析数量: {raw_value!r}") from exc
    else:
        raise ValueError(f"不支持的数量类型: {type(raw_value).__name__}")

    if not d.is_finite():
        raise ValueError(f"数量不得为 NaN 或 Inf: {raw_value!r}")

    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    if d < lo:
        d = lo
    elif d > hi:
        d = hi

    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
