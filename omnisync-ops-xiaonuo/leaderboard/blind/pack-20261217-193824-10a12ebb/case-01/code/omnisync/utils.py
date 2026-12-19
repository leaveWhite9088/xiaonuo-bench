# -*- coding: utf-8 -*-
"""时间、数量规整与工具辅助模块（omnisync/utils.py）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import math
import os
from typing import Any, Iterable


def parse_iso_utc(s: str | None) -> datetime:
    """解析任意 ISO-8601（含 +08:00 等偏移或 Z）字符串为 UTC aware datetime。"""
    if not s:
        return datetime.now(timezone.utc)
    txt = str(s).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        dt = datetime.strptime(txt[:19], "%Y-%m-%d %H:%M:%S")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def format_iso_utc(dt: datetime) -> str:
    """格式化为标准 ISO-8601 UTC 字符串（末尾带 Z）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_now(mock_now_header: str | None) -> datetime:
    """根据 X-Mock-Now 请求头或系统当前 UTC 时间返回当前时钟。"""
    if mock_now_header and str(mock_now_header).strip():
        return parse_iso_utc(str(mock_now_header).strip())
    return datetime.now(timezone.utc)


def add_seconds(dt: datetime, sec: float) -> datetime:
    return dt + timedelta(seconds=float(sec))


def fingerprint_12(items: Iterable[str]) -> str:
    """生成稳定 12 位十六进制指纹。"""
    joined = "\n".join(sorted(str(x) for x in items))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


def is_batch_managed_flag(val: Any, shelf_life_days: Any = None) -> bool:
    """动态判定百川商品在指定仓是否开启批次/效期管理（支持 bool / int / str 及 shelf_life_days）。"""
    if isinstance(val, bool):
        if val:
            return True
    elif isinstance(val, (int, float)):
        if not math.isnan(float(val)) and int(val) == 1:
            return True
    elif isinstance(val, str):
        s = val.strip().lower()
        if s in ("1", "true", "yes", "y", "on", "是"):
            return True
    if shelf_life_days is not None and not isinstance(shelf_life_days, bool):
        try:
            if float(str(shelf_life_days).strip()) > 0:
                return True
        except (ValueError, TypeError):
            pass
    return False


def to_decimal(val: Any) -> Decimal:
    """安全转换为 Decimal，拒绝 bool / NaN / Inf / 非数字。"""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"非法数值类型: {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"非有限数值: {val!r}")
        return val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"非有限浮点数: {val!r}")
        return Decimal(str(val))
    s = str(val).strip()
    if not s:
        raise ValueError("空数值字符串")
    try:
        d = Decimal(s)
    except InvalidOperation as e:
        raise ValueError(f"无法解析为数值: {val!r}") from e
    if not d.is_finite():
        raise ValueError(f"非有限数值: {val!r}")
    return d


def clamp_and_round_riverb_qty(raw_val: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """百川数量规整保序铁律：
    1. 拒绝 bool / NaN / Inf；
    2. 先将原始值钳制到 [min_qty, max_qty]（例如 -0.6 -> 0, 99999.6 -> 99999）；
    3. 再按商业四舍五入（ROUND_HALF_UP，如 2.5 -> 3, 11.6 -> 12）转为整数；
    4. 最终确保严格落在 [min_qty, max_qty]。
    """
    d = to_decimal(raw_val)
    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    if d < lo:
        d = lo
    elif d > hi:
        d = hi
    rounded = int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(int(min_qty), min(int(max_qty), rounded))


def compute_drift_target_riverb(base_qty: Any, reread_qty: Any, snapshot_qty: Any) -> int:
    """使用 Decimal 精确计算校准并发漂移目标值 base + (reread - snapshot) 并规整。"""
    d_base = to_decimal(base_qty)
    d_reread = to_decimal(reread_qty)
    d_snap = to_decimal(snapshot_qty)
    raw_target = d_base + (d_reread - d_snap)
    return clamp_and_round_riverb_qty(raw_target)


def env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or str(val).strip() == "":
        return default
    try:
        return int(str(val).strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or str(val).strip() == "":
        return default
    try:
        return float(str(val).strip())
    except ValueError:
        return default
