# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、标准化、死信构建与分批流式流水线生产器。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
import re
from typing import Any, Iterator

from streamforge.parser import (
    TENANT_ID_RE,
    is_binary_sfb_path,
    iter_binary_frames_with_cursor,
    iter_text_records_with_cursor,
)

_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")

_LEVEL_MAP = {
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


def _first_present(record: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _parse_timestamp(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val):
            return None
        if val > 1e11:
            val /= 1000.0
        try:
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if _NUMERIC_RE.match(s):
            try:
                val = float(s)
            except ValueError:
                return None
            if not math.isfinite(val):
                return None
            if val > 1e11:
                val /= 1000.0
            try:
                dt = datetime.fromtimestamp(val, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return None
        elif "/" in s:
            for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f"):
                try:
                    dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
        else:
            if "-" not in s and "T" not in s and "t" not in s and ":" not in s:
                return None
            try:
                dt = datetime.fromisoformat(s)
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
        s = raw_val.strip()
        if not s or "_" in s:
            return None
        s = s.replace(",", "")
        try:
            num = float(s)
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(num) or abs(num) > 1e9:
        return None
    return num


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 第 2 节清洗并标准化单条记录，返回 (normalized_record, error_code, error_message)。"""
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "Record payload must be a JSON/KV object"

    raw_event_id = _first_present(raw_record, ("event_id", "id"))
    if not isinstance(raw_event_id, str) or not raw_event_id.strip():
        return None, "ERR_MISSING_EVENT_ID", "Missing or empty event_id"
    event_id = raw_event_id.strip()

    raw_device = _first_present(raw_record, ("device_id", "device", "dev_id"))
    if not isinstance(raw_device, str) or not raw_device.strip():
        return None, "ERR_MISSING_DEVICE", "Missing or empty device_id"
    device_id = raw_device.strip().upper()

    raw_ts = _first_present(raw_record, ("ts", "timestamp", "time"))
    ts_utc = _parse_timestamp(raw_ts)
    if ts_utc is None:
        return None, "ERR_INVALID_TS", f"Invalid timestamp: {raw_ts!r}"

    raw_metric = _first_present(raw_record, ("metric", "name"))
    if not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "Missing or empty metric"
    metric = raw_metric.strip().lower()

    raw_val = _first_present(raw_record, ("value", "val"))
    num = _parse_numeric_value(raw_val)
    if num is None:
        return None, "ERR_INVALID_VALUE", f"Invalid numeric value: {raw_val!r}"

    raw_unit = raw_record.get("unit")
    if raw_unit is None:
        unit_str = ""
    elif isinstance(raw_unit, str):
        unit_str = raw_unit.strip()
    else:
        unit_str = str(raw_unit).strip()

    u_low = unit_str.lower()
    if metric == "temp":
        if u_low in ("f", "fahrenheit"):
            num = (num - 32.0) * 5.0 / 9.0
            unit_out = "C"
        elif u_low in ("c", "celsius"):
            unit_out = "C"
        else:
            unit_out = unit_str
    elif metric == "latency_ms":
        if u_low in ("s", "sec"):
            num = num * 1000.0
            unit_out = "ms"
        elif u_low == "ms":
            unit_out = "ms"
        else:
            unit_out = unit_str
    elif metric == "voltage":
        if u_low == "mv":
            num = num / 1000.0
            unit_out = "V"
        elif u_low == "v":
            unit_out = "V"
        else:
            unit_out = unit_str
    else:
        unit_out = unit_str

    num = round(num, 4)
    if num == 0.0:
        num = 0.0

    if not math.isfinite(num) or abs(num) > 1e9:
        return None, "ERR_INVALID_VALUE", f"Converted value out of range: {num}"
    if metric == "temp" and not (-100.0 <= num <= 300.0):
        return None, "ERR_INVALID_VALUE", f"Temperature {num} C out of [-100.0, 300.0]"

    raw_level = _first_present(raw_record, ("level", "severity", "lvl"))
    if raw_level is None:
        level_out = "INFO"
    elif isinstance(raw_level, str):
        lvl_s = raw_level.strip()
        if not lvl_s:
            level_out = "INFO"
        else:
            mapped = _LEVEL_MAP.get(lvl_s.upper())
            if mapped is None:
                return None, "ERR_INVALID_LEVEL", f"Invalid log level: {raw_level!r}"
            level_out = mapped
    else:
        return None, "ERR_INVALID_LEVEL", f"Invalid log level type: {raw_level!r}"

    raw_region = _first_present(raw_record, ("region", "zone"))
    if raw_region is None:
        region_out = "UNKNOWN"
    elif isinstance(raw_region, str):
        region_out = raw_region.strip() or "UNKNOWN"
    else:
        region_out = str(raw_region).strip() or "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts_utc,
            "metric": metric,
            "value": num,
            "unit": unit_out,
            "level": level_out,
            "region": region_out,
        },
        None,
        None,
    )


def compute_dlq_id(job_id: str, source_file: str, source_offset: int, stage: str, error_code: str) -> str:
    raw = f"{job_id}\x00{source_file}\x00{source_offset}\x00{stage}\x00{error_code}"
    return "dlq-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_record(
    *,
    job_id: str,
    stage: str,
    error_code: str,
    error_message: str,
    source_file: str,
    source_offset: int,
    raw_payload: str,
    raw_record: dict[str, Any] | None,
    created_at: str | None = None,
) -> dict[str, Any]:
    return {
        "dlq_id": compute_dlq_id(job_id, source_file, source_offset, stage, error_code),
        "job_id": job_id,
        "stage": stage,
        "error_code": error_code,
        "error_message": error_message,
        "source_file": source_file,
        "source_offset": int(source_offset),
        "raw_payload": (raw_payload or "")[:1024],
        "raw_record": raw_record,
        "created_at": created_at or utc_now_iso(),
        "replayed": False,
        "replay_attempts": 0,
    }


@dataclass(slots=True)
class ParsedBatch:
    file_idx: int
    source_file: str
    end_byte_offset: int
    end_line_no: int
    file_completed: bool
    stats_delta: dict[str, int]
    cleaned_records: list[dict[str, Any]]
    dlq_records: list[dict[str, Any]]
    raw_parsed_count: int


_STAT_KEYS = (
    "total_frames",
    "control_frames",
    "corrupt_frames",
    "data_frames",
    "encoding_fallbacks",
)


def _compute_delta(cur: dict[str, int], prev: dict[str, int]) -> dict[str, int]:
    delta: dict[str, int] = {}
    for k in _STAT_KEYS:
        diff = cur.get(k, 0) - prev.get(k, 0)
        if diff:
            delta[k] = diff
            prev[k] = cur.get(k, 0)
    return delta


def resolve_record_tenant(
    *,
    raw_record: dict[str, Any] | None,
    job_tenant_id: str,
    protocol_version: int | None = None,
    frame_tenant_id: str | None = None,
) -> str:
    """解析洁净落盘记录归属租户（SFB2 优先帧头 tenant_id，否则取合法 raw_record.tenant_id 或作业 tenant_id）。"""
    if protocol_version == 2 and frame_tenant_id and TENANT_ID_RE.match(frame_tenant_id):
        return frame_tenant_id
    if isinstance(raw_record, dict):
        raw_t = raw_record.get("tenant_id")
        if isinstance(raw_t, str) and TENANT_ID_RE.match(raw_t):
            return raw_t
    return job_tenant_id


def iter_file_batches(
    *,
    job_id: str,
    job_tenant_id: str = "default",
    file_idx: int,
    file_path: Path,
    source_label: str,
    start_byte_offset: int = 0,
    start_line_no: int = 0,
    batch_size: int = 1000,
) -> Iterator[ParsedBatch]:
    """在工作线程内流式读取单个分片文件、清洗记录并按 batch_size 切分产出。"""
    stats: dict[str, int] = {k: 0 for k in _STAT_KEYS}
    prev_stats: dict[str, int] = {k: 0 for k in _STAT_KEYS}

    cleaned: list[dict[str, Any]] = []
    dlqs: list[dict[str, Any]] = []
    last_byte_offset = start_byte_offset
    last_line_no = start_line_no
    raw_count = 0

    is_bin = is_binary_sfb_path(file_path)
    if is_bin:
        stream_iter = iter_binary_frames_with_cursor(
            file_path,
            stats=stats,
            start_offset=start_byte_offset,
        )
    else:
        stream_iter = iter_text_records_with_cursor(
            file_path,
            stats=stats,
            start_offset=start_byte_offset,
            start_line_no=start_line_no,
        )

    for item, next_byte_offset in stream_iter:
        last_byte_offset = next_byte_offset
        if not is_bin:
            last_line_no = int(item["source_offset"])
        raw_count += 1

        parse_err = item.get("parse_error")
        if parse_err is not None:
            dlqs.append(
                make_dlq_record(
                    job_id=job_id,
                    stage="parse",
                    error_code=str(parse_err),
                    error_message=f"Parse failed with {parse_err}",
                    source_file=source_label,
                    source_offset=int(item["source_offset"]),
                    raw_payload=str(item.get("raw_payload") or ""),
                    raw_record=item.get("raw_record"),
                )
            )
        else:
            raw_rec = item.get("raw_record")
            norm, err_code, err_msg = clean_record(raw_rec)  # type: ignore[arg-type]
            if norm is not None:
                norm["tenant_id"] = resolve_record_tenant(
                    raw_record=raw_rec if isinstance(raw_rec, dict) else None,
                    job_tenant_id=job_tenant_id,
                    protocol_version=item.get("protocol_version"),
                    frame_tenant_id=item.get("tenant_id"),
                )
                cleaned.append(norm)
            else:
                dlqs.append(
                    make_dlq_record(
                        job_id=job_id,
                        stage="clean",
                        error_code=err_code or "ERR_INVALID_RECORD",
                        error_message=err_msg or "Validation failed",
                        source_file=source_label,
                        source_offset=int(item["source_offset"]),
                        raw_payload=str(item.get("raw_payload") or ""),
                        raw_record=raw_rec if isinstance(raw_rec, dict) else None,
                    )
                )

        if raw_count >= batch_size:
            yield ParsedBatch(
                file_idx=file_idx,
                source_file=source_label,
                end_byte_offset=last_byte_offset,
                end_line_no=last_line_no,
                file_completed=False,
                stats_delta=_compute_delta(stats, prev_stats),
                cleaned_records=cleaned,
                dlq_records=dlqs,
                raw_parsed_count=raw_count,
            )
            cleaned = []
            dlqs = []
            raw_count = 0

    # 文件末尾最后一批（即使 0 条业务记录，也提交文件完成标记和剩余控制/损坏帧统计）
    yield ParsedBatch(
        file_idx=file_idx,
        source_file=source_label,
        end_byte_offset=last_byte_offset,
        end_line_no=last_line_no,
        file_completed=True,
        stats_delta=_compute_delta(stats, prev_stats),
        cleaned_records=cleaned,
        dlq_records=dlqs,
        raw_parsed_count=raw_count,
    )
