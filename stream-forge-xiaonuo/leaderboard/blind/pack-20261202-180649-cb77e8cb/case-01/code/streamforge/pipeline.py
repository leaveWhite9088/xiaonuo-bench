# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、幂等去重与异步任务流水线。

分层：
- ``clean_record``：CONTRACT.md §2.1 的字段归一 / 单位换算 / 范围校验；
- ``JobStorage``：单作业持久化层（SQLite 元数据 + 有界磁盘去重表 +
  死信表 + 聚合表 + 洁净分片 staging），所有写入以批量事务提交，
  进程强杀后可从最近一致检查点增量续跑；
- ``PipelineEngine``：摄取 -> 解析 -> 清洗/幂等去重 -> 聚合落盘的
  多阶段异步流水线，队列有界形成阶段间背压，支持零丢失零重复恢复。

账目守恒不变量：``total_records == valid + duplicate + dlq``。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# --------------------------------------------------------------------------- #
# §2.1 字段映射与标准化
# --------------------------------------------------------------------------- #
_LEVEL_MAP = {
    "DEBUG": "DEBUG", "DBG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERROR": "ERROR", "ERR": "ERROR",
    "CRITICAL": "CRITICAL", "FATAL": "CRITICAL",
}
_NUM_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_TS_SLASH_RE = re.compile(r"^\d{4}/\d{1,2}/\d{1,2}[ T]\d{1,2}:\d{2}:\d{2}$")

STANDARD_FIELDS = ("event_id", "device_id", "ts", "metric", "value", "unit", "level", "region")


def _first(raw: dict, *keys: str) -> Any:
    """按别名顺序取第一个存在且非 None 的值。"""
    for k in keys:
        if k in raw and raw[k] is not None:
            return raw[k]
    return None


def _clean_str(v: Any) -> str | None:
    if isinstance(v, str):
        s = v.strip()
        return s if s else None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v).strip()
    return None


def _norm_ts(v: Any) -> str | None:
    """统一转 UTC ``YYYY-MM-DDTHH:MM:SSZ``；非法返回 None。"""
    dt: datetime | None = None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        secs = float(v)
        if math.isnan(secs) or math.isinf(secs):
            return None
        if secs > 1e11:
            secs /= 1000.0
        try:
            dt = datetime.fromtimestamp(secs, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if _NUM_RE.match(s):
            secs = float(s)
            if math.isnan(secs) or math.isinf(secs):
                return None
            if secs > 1e11:
                secs /= 1000.0
            try:
                dt = datetime.fromtimestamp(secs, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return None
        elif _TS_SLASH_RE.match(s):
            try:
                dt = datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        else:
            iso = s
            if iso.endswith(("Z", "z")):
                iso = iso[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(iso)
            except ValueError:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(timezone.utc)
    else:
        return None
    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_value_unit(raw_v: Any, metric: str, raw_unit: Any) -> tuple[float, str] | None:
    """数值解析 + 千分位逗号 + 单位换算。失败返回 None。"""
    if isinstance(raw_v, bool) or raw_v is None:
        return None
    if isinstance(raw_v, (int, float)):
        v = float(raw_v)
    elif isinstance(raw_v, str):
        s = raw_v.strip().replace(",", "")
        if not _NUM_RE.match(s):
            return None
        try:
            v = float(s)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    if abs(v) > 1e9:
        return None
    unit_raw = raw_unit if isinstance(raw_unit, str) else ""
    u = unit_raw.strip().lower()
    unit_out = unit_raw.strip() if unit_raw.strip() else ""
    if metric == "temp":
        if u in ("f", "fahrenheit"):
            v = (v - 32.0) * 5.0 / 9.0
            unit_out = "C"
        elif u in ("c", "celsius"):
            unit_out = "C"
        if not (-100.0 <= v <= 300.0):
            return None
    elif metric == "latency_ms":
        if u in ("s", "sec"):
            v = v * 1000.0
            unit_out = "ms"
        elif u == "ms":
            unit_out = "ms"
    elif metric == "voltage":
        if u == "mv":
            v = v / 1000.0
            unit_out = "V"
        elif u == "v":
            unit_out = "V"
    return round(v, 4), unit_out


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """清洗与标准化。返回 ``(normalized_record, error_code, error_message)``。"""
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "原始记录不是 JSON 对象"

    # event_id
    eid = _clean_str(_first(raw_record, "event_id", "id"))
    if eid is None:
        return None, "ERR_MISSING_EVENT_ID", "缺少必填的非空 event_id 字段"

    # device_id
    device = _clean_str(_first(raw_record, "device_id", "device", "dev_id"))
    if device is None:
        return None, "ERR_MISSING_DEVICE", "缺少必填的非空 device_id 字段"
    device = device.upper()

    # ts
    ts_raw = _first(raw_record, "ts", "timestamp", "time")
    ts = _norm_ts(ts_raw)
    if ts is None:
        return None, "ERR_INVALID_TS", f"时间字段无法标准化为合法 UTC 时间: {ts_raw!r}"

    # metric
    metric = _clean_str(_first(raw_record, "metric", "name"))
    if metric is None:
        return None, "ERR_MISSING_METRIC", "缺少必填的非空 metric 字段"
    metric = metric.lower()

    # value + unit
    vu = _norm_value_unit(_first(raw_record, "value", "val"), metric, raw_record.get("unit"))
    if vu is None:
        return None, "ERR_INVALID_VALUE", "value 字段不是合法数值或超出允许范围"
    value, unit = vu

    # level
    lvl_raw = _first(raw_record, "level", "severity", "lvl")
    if lvl_raw is None or (isinstance(lvl_raw, str) and not lvl_raw.strip()):
        level = "INFO"
    elif isinstance(lvl_raw, str):
        level = _LEVEL_MAP.get(lvl_raw.strip().upper())
        if level is None:
            return None, "ERR_INVALID_LEVEL", f"未知日志级别: {lvl_raw!r}"
    else:
        return None, "ERR_INVALID_LEVEL", f"日志级别字段类型非法: {lvl_raw!r}"

    # region
    region_raw = _first(raw_record, "region", "zone")
    region = _clean_str(region_raw) if isinstance(region_raw, str) else (
        str(region_raw).strip() if region_raw is not None and not isinstance(region_raw, (dict, list)) else None
    )
    region = region if region else "UNKNOWN"

    return (
        {
            "event_id": eid,
            "device_id": device,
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


# --------------------------------------------------------------------------- #
# 持久化存储层
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dlq_id(job_id: str, source_file: str, source_offset: int, stage: str, error_code: str) -> str:
    h = hashlib.sha1(f"{job_id}|{source_file}|{source_offset}|{stage}|{error_code}".encode("utf-8")).hexdigest()
    return f"dlq-{h[:20]}"


ZERO_COUNTERS = {
    "total_records": 0,
    "valid_records": 0,
    "duplicate_records": 0,
    "dlq_records": 0,
    "total_frames": 0,
    "control_frames": 0,
    "corrupt_frames": 0,
    "encoding_fallbacks": 0,
    "parse_errors": 0,
    "blank_or_comment_lines": 0,
    "total_lines": 0,
}

PART_ROTATE_LINES = 5000

_TENANT_RE_COMPILED = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def record_tenant(rec: dict, norm: dict | None, job_tenant: str) -> str:
    """确定洁净记录 tenant_id：SFB2 帧优先帧头；其次原始记录；否则作业租户。"""
    if rec.get("protocol_version") == 2:
        t = rec.get("tenant_id")
        if isinstance(t, str) and _TENANT_RE_COMPILED.match(t):
            return t
    raw = rec.get("raw_record")
    if isinstance(raw, dict):
        t = raw.get("tenant_id")
        if isinstance(t, str) and _TENANT_RE_COMPILED.match(t):
            return t
    return job_tenant if job_tenant and _TENANT_RE_COMPILED.match(job_tenant) else "default"


class JobStorage:
    """单作业持久化层：SQLite（元数据/去重/死信/聚合）+ staging 洁净分片。

    所有写操作在调用方持有的批量事务中执行；``commit_batch`` 将计数器、
    解析统计、检查点（含 staging 截断位）与聚合快照原子落盘，进程强杀后
    重启可从最近一致状态增量续跑（零丢失零重复）。
    """

    def __init__(self, jobs_root: Path, job_id: str):
        self.job_id = job_id
        self.dir = Path(jobs_root) / job_id
        self.db_path = self.dir / "run.db"
        self.job_json = self.dir / "job.json"
        self.staging_dir = self.dir / "staging"
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._staging_fp = None
        self._part_index = 0
        self._part_lines = 0

    # ---- 生命周期 ----
    def ensure(self) -> None:
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            if self._conn is None:
                conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=OFF")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
                    CREATE TABLE IF NOT EXISTS seen (event_id TEXT PRIMARY KEY);
                    CREATE TABLE IF NOT EXISTS dlq (
                        dlq_id TEXT PRIMARY KEY,
                        stage TEXT, error_code TEXT, error_message TEXT,
                        source_file TEXT, source_offset INTEGER,
                        raw_payload TEXT, raw_record TEXT,
                        created_at TEXT, replayed INTEGER DEFAULT 0,
                        replay_attempts INTEGER DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_dlq_code ON dlq (error_code, stage);
                    CREATE TABLE IF NOT EXISTS agg (
                        gkey TEXT PRIMARY KEY, device_id TEXT, metric TEXT, unit TEXT,
                        count INTEGER, sum REAL, min REAL, max REAL
                    );
                    """
                )
                conn.commit()
                self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._staging_fp is not None:
                try:
                    self._staging_fp.close()
                except OSError:
                    pass
                self._staging_fp = None
            if self._conn is not None:
                try:
                    self._conn.commit()
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    # ---- 元数据 ----
    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            self.ensure()
            assert self._conn is not None
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if row is None:
                return default
            try:
                return json.loads(row[0])
            except (ValueError, TypeError):
                return row[0]

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self.ensure()
            assert self._conn is not None
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def load_state(self) -> dict:
        with self._lock:
            self.ensure()
            assert self._conn is not None
            rows = self._conn.execute("SELECT key, value FROM meta").fetchall()
            state: dict[str, Any] = {}
            for k, v in rows:
                try:
                    state[k] = json.loads(v)
                except (ValueError, TypeError):
                    state[k] = v
            return state

    def commit_batch(self, counters: dict, pstats: dict, checkpoint: dict, dirty_agg: dict) -> None:
        """原子提交：元数据 + 聚合 + 事务 commit。"""
        with self._lock:
            self.ensure()
            assert self._conn is not None
            conn = self._conn
            self.set_meta("counters", counters)
            self.set_meta("pstats", pstats)
            self.set_meta("checkpoint", checkpoint)
            if dirty_agg:
                conn.executemany(
                    "INSERT INTO agg(gkey, device_id, metric, unit, count, sum, min, max) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(gkey) DO UPDATE SET "
                    "unit=excluded.unit, count=excluded.count, sum=excluded.sum, "
                    "min=excluded.min, max=excluded.max",
                    [
                        (
                            gk, a["device_id"], a["metric"], a["unit"],
                            a["count"], a["sum"], a["min"], a["max"],
                        )
                        for gk, a in dirty_agg.items()
                    ],
                )
            conn.commit()

    # ---- 幂等去重 ----
    def seen_try_insert(self, event_id: str) -> bool:
        """在当前事务内插入 event_id。返回 True 表示首次出现。"""
        with self._lock:
            self.ensure()
            assert self._conn is not None
            cur = self._conn.execute("INSERT OR IGNORE INTO seen(event_id) VALUES(?)", (event_id,))
            return cur.rowcount > 0

    def seen_exists(self, event_id: str) -> bool:
        with self._lock:
            self.ensure()
            assert self._conn is not None
            row = self._conn.execute("SELECT 1 FROM seen WHERE event_id=?", (event_id,)).fetchone()
            return row is not None

    # ---- 死信 ----
    def dlq_insert(self, entry: dict) -> bool:
        """插入死信记录（同源同偏移同错误码幂等）。返回是否新插入。"""
        with self._lock:
            self.ensure()
            assert self._conn is not None
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO dlq(dlq_id, stage, error_code, error_message, "
                "source_file, source_offset, raw_payload, raw_record, created_at, "
                "replayed, replay_attempts) VALUES(?,?,?,?,?,?,?,?,?,0,0)",
                (
                    entry["dlq_id"], entry["stage"], entry["error_code"],
                    entry.get("error_message", ""), entry.get("source_file", ""),
                    int(entry.get("source_offset", 0)), entry.get("raw_payload", ""),
                    json.dumps(entry.get("raw_record"), ensure_ascii=False),
                    entry.get("created_at", _now_iso()),
                ),
            )
            return cur.rowcount > 0

    def dlq_query(self, error_code: str | None = None, stage: str | None = None,
                  limit: int = 100, offset: int = 0) -> tuple[int, list[dict]]:
        with self._lock:
            self.ensure()
            assert self._conn is not None
            where, params = [], []
            if error_code:
                where.append("error_code=?")
                params.append(error_code)
            if stage:
                where.append("stage=?")
                params.append(stage)
            wsql = ("WHERE " + " AND ".join(where)) if where else ""
            total = self._conn.execute(f"SELECT COUNT(*) FROM dlq {wsql}", params).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT dlq_id, stage, error_code, error_message, source_file, source_offset, "
                f"raw_payload, raw_record, created_at, replayed, replay_attempts "
                f"FROM dlq {wsql} ORDER BY source_file, source_offset, dlq_id LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            items = []
            for r in rows:
                try:
                    raw_record = json.loads(r[7]) if r[7] else None
                except (ValueError, TypeError):
                    raw_record = None
                items.append({
                    "dlq_id": r[0], "job_id": self.job_id, "stage": r[1],
                    "error_code": r[2], "error_message": r[3], "source_file": r[4],
                    "source_offset": r[5], "raw_payload": r[6], "raw_record": raw_record,
                    "created_at": r[8], "replayed": bool(r[9]), "replay_attempts": r[10],
                })
            return total, items

    def dlq_mark_replayed(self, dlq_id: str) -> None:
        with self._lock:
            self.ensure()
            assert self._conn is not None
            self._conn.execute(
                "UPDATE dlq SET replayed=1, replay_attempts=replay_attempts+1 WHERE dlq_id=?",
                (dlq_id,),
            )

    # ---- 聚合 ----
    def agg_load(self) -> dict[str, dict]:
        with self._lock:
            self.ensure()
            assert self._conn is not None
            rows = self._conn.execute(
                "SELECT gkey, device_id, metric, unit, count, sum, min, max FROM agg"
            ).fetchall()
            return {
                r[0]: {
                    "device_id": r[1], "metric": r[2], "unit": r[3],
                    "count": r[4], "sum": r[5], "min": r[6], "max": r[7],
                }
                for r in rows
            }

    @staticmethod
    def agg_key(device_id: str, metric: str) -> str:
        return f"{device_id}::{metric}"

    @staticmethod
    def agg_apply(aggregates: dict[str, dict], rec: dict) -> None:
        gk = JobStorage.agg_key(rec["device_id"], rec["metric"])
        v = float(rec["value"])
        a = aggregates.get(gk)
        if a is None:
            a = aggregates[gk] = {
                "device_id": rec["device_id"], "metric": rec["metric"],
                "unit": rec["unit"], "count": 0, "sum": 0.0, "min": v, "max": v,
            }
        a["count"] += 1
        a["sum"] += v
        a["min"] = min(a["min"], v)
        a["max"] = max(a["max"], v)
        a["unit"] = rec["unit"]

    # ---- staging 洁净分片 ----
    def staging_open(self, part_index: int, truncate_to: int | None = None) -> None:
        """打开（或续写）指定分片文件；truncate_to 用于恢复期截断到已提交位。"""
        with self._lock:
            self.staging_close()
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            path = self._part_path(part_index)
            if truncate_to is not None and path.exists():
                size = path.stat().st_size
                if size > truncate_to:
                    with open(path, "r+b") as f:
                        f.truncate(truncate_to)
            self._staging_fp = open(path, "ab")
            self._part_index = part_index
            self._part_lines = self.get_meta("part_lines", 0) if truncate_to is not None else 0

    def staging_append(self, record: dict) -> int:
        """追加一条洁净记录（JSON 行，Stage 2 记录附带 tenant_id）并 flush。"""
        with self._lock:
            if self._staging_fp is None:
                self.staging_open(1)
            fields = list(STANDARD_FIELDS)
            if "tenant_id" in record:
                fields.append("tenant_id")
            line = json.dumps(
                {k: record[k] for k in fields},
                ensure_ascii=False, separators=(",", ":"),
            ) + "\n"
            self._staging_fp.write(line.encode("utf-8"))
            self._staging_fp.flush()
            self._part_lines += 1
            return self._part_lines

    def staging_maybe_rotate(self) -> None:
        with self._lock:
            if self._staging_fp is not None and self._part_lines >= PART_ROTATE_LINES:
                self._staging_fp.close()
                self._staging_fp = None
                self._part_index += 1
                self._part_lines = 0
                self.staging_open(self._part_index)

    def staging_close(self) -> None:
        with self._lock:
            if self._staging_fp is not None:
                try:
                    self._staging_fp.close()
                except OSError:
                    pass
                self._staging_fp = None

    def staging_parts(self) -> list[tuple[int, Path]]:
        out = []
        if self.staging_dir.is_dir():
            for p in sorted(self.staging_dir.glob("part-*.ndjson")):
                try:
                    idx = int(p.stem.split("-")[1])
                except (IndexError, ValueError):
                    continue
                out.append((idx, p))
        return sorted(out)

    def _part_path(self, index: int) -> Path:
        return self.staging_dir / f"part-{index:05d}.ndjson"

    def staging_tell(self) -> int:
        with self._lock:
            return self._staging_fp.tell() if self._staging_fp is not None else 0

    def staging_state(self) -> tuple[int, int, int]:
        """返回 (当前分片号, 当前分片字节数, 当前分片行数)。"""
        with self._lock:
            return self._part_index, self.staging_tell(), self._part_lines

    # ---- job.json ----
    def write_job_json(self, meta: dict) -> None:
        with self._lock:
            self.ensure()
            tmp = self.job_json.with_suffix(".tmp")
            tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.job_json)

    def read_job_json(self) -> dict | None:
        try:
            return json.loads(self.job_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None


def build_summary(job_id: str, status: str, counters: dict, aggregates: dict[str, dict]) -> dict:
    """构造与 ``GET /summary`` 结构一致的汇总对象。"""
    total = counters.get("total_records", 0)
    valid = counters.get("valid_records", 0)
    dup = counters.get("duplicate_records", 0)
    dlq = counters.get("dlq_records", 0)
    agg_out = {}
    for gk, a in aggregates.items():
        count = a["count"]
        s = round(a["sum"], 6)
        agg_out[gk] = {
            "device_id": a["device_id"], "metric": a["metric"], "unit": a["unit"],
            "count": count, "min": a["min"], "max": a["max"], "sum": s,
            "avg": round(s / count, 4) if count else 0.0,
        }
    return {
        "job_id": job_id,
        "status": status,
        "conservation": {
            "total_records": total,
            "valid_records": valid,
            "duplicate_records": dup,
            "dlq_records": dlq,
            "balanced": total == valid + dup + dlq,
        },
        "aggregates": agg_out,
        "degraded_cache": False,
    }


# --------------------------------------------------------------------------- #
# 异步流水线引擎
# --------------------------------------------------------------------------- #
class _ResumeStats(dict):
    """恢复期统计门控代理：检查点之前的重放解析增量被丢弃。"""

    def __init__(self, real: dict):
        super().__init__()
        self._real = real
        self._on = False

    def enable(self) -> None:
        self._on = True

    def get(self, k, default=None):  # type: ignore[override]
        return self._real.get(k, default)

    def __getitem__(self, k):
        return self._real[k]

    def __setitem__(self, k, v):
        if self._on:
            self._real[k] = v


class PipelineHooks:
    """引擎对外回调（由 server 注入；默认为无操作）。"""

    def on_commit(self, job_id: str) -> None:  # 让 server 失效缓存
        pass

    def on_parse(self, job_id: str) -> None:
        pass

    def on_clean(self, job_id: str) -> None:
        pass

    def on_sink(self, job_id: str) -> None:
        pass

    def broker_error(self) -> None:
        pass


class PipelineEngine:
    """单作业异步流水线执行器。

    阶段：producer（流式摄取+解析）-> N 个 cleaner -> 单一 writer
    （幂等去重 + staging 落盘 + 聚合 + 批量事务检查点）。
    队列均有界，形成阶段间背压；下游 ObjectStore/Broker 通过注入的
    客户端上传/发布并内置重试。
    """

    BATCH_LIMIT = 256
    BATCH_SECONDS = 0.5

    def __init__(
        self,
        job_id: str,
        sources: list[str],
        jobs_root: Path,
        *,
        max_concurrency: int = 4,
        bucket: str = "streamforge",
        broker=None,
        objectstore=None,
        hooks: PipelineHooks | None = None,
        tenant_id: str = "default",
    ):
        self.job_id = job_id
        self.sources = list(sources)
        self.jobs_root = Path(jobs_root)
        self.max_concurrency = max(1, int(max_concurrency))
        self.bucket = bucket
        self.broker = broker
        self.objectstore = objectstore
        self.hooks = hooks or PipelineHooks()
        self.tenant_id = tenant_id

    # ---- 主入口 ----
    async def run(self) -> dict:
        """执行到完成（或失败）。返回最终 counters。"""
        storage = JobStorage(self.jobs_root, self.job_id)
        try:
            return await self._run_inner(storage)
        except Exception:
            counters = self._counters_of(storage)
            self._persist_status(storage, "failed", counters)
            raise
        finally:
            storage.close()

    def _counters_of(self, storage: JobStorage) -> dict:
        try:
            return storage.get_meta("counters", dict(ZERO_COUNTERS))
        except Exception:
            return dict(ZERO_COUNTERS)

    def _persist_status(self, storage: JobStorage, status: str, counters: dict) -> None:
        try:
            storage.set_meta("status", status)
            storage.set_meta("counters", counters)
            storage.set_meta("updated_at", _now_iso())
            if status == "completed":
                storage.set_meta("completed_at", _now_iso())
            meta = storage.read_job_json() or {}
            meta["status"] = status
            meta["updated_at"] = _now_iso()
            if status == "completed":
                meta["completed_at"] = _now_iso()
            storage.write_job_json(meta)
        except Exception:
            pass

    async def _run_inner(self, storage: JobStorage) -> dict:
        from streamforge.parser import expand_sources_labeled, iter_source_records

        storage.ensure()
        saved = storage.load_state()
        counters = dict(ZERO_COUNTERS)
        counters.update(saved.get("counters") or {})
        pstats = dict(saved.get("pstats") or {})
        checkpoint = saved.get("checkpoint") or None
        resume = checkpoint is not None

        aggregates: dict[str, dict] = storage.agg_load() if resume else {}

        # staging 续写：截断到最近已提交长度
        if resume:
            part_index = int(checkpoint.get("part", 1))
            part_bytes = checkpoint.get("part_bytes")
            storage.staging_open(part_index, part_bytes if isinstance(part_bytes, int) else None)
        else:
            storage.staging_open(1)

        parse_q: asyncio.Queue = asyncio.Queue(maxsize=4096)
        clean_q: asyncio.Queue = asyncio.Queue(maxsize=4096)
        pub_q: asyncio.Queue = asyncio.Queue(maxsize=4096)

        gate = _ResumeStats(pstats)
        real_stats = pstats  # gate._real 与 pstats 是同一对象
        prod_done = asyncio.Event()

        # 文件序号表：与 iter_source_records 的展开顺序一致
        labeled = expand_sources_labeled([str(s) for s in self.sources])
        file_idx: dict[str, int] = {}
        for i, (label, _p) in enumerate(labeled):
            file_idx.setdefault(label, i)

        cp_file = str(checkpoint.get("file")) if resume else None
        cp_offset = int(checkpoint.get("offset", -1)) if resume else -1
        cp_file_idx = int(file_idx.get(cp_file, -1)) if resume else -1

        async def producer() -> None:
            active = not resume
            stats_arg: dict = gate if resume else pstats
            n = 0
            try:
                for rec in iter_source_records(self.sources, stats=stats_arg):
                    self.hooks.on_parse(self.job_id)
                    if not active:
                        f = str(rec.get("source_file") or "")
                        off = rec.get("source_offset", -1)
                        f_i = file_idx.get(f, -1)
                        if (f == cp_file and off <= cp_offset) or (0 <= f_i < cp_file_idx):
                            continue
                        active = True
                        gate.enable()
                    await parse_q.put(rec)
                    n += 1
                    if n >= 128:  # 周期让出事件循环，保障 HTTP 响应能力
                        n = 0
                        await asyncio.sleep(0)
            finally:
                prod_done.set()

        async def cleaner() -> None:
            n = 0
            while True:
                rec = await parse_q.get()
                try:
                    if rec is None:
                        return
                    self.hooks.on_clean(self.job_id)
                    if rec.get("parse_error"):
                        await clean_q.put(("dlq", rec, rec["parse_error"], "parse", None))
                    else:
                        norm, err, _msg = clean_record(rec.get("raw_record") or {})
                        if err is not None:
                            await clean_q.put(("dlq", rec, err, "clean", None))
                        else:
                            await clean_q.put(("ok", rec, None, "clean", norm))
                    n += 1
                    if n >= 64:  # 周期让出事件循环
                        n = 0
                        await asyncio.sleep(0)
                finally:
                    parse_q.task_done()

        async def writer() -> None:
            nonlocal aggregates
            last_commit = time.monotonic()
            batch = 0
            w_n = 0
            dirty_agg: dict[str, dict] = {}
            cp: dict | None = None

            def flush(force_commit: bool = False) -> None:
                nonlocal batch, last_commit, cp, dirty_agg
                if cp is None:
                    return
                if (
                    force_commit
                    or batch >= self.BATCH_LIMIT
                    or (time.monotonic() - last_commit) >= self.BATCH_SECONDS
                ):
                    part_no, part_bytes, _lines = storage.staging_state()
                    ckpt = dict(cp)
                    ckpt["part"] = part_no
                    ckpt["part_bytes"] = part_bytes
                    counters.update(real_stats)  # 解析统计并入统一计数视图
                    storage.commit_batch(counters, real_stats, ckpt, dirty_agg)
                    dirty_agg = {}
                    batch = 0
                    last_commit = time.monotonic()
                    self.hooks.on_commit(self.job_id)

            while True:
                kind, rec, err_code, stage, norm = await clean_q.get()
                try:
                    if kind is None:
                        flush(force_commit=True)
                        return
                    src_file = str(rec.get("source_file") or "")
                    src_off = rec.get("source_offset", 0)
                    counters["total_records"] += 1

                    if kind == "dlq":
                        entry = {
                            "dlq_id": _dlq_id(self.job_id, src_file, src_off, stage, err_code),
                            "job_id": self.job_id,
                            "stage": stage,
                            "error_code": err_code,
                            "error_message": err_code.replace("ERR_", "命中错误: "),
                            "source_file": src_file,
                            "source_offset": src_off,
                            "raw_payload": (rec.get("raw_payload") or "")[:1024],
                            "raw_record": rec.get("raw_record"),
                            "created_at": _now_iso(),
                        }
                        if storage.dlq_insert(entry):
                            counters["dlq_records"] += 1
                            try:
                                pub_q.put_nowait(entry)
                            except asyncio.QueueFull:
                                self.hooks.broker_error()
                    else:
                        gk = JobStorage.agg_key(norm["device_id"], norm["metric"])
                        norm = dict(norm)
                        norm["tenant_id"] = record_tenant(rec, norm, self.tenant_id)
                        if storage.seen_try_insert(norm["event_id"]):
                            lines = storage.staging_append(norm)
                            storage.agg_apply(aggregates, norm)
                            dirty_agg[gk] = aggregates[gk]
                            counters["valid_records"] += 1
                            if lines >= PART_ROTATE_LINES:
                                storage.staging_maybe_rotate()
                        else:
                            counters["duplicate_records"] += 1

                    cp = {
                        "file": src_file,
                        "offset": src_off,
                        "file_idx": file_idx.get(src_file, -1),
                    }
                    batch += 1
                    flush()
                    w_n += 1
                    if w_n >= 64:  # 周期让出事件循环，保障 HTTP 响应能力
                        w_n = 0
                        await asyncio.sleep(0)
                finally:
                    clean_q.task_done()

        async def publisher() -> None:
            """DLQ 异步发布至 Broker（带退避重试与拥塞降级）。"""
            consec_fail = 0
            while True:
                entry = await pub_q.get()
                try:
                    if entry is None:
                        return
                    if self.broker is None:
                        continue
                    payload = json.dumps(entry, ensure_ascii=False).encode("utf-8")
                    ok = False
                    delay = 0.05
                    for _attempt in range(5):
                        try:
                            ok = await self.broker.publish(
                                f"dlq:{self.job_id}", payload, idem_key=entry["dlq_id"], timeout=2.0
                            )
                            if ok:
                                break
                        except Exception:
                            ok = False
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, 0.8)
                    if ok:
                        consec_fail = 0
                    else:
                        consec_fail += 1
                        self.hooks.broker_error()
                        if consec_fail >= 20:
                            # 降级：清空积压发布队列，稍后周期重试新记录
                            while True:
                                try:
                                    e2 = pub_q.get_nowait()
                                except asyncio.QueueEmpty:
                                    break
                                if e2 is None:
                                    await pub_q.put(None)
                                    return
                            await asyncio.sleep(2.0)
                finally:
                    pub_q.task_done()

        storage.set_meta("status", "running")
        storage.set_meta("started_at", _now_iso())
        storage.commit_batch(counters, real_stats, checkpoint or {}, {})

        prod_task = asyncio.create_task(producer())
        clean_tasks = [asyncio.create_task(cleaner()) for _ in range(self.max_concurrency)]
        write_task = asyncio.create_task(writer())
        pub_task = asyncio.create_task(publisher())

        try:
            await prod_done.wait()
            for _ in clean_tasks:
                await parse_q.put(None)
            await asyncio.gather(*clean_tasks)
            await clean_q.put((None, None, None, None, None))
            await write_task
            await pub_q.put(None)
            await pub_task
        finally:
            for t in (prod_task, write_task, pub_task, *clean_tasks):
                if not t.done():
                    t.cancel()

        return await self._finalize(storage, counters, real_stats, aggregates)

    # ---- 收尾：上传洁净分片与汇总对象，落终态 ----
    async def _finalize(
        self,
        storage: JobStorage,
        counters: dict,
        real_stats: dict,
        aggregates: dict[str, dict],
    ) -> dict:
        storage.staging_close()
        counters = dict(counters)
        real_stats = dict(real_stats)

        if self.objectstore is not None:
            for idx, path in storage.staging_parts():
                data = path.read_bytes()
                if not data:
                    continue
                key = f"jobs/{self.job_id}/clean/part-{idx:05d}.ndjson"
                idem = f"{self.job_id}:clean:{idx}:{hashlib.sha1(data).hexdigest()[:16]}"
                await self._upload_with_retry(self.objectstore, self.bucket, key, data, idem)

            summary = build_summary(self.job_id, "completed", counters, aggregates)
            body = json.dumps(summary, ensure_ascii=False, sort_keys=True).encode("utf-8")
            idem = f"{self.job_id}:summary:{hashlib.sha1(body).hexdigest()[:16]}"
            await self._upload_with_retry(self.objectstore, self.bucket, "jobs/{0}/summary.json".format(self.job_id), body, idem)

        self._persist_status(storage, "completed", counters)
        return counters

    async def _upload_with_retry(self, store, bucket: str, key: str, data: bytes, idem: str) -> None:
        delay = 0.2
        deadline = time.monotonic() + 60.0
        while True:
            try:
                if await store.put_object(bucket, key, data, idem_key=idem, timeout=15.0):
                    return
            except Exception:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError(f"ObjectStore 持续不可用，上传失败: {key}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)


def _noop() -> None:
    return None
