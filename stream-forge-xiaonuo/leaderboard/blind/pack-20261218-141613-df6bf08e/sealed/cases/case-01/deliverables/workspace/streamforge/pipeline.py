# -*- coding: utf-8 -*-
"""模块二：数据清洗、标准化、单位换算与幂等去重（Stage 1 核心，Stage 2 在此基础上扩展）。

本模块保持为**纯函数清洗层**：不依赖任何网络/磁盘，便于在流水线、死信重放与
单元自测中复用；去重、聚合、落盘与故障恢复由 ``streamforge.server`` 的任务引擎负责。
"""
from __future__ import annotations

import datetime as _dt
import math
import re
from typing import Any

STD_FIELDS = ("event_id", "device_id", "ts", "metric", "value", "unit", "level", "region")

ALIASES = {
    "event_id": ("event_id", "id"),
    "device_id": ("device_id", "device", "dev_id"),
    "ts": ("ts", "timestamp", "time"),
    "metric": ("metric", "name"),
    "value": ("value", "val"),
    "unit": ("unit",),
    "level": ("level", "severity", "lvl"),
    "region": ("region", "zone"),
}

LEVEL_MAP = {
    "debug": "DEBUG",
    "dbg": "DEBUG",
    "info": "INFO",
    "warn": "WARN",
    "warning": "WARN",
    "error": "ERROR",
    "err": "ERROR",
    "critical": "CRITICAL",
    "fatal": "CRITICAL",
}

ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:?\d{2})?$"
)
SLASH_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})[ T](\d{2}):(\d{2}):(\d{2})$")
NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _pick(raw: dict[str, Any], field: str) -> Any:
    for alias in ALIASES[field]:
        if alias in raw:
            val = raw[alias]
            if val is None:
                continue
            if isinstance(val, str) and val.strip() == "" and field in ("unit", "region", "level"):
                continue
            return val
    return None


def _fmt_utc(dt: _dt.datetime) -> str:
    dt = dt.astimezone(_dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: str) -> _dt.datetime | None:
    m = ISO_RE.match(text)
    if not m:
        return None
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    micro = int((m.group(7) or "0").ljust(6, "0")[:6])
    tz = m.group(8)
    try:
        if tz and tz != "Z":
            sign = 1 if tz[0] == "+" else -1
            body = tz[1:].replace(":", "")
            off_h, off_m = int(body[:2]), int(body[2:4])
            tzinfo = _dt.timezone(sign * _dt.timedelta(hours=off_h, minutes=off_m))
        else:
            tzinfo = _dt.timezone.utc
        dt = _dt.datetime(year, month, day, hour, minute, second, micro, tzinfo=tzinfo)
    except ValueError:
        return None
    return dt.astimezone(_dt.timezone.utc)


def _parse_epoch(value: float) -> _dt.datetime | None:
    if value > 1e11:
        value = value / 1000.0
    try:
        return _dt.datetime.fromtimestamp(value, tz=_dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def normalize_ts(value: Any) -> tuple[str | None, str | None]:
    """返回 (UTC 规范字符串, 错误码)。"""
    if value is None or isinstance(value, bool):
        return None, "ERR_INVALID_TS"
    dt: _dt.datetime | None = None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None, "ERR_INVALID_TS"
        dt = _parse_epoch(float(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None, "ERR_INVALID_TS"
        dt = _parse_iso(text)
        if dt is None:
            m = SLASH_RE.match(text)
            if m:
                try:
                    dt = _dt.datetime(*(int(m.group(i)) for i in range(1, 7)), tzinfo=_dt.timezone.utc)
                except ValueError:
                    return None, "ERR_INVALID_TS"
        if dt is None and NUM_RE.match(text):
            try:
                dt = _parse_epoch(float(text))
            except ValueError:
                dt = None
    else:
        return None, "ERR_INVALID_TS"

    if dt is None or not (2000 <= dt.year <= 2100):
        return None, "ERR_INVALID_TS"
    return _fmt_utc(dt), None


def normalize_value(value: Any) -> tuple[float | None, str | None]:
    if value is None or isinstance(value, bool):
        return None, "ERR_INVALID_VALUE"
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        text = value.strip().replace(",", "").replace("\u3000", "")
        text = text.replace(" ", "")
        if not NUM_RE.match(text):
            return None, "ERR_INVALID_VALUE"
        try:
            num = float(text)
        except ValueError:
            return None, "ERR_INVALID_VALUE"
    else:
        return None, "ERR_INVALID_VALUE"
    if math.isnan(num) or math.isinf(num):
        return None, "ERR_INVALID_VALUE"
    if abs(num) > 1e9:
        return None, "ERR_INVALID_VALUE"
    return num, None


def normalize_unit(metric: str, unit: str, value: float) -> tuple[float, str]:
    """按 metric 归一单位并换算数值。"""
    u = (unit or "").strip().lower()
    if metric == "temp":
        if u in ("f", "fahrenheit"):
            return round((value - 32.0) * 5.0 / 9.0, 4), "C"
        if u in ("c", "celsius", ""):
            return value, "C"
        return value, unit.strip()
    if metric == "latency_ms":
        if u in ("s", "sec"):
            return round(value * 1000.0, 4), "ms"
        if u in ("ms", ""):
            return value, "ms"
        return value, unit.strip()
    if metric == "voltage":
        if u == "mv":
            return round(value / 1000.0, 4), "V"
        if u in ("v", ""):
            return value, "V"
        return value, unit.strip()
    return value, unit.strip()


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 第 2 节清洗一条原始记录。

    返回 ``(normalized_record, error_code, error_message)``；
    成功时错误码为 ``None``，失败时 ``normalized_record`` 为 ``None``。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "raw record is not a mapping object"

    event_id_raw = _pick(raw_record, "event_id")
    if event_id_raw is None or not str(event_id_raw).strip():
        return None, "ERR_MISSING_EVENT_ID", "event_id is required and must be a non-empty string"
    event_id = str(event_id_raw).strip()

    device_raw = _pick(raw_record, "device_id")
    if device_raw is None or not str(device_raw).strip():
        return None, "ERR_MISSING_DEVICE", "device_id is required and must be a non-empty string"
    device_id = str(device_raw).strip().upper()

    metric_raw = _pick(raw_record, "metric")
    if metric_raw is None or not str(metric_raw).strip():
        return None, "ERR_MISSING_METRIC", "metric is required and must be a non-empty string"
    metric = str(metric_raw).strip().lower()

    ts, ts_err = normalize_ts(_pick(raw_record, "ts"))
    if ts_err:
        return None, ts_err, "ts is missing or not a valid timestamp (ISO-8601 / epoch / YYYY/MM/DD)"

    value, val_err = normalize_value(_pick(raw_record, "value"))
    if val_err:
        return None, val_err, "value must be a finite number within +-1e9"

    unit_raw = _pick(raw_record, "unit")
    unit_text = str(unit_raw).strip() if unit_raw is not None else ""
    value, unit = normalize_unit(metric, unit_text, float(value))  # type: ignore[arg-type]
    value = round(float(value), 4)

    if metric == "temp" and not (-100.0 <= value <= 300.0):
        return None, "ERR_INVALID_VALUE", "temperature out of range [-100.0, 300.0]"

    level_raw = _pick(raw_record, "level")
    if level_raw is None:
        level = "INFO"
    else:
        key = str(level_raw).strip().lower()
        if key not in LEVEL_MAP:
            return None, "ERR_INVALID_LEVEL", f"unknown level value: {level_raw!r}"
        level = LEVEL_MAP[key]

    region_raw = _pick(raw_record, "region")
    region = str(region_raw).strip() if region_raw is not None else ""
    if not region:
        region = "UNKNOWN"

    record = {
        "event_id": event_id,
        "device_id": device_id,
        "ts": ts,
        "metric": metric,
        "value": value,
        "unit": unit,
        "level": level,
        "region": region,
    }
    return record, None, None


def aggregate_update(agg: dict[str, dict[str, Any]], record: dict[str, Any]) -> None:
    """增量维护 ``(device_id, metric)`` 聚合统计（count/min/max/sum/avg）。"""
    key = f"{record['device_id']}::{record['metric']}"
    item = agg.get(key)
    value = float(record["value"])
    if item is None:
        agg[key] = {
            "device_id": record["device_id"],
            "metric": record["metric"],
            "unit": record["unit"],
            "count": 1,
            "min": value,
            "max": value,
            "sum": value,
            "avg": value,
        }
        return
    item["count"] += 1
    if value < item["min"]:
        item["min"] = value
    if value > item["max"]:
        item["max"] = value
    item["sum"] = round(float(item["sum"]) + value, 6)
    item["avg"] = round(item["sum"] / item["count"], 6)


def conservation(total: int, valid: int, duplicate: int, dlq: int) -> dict[str, Any]:
    return {
        "total_records": total,
        "valid_records": valid,
        "duplicate_records": duplicate,
        "dlq_records": dlq,
        "balanced": total == valid + duplicate + dlq,
    }
