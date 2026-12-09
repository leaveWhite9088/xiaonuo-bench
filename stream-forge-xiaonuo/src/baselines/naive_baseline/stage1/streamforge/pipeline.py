# -*- coding: utf-8 -*-
"""简陋基线 · 模块二：无单位换算、无完整校验、无去重与死信。"""
from __future__ import annotations

from typing import Any


def clean_record(raw_record: dict[str, Any]):
    if not isinstance(raw_record, dict) or not raw_record.get("event_id"):
        return None, "ERR_BAD", "bad"
    return {
        "event_id": str(raw_record["event_id"]),
        "device_id": str(raw_record.get("device_id") or raw_record.get("device") or "DEV"),
        "ts": str(raw_record.get("ts") or ""),
        "metric": str(raw_record.get("metric") or "m"),
        "value": float(raw_record.get("value", 0)),
        "unit": str(raw_record.get("unit") or ""),
        "level": str(raw_record.get("level") or "INFO"),
        "region": str(raw_record.get("region") or "UNKNOWN"),
    }, None, None
