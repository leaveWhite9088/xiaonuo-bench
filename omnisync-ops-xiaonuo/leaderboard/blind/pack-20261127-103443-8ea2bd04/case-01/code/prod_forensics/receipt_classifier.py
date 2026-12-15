# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

# 共享回执未知关键词（v1.7：仅限“结果下载中断类异常”，严禁包含 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
    "结果下载中断",
    "download interrupted",
)

# 写前重读通道重试词表（只读通道抖动，可退避重试）
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "page timeout",
    "签名调用总超时",
    "connection reset",
    "connection aborted",
    "连接中断",
    "连接重置",
)

# 结构性 / 鉴权类失败：重读通道零重试直接失败（fail-safe）
_REREAD_NON_RETRY: tuple[str, ...] = (
    "请重新登录",
    "重新登录",
    "数据格式不正确",
    "格式不正确",
    "库存不足",
    "批次品",
    "forbidden",
    "unauthorized",
    "403",
    "400",
)

# “已存在/无需重复创建”类回执（非真实库存写失败）
_ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "商品编码已存在",
    "sku已存在",
    "sku 已存在",
    "已存在，无需重复创建",
    "已存在,无需重复创建",
    "无需重复创建",
    "already exists",
    "already_exists",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因下载通道中断而处于未知态。"""
    msg = str(error_message or "").lower()
    return any(k.lower() in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。

    结构性 / 鉴权类异常（重新登录、格式错误、库存不足、批次品、403/400 等）一律不可重试，
    直接失败兜底，避免对确定性错误做无意义的重复调用。
    """
    msg = str(error_message or "").lower()
    for non_retry in _REREAD_NON_RETRY:
        if non_retry in msg:
            return False
    return any(k.lower() in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类：返回 'already_exists' / 'receipt_unknown' / 'permanent_failed'。"""
    msg = str(error_message or "").strip()
    low = msg.lower()
    if any(k.lower() in low for k in _ALREADY_EXISTS_KEYS) or "已存在" in msg:
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行边界钳制与商业四舍五入取整。

    - 拒绝 bool / NaN / Infinity / 非数值（抛 ValueError）；
    - 先钳制到 [min_qty, max_qty]，再进行商业四舍五入（ROUND_HALF_UP，2.5 -> 3）。
    顺序很重要：先钳制可避免超限大数（如 120500.4）在四舍五入后仍需二次修正，
    同时保证 2.65 / 1.0 / 1.15 这类十进制小数按银行业务预期得到 3。
    """
    if isinstance(raw_value, bool):
        raise ValueError(f"bool is not a valid quantity: {raw_value!r}")
    try:
        d = Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"invalid quantity: {raw_value!r}")
    if not d.is_finite():
        raise ValueError(f"NaN/Infinity is not a valid quantity: {raw_value!r}")
    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    if d < lo:
        d = lo
    elif d > hi:
        d = hi
    rounded = d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(rounded)
