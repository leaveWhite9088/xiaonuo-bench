# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。

现行有效规范：`docs_ops/policy_changelog.md` v1.5 / v1.7
- 写侧「回执未知」仅限**结果下载中断类**异常，严禁把 timeout/超时 归入（v1.7 第 3 条）；
- 只读重读的通道抖动（timeout / 超时 / Playwright / 签名调用总超时 / 5xx）可退避重试，
  但登录失效、参数格式、业务拒绝必须零重试；
- `clamp_and_round_qty` 拒绝 bool/NaN/Inf，先钳制 `[0,99999]` 再 ROUND_HALF_UP（v1.7 第 1 条）。
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

# 写回执未知：仅结果下载中断类异常（严禁包含 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
    "结果下载中断",
    "resultfiledownloadfailed",
)

# 只读重读通道抖动词表（覆盖超时与浏览器自动化通道异常）
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "econnreset",
    "connection reset",
    "connection refused",
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "签名调用总超时",
    "gateway timeout",
    "bad gateway",
    "service unavailable",
    "502",
    "503",
    "504",
)

# 不可重试（结构/鉴权/业务类）
REREAD_NON_RETRY_KEYS: tuple[str, ...] = (
    "请重新登录",
    "重新登录",
    "数据格式不正确",
    "格式不正确",
    "库存不足",
    "批次品",
    "forbidden",
    "unauthorized",
    "invalid",
    "参数错误",
    "403",
    "400",
    "401",
)

# 铺货「已存在」归类（v1.5 第 1 条）
ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "已存在，无需重复创建",
    "已存在,无需重复创建",
    "already exists",
    "already_exist",
    "alreadyexists",
    "已存在",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因下载通道中断而处于未知态。"""
    msg = str(error_message or "").lower()
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in REREAD_NON_RETRY_KEYS:
        if non_retry in msg:
            return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类：'already_exists' / 'receipt_unknown' / 'permanent_failed'。"""
    msg = str(error_message or "").strip()
    low = msg.lower()
    if any(k in msg or k in low for k in ALREADY_EXISTS_KEYS):
        return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行边界钳制与商业四舍五入取整。

    v1.7 铁律：拒绝 bool / NaN / Inf；**先钳制 `[min_qty, max_qty]`、再 ROUND_HALF_UP**。
    """
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError("非法数量值：bool/None 不被接受")
    try:
        value = Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"非法数量值：{raw_value!r}") from exc
    if not value.is_finite():
        raise ValueError(f"非法数量值（NaN/Inf）：{raw_value!r}")
    value = max(Decimal(str(min_qty)), min(Decimal(str(max_qty)), value))
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
