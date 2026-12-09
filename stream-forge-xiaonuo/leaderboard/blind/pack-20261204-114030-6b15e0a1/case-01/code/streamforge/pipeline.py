# -*- coding: utf-8 -*-
"""Cleaning rules and the durable, restartable Stage 1 job pipeline."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterable

from .parser import iter_source_records

_FIELDS = {
    "event_id": ("event_id", "id"),
    "device_id": ("device_id", "device", "dev_id"),
    "ts": ("ts", "timestamp", "time"),
    "metric": ("metric", "name"),
    "value": ("value", "val"),
    "level": ("level", "severity", "lvl"),
    "region": ("region", "zone"),
}
_LEVELS = {
    "DEBUG": "DEBUG", "DBG": "DEBUG", "INFO": "INFO",
    "WARN": "WARN", "WARNING": "WARN", "ERROR": "ERROR", "ERR": "ERROR",
    "CRITICAL": "CRITICAL", "FATAL": "CRITICAL",
}
_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_TENANT_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _alias(raw: dict[str, Any], field: str, default: Any = None) -> Any:
    for name in _FIELDS[field]:
        if name in raw:
            return raw[name]
    return default


def _normalise_ts(value: Any) -> str:
    try:
        if isinstance(value, bool) or value is None:
            raise ValueError
        if isinstance(value, (int, float)):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError
            if abs(number) > 1e11:
                number /= 1000.0
            parsed = datetime.fromtimestamp(number, timezone.utc)
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                raise ValueError
            if _NUMBER.fullmatch(text):
                number = float(text)
                if not math.isfinite(number):
                    raise ValueError
                if abs(number) > 1e11:
                    number /= 1000.0
                parsed = datetime.fromtimestamp(number, timezone.utc)
            else:
                if "/" in text and "T" not in text:
                    parsed = datetime.strptime(text, "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
                else:
                    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    parsed = parsed.astimezone(timezone.utc)
        else:
            raise ValueError
        if not 2000 <= parsed.year <= 2100:
            raise ValueError
        return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        raise ValueError("ERR_INVALID_TS") from exc


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Return ``(normalized_record, error_code, human_readable_error)``."""
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "record must be an object"
    try:
        event_id = _alias(raw_record, "event_id")
        if not isinstance(event_id, str) or not event_id.strip():
            return None, "ERR_MISSING_EVENT_ID", "event_id must be a non-empty string"
        device_id = _alias(raw_record, "device_id")
        if not isinstance(device_id, str) or not device_id.strip():
            return None, "ERR_MISSING_DEVICE", "device_id must be a non-empty string"
        metric = _alias(raw_record, "metric")
        if not isinstance(metric, str) or not metric.strip():
            return None, "ERR_MISSING_METRIC", "metric must be a non-empty string"
        metric = metric.strip().lower()

        try:
            timestamp = _normalise_ts(_alias(raw_record, "ts"))
        except ValueError:
            return None, "ERR_INVALID_TS", "timestamp is invalid or outside years 2000..2100"

        number = _alias(raw_record, "value")
        try:
            if isinstance(number, bool) or number is None:
                raise ValueError
            if isinstance(number, str):
                text = number.strip().replace(",", "")
                if not _NUMBER.fullmatch(text):
                    raise ValueError
                number = float(text)
            elif isinstance(number, (int, float)):
                number = float(number)
            else:
                raise ValueError
            if not math.isfinite(number) or abs(number) > 1e9:
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            return None, "ERR_INVALID_VALUE", "value must be a finite number with absolute value <= 1e9"

        raw_unit = raw_record.get("unit", "")
        unit = "" if raw_unit is None else str(raw_unit).strip()
        folded_unit = unit.lower()
        if metric == "temp":
            if folded_unit in ("f", "fahrenheit"):
                number = round((number - 32.0) * 5.0 / 9.0, 4)
                unit = "C"
            elif folded_unit in ("c", "celsius"):
                unit = "C"
            if not -100.0 <= number <= 300.0:
                return None, "ERR_INVALID_VALUE", "temperature is outside -100..300 Celsius"
        elif metric == "latency_ms":
            if folded_unit in ("s", "sec"):
                number = round(number * 1000.0, 4)
                unit = "ms"
            elif folded_unit == "ms":
                unit = "ms"
        elif metric == "voltage":
            if folded_unit == "mv":
                number = round(number / 1000.0, 4)
                unit = "V"
            elif folded_unit == "v":
                unit = "V"
        number = round(number, 4)
        if abs(number) > 1e9:
            return None, "ERR_INVALID_VALUE", "normalized value exceeds absolute limit 1e9"

        raw_level = _alias(raw_record, "level", "INFO")
        level_text = "INFO" if raw_level is None or not str(raw_level).strip() else str(raw_level).strip().upper()
        if level_text not in _LEVELS:
            return None, "ERR_INVALID_LEVEL", f"unknown log level: {raw_level}"
        raw_region = _alias(raw_record, "region", "UNKNOWN")
        region = "UNKNOWN" if raw_region is None or not str(raw_region).strip() else str(raw_region).strip()
        return {
            "event_id": event_id.strip(),
            "device_id": device_id.strip().upper(),
            "ts": timestamp,
            "metric": metric,
            "value": number,
            "unit": unit,
            "level": _LEVELS[level_text],
            "region": region,
        }, None, None
    except Exception:
        # Malformed user data must never terminate ingestion.
        return None, "ERR_INVALID_RECORD", "record could not be normalized"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class DurableStore:
    """SQLite WAL journal: raw records, dedup keys, DLQ state and job metadata.

    A single connection is protected for worker-thread use; every batch is atomic.
    Ordinal keys make reparsing after a crash idempotent, while valid_events enforces
    the job/event_id invariant independently of object-store acknowledgement timing.
    """

    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "streamforge.db"
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    idempotency_key TEXT,
                    sources_json TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL,
                    priority TEXT NOT NULL,
                    status TEXT NOT NULL,
                    ingest_complete INTEGER NOT NULL DEFAULT 0,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    degraded_cache INTEGER NOT NULL DEFAULT 0,
                    aggregates_json TEXT NOT NULL DEFAULT '{}',
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS jobs_idem_idx
                    ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL;
                CREATE TABLE IF NOT EXISTS events (
                    job_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    protocol_version INTEGER,
                    flags INTEGER NOT NULL DEFAULT 0,
                    source_file TEXT NOT NULL,
                    source_offset INTEGER NOT NULL,
                    raw_payload TEXT NOT NULL,
                    raw_record_json TEXT,
                    parse_error TEXT,
                    disposition TEXT NOT NULL DEFAULT 'pending',
                    clean_json TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    dlq_id TEXT,
                    replayed INTEGER NOT NULL DEFAULT 0,
                    replay_attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(job_id, ordinal),
                    FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS events_pending_idx ON events(job_id, disposition, ordinal);
                CREATE TABLE IF NOT EXISTS valid_events (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    PRIMARY KEY(job_id, event_id),
                    UNIQUE(job_id, ordinal),
                    FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
                );
            """)
            # In-place Stage 1 -> Stage 2 migration: never drop or recreate data tables.
            job_columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
            if "tenant_id" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            event_columns = {row[1] for row in self.db.execute("PRAGMA table_info(events)")}
            for name, declaration in (
                ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("protocol_version", "INTEGER"),
                ("flags", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in event_columns:
                    self.db.execute(f"ALTER TABLE events ADD COLUMN {name} {declaration}")
            self.db.execute("DROP INDEX IF EXISTS jobs_idem_idx")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_tenant_idem_idx ON jobs(tenant_id,idempotency_key) WHERE idempotency_key IS NOT NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS jobs_tenant_list_idx ON jobs(tenant_id,created_at,job_id)")
            self.db.execute("UPDATE jobs SET tenant_id='default' WHERE tenant_id IS NULL OR tenant_id=''")
            self.db.execute("UPDATE events SET tenant_id='default' WHERE tenant_id IS NULL OR tenant_id=''")
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    @staticmethod
    def fingerprint(sources: list[str]) -> str:
        canonical = [str(Path(p).resolve()) for p in sources]
        return hashlib.sha256(_json(canonical).encode()).hexdigest()

    def create_job(self, job_id: str, tenant_id: str, sources: list[str], max_concurrency: int,
                   priority: str, idem_key: str | None) -> None:
        now = utc_now()
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO jobs(job_id,tenant_id,idempotency_key,sources_json,fingerprint,max_concurrency,priority,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?, 'queued',?,?)",
                (job_id, tenant_id, idem_key, _json(sources), self.fingerprint(sources), max_concurrency, priority, now, now),
            )

    def find_job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._job_dict(row) if row else None

    def find_idempotent(self, key: str, tenant_id: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM jobs WHERE tenant_id=? AND idempotency_key=?", (tenant_id, key)).fetchone()
        return self._job_dict(row) if row else None

    def list_jobs(self, status: str | None, limit: int, offset: int, tenant_id: str | None = "default") -> tuple[int, list[dict]]:
        clauses: list[str] = []
        values: list[Any] = []
        if status:
            clauses.append("status=?"); values.append(status)
        if tenant_id is not None:
            clauses.append("tenant_id=?"); values.append(tenant_id)
        query = " FROM jobs" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        args: tuple[Any, ...] = tuple(values)
        with self._lock:
            total = self.db.execute("SELECT COUNT(*)" + query, args).fetchone()[0]
            rows = self.db.execute(
                "SELECT *" + query + " ORDER BY created_at,job_id LIMIT ? OFFSET ?",
                args + (limit, offset),
            ).fetchall()
        return total, [self._job_dict(row) for row in rows]

    def _job_dict(self, row: sqlite3.Row) -> dict:
        item = dict(row)
        item["sources"] = json.loads(item.pop("sources_json"))
        for key in ("fingerprint", "idempotency_key", "max_concurrency", "ingest_complete", "aggregates_json", "last_error"):
            item.pop(key, None)
        item["degraded_cache"] = bool(item["degraded_cache"])
        counts = self.counts(row["job_id"])
        item.update(counts)
        return item

    def counts(self, job_id: str) -> dict[str, int | bool]:
        with self._lock:
            rows = self.db.execute("SELECT disposition,COUNT(*) AS n FROM events WHERE job_id=? GROUP BY disposition", (job_id,)).fetchall()
        values = {row["disposition"]: row["n"] for row in rows}
        valid = values.get("valid", 0)
        duplicate = values.get("duplicate", 0)
        dlq = values.get("dlq", 0)
        total = sum(values.values())
        return {"total_records": total, "valid_records": valid, "duplicate_records": duplicate,
                "dlq_records": dlq, "balanced": total == valid + duplicate + dlq}

    def recoverable_jobs(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT job_id FROM jobs WHERE status IN ('queued','running') ORDER BY created_at,job_id").fetchall()
        return [self.find_job(row["job_id"]) for row in rows]

    def is_ingest_complete(self, job_id: str) -> bool:
        with self._lock:
            row = self.db.execute("SELECT ingest_complete FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return bool(row and row[0])

    def next_ordinal(self, job_id: str) -> int:
        """First not-yet-journaled input ordinal (committed batches are contiguous)."""
        with self._lock:
            row = self.db.execute("SELECT COALESCE(MAX(ordinal)+1,0) FROM events WHERE job_id=?", (job_id,)).fetchone()
        return int(row[0])

    def set_status(self, job_id: str, status: str, error: str | None = None) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE jobs SET status=?,last_error=?,updated_at=?,completed_at=? WHERE job_id=?",
                            (status, error, utc_now(), utc_now() if status in ("completed", "failed") else None, job_id))

    def reset_parse_stats(self, job_id: str) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE jobs SET total_frames=0,control_frames=0,corrupt_frames=0,encoding_fallbacks=0,updated_at=? WHERE job_id=?", (utc_now(), job_id))

    def finish_ingest(self, job_id: str, stats: dict) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE jobs SET ingest_complete=1,total_frames=?,control_frames=?,corrupt_frames=?,encoding_fallbacks=?,updated_at=? WHERE job_id=?",
                            (stats.get("total_frames", 0), stats.get("control_frames", 0), stats.get("corrupt_frames", 0), stats.get("encoding_fallbacks", 0), utc_now(), job_id))

    def ingest_batch(self, job_id: str, records: list[dict]) -> None:
        now = utc_now()
        with self._lock, self.db:
            self.db.executemany("""
                INSERT OR IGNORE INTO events(job_id,ordinal,tenant_id,protocol_version,flags,source_file,source_offset,raw_payload,raw_record_json,parse_error,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """, [(job_id, rec["ordinal"], rec.get("tenant_id", "default"), rec.get("protocol_version"),
                   rec.get("flags", 0), rec.get("source_file", ""), rec.get("source_offset", 0),
                   rec.get("raw_payload", "")[:1024], _json(rec["raw_record"]) if rec.get("raw_record") is not None else None,
                   rec.get("parse_error"), now) for rec in records])

    def pending(self, job_id: str, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM events WHERE job_id=? AND disposition='pending' ORDER BY ordinal LIMIT ?", (job_id, limit)).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _dlq_id(job_id: str, source: str, offset: int, code: str) -> str:
        return hashlib.sha256(f"{job_id}\0{source}\0{offset}\0{code}".encode()).hexdigest()[:32]

    def _job_tenant(self, job_id: str) -> str:
        row = self.db.execute("SELECT tenant_id FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row[0] if row else "default"

    def _attach_tenant(self, job_tenant: str, row: dict, raw: dict, clean: dict) -> None:
        # SFB2 header wins; otherwise a legal raw tenant_id wins; finally job tenant.
        tenant = None
        if row.get("protocol_version") == 2:
            tenant = row.get("tenant_id")
        elif isinstance(raw.get("tenant_id"), str) and _TENANT_ID.fullmatch(raw["tenant_id"]):
            tenant = raw["tenant_id"]
        clean["tenant_id"] = tenant if isinstance(tenant, str) and _TENANT_ID.fullmatch(tenant) else job_tenant

    def process_batch(self, job_id: str, rows: list[dict]) -> None:
        with self._lock, self.db:
            job_tenant = self._job_tenant(job_id)
            for row in rows:
                raw = json.loads(row["raw_record_json"]) if row["raw_record_json"] else None
                if row["parse_error"]:
                    clean, code, message = None, row["parse_error"], "payload parsing failed"
                    stage = "parse"
                else:
                    clean, code, message = clean_record(raw)
                    stage = "clean"
                if clean is not None:
                    self._attach_tenant(job_tenant, row, raw, clean)
                    cursor = self.db.execute("INSERT OR IGNORE INTO valid_events(job_id,event_id,ordinal) VALUES(?,?,?)",
                                             (job_id, clean["event_id"], row["ordinal"]))
                    if cursor.rowcount:
                        self.db.execute("UPDATE events SET disposition='valid',clean_json=?,error_code=NULL,error_message=NULL WHERE job_id=? AND ordinal=?",
                                        (_json(clean), job_id, row["ordinal"]))
                    else:
                        self.db.execute("UPDATE events SET disposition='duplicate',clean_json=? WHERE job_id=? AND ordinal=?",
                                        (_json(clean), job_id, row["ordinal"]))
                else:
                    code = code or "ERR_INVALID_RECORD"
                    dlq_id = self._dlq_id(job_id, row["source_file"], row["source_offset"], code)
                    self.db.execute("UPDATE events SET disposition='dlq',error_code=?,error_message=?,dlq_id=? WHERE job_id=? AND ordinal=?",
                                    (code, message or "record rejected", dlq_id, job_id, row["ordinal"]))

    def valid_rows(self, job_id: str, after: int = -1, limit: int = 1000) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT ordinal,clean_json FROM events WHERE job_id=? AND disposition='valid' AND ordinal>? ORDER BY ordinal LIMIT ?",
                                   (job_id, after, limit)).fetchall()
        return [{"ordinal": row["ordinal"], "clean": json.loads(row["clean_json"])} for row in rows]

    def dlq_rows(self, job_id: str, error_code: str | None = None, stage: str | None = None,
                 limit: int = 100, offset: int = 0, dlq_ids: list[str] | None = None,
                 after: int = -1) -> tuple[int, list[dict]]:
        # Keep resolved dead letters queryable (replayed=true) so retries can skip them.
        clauses = ["job_id=?", "dlq_id IS NOT NULL"]
        args: list[Any] = [job_id]
        if after >= 0:
            clauses.append("ordinal>?"); args.append(after)
        if error_code:
            clauses.append("error_code=?"); args.append(error_code)
        if stage == "parse":
            clauses.append("parse_error IS NOT NULL")
        elif stage == "clean":
            clauses.append("parse_error IS NULL")
        if dlq_ids is not None:
            if not dlq_ids:
                return 0, []
            clauses.append("dlq_id IN (%s)" % ",".join("?" for _ in dlq_ids)); args.extend(dlq_ids)
        where = " AND ".join(clauses)
        with self._lock:
            total = self.db.execute(f"SELECT COUNT(*) FROM events WHERE {where}", args).fetchone()[0]
            rows = self.db.execute(f"SELECT * FROM events WHERE {where} ORDER BY ordinal LIMIT ? OFFSET ?",
                                   args + [limit, offset]).fetchall()
        return total, [self._dlq_dict(row) for row in rows]

    def _dlq_dict(self, row: sqlite3.Row) -> dict:
        return {
            "dlq_id": row["dlq_id"], "job_id": row["job_id"],
            "stage": "parse" if row["parse_error"] else "clean",
            "error_code": row["error_code"], "error_message": row["error_message"],
            "source_file": row["source_file"], "source_offset": row["source_offset"],
            "raw_payload": row["raw_payload"],
            "raw_record": json.loads(row["raw_record_json"]) if row["raw_record_json"] else None,
            "created_at": row["created_at"], "replayed": bool(row["replayed"]),
            "replay_attempts": row["replay_attempts"], "ordinal": row["ordinal"],
        }

    def replay(self, job_id: str, error_code: str | None, stage: str | None,
               dlq_ids: list[str] | None, overrides: dict, dry_run: bool) -> dict:
        with self._lock:
            job_tenant = self._job_tenant(job_id)
        matched, _ = self.dlq_rows(job_id, error_code, stage, 1, 0, dlq_ids)
        response = {"job_id": job_id, "matched": matched, "replayed": 0,
                    "resolved": 0, "still_failed": 0,
                    "skipped_already_replayed": 0, "dry_run": dry_run}
        after = -1
        while True:
            _remaining, rows = self.dlq_rows(job_id, error_code, stage, 500, 0, dlq_ids, after)
            if not rows:
                break
            after = rows[-1]["ordinal"]  # Keyset pagination is stable even if a filter changes.
            eligible = [row for row in rows if not row["replayed"]]
            response["replayed"] += len(eligible)
            response["skipped_already_replayed"] += len(rows) - len(eligible)
            if dry_run or not eligible:
                continue
            with self._lock, self.db:
                placeholders = ",".join("?" for _ in eligible)
                event_rows = {row["ordinal"]: dict(row) for row in self.db.execute(
                    f"SELECT ordinal,tenant_id,protocol_version FROM events WHERE job_id=? AND ordinal IN ({placeholders})",
                    [job_id] + [row["ordinal"] for row in eligible]).fetchall()}
                for item in eligible:
                    ordinal = item["ordinal"]
                    raw = dict(item["raw_record"] or {})
                    raw.update(overrides)
                    clean, code, message = clean_record(raw)
                    self.db.execute("UPDATE events SET raw_record_json=?,replay_attempts=replay_attempts+1 WHERE job_id=? AND ordinal=?",
                                    (_json(raw), job_id, ordinal))
                    if clean is None:
                        code = code or "ERR_INVALID_RECORD"
                        new_id = self._dlq_id(job_id, item["source_file"], item["source_offset"], code)
                        self.db.execute("UPDATE events SET error_code=?,error_message=?,dlq_id=? WHERE job_id=? AND ordinal=?",
                                        (code, message, new_id, job_id, ordinal))
                        response["still_failed"] += 1
                        continue
                    self._attach_tenant(job_tenant, event_rows.get(ordinal, {}), raw, clean)
                    cursor = self.db.execute("INSERT OR IGNORE INTO valid_events(job_id,event_id,ordinal) VALUES(?,?,?)",
                                             (job_id, clean["event_id"], ordinal))
                    disposition = "valid" if cursor.rowcount else "duplicate"
                    # Preserve the original code so an identical filtered replay is skipped.
                    self.db.execute("UPDATE events SET disposition=?,clean_json=?,replayed=1 WHERE job_id=? AND ordinal=?",
                                    (disposition, _json(clean), job_id, ordinal))
                    response["resolved"] += 1
        return response

    def dlq_by_ordinal(self, job_id: str, after: int = -1, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM events WHERE job_id=? AND disposition='dlq' AND ordinal>? ORDER BY ordinal LIMIT ?",
                                   (job_id, after, limit)).fetchall()
        return [self._dlq_dict(row) for row in rows]

    def save_summary(self, job_id: str, aggregates: dict) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE jobs SET aggregates_json=?,updated_at=? WHERE job_id=?", (_json(aggregates), utc_now(), job_id))

    def summary(self, job_id: str) -> dict | None:
        job = self.find_job(job_id)
        if not job:
            return None
        with self._lock:
            row = self.db.execute("SELECT aggregates_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        counts = self.counts(job_id)
        return {"job_id": job_id, "tenant_id": job["tenant_id"], "status": job["status"],
                "conservation": {key: counts[key] for key in ("total_records", "valid_records", "duplicate_records", "dlq_records", "balanced")},
                "aggregates": json.loads(row["aggregates_json"] or "{}"),
                "degraded_cache": job["degraded_cache"]}


class Aggregate:
    """Numerically stable streaming aggregate for one device/metric pair."""
    def __init__(self, record: dict):
        self.device_id = record["device_id"]
        self.metric = record["metric"]
        self.unit = record["unit"]
        self.count = 0
        self.min = record["value"]
        self.max = record["value"]
        self.sum = 0.0
        self._compensation = 0.0

    def add(self, value: float) -> None:
        self.count += 1
        self.min = min(self.min, value)
        self.max = max(self.max, value)
        adjusted = value - self._compensation
        new_sum = self.sum + adjusted
        self._compensation = (new_sum - self.sum) - adjusted
        self.sum = new_sum

    def as_dict(self) -> dict:
        return {"device_id": self.device_id, "metric": self.metric, "unit": self.unit,
                "count": self.count, "min": round(self.min, 4), "max": round(self.max, 4),
                "sum": round(self.sum, 4), "avg": round(self.sum / self.count, 4)}


def ingest_job(store: DurableStore, job_id: str, sources: list[str]) -> None:
    """Synchronous worker-thread ingestion with bounded batches and stable ordinals."""
    store.reset_parse_stats(job_id)
    stats: dict = {}
    batch: list[dict] = []
    ordinal = 0
    next_uncommitted = store.next_ordinal(job_id)
    for record in iter_source_records(sources, stats=stats):
        record["ordinal"] = ordinal
        ordinal += 1
        if record["ordinal"] < next_uncommitted:
            continue  # Parser stats are rebuilt, committed input batches are not rewritten.
        batch.append(record)
        if len(batch) >= 500:
            store.ingest_batch(job_id, batch)
            batch.clear()
    if batch:
        store.ingest_batch(job_id, batch)
    store.finish_ingest(job_id, stats)


def clean_pending(store: DurableStore, job_id: str) -> None:
    while True:
        rows = store.pending(job_id)
        if not rows:
            return
        store.process_batch(job_id, rows)
