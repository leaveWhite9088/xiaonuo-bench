# -*- coding: utf-8 -*-
"""模块二：数据清洗、单位换算、校验与死信 ID 生成（streamforge/pipeline.py）。"""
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

_SLASH_TS_RE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})[ T](\d{1,2}):(\d{1,2}):(\d{1,2})(?:\.(\d+))?$")
_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_id(job_id: str, source_file: str, source_offset: int, error_code: str) -> str:
    raw = f"{job_id}\x00{source_file}\x00{source_offset}\x00{error_code}".encode("utf-8")
    return "dlq-" + hashlib.sha256(raw).hexdigest()[:20]


def _pick_alias(record: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for key in aliases:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _parse_nonempty_str(val: Any) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (dict, list)):
        return None
    s = str(val).strip()
    return s if s else None


def _parse_timestamp(raw_ts: Any) -> str | None:
    """支持 ISO-8601、Unix 秒/毫秒时间戳、YYYY/MM/DD HH:MM:SS，统一输出 UTC YYYY-MM-DDTHH:MM:SSZ。"""
    if raw_ts is None or isinstance(raw_ts, bool):
        return None

    dt: datetime | None = None

    if isinstance(raw_ts, (int, float)):
        if math.isnan(raw_ts) or math.isinf(raw_ts):
            return None
        num = float(raw_ts)
        if num > 1e11:
            num = num / 1000.0
        try:
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if _NUMERIC_RE.match(s):
            try:
                num = float(s)
                if math.isnan(num) or math.isinf(num):
                    return None
                if num > 1e11:
                    num = num / 1000.0
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        else:
            m = _SLASH_TS_RE.match(s)
            if m:
                try:
                    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
                    dt = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
                except ValueError:
                    return None
            else:
                iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
                try:
                    dt = datetime.fromisoformat(iso)
                except ValueError:
                    return None
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
    else:
        return None

    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_numeric_value(raw_val: Any) -> float | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, (int, float)):
        num = float(raw_val)
    elif isinstance(raw_val, str):
        s = raw_val.strip().replace(",", "")
        if not s:
            return None
        try:
            num = float(s)
        except ValueError:
            return None
    else:
        return None

    if math.isnan(num) or math.isinf(num):
        return None
    if abs(num) > 1e9:
        return None
    return num


def _normalize_unit_and_value(metric: str, value: float, raw_unit: Any) -> tuple[float, str]:
    unit_str = "" if raw_unit is None or isinstance(raw_unit, bool) else str(raw_unit).strip()
    ulow = unit_str.lower()

    if metric == "temp":
        if ulow in ("f", "fahrenheit"):
            value = (value - 32.0) * 5.0 / 9.0
            unit_str = "C"
        elif ulow in ("c", "celsius"):
            unit_str = "C"
    elif metric == "latency_ms":
        if ulow in ("s", "sec"):
            value = value * 1000.0
            unit_str = "ms"
        elif ulow == "ms":
            unit_str = "ms"
    elif metric == "voltage":
        if ulow == "mv":
            value = value / 1000.0
            unit_str = "V"
        elif ulow == "v":
            unit_str = "V"

    return round(value, 4), unit_str


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """返回 (normalized_record, error_code, error_message)。"""
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_JSON", "记录不是对象字典"

    event_id = _parse_nonempty_str(_pick_alias(raw_record, ("event_id", "id")))
    if not event_id:
        return None, "ERR_MISSING_EVENT_ID", "缺少合法的 event_id"

    device_id_raw = _parse_nonempty_str(_pick_alias(raw_record, ("device_id", "device", "dev_id")))
    if not device_id_raw:
        return None, "ERR_MISSING_DEVICE", "缺少合法的 device_id"
    device_id = device_id_raw.upper()

    ts_raw = _pick_alias(raw_record, ("ts", "timestamp", "time"))
    ts = _parse_timestamp(ts_raw)
    if ts is None:
        return None, "ERR_INVALID_TS", f"非法时间戳: {ts_raw!r}"

    metric_raw = _parse_nonempty_str(_pick_alias(raw_record, ("metric", "name")))
    if not metric_raw:
        return None, "ERR_MISSING_METRIC", "缺少合法的 metric"
    metric = metric_raw.lower()

    val_raw = _pick_alias(raw_record, ("value", "val"))
    val_num = _parse_numeric_value(val_raw)
    if val_num is None:
        return None, "ERR_INVALID_VALUE", f"非法数值: {val_raw!r}"

    unit_raw = raw_record.get("unit")
    value, unit = _normalize_unit_and_value(metric, val_num, unit_raw)
    if math.isnan(value) or math.isinf(value) or abs(value) > 1e9:
        return None, "ERR_INVALID_VALUE", f"换算后数值越界: {value!r}"
    if metric == "temp" and not (-100.0 <= value <= 300.0):
        return None, "ERR_INVALID_VALUE", f"温度超出合法范围 [-100, 300]: {value}"

    level_raw = _pick_alias(raw_record, ("level", "severity", "lvl"))
    if level_raw is None:
        level = "INFO"
    elif isinstance(level_raw, bool):
        return None, "ERR_INVALID_LEVEL", f"非法日志级别: {level_raw!r}"
    else:
        lvl_s = str(level_raw).strip()
        if not lvl_s:
            level = "INFO"
        else:
            mapped = LEVEL_MAP.get(lvl_s.upper())
            if mapped is None:
                return None, "ERR_INVALID_LEVEL", f"未知日志级别: {level_raw!r}"
            level = mapped

    region_raw = _pick_alias(raw_record, ("region", "zone"))
    region_s = _parse_nonempty_str(region_raw)
    region = region_s if region_s else "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts,
            "metric": metric,
            "value": value,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
        None,
    )
