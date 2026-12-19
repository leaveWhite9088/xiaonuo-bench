# -*- coding: utf-8 -*-
"""模块二：清洗、标准化、幂等去重分类与聚合增量（纯函数，无 I/O，便于在线程池中运行与重放复用）。"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

_NUM_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_DIGITS_RE = re.compile(r"^\d+(\.\d+)?$")
_SLASH_TS_RE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})[ T](\d{1,2}):(\d{1,2}):(\d{1,2})$")

LEVEL_MAP = {
    "DEBUG": "DEBUG", "DBG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERROR": "ERROR", "ERR": "ERROR",
    "CRITICAL": "CRITICAL", "FATAL": "CRITICAL",
}

FIELDS = ("event_id", "device_id", "ts", "metric", "value", "unit", "level", "region")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pick(rec: dict, aliases: tuple[str, ...]) -> Any:
    for a in aliases:
        if a in rec and rec[a] is not None:
            return rec[a]
    return None


def _parse_ts(v: Any) -> str | None:
    dt: datetime | None = None
    try:
        if isinstance(v, bool):
            return None
        num: float | None = None
        if isinstance(v, (int, float)):
            num = float(v)
        elif isinstance(v, str):
            s = v.strip()
            if not s:
                return None
            if _DIGITS_RE.match(s):
                num = float(s)
            else:
                m = _SLASH_TS_RE.match(s)
                if m:
                    y, mo, d, h, mi, se = (int(x) for x in m.groups())
                    dt = datetime(y, mo, d, h, mi, se, tzinfo=timezone.utc)
                else:
                    t = s
                    if t[-1] in "zZ":
                        t = t[:-1] + "+00:00"
                    dt = datetime.fromisoformat(t)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    dt = dt.astimezone(timezone.utc)
        else:
            return None
        if num is not None:
            if not math.isfinite(num):
                return None
            if num > 1e11:
                num = num / 1000.0
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
        assert dt is not None
        if not (2000 <= dt.year <= 2100):
            return None
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _parse_value(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        s = v.strip().replace(",", "")
        if not _NUM_RE.match(s):
            return None
        try:
            f = float(s)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(f) or abs(f) > 1e9:
        return None
    return f


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """返回 (normalized_record, error_code, error_message)。"""
    if not isinstance(raw_record, dict):
        return None, "ERR_MISSING_EVENT_ID", "record is not an object"

    eid = _pick(raw_record, ("event_id", "id"))
    if not isinstance(eid, str) or not eid.strip():
        return None, "ERR_MISSING_EVENT_ID", "event_id is missing or empty"
    eid = eid.strip()

    dev = _pick(raw_record, ("device_id", "device", "dev_id"))
    if not isinstance(dev, str) or not dev.strip():
        return None, "ERR_MISSING_DEVICE", "device_id is missing or empty"
    dev = dev.strip().upper()

    ts_raw = _pick(raw_record, ("ts", "timestamp", "time"))
    ts = _parse_ts(ts_raw) if ts_raw is not None else None
    if ts is None:
        return None, "ERR_INVALID_TS", "timestamp is missing or invalid"

    metric = _pick(raw_record, ("metric", "name"))
    if not isinstance(metric, str) or not metric.strip():
        return None, "ERR_MISSING_METRIC", "metric is missing or empty"
    metric = metric.strip().lower()

    val_raw = _pick(raw_record, ("value", "val"))
    value = _parse_value(val_raw) if val_raw is not None else None
    if value is None:
        return None, "ERR_INVALID_VALUE", "value is missing, non-numeric or out of range"

    unit_raw = raw_record.get("unit")
    unit = "" if unit_raw is None else (unit_raw.strip() if isinstance(unit_raw, str) else str(unit_raw).strip())
    ul = unit.lower()
    if metric == "temp":
        if ul in ("f", "fahrenheit"):
            value = round((value - 32.0) * 5.0 / 9.0, 4)
            unit = "C"
        elif ul in ("c", "celsius"):
            unit = "C"
    elif metric == "latency_ms":
        if ul in ("s", "sec"):
            value = round(value * 1000.0, 4)
            unit = "ms"
        elif ul == "ms":
            unit = "ms"
    elif metric == "voltage":
        if ul == "mv":
            value = round(value / 1000.0, 4)
            unit = "V"
        elif ul == "v":
            unit = "V"
    value = round(value, 4)
    if metric == "temp" and not (-100.0 <= value <= 300.0):
        return None, "ERR_INVALID_VALUE", "temperature out of range [-100, 300] C"

    lv_raw = _pick(raw_record, ("level", "severity", "lvl"))
    if lv_raw is None or (isinstance(lv_raw, str) and not lv_raw.strip()):
        level = "INFO"
    else:
        level = LEVEL_MAP.get(lv_raw.strip().upper()) if isinstance(lv_raw, str) else None
        if level is None:
            return None, "ERR_INVALID_LEVEL", f"unknown level: {str(lv_raw)[:40]}"

    rg = _pick(raw_record, ("region", "zone"))
    region = rg.strip() if isinstance(rg, str) else (str(rg).strip() if rg is not None else "")
    if not region:
        region = "UNKNOWN"

    return (
        {
            "event_id": eid, "device_id": dev, "ts": ts, "metric": metric,
            "value": value, "unit": unit, "level": level, "region": region,
        },
        None,
        None,
    )


_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def record_tenant(item: dict, job_tenant: str) -> str:
    """SFB2 帧头租户优先；SFB1/文本记录若原始记录带合法 tenant_id 则沿用，否则取作业租户。"""
    if item.get("protocol_version") == 2 and item.get("tenant_id"):
        return item["tenant_id"]
    rr = item.get("raw_record")
    if isinstance(rr, dict):
        t = rr.get("tenant_id")
        if isinstance(t, str) and _TENANT_RE.match(t):
            return t
    return job_tenant


def make_dlq(job_id: str, item: dict, stage: str, code: str, message: str, created_at: str) -> dict:
    src = item.get("source_file", "")
    off = item.get("source_offset", 0)
    h = hashlib.sha1(f"{job_id}\x00{src}\x00{off}\x00{stage}\x00{code}".encode("utf-8")).hexdigest()[:32]
    return {
        "dlq_id": h,
        "job_id": job_id,
        "stage": stage,
        "error_code": code,
        "error_message": message,
        "source_file": src,
        "source_offset": off,
        "raw_payload": (item.get("raw_payload") or "")[:1024],
        "raw_record": item.get("raw_record") if item.get("raw_record") is not None else {},
        "created_at": created_at,
        "replayed": False,
        "replay_attempts": 0,
        "_rec_tenant": item.get("tenant_id") if item.get("protocol_version") == 2 else None,
    }


def dumps_line(rec: dict) -> str:
    return json.dumps(rec, ensure_ascii=False, separators=(",", ":"))


class BatchResult:
    __slots__ = ("total", "valid", "duplicate", "dlq", "clean_lines", "new_ids", "dlq_rows", "agg")

    def __init__(self) -> None:
        self.total = 0
        self.valid = 0
        self.duplicate = 0
        self.dlq: int = 0
        self.clean_lines: list[str] = []
        self.new_ids: list[str] = []
        self.dlq_rows: list[dict] = []
        self.agg: dict[str, list] = {}


def _agg_add(agg: dict[str, list], rec: dict) -> None:
    key = f"{rec['device_id']}::{rec['metric']}"
    v = rec["value"]
    a = agg.get(key)
    if a is None:
        agg[key] = [rec["device_id"], rec["metric"], rec["unit"], 1, v, v, v]
    else:
        a[3] += 1
        if v < a[4]:
            a[4] = v
        if v > a[5]:
            a[5] = v
        a[6] += v


def classify_batch(
    job_id: str,
    items: Iterable[dict],
    seen_lookup: Callable[[list[str]], set[str]],
    created_at: str | None = None,
    job_tenant: str = "default",
) -> BatchResult:
    """清洗 + 去重分类。去重基于已提交的 seen 集合（磁盘）与批内集合，内存与批大小成正比。"""
    created_at = created_at or now_iso()
    res = BatchResult()
    ok: list[dict] = []
    for it in items:
        res.total += 1
        perr = it.get("parse_error")
        if perr:
            res.dlq += 1
            res.dlq_rows.append(make_dlq(job_id, it, "parse", perr, f"record parse failed: {perr}", created_at))
            continue
        norm, code, msg = clean_record(it.get("raw_record") or {})
        if norm is None:
            res.dlq += 1
            res.dlq_rows.append(make_dlq(job_id, it, "clean", code or "ERR_UNKNOWN", msg or "", created_at))
            continue
        norm["tenant_id"] = record_tenant(it, job_tenant)
        ok.append(norm)
    if ok:
        existing = seen_lookup([r["event_id"] for r in ok])
        batch_seen: set[str] = set()
        for r in ok:
            eid = r["event_id"]
            if eid in existing or eid in batch_seen:
                res.duplicate += 1
                continue
            batch_seen.add(eid)
            res.valid += 1
            res.new_ids.append(eid)
            res.clean_lines.append(dumps_line(r))
            _agg_add(res.agg, r)
    return res
