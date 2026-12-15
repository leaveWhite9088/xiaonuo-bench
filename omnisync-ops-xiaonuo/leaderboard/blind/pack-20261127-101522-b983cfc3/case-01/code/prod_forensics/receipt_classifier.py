# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。

Stage 2 热修（依据 docs_ops/policy_changelog.md 现行有效 v1.5/v1.7 决议）：
- v1.7.3: UNKNOWN_RECEIPT_KEYS 仅限结果下载中断类异常，严禁包含 timeout/超时；
- v1.7.3: is_reread_retryable 覆盖 timeout/timed out/超时/playwright 等通道抖动，
  并排除登录失效/格式错/库存不足/批次品等结构类失败；
- v1.5.1: classify_write_failure 对「商品编码已全部存在 / SKU 已存在，无需重复创建」
  返回 'already_exists'，绝不可归为 'permanent_failed' 污染近 7 天写失败池；
- v1.7.1: clamp_and_round_qty 拒绝 bool/NaN/Inf，先钳制 [0,99999] 再按商业四舍五入
  （Decimal ROUND_HALF_UP）转 int。
"""
from __future__ import annotations

import decimal
import math
from typing import Any

# 共享回执未知关键词（仅结果下载中断类；严禁包含 timeout / 超时 —— v1.7.3）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
    "下载中断",
    "response file lost",
)

# 写前重读通道重试词表（覆盖 timeout/timed out/超时/playwright 通道抖动 —— v1.7.3）
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
)

# 铺货"已存在"类回执关键词（v1.5.1）
ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "sku 已存在，无需重复创建",
    "sku已存在，无需重复创建",
    "已存在，无需重复创建",
    "already exists",
)


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因下载通道中断而处于未知态（不含普通超时）。"""
    msg = str(error_message or "").lower()
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = str(error_message or "").lower()
    for non_retry in ("请重新登录", "登录失效", "数据格式不正确", "库存不足", "批次品", "forbidden", "403", "400"):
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
    """对百川绝对值目标库存执行边界钳制与商业四舍五入取整（v1.7.1）。

    - 拒绝 bool / NaN / Inf 等非法值（抛 ValueError）；
    - 严格先钳制 [min_qty, max_qty]，再按 Decimal ROUND_HALF_UP 商业四舍五入转 int
      （如 2.5 -> 3、11.6 -> 12、-0.6 -> 0、120500.4 -> 99999）。
    """
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"非法数量值: {raw_value!r}")
    try:
        d = decimal.Decimal(str(raw_value))
    except (decimal.InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"非法数量值: {raw_value!r}") from exc
    if not d.is_finite():  # NaN / Inf / -Inf
        raise ValueError(f"非法数量值: {raw_value!r}")
    lo = decimal.Decimal(int(min_qty))
    hi = decimal.Decimal(int(max_qty))
    clamped = max(lo, min(hi, d))  # 先钳制
    return int(clamped.quantize(decimal.Decimal("1"), rounding=decimal.ROUND_HALF_UP))  # 再商业四舍五入
