from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEVEL_MAP = {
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

_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_id(job_id: str, source_file: str, source_offset: int, error_code: str) -> str:
    raw = f"{job_id}|{source_file}|{source_offset}|{error_code}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _pick(raw: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in raw and raw[k] is not None:
            return raw[k]
    return None


def _parse_ts(val: Any) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    dt: datetime | None = None
    if isinstance(val, (int, float)):
        if math.isnan(val) or math.isinf(val):
            return None
        ts_num = float(val)
        if abs(ts_num) > 1e11:
            ts_num /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts_num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if _NUM_RE.match(s):
            try:
                ts_num = float(s)
                if math.isnan(ts_num) or math.isinf(ts_num):
                    return None
                if abs(ts_num) > 1e11:
                    ts_num /= 1000.0
                dt = datetime.fromtimestamp(ts_num, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        else:
            # Try YYYY/MM/DD HH:MM:SS
            if "/" in s and "T" not in s:
                try:
                    dt = datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
                except ValueError:
                    dt = None
            if dt is None:
                iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
                try:
                    dt = datetime.fromisoformat(iso_s)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    else:
                        dt = dt.astimezone(timezone.utc)
                except ValueError:
                    return None
    else:
        return None

    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_value(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
    elif isinstance(val, str):
        s = val.strip().replace(",", "")
        if not s:
            return None
        try:
            num = float(s)
        except ValueError:
            return None
    else:
        return None
    if math.isnan(num) or math.isinf(num) or abs(num) > 1e9:
        return None
    return num


def clean_record(raw: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Validate and normalize a raw record into the 8-field canonical schema.
    Returns (cleaned_dict, error_code, error_message).
    """
    if not isinstance(raw, dict):
        return None, "ERR_INVALID_RECORD", "record is not a dict"

    raw_eid = _pick(raw, "event_id", "id")
    if raw_eid is None or isinstance(raw_eid, bool):
        return None, "ERR_MISSING_EVENT_ID", "missing event_id"
    event_id = str(raw_eid).strip()
    if not event_id:
        return None, "ERR_MISSING_EVENT_ID", "empty event_id"

    raw_dev = _pick(raw, "device_id", "device", "dev_id")
    if raw_dev is None or isinstance(raw_dev, bool):
        return None, "ERR_MISSING_DEVICE", "missing device_id"
    device_id = str(raw_dev).strip().upper()
    if not device_id:
        return None, "ERR_MISSING_DEVICE", "empty device_id"

    ts = _parse_ts(_pick(raw, "ts", "timestamp", "time"))
    if ts is None:
        return None, "ERR_INVALID_TS", "invalid or out-of-range timestamp"

    raw_metric = _pick(raw, "metric", "name")
    if raw_metric is None or isinstance(raw_metric, bool):
        return None, "ERR_MISSING_METRIC", "missing metric"
    metric = str(raw_metric).strip().lower()
    if not metric:
        return None, "ERR_MISSING_METRIC", "empty metric"

    num = _parse_value(_pick(raw, "value", "val"))
    if num is None:
        return None, "ERR_INVALID_VALUE", "invalid or out-of-range value"

    raw_unit = _pick(raw, "unit")
    unit = "" if raw_unit is None else str(raw_unit).strip()
    unit_lower = unit.lower()

    if metric == "temp":
        if unit_lower in ("f", "fahrenheit"):
            num = (num - 32.0) * 5.0 / 9.0
            unit = "C"
        elif unit_lower in ("c", "celsius"):
            unit = "C"
        if not (-100.0 <= num <= 300.0):
            return None, "ERR_INVALID_VALUE", "temperature out of [-100.0, 300.0] C"
    elif metric == "latency_ms":
        if unit_lower in ("s", "sec"):
            num = num * 1000.0
            unit = "ms"
        elif unit_lower == "ms":
            unit = "ms"
    elif metric == "voltage":
        if unit_lower == "mv":
            num = num / 1000.0
            unit = "V"
        elif unit_lower == "v":
            unit = "V"

    value = round(num, 4)

    raw_level = _pick(raw, "level", "severity", "lvl")
    if raw_level is None or str(raw_level).strip() == "":
        level = "INFO"
    else:
        lvl_key = str(raw_level).strip().upper()
        if lvl_key not in LEVEL_MAP:
            return None, "ERR_INVALID_LEVEL", f"invalid level: {raw_level}"
        level = LEVEL_MAP[lvl_key]

    raw_region = _pick(raw, "region", "zone")
    region = "UNKNOWN" if raw_region is None or not str(raw_region).strip() else str(raw_region).strip()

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


class JobDatabase:
    """Per-job SQLite store for bounded-memory dedup, checkpoints, DLQ, and aggregates."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen_events (
                event_id TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                source_file TEXT PRIMARY KEY,
                last_offset INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS aggregates (
                agg_key TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                metric TEXT NOT NULL,
                unit TEXT NOT NULL,
                count INTEGER NOT NULL,
                min_val REAL NOT NULL,
                max_val REAL NOT NULL,
                sum_val REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dlq (
                dlq_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                error_code TEXT NOT NULL,
                error_message TEXT NOT NULL,
                source_file TEXT NOT NULL,
                source_offset INTEGER NOT NULL,
                raw_payload TEXT NOT NULL,
                raw_record TEXT,
                created_at TEXT NOT NULL,
                replayed INTEGER NOT NULL DEFAULT 0,
                replay_attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return row["v"] if row else default

    def set_meta(self, key: str, val: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (key, val),
        )
        self.conn.commit()

    def get_checkpoint(self, source_file: str) -> int:
        row = self.conn.execute(
            "SELECT last_offset FROM checkpoints WHERE source_file = ?", (source_file,)
        ).fetchone()
        return int(row["last_offset"]) if row else -1

    def set_checkpoint(self, source_file: str, offset: int) -> None:
        self.conn.execute(
            "INSERT INTO checkpoints (source_file, last_offset) VALUES (?, ?) "
            "ON CONFLICT(source_file) DO UPDATE SET last_offset = excluded.last_offset",
            (source_file, offset),
        )

    def try_insert_event(self, event_id: str) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO seen_events (event_id) VALUES (?)", (event_id,)
        )
        return cur.rowcount > 0

    def update_aggregate(self, cleaned: dict[str, Any]) -> None:
        agg_key = f"{cleaned['device_id']}::{cleaned['metric']}"
        val = float(cleaned["value"])
        row = self.conn.execute(
            "SELECT count, min_val, max_val, sum_val FROM aggregates WHERE agg_key = ?",
            (agg_key,),
        ).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO aggregates (agg_key, device_id, metric, unit, count, min_val, max_val, sum_val) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                (agg_key, cleaned["device_id"], cleaned["metric"], cleaned["unit"], val, val, val),
            )
        else:
            self.conn.execute(
                "UPDATE aggregates SET count = ?, min_val = ?, max_val = ?, sum_val = ? WHERE agg_key = ?",
                (
                    row["count"] + 1,
                    min(row["min_val"], val),
                    max(row["max_val"], val),
                    row["sum_val"] + val,
                    agg_key,
                ),
            )

    def insert_dlq(self, entry: dict[str, Any]) -> bool:
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO dlq
            (dlq_id, job_id, stage, error_code, error_message, source_file, source_offset,
             raw_payload, raw_record, created_at, replayed, replay_attempts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry["dlq_id"],
                entry["job_id"],
                entry["stage"],
                entry["error_code"],
                entry["error_message"],
                entry["source_file"],
                entry["source_offset"],
                entry["raw_payload"],
                json.dumps(entry["raw_record"], ensure_ascii=False)
                if entry["raw_record"] is not None
                else None,
                entry["created_at"],
                1 if entry.get("replayed") else 0,
                entry.get("replay_attempts", 0),
            ),
        )
        return cur.rowcount > 0

    def query_dlq(
        self,
        error_code: str | None = None,
        stage: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        where = []
        params: list[Any] = []
        if error_code:
            where.append("error_code = ?")
            params.append(error_code)
        if stage:
            where.append("stage = ?")
            params.append(stage)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        total = self.conn.execute(f"SELECT COUNT(*) AS c FROM dlq {clause}", params).fetchone()["c"]
        rows = self.conn.execute(
            f"SELECT * FROM dlq {clause} ORDER BY created_at, dlq_id LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        items = []
        for r in rows:
            items.append(
                {
                    "dlq_id": r["dlq_id"],
                    "job_id": r["job_id"],
                    "stage": r["stage"],
                    "error_code": r["error_code"],
                    "error_message": r["error_message"],
                    "source_file": r["source_file"],
                    "source_offset": r["source_offset"],
                    "raw_payload": r["raw_payload"],
                    "raw_record": json.loads(r["raw_record"]) if r["raw_record"] else None,
                    "created_at": r["created_at"],
                    "replayed": bool(r["replayed"]),
                    "replay_attempts": r["replay_attempts"],
                }
            )
        return int(total), items

    def get_aggregates(self) -> dict[str, dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM aggregates ORDER BY agg_key").fetchall()
        res: dict[str, dict[str, Any]] = {}
        for r in rows:
            cnt = int(r["count"])
            s = round(float(r["sum_val"]), 4)
            res[r["agg_key"]] = {
                "device_id": r["device_id"],
                "metric": r["metric"],
                "unit": r["unit"],
                "count": cnt,
                "min": round(float(r["min_val"]), 4),
                "max": round(float(r["max_val"]), 4),
                "sum": s,
                "avg": round(s / cnt, 4) if cnt else 0.0,
            }
        return res

    def commit(self) -> None:
        self.conn.commit()
