# -*- coding: utf-8 -*-
"""生产护栏工具：十进制商业舍入钳制、动态效期判定、重读错误分类、捷通分片与 dev 写防火墙（omnisync/guards.py）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any

from gateway_sdk import GatewayError

SWIFTC_MAX_CHUNK_SKUS = 40
SWIFTC_MAX_CHUNK_CHARS = 900
SWIFTC_MAX_PAGE_SIZE = 50

_NON_RETRYABLE_TOKENS = (
    "请重新登录",
    "未登录",
    "鉴权",
    "token",
    "forbidden",
    "unauthorized",
    "数据格式不正确",
    "参数",
    "非法格式",
    "poison",
    "库存不足",
    "批次品",
)

_TRANSIENT_RETRYABLE_TOKENS = (
    "timeout",
    "timed out",
    "超时",
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "playwright",
    "connection reset",
    "temporarily unavailable",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)

_ALREADY_EXISTS_TOKENS = (
    "商品编码已全部存在",
    "sku 已存在",
    "已全部存在",
    "无需重复创建",
    "already exists",
    "already_exists",
)


def is_batch_managed_flag(value: Any) -> bool:
    """动态识别百川批次/效期管理标记（兼容 bool / 0/1 / '0'/'1' / 'true' / '是'）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(value) and int(value) == 1
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on", "是", "开启"}
    return False


def to_decimal_strict(raw_value: Any) -> Decimal:
    """严格将数值转换为有限 Decimal，拒绝 bool、None、NaN、Inf。"""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"Invalid numeric value: {raw_value!r}")
    if isinstance(raw_value, float) and not math.isfinite(raw_value):
        raise ValueError(f"Non-finite float value: {raw_value!r}")
    try:
        d = Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Cannot parse decimal from {raw_value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite decimal value: {raw_value!r}")
    return d


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """百川绝对值目标库存规整铁律：先钳制 [min_qty, max_qty]，再按 ROUND_HALF_UP 商业四舍五入转 int。"""
    d = to_decimal_strict(raw_value)
    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    clamped = min(hi, max(lo, d))
    rounded = int(clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(int(min_qty), min(int(max_qty), rounded))


def compute_drift_target_decimal(base_qty: Any, reread_qty: Any, snapshot_qty: Any) -> Decimal:
    """十进制精确计算校准并发漂移目标值：base_qty + (reread_qty - snapshot_qty)。"""
    b = to_decimal_strict(base_qty)
    r = to_decimal_strict(reread_qty)
    s = to_decimal_strict(snapshot_qty)
    return b + (r - s)


def round_delta_int(target_qty: int, cur_qty: Any) -> int:
    """计算整数目标库存相对当前库存的整数变动量。"""
    diff = Decimal(int(target_qty)) - to_decimal_strict(cur_qty)
    return int(diff.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def is_reread_transient_error(err: GatewayError) -> bool:
    """判定写前只读重读异常是否属于可有限重试的瞬态通道抖动（严禁重试 400/403 等结构/鉴权错误）。"""
    if err.status in (400, 401, 403, 404, 422):
        return False
    if err.kind in ("structural", "business", "auth"):
        return False
    msg_low = f"{err.message}".lower()
    if any(tok in msg_low for tok in _NON_RETRYABLE_TOKENS):
        return False
    if err.status in (408, 429, 500, 502, 503, 504, 599) or err.kind == "transient":
        return True
    return any(tok in msg_low for tok in _TRANSIENT_RETRYABLE_TOKENS)


def is_already_exists_message(msg: str | None) -> bool:
    low = str(msg or "").strip().lower()
    return any(tok in low for tok in _ALREADY_EXISTS_TOKENS)


def chunk_swiftc_skus(
    sku_ids: list[str],
    *,
    max_count: int = SWIFTC_MAX_CHUNK_SKUS,
    max_chars: int = SWIFTC_MAX_CHUNK_CHARS,
) -> list[list[str]]:
    """按单批数量上限（<=40）与拼接字符上限（<=900 < 1000）双重约束切分捷通批量读分片。"""
    chunks: list[list[str]] = []
    cur_chunk: list[str] = []
    cur_chars = 0

    for raw in sku_ids:
        sku = str(raw or "").strip()
        if not sku:
            continue
        added_len = len(sku) if not cur_chunk else (len(sku) + 1)
        if cur_chunk and (len(cur_chunk) >= max_count or (cur_chars + added_len) > max_chars):
            chunks.append(cur_chunk)
            cur_chunk = [sku]
            cur_chars = len(sku)
        else:
            cur_chunk.append(sku)
            cur_chars += added_len

    if cur_chunk:
        chunks.append(cur_chunk)
    return chunks


class DevReadOnlyGatewayProxy:
    """OMNISYNC_ROLE=dev 结构性写防火墙：在 SDK 传输层硬阻断任何三平台真实写调用。"""

    _BLOCKED_WRITE_ACTIONS = frozenset(
        {
            "cloudx_delta_write",
            "riverb_abs_write",
            "swiftc_abs_write",
        }
    )

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        clean = action.lstrip("/")
        if clean in self._BLOCKED_WRITE_ACTIONS or "write" in clean:
            raise RuntimeError(f"Blocked real gateway write '{clean}' under OMNISYNC_ROLE=dev")
        return self._inner.call(action, payload)

    def cloudx_delta_write(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("Blocked cloudx_delta_write under OMNISYNC_ROLE=dev")

    def riverb_abs_write(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("Blocked riverb_abs_write under OMNISYNC_ROLE=dev")

    def swiftc_abs_write(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("Blocked swiftc_abs_write under OMNISYNC_ROLE=dev")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
