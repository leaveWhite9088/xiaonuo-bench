# -*- coding: utf-8 -*-
"""模块二：数据清洗、幂等去重、持久化账本与断点续传。

* ``clean_record``：按 CONTRACT 第 2 节做字段归一、时间/数值/单位标准化与校验。
* ``Store``：SQLite（WAL）持久层。去重集合、死信、聚合、作业检查点全部落盘，
  内存占用与基数无关；一个批次的“去重登记 + 死信 + 聚合 + 计数 + 游标”在同一事务内原子提交，
  因此进程在任意时刻被强杀后，重启只会从上一个已提交的游标继续，不丢不重。
* ``BatchReader``：同步的批次读取器（在线程池中运行），批次不跨文件，保证重放时批次边界确定。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from . import parser as sfparser

_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_INT_STR_RE = re.compile(r"^[+-]?\d+(\.\d+)?$")

LEVEL_MAP = {
    "DEBUG": "DEBUG", "DBG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERROR": "ERROR", "ERR": "ERROR",
    "CRITICAL": "CRITICAL", "FATAL": "CRITICAL",
}
_MISSING = object()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pick(rec: dict, aliases: tuple[str, ...]) -> Any:
    for a in aliases:
        if a in rec and rec[a] is not None:
            return rec[a]
    return _MISSING


def _req_str(rec: dict, aliases: tuple[str, ...]) -> str | None:
    v = _pick(rec, aliases)
    if v is _MISSING or not isinstance(v, str):
        return None
    v = v.strip()
    return v or None


def _parse_ts(v: Any) -> str | None:
    num: float | None = None
    dt: datetime | None = None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        num = float(v)
    elif isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if _INT_STR_RE.match(s):
            num = float(s)
        else:
            try:
                if "/" in s:
                    dt = datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
                else:
                    dt = datetime.fromisoformat(s)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    dt = dt.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                return None
    else:
        return None
    if num is not None:
        if not math.isfinite(num):
            return None
        if num > 1e11:
            num = num / 1000.0
        try:
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_value(v: Any) -> float | None:
    try:
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            num = float(v)
        elif isinstance(v, str):
            s = v.strip().replace(",", "")
            if not _NUM_RE.match(s):
                return None
            num = float(s)
        else:
            return None
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(num) or abs(num) > 1e9:
        return None
    return num


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """返回 (normalized_record, error_code, error_message)。"""
    if not isinstance(raw_record, dict):
        return None, "ERR_MISSING_EVENT_ID", "record is not an object"
    event_id = _req_str(raw_record, ("event_id", "id"))
    if event_id is None:
        return None, "ERR_MISSING_EVENT_ID", "event_id is missing or empty"
    device = _req_str(raw_record, ("device_id", "device", "dev_id"))
    if device is None:
        return None, "ERR_MISSING_DEVICE", "device_id is missing or empty"
    ts_raw = _pick(raw_record, ("ts", "timestamp", "time"))
    ts = None if ts_raw is _MISSING else _parse_ts(ts_raw)
    if ts is None:
        return None, "ERR_INVALID_TS", "ts is missing or not a supported timestamp in [2000, 2100]"
    metric = _req_str(raw_record, ("metric", "name"))
    if metric is None:
        return None, "ERR_MISSING_METRIC", "metric is missing or empty"
    metric = metric.lower()
    val_raw = _pick(raw_record, ("value", "val"))
    value = None if val_raw is _MISSING else _parse_value(val_raw)
    if value is None:
        return None, "ERR_INVALID_VALUE", "value is missing, non-numeric, non-finite or exceeds 1e9"

    unit_raw = raw_record.get("unit")
    unit = "" if unit_raw is None else (unit_raw if isinstance(unit_raw, str) else str(unit_raw)).strip()
    ul = unit.lower()
    if metric == "temp" and ul in ("f", "fahrenheit"):
        value = round((value - 32.0) * 5.0 / 9.0, 4)
        unit = "C"
    elif ul in ("c", "celsius"):
        unit = "C"
    elif metric == "latency_ms" and ul in ("s", "sec"):
        value = round(value * 1000.0, 4)
        unit = "ms"
    elif metric == "latency_ms" and ul == "ms":
        unit = "ms"
    elif metric == "voltage" and ul == "mv":
        value = round(value / 1000.0, 4)
        unit = "V"
    elif metric == "voltage" and ul == "v":
        unit = "V"
    value = round(value, 4)
    if metric == "temp" and not (-100.0 <= value <= 300.0):
        return None, "ERR_INVALID_VALUE", "temperature out of range [-100, 300] C"

    lvl_raw = _pick(raw_record, ("level", "severity", "lvl"))
    level = "INFO"
    if lvl_raw is not _MISSING:
        if not isinstance(lvl_raw, str):
            return None, "ERR_INVALID_LEVEL", "level must be a string"
        s = lvl_raw.strip()
        if s:
            level = LEVEL_MAP.get(s.upper())
            if level is None:
                return None, "ERR_INVALID_LEVEL", f"unknown level: {s[:64]}"
    region = "UNKNOWN"
    reg_raw = _pick(raw_record, ("region", "zone"))
    if reg_raw is not _MISSING:
        region = (reg_raw if isinstance(reg_raw, str) else str(reg_raw)).strip() or "UNKNOWN"
    return {
        "event_id": event_id,
        "device_id": device.upper(),
        "ts": ts,
        "metric": metric,
        "value": value,
        "unit": unit,
        "level": level,
        "region": region,
    }, None, None


def record_tenant(rec: dict, job_tenant: str) -> str:
    """SFB2 帧头租户优先；否则沿用原始记录里合法的 tenant_id；否则取作业租户。"""
    if rec.get("protocol_version") == 2 and rec.get("tenant_id"):
        return rec["tenant_id"]
    raw = rec.get("raw_record")
    if isinstance(raw, dict):
        t = raw.get("tenant_id")
        if isinstance(t, str) and TENANT_RE.match(t):
            return t
    return job_tenant


def make_dlq_id(job_id: str, source_file: str, offset: int, error_code: str) -> str:
    h = hashlib.sha1(f"{job_id}\x1f{source_file}\x1f{offset}\x1f{error_code}".encode("utf-8")).hexdigest()
    return "dlq-" + h[:32]


def encode_clean_lines(records: list[dict]) -> bytes:
    return b"".join(
        (json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8") for r in records
    )


# --------------------------------------------------------------------------
# 批次读取
# --------------------------------------------------------------------------
STAT_KEYS = ("data_frames", "control_frames", "corrupt_frames", "encoding_fallbacks",
             "total_lines", "blank_or_comment_lines", "parse_errors")


class BatchReader:
    def __init__(self, files: list[tuple[str, str, str]], cursor: dict | None, batch_size: int = 1000):
        cursor = cursor or {}
        self.files = files
        self.batch_size = batch_size
        self.idx = int(cursor.get("file_idx", 0))
        self.offset = int(cursor.get("offset", 0))
        self.line = int(cursor.get("line", 1))
        self._fh = None
        self._gen = None
        self._stats: dict[str, int] = {}
        self._last: dict[str, int] = {}
        self._base_offset = 0

    def close(self) -> None:
        gen, self._gen = self._gen, None
        if gen is not None:
            try:
                gen.close()
            except Exception:
                pass
        fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass

    def _open_current(self) -> None:
        path, kind, _name = self.files[self.idx]
        self._fh = open(path, "rb")
        self._stats = {}
        self._last = {}
        if kind == "binary":
            self._base_offset = self.offset
            self._fh.seek(self.offset)
            self._gen = sfparser._scan_binary(self._fh, 65536, self._stats, self.offset)
        else:
            self._base_offset = self.offset
            self._fh.seek(self.offset)
            self._gen = sfparser._scan_text(self._fh, self._stats, self.line)

    def next_batch(self) -> dict | None:
        if self._gen is None and self.idx >= len(self.files):
            return None
        records: list[dict] = []
        file_done = False
        while len(records) < self.batch_size:
            if self._gen is None:
                if self.idx >= len(self.files):
                    break
                self._open_current()
            name = self.files[self.idx][2]
            kind = self.files[self.idx][1]
            try:
                item = next(self._gen)
            except StopIteration:
                file_done = True
                break
            if kind == "binary":
                rec, end = item
                self.offset = end
            else:
                rec, consumed, nxt = item
                self.offset = self._base_offset + consumed
                self.line = nxt
            rec["source_file"] = name
            records.append(rec)
        delta = {k: self._stats.get(k, 0) - self._last.get(k, 0) for k in STAT_KEYS}
        self._last = dict(self._stats)
        if file_done:
            self.close()
            self.idx += 1
            self.offset = 0
            self.line = 1
            self._stats = {}
            self._last = {}
        cursor = {"file_idx": self.idx, "offset": self.offset, "line": self.line}
        return {"records": records, "delta": delta, "cursor": cursor}


# --------------------------------------------------------------------------
# 持久层
# --------------------------------------------------------------------------
SCHEMA_VERSION = 2
DEFAULT_TENANT = "default"
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL DEFAULT 'default',
  seq INTEGER NOT NULL,
  status TEXT NOT NULL,
  sources TEXT NOT NULL,
  priority TEXT NOT NULL DEFAULT 'normal',
  max_concurrency INTEGER NOT NULL DEFAULT 4,
  idem_key TEXT,
  data_frames INTEGER NOT NULL DEFAULT 0,
  control_frames INTEGER NOT NULL DEFAULT 0,
  corrupt_frames INTEGER NOT NULL DEFAULT 0,
  encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
  total_lines INTEGER NOT NULL DEFAULT 0,
  blank_lines INTEGER NOT NULL DEFAULT 0,
  parse_errors INTEGER NOT NULL DEFAULT 0,
  total_records INTEGER NOT NULL DEFAULT 0,
  valid_records INTEGER NOT NULL DEFAULT 0,
  duplicate_records INTEGER NOT NULL DEFAULT 0,
  dlq_records INTEGER NOT NULL DEFAULT 0,
  cursor TEXT NOT NULL DEFAULT '{}',
  next_part INTEGER NOT NULL DEFAULT 1,
  version INTEGER NOT NULL DEFAULT 1,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  completed_at TEXT
);
CREATE TABLE IF NOT EXISTS idem (key TEXT PRIMARY KEY, job_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idem2 (
  tenant_id TEXT NOT NULL, key TEXT NOT NULL, job_id TEXT NOT NULL,
  PRIMARY KEY (tenant_id, key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS seen (
  job_id TEXT NOT NULL, event_id TEXT NOT NULL,
  PRIMARY KEY (job_id, event_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dlq (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  dlq_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  error_code TEXT NOT NULL,
  data TEXT NOT NULL,
  replayed INTEGER NOT NULL DEFAULT 0,
  replay_attempts INTEGER NOT NULL DEFAULT 0,
  published INTEGER NOT NULL DEFAULT 0,
  UNIQUE (job_id, dlq_id)
);
CREATE INDEX IF NOT EXISTS idx_dlq_job ON dlq (job_id, id);
CREATE INDEX IF NOT EXISTS idx_dlq_unpub ON dlq (published, id);
CREATE TABLE IF NOT EXISTS agg (
  job_id TEXT NOT NULL, key TEXT NOT NULL,
  device_id TEXT NOT NULL, metric TEXT NOT NULL, unit TEXT NOT NULL,
  cnt INTEGER NOT NULL, vmin REAL NOT NULL, vmax REAL NOT NULL, vsum REAL NOT NULL,
  PRIMARY KEY (job_id, key)
) WITHOUT ROWID;
"""

JOB_COLS = ("job_id", "tenant_id", "seq", "status", "sources", "priority", "max_concurrency", "idem_key",
            "data_frames", "control_frames", "corrupt_frames", "encoding_fallbacks", "total_lines",
            "blank_lines", "parse_errors", "total_records", "valid_records", "duplicate_records",
            "dlq_records", "cursor", "next_part", "version", "error", "created_at", "updated_at",
            "completed_at")


class Store:
    def __init__(self, path: str):
        self.path = path
        self._tl = threading.local()

    # ---- 连接（线程本地）----
    def init_writer(self) -> None:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        self._migrate(conn)
        conn.row_factory = sqlite3.Row
        self._tl.conn = conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Stage 1 -> Stage 2 原地无损升级：只增列/增表/拷贝幂等键，不删除任何历史数据；全部步骤幂等可重入。"""
        conn.execute("BEGIN IMMEDIATE")
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
            if "tenant_id" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            conn.execute("UPDATE jobs SET tenant_id='default' WHERE tenant_id IS NULL OR tenant_id=''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs (tenant_id, seq)")
            conn.execute("INSERT OR IGNORE INTO idem2(tenant_id, key, job_id) SELECT 'default', key, job_id FROM idem")
            conn.execute("INSERT INTO meta(k, v) VALUES ('schema_version', ?)"
                         " ON CONFLICT(k) DO UPDATE SET v=excluded.v WHERE CAST(v AS INTEGER) < CAST(excluded.v AS INTEGER)",
                         (str(SCHEMA_VERSION),))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def init_reader(self) -> None:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.execute("PRAGMA query_only=1")
        conn.row_factory = sqlite3.Row
        self._tl.conn = conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._tl.conn

    # ---- 作业 ----
    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        d = {c: r[c] for c in JOB_COLS}
        d["sources"] = json.loads(d["sources"])
        d["cursor"] = json.loads(d["cursor"] or "{}")
        return d

    def load_jobs(self) -> tuple[list[dict], dict[tuple[str, str], str]]:
        rows = self.conn.execute("SELECT * FROM jobs ORDER BY seq").fetchall()
        idem = {(r["tenant_id"], r["key"]): r["job_id"]
                for r in self.conn.execute("SELECT tenant_id, key, job_id FROM idem2")}
        return [self._row(r) for r in rows], idem

    def get_job(self, job_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._row(r) if r else None

    def insert_job(self, job_id: str, tenant: str, sources: list[str], priority: str, max_conc: int, idem_key: str | None) -> dict:
        now = utc_now()
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            seq = (c.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM jobs").fetchone()[0])
            c.execute(
                "INSERT INTO jobs(job_id, tenant_id, seq, status, sources, priority, max_concurrency, idem_key, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (job_id, tenant, seq, "queued", json.dumps(sources, ensure_ascii=False), priority, max_conc, idem_key, now, now),
            )
            if idem_key:
                c.execute("INSERT OR IGNORE INTO idem2(tenant_id, key, job_id) VALUES (?,?,?)", (tenant, idem_key, job_id))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return self.get_job(job_id)  # type: ignore[return-value]

    def set_status(self, job_id: str, status: str, error: str | None = None, completed: bool = False) -> dict:
        now = utc_now()
        self.conn.execute(
            "UPDATE jobs SET status=?, error=?, updated_at=?, version=version+1,"
            " completed_at=CASE WHEN ? THEN ? ELSE completed_at END WHERE job_id=?",
            (status, error, now, 1 if completed else 0, now, job_id),
        )
        return self.get_job(job_id)  # type: ignore[return-value]

    # ---- 批次：准备（只读）----
    def _existing(self, job_id: str, ids: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            q = "SELECT event_id FROM seen WHERE job_id=? AND event_id IN (%s)" % ",".join("?" * len(part))
            for r in self.conn.execute(q, [job_id, *part]):
                found.add(r[0])
        return found

    def prepare_batch(self, job_id: str, records: list[dict], tenant: str = DEFAULT_TENANT) -> dict:
        cleaned: list[tuple[dict, dict]] = []  # (src_rec, normalized)
        dlq: list[dict] = []
        now = utc_now()
        for rec in records:
            perr = rec.get("parse_error")
            if perr:
                dlq.append(self._dlq_entry(job_id, "parse", perr, f"record could not be parsed: {perr}", rec, now, tenant))
                continue
            norm, code, msg = clean_record(rec.get("raw_record") or {})
            if code:
                dlq.append(self._dlq_entry(job_id, "clean", code, msg or code, rec, now, tenant))
                continue
            norm["tenant_id"] = record_tenant(rec, tenant)  # type: ignore[index]
            cleaned.append((rec, norm))  # type: ignore[arg-type]
        existing = self._existing(job_id, list({n["event_id"] for _r, n in cleaned}))
        batch_seen: set[str] = set()
        valid: list[dict] = []
        dup = 0
        for _r, n in cleaned:
            eid = n["event_id"]
            if eid in existing or eid in batch_seen:
                dup += 1
            else:
                batch_seen.add(eid)
                valid.append(n)
        return {
            "total": len(records), "valid": valid, "duplicates": dup, "dlq": dlq,
            "agg": self._agg_delta(valid),
        }

    @staticmethod
    def _dlq_entry(job_id: str, stage: str, code: str, msg: str, rec: dict, now: str, tenant: str) -> dict:
        sf = rec.get("source_file", "")
        off = int(rec.get("source_offset", 0))
        return {
            "dlq_id": make_dlq_id(job_id, sf, off, code),
            "job_id": job_id,
            "stage": stage,
            "error_code": code,
            "error_message": msg,
            "source_file": sf,
            "source_offset": off,
            "raw_payload": (rec.get("raw_payload") or "")[:1024],
            "raw_record": rec.get("raw_record") or {},
            "created_at": now,
            "replayed": False,
            "replay_attempts": 0,
            "tenant_id": record_tenant(rec, tenant),
        }

    @staticmethod
    def _agg_delta(valid: list[dict]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for n in valid:
            key = f"{n['device_id']}::{n['metric']}"
            a = out.get(key)
            v = n["value"]
            if a is None:
                out[key] = {"device_id": n["device_id"], "metric": n["metric"], "unit": n["unit"],
                            "cnt": 1, "vmin": v, "vmax": v, "vsum": v}
            else:
                a["cnt"] += 1
                a["vmin"] = min(a["vmin"], v)
                a["vmax"] = max(a["vmax"], v)
                a["vsum"] += v
        return out

    # ---- 批次：原子提交 ----
    def _apply_agg(self, job_id: str, agg: dict[str, dict]) -> None:
        for key, a in agg.items():
            self.conn.execute(
                "INSERT INTO agg(job_id, key, device_id, metric, unit, cnt, vmin, vmax, vsum) VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(job_id, key) DO UPDATE SET cnt=cnt+excluded.cnt,"
                " vmin=MIN(vmin, excluded.vmin), vmax=MAX(vmax, excluded.vmax), vsum=vsum+excluded.vsum",
                (job_id, key, a["device_id"], a["metric"], a["unit"], a["cnt"], a["vmin"], a["vmax"], a["vsum"]),
            )

    def commit_batch(self, job_id: str, prep: dict, delta: dict, cursor: dict, wrote_part: bool,
                     published: set[str]) -> dict:
        c = self.conn
        now = utc_now()
        c.execute("BEGIN IMMEDIATE")
        try:
            if prep["valid"]:
                c.executemany("INSERT OR IGNORE INTO seen(job_id, event_id) VALUES (?,?)",
                              [(job_id, n["event_id"]) for n in prep["valid"]])
            for d in prep["dlq"]:
                c.execute(
                    "INSERT OR REPLACE INTO dlq(job_id, dlq_id, stage, error_code, data, published) VALUES (?,?,?,?,?,?)",
                    (job_id, d["dlq_id"], d["stage"], d["error_code"], json.dumps(d, ensure_ascii=False),
                     1 if d["dlq_id"] in published else 0),
                )
            self._apply_agg(job_id, prep["agg"])
            c.execute(
                "UPDATE jobs SET data_frames=data_frames+?, control_frames=control_frames+?,"
                " corrupt_frames=corrupt_frames+?, encoding_fallbacks=encoding_fallbacks+?,"
                " total_lines=total_lines+?, blank_lines=blank_lines+?, parse_errors=parse_errors+?,"
                " total_records=total_records+?, valid_records=valid_records+?,"
                " duplicate_records=duplicate_records+?, dlq_records=dlq_records+?,"
                " cursor=?, next_part=next_part+?, updated_at=?, version=version+1 WHERE job_id=?",
                (delta["data_frames"], delta["control_frames"], delta["corrupt_frames"],
                 delta["encoding_fallbacks"], delta["total_lines"], delta["blank_or_comment_lines"],
                 delta["parse_errors"], prep["total"], len(prep["valid"]), prep["duplicates"],
                 len(prep["dlq"]), json.dumps(cursor), 1 if wrote_part else 0, now, job_id),
            )
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return self.get_job(job_id)  # type: ignore[return-value]

    # ---- 汇总 / 死信查询 ----
    def build_summary(self, job_id: str) -> dict | None:
        job = self.get_job(job_id)
        if job is None:
            return None
        aggs: dict[str, dict] = {}
        for r in self.conn.execute("SELECT * FROM agg WHERE job_id=? ORDER BY key", (job_id,)):
            cnt = r["cnt"]
            aggs[r["key"]] = {
                "device_id": r["device_id"], "metric": r["metric"], "unit": r["unit"], "count": cnt,
                "min": round(r["vmin"], 4), "max": round(r["vmax"], 4),
                "sum": round(r["vsum"], 4), "avg": round(r["vsum"] / cnt, 4) if cnt else 0.0,
            }
        total = job["total_records"]
        v, d, q = job["valid_records"], job["duplicate_records"], job["dlq_records"]
        return {
            "job_id": job_id,
            "status": job["status"],
            "conservation": {"total_records": total, "valid_records": v, "duplicate_records": d,
                             "dlq_records": q, "balanced": total == v + d + q},
            "aggregates": aggs,
            "degraded_cache": False,
        }

    def query_dlq(self, job_id: str, error_code: str | None, stage: str | None, limit: int, offset: int) -> tuple[int, list[dict]]:
        where, args = ["job_id=?"], [job_id]
        if error_code:
            where.append("error_code=?")
            args.append(error_code)
        if stage:
            where.append("stage=?")
            args.append(stage)
        w = " AND ".join(where)
        total = self.conn.execute(f"SELECT COUNT(*) FROM dlq WHERE {w}", args).fetchone()[0]
        items = []
        for r in self.conn.execute(f"SELECT * FROM dlq WHERE {w} ORDER BY id LIMIT ? OFFSET ?", [*args, limit, offset]):
            d = json.loads(r["data"])
            d["replayed"] = bool(r["replayed"])
            d["replay_attempts"] = r["replay_attempts"]
            items.append(d)
        return total, items

    def unpublished(self, limit: int) -> list[dict]:
        out = []
        for r in self.conn.execute("SELECT job_id, dlq_id, data FROM dlq WHERE published=0 AND replayed=0 ORDER BY id LIMIT ?", (limit,)):
            out.append({"job_id": r["job_id"], "dlq_id": r["dlq_id"], "data": json.loads(r["data"])})
        return out

    def mark_published(self, items: list[tuple[str, str]]) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany("UPDATE dlq SET published=1 WHERE job_id=? AND dlq_id=?", items)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # ---- 死信重放 ----
    def prepare_replay(self, job_id: str, error_code: str | None, stage: str | None,
                       dlq_ids: list[str] | None, fixes: dict | None, tenant: str = DEFAULT_TENANT) -> dict:
        where, args = ["job_id=?"], [job_id]
        if error_code:
            where.append("error_code=?")
            args.append(error_code)
        if stage:
            where.append("stage=?")
            args.append(stage)
        rows = self.conn.execute(f"SELECT * FROM dlq WHERE {' AND '.join(where)} ORDER BY id", args).fetchall()
        idset = set(dlq_ids) if dlq_ids is not None else None
        matched = skipped = 0
        resolved_valid: list[dict] = []
        resolved_ids: list[str] = []
        dup = 0
        failed_ids: list[str] = []
        candidates: list[tuple[str, dict]] = []
        for r in rows:
            if idset is not None and r["dlq_id"] not in idset:
                continue
            matched += 1
            if r["replayed"]:
                skipped += 1
                continue
            d = json.loads(r["data"])
            raw = dict(d.get("raw_record") or {})
            if fixes:
                raw.update(fixes)
            if not raw:
                failed_ids.append(r["dlq_id"])
                continue
            norm, code, _msg = clean_record(raw)
            if code:
                failed_ids.append(r["dlq_id"])
                continue
            norm["tenant_id"] = record_tenant({"raw_record": raw, "protocol_version": 2 if d.get("tenant_id") and "tenant_id" not in raw else 0,
                                               "tenant_id": d.get("tenant_id")}, tenant)  # type: ignore[index]
            candidates.append((r["dlq_id"], norm))  # type: ignore[arg-type]
        existing = self._existing(job_id, list({n["event_id"] for _i, n in candidates}))
        seen_now: set[str] = set()
        for did, n in candidates:
            resolved_ids.append(did)
            if n["event_id"] in existing or n["event_id"] in seen_now:
                dup += 1
            else:
                seen_now.add(n["event_id"])
                resolved_valid.append(n)
        return {
            "matched": matched, "skipped": skipped, "valid": resolved_valid, "duplicates": dup,
            "resolved_ids": resolved_ids, "failed_ids": failed_ids,
            "agg": self._agg_delta(resolved_valid),
        }

    def commit_replay(self, job_id: str, plan: dict, wrote_part: bool) -> dict:
        c = self.conn
        now = utc_now()
        c.execute("BEGIN IMMEDIATE")
        try:
            if plan["valid"]:
                c.executemany("INSERT OR IGNORE INTO seen(job_id, event_id) VALUES (?,?)",
                              [(job_id, n["event_id"]) for n in plan["valid"]])
            self._apply_agg(job_id, plan["agg"])
            c.executemany("UPDATE dlq SET replayed=1, replay_attempts=replay_attempts+1 WHERE job_id=? AND dlq_id=?",
                          [(job_id, i) for i in plan["resolved_ids"]])
            c.executemany("UPDATE dlq SET replay_attempts=replay_attempts+1 WHERE job_id=? AND dlq_id=?",
                          [(job_id, i) for i in plan["failed_ids"]])
            n_res = len(plan["resolved_ids"])
            c.execute(
                "UPDATE jobs SET dlq_records=dlq_records-?, valid_records=valid_records+?,"
                " duplicate_records=duplicate_records+?, next_part=next_part+?, updated_at=?,"
                " version=version+1 WHERE job_id=?",
                (n_res, len(plan["valid"]), plan["duplicates"], 1 if wrote_part else 0, now, job_id),
            )
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return self.get_job(job_id)  # type: ignore[return-value]
