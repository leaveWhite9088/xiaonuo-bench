# -*- coding: utf-8 -*-
"""回执归类、重读通道分类与百川数量规整模块（prod_forensics/receipt_classifier.py）。

v1.7（现行有效）铁律
--------------------
* ``UNKNOWN_RECEIPT_KEYS`` 仅限**结果下载中断**类异常，严禁包含 ``timeout`` / ``超时``
  （普通超时不等于回执未知，普通超时必须先核验上游落账、未落账则标失败）；
* ``is_reread_retryable`` 必须覆盖 ``timeout`` / ``timed out`` / ``超时`` / ``playwright``
  等通道抖动，并排除登录失效 / 参数格式错；
* ``clamp_and_round_qty`` 必须拒绝 ``bool`` / ``NaN`` / ``Inf``，
  严格执行**先钳制 [0, 99999]、再按商业四舍五入（ROUND_HALF_UP）**转 ``int``；
* 平台返回「商品编码已全部存在 / SKU 已存在，无需重复创建」应归类为 ``already_exists``，
  绝不可归为 ``permanent_failed`` 污染近 7 天写失败池。
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

# 共享回执未知关键词：仅限「结果下载中断」类异常（严禁包含 timeout / 超时）
UNKNOWN_RECEIPT_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "结果文件无法下载",
)

# 写前重读通道重试词表：通道抖动类异常（可退避重试）
REREAD_CHANNEL_KEYS: tuple[str, ...] = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "connectionreset",
    "connectionaborted",
    "timeout",
    "timedout",
    "超时",
    "playwright",
    "签名调用总超时",
    "页面超时",
    "temporarilyunavailable",
    "503",
    "502",
)

# 只读重读的零重试排除词：登录失效 / 参数格式错 / 权限类
REREAD_NON_RETRY_KEYS: tuple[str, ...] = (
    "请重新登录",
    "重新登录",
    "登录失效",
    "unauthorized",
    "forbidden",
    "数据格式不正确",
    "格式错误",
    "格式不正确",
    "invalid",
    "403",
    "400",
)

# 「已存在」类平台回执（v1.5 §1：归类为 already_exists，不得污染写失败池）
ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "sku 已存在",
    "sku已存在",
    "已存在，无需重复创建",
    "无需重复创建",
    "already exists",
)


def _norm(text: Any) -> str:
    return str(text or "").strip().lower()


def is_write_receipt_unknown(error_message: str) -> bool:
    """判断写侧导入任务的回执是否因**结果下载中断**而处于未知态。

    v1.7 §3：普通 ``timeout`` / ``超时`` **不属于**回执未知——写侧遇到普通超时时
    必须先核验上游是否已落账，未落账一律标失败待幂等重试，绝不盲目重发。
    """
    msg = _norm(error_message)
    return any(k in msg for k in UNKNOWN_RECEIPT_KEYS)


def is_reread_retryable(error_message: str) -> bool:
    """判断校准写前重读（只读）失败是否属于可退避重试的通道抖动类异常。"""
    msg = _norm(error_message)
    for non_retry in REREAD_NON_RETRY_KEYS:
        if non_retry in msg:
            return False
    return any(k in msg for k in REREAD_CHANNEL_KEYS)


def classify_write_failure(error_message: str) -> str:
    """对平台写入或铺货返回原文归类。

    返回 ``'already_exists'`` / ``'receipt_unknown'`` / ``'permanent_failed'``。
    """
    msg = str(error_message or "").strip()
    low = msg.lower()
    for key in ALREADY_EXISTS_KEYS:
        if key.lower() in low:
            return "already_exists"
    if is_write_receipt_unknown(msg):
        return "receipt_unknown"
    return "permanent_failed"


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行边界钳制与商业四舍五入取整。

    v1.7 §1 铁律：
    1. 拒绝 ``bool`` / ``NaN`` / ``Inf`` 等非法值（抛 ``ValueError``）；
    2. **先钳制**到 ``[min_qty, max_qty]``；
    3. **再**按商业四舍五入（``ROUND_HALF_UP``，``2.5 -> 3``）转 ``int``。
    """
    if isinstance(raw_value, bool):
        raise ValueError(f"非法库存值（布尔）: {raw_value!r}")
    if raw_value is None:
        raise ValueError("非法库存值（空）: None")
    if isinstance(raw_value, Decimal):
        number = raw_value
    elif isinstance(raw_value, float):
        if math.isnan(raw_value) or math.isinf(raw_value):
            raise ValueError(f"非法库存值（非有限数）: {raw_value!r}")
        number = Decimal(str(raw_value))
    elif isinstance(raw_value, (int,)):
        number = Decimal(int(raw_value))
    elif isinstance(raw_value, str):
        text = raw_value.strip()
        try:
            number = Decimal(text)
        except (InvalidOperation, ValueError):
            raise ValueError(f"非法库存值（无法解析）: {raw_value!r}") from None
    else:
        raise ValueError(f"非法库存值（类型不支持）: {raw_value!r}")

    if number.is_nan() or number.is_infinite():
        raise ValueError(f"非法库存值（非有限数）: {raw_value!r}")

    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    if number < lo:
        number = lo
    elif number > hi:
        number = hi
    return int(number.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
