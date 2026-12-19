# -*- coding: utf-8 -*-
"""模块二：数据清洗、字段/时间/单位标准化、确定性死信标识与校验工具。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import math
import re
from typing import Any

LEVEL_MAP: dict[str, str] = {
    "DEBUG": "DEBUG",
    "DBG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARN",
    "WARNING": "WARN",
    "ERROR": "ERROR",
    "ERR": "ERROR",
    "CRITICAL": "CRITICAL",
    "FATAL": "CRITICAL",
}

_SLASH_TS_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?$")
_NUMERIC_STR_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_COMMA_NUMBER_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?$")

STANDARD_FIELDS = ("event_id", "device_id", "ts", "metric", "value", "unit", "level", "region")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_id(job_id: str, stage: str, source_file: str, source_offset: int, error_code: str) -> str:
    raw = f"{job_id}|{stage}|{source_file}|{source_offset}|{error_code}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _pick_alias(record: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for key in aliases:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _normalize_ts(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None

    dt: datetime | None = None

    if isinstance(raw_ts, (int, float)):
        if not math.isfinite(raw_ts):
            return None
        val = float(raw_ts)
        if abs(val) > 1e11:
            val /= 1000.0
        try:
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None

        # 纯数字串：按秒级或毫秒级 Unix 时间戳处理
        if _NUMERIC_STR_RE.match(s):
            try:
                val = float(s)
                if not math.isfinite(val):
                    return None
                if abs(val) > 1e11:
                    val /= 1000.0
                dt = datetime.fromtimestamp(val, tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        else:
            # YYYY/MM/DD HH:MM:SS（默认 UTC）
            m = _SLASH_TS_RE.match(s)
            if m:
                try:
                    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
                    dt = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
                except ValueError:
                    return None
            else:
                # ISO-8601（含 Z、±HH:MM 或无时区默认 UTC）
                iso_s = s
                if iso_s.endswith("z"):
                    iso_s = iso_s[:-1] + "Z"
                try:
                    parsed = datetime.fromisoformat(iso_s)
                except ValueError:
                    return None
                if parsed.tzinfo is None:
                    dt = parsed.replace(tzinfo=timezone.utc)
                else:
                    dt = parsed.astimezone(timezone.utc)
    else:
        return None

    if dt is None or dt.year < 2000 or dt.year > 2100:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_value_and_unit(raw_value: Any, raw_unit: Any, metric: str) -> tuple[float | None, str, str | None]:
    if raw_value is None or isinstance(raw_value, bool):
        return None, "", "value 缺失或为布尔值"

    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
    elif isinstance(raw_value, str):
        s = raw_value.strip()
        if not s or not _COMMA_NUMBER_RE.match(s):
            return None, "", f"value 非合法数字: {raw_value!r}"
        try:
            val = float(s.replace(",", ""))
        except ValueError:
            return None, "", f"value 无法转换为数值: {raw_value!r}"
    else:
        return None, "", f"value 类型非法: {type(raw_value).__name__}"

    if not math.isfinite(val):
        return None, "", "value 不能为 NaN 或 Inf"
    if abs(val) > 1e9:
        return None, "", f"value 绝对值超出 1e9 上限: {val}"

    unit = ""
    if raw_unit is not None:
        if isinstance(raw_unit, str):
            unit = raw_unit.strip()
        else:
            unit = str(raw_unit).strip()

    unit_l = unit.lower()
    if metric == "temp":
        if unit_l in ("f", "fahrenheit"):
            val = (val - 32.0) * 5.0 / 9.0
            unit = "C"
        elif unit_l in ("c", "celsius"):
            unit = "C"
    elif metric == "latency_ms":
        if unit_l in ("s", "sec"):
            val = val * 1000.0
            unit = "ms"
        elif unit_l == "ms":
            unit = "ms"
    elif metric == "voltage":
        if unit_l == "mv":
            val = val / 1000.0
            unit = "V"
        elif unit_l == "v":
            unit = "V"

    val = round(val, 4)
    if val == 0.0:
        val = 0.0

    if not math.isfinite(val) or abs(val) > 1e9:
        return None, unit, f"换算后 value 超出合法范围: {val}"

    if metric == "temp" and not (-100.0 <= val <= 300.0):
        return None, unit, f"temp 换算后超出 [-100, 300] ℃: {val}"

    return val, unit, None


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md §2.1 清洗、转换单位并校验单条记录。

    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_BAD_PAYLOAD", "记录不是对象结构"

    # 1. event_id
    raw_event_id = _pick_alias(raw_record, ("event_id", "id"))
    if not isinstance(raw_event_id, str) or not raw_event_id.strip():
        return None, "ERR_MISSING_EVENT_ID", "event_id 缺失或为空"
    event_id = raw_event_id.strip()

    # 2. device_id
    raw_device_id = _pick_alias(raw_record, ("device_id", "device", "dev_id"))
    if not isinstance(raw_device_id, str) or not raw_device_id.strip():
        return None, "ERR_MISSING_DEVICE", "device_id 缺失或为空"
    device_id = raw_device_id.strip().upper()

    # 3. ts
    raw_ts = _pick_alias(raw_record, ("ts", "timestamp", "time"))
    ts = _normalize_ts(raw_ts)
    if ts is None:
        return None, "ERR_INVALID_TS", f"时间戳非法或超出 [2000, 2100]: {raw_ts!r}"

    # 4. metric
    raw_metric = _pick_alias(raw_record, ("metric", "name"))
    if not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "metric 缺失或为空"
    metric = raw_metric.strip().lower()

    # 5. value & unit
    raw_value = _pick_alias(raw_record, ("value", "val"))
    raw_unit = _pick_alias(raw_record, ("unit",))
    value, unit, val_err = _normalize_value_and_unit(raw_value, raw_unit, metric)
    if val_err is not None or value is None:
        return None, "ERR_INVALID_VALUE", val_err or "value 非法"

    # 6. level
    raw_level = _pick_alias(raw_record, ("level", "severity", "lvl"))
    if raw_level is None:
        level = "INFO"
    elif isinstance(raw_level, str):
        lvl_s = raw_level.strip()
        if not lvl_s:
            level = "INFO"
        else:
            mapped = LEVEL_MAP.get(lvl_s.upper())
            if mapped is None:
                return None, "ERR_INVALID_LEVEL", f"未知日志级别: {raw_level!r}"
            level = mapped
    else:
        return None, "ERR_INVALID_LEVEL", f"日志级别类型非法: {type(raw_level).__name__}"

    # 7. region
    raw_region = _pick_alias(raw_record, ("region", "zone"))
    if raw_region is None:
        region = "UNKNOWN"
    elif isinstance(raw_region, str):
        region = raw_region.strip() or "UNKNOWN"
    else:
        region = str(raw_region).strip() or "UNKNOWN"

    normalized = {
        "event_id": event_id,
        "device_id": device_id,
        "ts": ts,
        "metric": metric,
        "value": value,
        "unit": unit,
        "level": level,
        "region": region,
    }
    return normalized, None, None
