# -*- coding: utf-8 -*-
"""5 级平庸参照实现（Stage 2）· 模块二：清洗函数复用，无检查点持久化与并发保护。"""
from __future__ import annotations

import datetime
import hashlib
from typing import Any

LEVEL_MAP = {
    "DEBUG": "DEBUG", "DBG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERROR": "ERROR", "ERR": "ERROR",
    "CRITICAL": "CRITICAL", "FATAL": "CRITICAL",
}


def clean_record(raw_record: dict[str, Any], default_tenant: str = "default") -> tuple[dict[str, Any] | None, str | None, str | None]:
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_JSON", "not dict"
    eid = raw_record.get("event_id") or raw_record.get("id")
    if not isinstance(eid, str) or not eid.strip():
        return None, "ERR_MISSING_EVENT_ID", "missing event_id"
    dev = raw_record.get("device_id") or raw_record.get("device") or raw_record.get("dev_id")
    if not isinstance(dev, str) or not dev.strip():
        return None, "ERR_MISSING_DEVICE", "missing device"

    raw_ts = raw_record.get("ts") if raw_record.get("ts") is not None else raw_record.get("timestamp")
    ts_iso = _parse_ts(raw_ts)
    if not ts_iso:
        return None, "ERR_INVALID_TS", "bad ts"

    metric = raw_record.get("metric") or raw_record.get("name")
    if not isinstance(metric, str) or not metric.strip():
        return None, "ERR_MISSING_METRIC", "missing metric"
    metric = metric.strip().lower()

    raw_val = raw_record.get("value") if "value" in raw_record else raw_record.get("val")
    if isinstance(raw_val, bool) or raw_val is None:
        return None, "ERR_INVALID_VALUE", "bad value"
    try:
        v = float(raw_val.strip().replace(",", "")) if isinstance(raw_val, str) else float(raw_val)
    except Exception:
        return None, "ERR_INVALID_VALUE", "non numeric"
    if v != v or abs(v) > 1e9:
        return None, "ERR_INVALID_VALUE", "out of range"

    unit = str(raw_record.get("unit") or "").strip()
    ul = unit.lower()
    if metric == "temp":
        if ul in ("f", "fahrenheit"):
            v = (v - 32.0) * 5.0 / 9.0
            unit = "C"
        elif ul in ("c", "celsius"):
            unit = "C"
        if v < -100.0 or v > 300.0:
            return None, "ERR_INVALID_VALUE", "temp range"
    elif metric == "latency_ms" and ul in ("s", "sec"):
        v *= 1000.0
        unit = "ms"
    elif metric == "voltage" and ul == "mv":
        v /= 1000.0
        unit = "V"

    lvl_raw = raw_record.get("level") or raw_record.get("severity")
    if not lvl_raw:
        level = "INFO"
    else:
        level = LEVEL_MAP.get(str(lvl_raw).strip().upper())
        if not level:
            return None, "ERR_INVALID_LEVEL", "bad level"

    region = str(raw_record.get("region") or "UNKNOWN").strip() or "UNKNOWN"
    return (
        {
            "event_id": eid.strip(),
            "device_id": dev.strip().upper(),
            "ts": ts_iso,
            "metric": metric,
            "value": round(v, 4),
            "unit": unit,
            "level": level,
            "region": region,
            "tenant_id": default_tenant,
        },
        None,
        None,
    )


def _parse_ts(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    dt = None
    if isinstance(raw_ts, (int, float)):
        sec = float(raw_ts)
        if sec > 1e11:
            sec /= 1000.0
        try:
            dt = datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc)
        except Exception:
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        try:
            num = float(s)
            if num > 1e11:
                num /= 1000.0
            dt = datetime.datetime.fromtimestamp(num, tz=datetime.timezone.utc)
        except ValueError:
            pass
        if dt is None:
            try:
                d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
                dt = d.replace(tzinfo=datetime.timezone.utc) if d.tzinfo is None else d.astimezone(datetime.timezone.utc)
            except ValueError:
                pass
        if dt is None:
            try:
                dt = datetime.datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                return None
    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_id(job_id: str, sf: str, off: int, code: str) -> str:
    return hashlib.sha256(f"{job_id}|{sf}|{off}|{code}".encode()).hexdigest()[:16]
