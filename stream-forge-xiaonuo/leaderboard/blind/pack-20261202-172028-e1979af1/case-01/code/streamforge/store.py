# -*- coding: utf-8 -*-
"""模块二支撑：基于 SQLite（WAL）的持久化状态存储。

用于作业元数据、幂等去重键、死信、聚合统计与断点检查点的持久化，
以支持进程强杀后的零丢失/零重复增量续跑。所有读写都发生在事件循环线程内
（同步、短事务），不跨 await 持有写事务，因此天然避免多线程竞争。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,
  tenant TEXT NOT NULL DEFAULT 'default',
  status TEXT NOT NULL,
  sources TEXT NOT NULL,
  idempotency_key TEXT,
  priority TEXT NOT NULL DEFAULT 'normal',
  max_concurrency INTEGER NOT NULL DEFAULT 4,
  total_frames INTEGER NOT NULL DEFAULT 0,
  control_frames INTEGER NOT NULL DEFAULT 0,
  corrupt_frames INTEGER NOT NULL DEFAULT 0,
  encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
  total_records INTEGER NOT NULL DEFAULT 0,
  valid_records INTEGER NOT NULL DEFAULT 0,
  duplicate_records INTEGER NOT NULL DEFAULT 0,
  dlq_records INTEGER NOT NULL DEFAULT 0,
  degraded_cache INTEGER NOT NULL DEFAULT 0,
  next_part INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  created_at TEXT,
  updated_at TEXT,
  completed_at TEXT
);
CREATE TABLE IF NOT EXISTS dedup (
  job_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  PRIMARY KEY (job_id, event_id)
);
CREATE TABLE IF NOT EXISTS dlq (
  dlq_id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  tenant TEXT NOT NULL DEFAULT 'default',
  stage TEXT,
  error_code TEXT,
  error_message TEXT,
  source_file TEXT,
  source_offset INTEGER,
  raw_payload TEXT,
  raw_record TEXT,
  created_at TEXT,
  replayed INTEGER NOT NULL DEFAULT 0,
  replay_attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_dlq_job ON dlq(job_id);
CREATE TABLE IF NOT EXISTS aggregates (
  job_id TEXT NOT NULL,
  device_id TEXT NOT NULL,
  metric TEXT NOT NULL,
  unit TEXT,
  count INTEGER NOT NULL DEFAULT 0,
  min REAL,
  max REAL,
  sum REAL,
  PRIMARY KEY (job_id, device_id, metric)
);
CREATE TABLE IF NOT EXISTS checkpoints (
  job_id TEXT NOT NULL,
  source_file TEXT NOT NULL,
  processed_records INTEGER NOT NULL DEFAULT 0,
  total_frames INTEGER NOT NULL DEFAULT 0,
  control_frames INTEGER NOT NULL DEFAULT 0,
  corrupt_frames INTEGER NOT NULL DEFAULT 0,
  encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
  finished INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (job_id, source_file)
);
"""

_JOB_COLS = (
    "job_id tenant status sources idempotency_key priority max_concurrency "
    "total_frames control_frames corrupt_frames encoding_fallbacks total_records "
    "valid_records duplicate_records dlq_records degraded_cache next_part error "
    "created_at updated_at completed_at"
).split()


class StateStore:
    def __init__(self, state_dir: str | Path):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "streamforge.sqlite3"
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        with self.conn:
            self.conn.executescript(_SCHEMA)
        # Stage-1 legacy DB online migration hook (Stage 2 may add columns).
        self._migrate()

    # ---- migration helpers -------------------------------------------------
    def _columns(self, table: str) -> set[str]:
        cur = self.conn.execute(f"PRAGMA table_info({table})")
        return {r[1] for r in cur.fetchall()}

    def _migrate(self) -> None:
        # Ensure forward-compatible columns exist without dropping any table/rows
        # (Stage 1 -> Stage 2 online, lossless schema evolution).
        additions = {
            "jobs": {
                "tenant": "TEXT NOT NULL DEFAULT 'default'",
                "priority": "TEXT NOT NULL DEFAULT 'normal'",
                "next_part": "INTEGER NOT NULL DEFAULT 0",
            },
            "dlq": {"tenant": "TEXT NOT NULL DEFAULT 'default'"},
        }
        with self.conn:
            for table, cols in additions.items():
                existing = self._columns(table)
                for name, ddl in cols.items():
                    if name not in existing:
                        try:
                            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                        except sqlite3.OperationalError:
                            pass
            # Race-safe, tenant-scoped idempotency uniqueness (nullable keys unaffected).
            try:
                self.conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uniq_jobs_tenant_idem"
                    " ON jobs(tenant, idempotency_key) WHERE idempotency_key IS NOT NULL"
                )
            except sqlite3.OperationalError:
                pass
        self.migrated_to_v2 = True

    # ---- job metadata ------------------------------------------------------
    @staticmethod
    def _row_to_job(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = {k: row[k] for k in row.keys()}
        d["sources"] = json.loads(d.get("sources") or "[]")
        d["degraded_cache"] = bool(d.get("degraded_cache"))
        return d

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def find_by_idempotency(self, idem: str, tenant: str | None = None) -> dict | None:
        if not idem:
            return None
        with self._lock:
            if tenant is None:
                row = self.conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key=? ORDER BY created_at LIMIT 1", (idem,)
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key=? AND tenant=? ORDER BY created_at LIMIT 1",
                    (idem, tenant),
                ).fetchone()
        return self._row_to_job(row)

    def create_job(
        self,
        job_id: str,
        sources: list[str],
        *,
        tenant: str = "default",
        idempotency_key: str | None = None,
        priority: str = "normal",
        max_concurrency: int = 4,
        status: str = "queued",
        created_at: str | None = None,
    ) -> None:
        ts = created_at or now_iso()
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO jobs(job_id,tenant,status,sources,idempotency_key,priority,max_concurrency,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (job_id, tenant, status, json.dumps(sources, ensure_ascii=False), idempotency_key,
                 priority, max_concurrency, ts, ts),
            )

    def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        for k in fields:
            if k not in _JOB_COLS:
                raise KeyError(k)
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self._lock, self.conn:
            self.conn.execute(f"UPDATE jobs SET {cols} WHERE job_id=?", vals)

    def set_status(self, job_id: str, status: str, **extra: Any) -> None:
        extra.setdefault("updated_at", now_iso())
        self.update_job(job_id, status=status, **extra)

    def list_jobs(self, status: str | None = None, limit: int = 100, offset: int = 0,
                  tenant: str | None = None) -> tuple[int, list[dict]]:
        where = []
        args: list[Any] = []
        if status:
            where.append("status=?")
            args.append(status)
        if tenant:
            where.append("tenant=?")
            args.append(tenant)
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            total = self.conn.execute(f"SELECT COUNT(*) FROM jobs{wsql}", args).fetchone()[0]
            rows = self.conn.execute(
                f"SELECT * FROM jobs{wsql} ORDER BY created_at DESC, job_id DESC LIMIT ? OFFSET ?",
                args + [limit, offset],
            ).fetchall()
        return total, [self._row_to_job(r) for r in rows]

    def count_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self.conn.execute("SELECT status, COUNT(*) c FROM jobs GROUP BY status").fetchall()
        return {r["status"]: r["c"] for r in rows}

    def global_totals(self) -> dict:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(total_records),0) tr, COALESCE(SUM(valid_records),0) vr,"
                " COALESCE(SUM(duplicate_records),0) dr, COALESCE(SUM(dlq_records),0) qr,"
                " COALESCE(SUM(total_frames),0) tf FROM jobs").fetchone()
        return {"total_records": int(row["tr"]), "valid": int(row["vr"]),
                "duplicate": int(row["dr"]), "dlq": int(row["qr"]),
                "total_frames": int(row["tf"])}

    def reset_incomplete_jobs(self) -> list[str]:
        with self._lock, self.conn:
            self.conn.execute("UPDATE jobs SET status='queued', updated_at=? WHERE status='running'",
                              (now_iso(),))
            rows = self.conn.execute("SELECT job_id FROM jobs WHERE status='queued'").fetchall()
        return [r[0] for r in rows]

    # ---- checkpoints -------------------------------------------------------
    def get_processed(self, job_id: str, source_file: str) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT processed_records FROM checkpoints WHERE job_id=? AND source_file=?",
                (job_id, source_file),
            ).fetchone()
        return int(row[0]) if row else 0

    def commit_batch(
        self,
        job_id: str,
        *,
        delta_total: int,
        delta_valid: int,
        delta_dup: int,
        delta_dlq: int,
        new_dedup_event_ids: Iterable[str],
        aggregates: dict[tuple[str, str], tuple[str, int, float, float, float]],
        dlq_rows: list[dict],
        processed_updates: dict[str, int],
        advanced_parts: int,
        updated_at: str | None = None,
    ) -> None:
        ts = updated_at or now_iso()
        ids = list(new_dedup_event_ids)
        with self._lock, self.conn:
            if ids:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO dedup(job_id,event_id) VALUES(?,?)",
                    [(job_id, e) for e in ids],
                )
            for (dev, metric), (unit, cnt, mn, mx, sm) in aggregates.items():
                self.conn.execute(
                    "INSERT INTO aggregates(job_id,device_id,metric,unit,count,min,max,sum)"
                    " VALUES(?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(job_id,device_id,metric) DO UPDATE SET"
                    " count=count+excluded.count,"
                    " min=min(min,excluded.min),"
                    " max=max(max,excluded.max),"
                    " sum=sum+excluded.sum",
                    (job_id, dev, metric, unit, cnt, mn, mx, sm),
                )
            for d in dlq_rows:
                self.conn.execute(
                    "INSERT OR IGNORE INTO dlq(dlq_id,job_id,tenant,stage,error_code,error_message,"
                    "source_file,source_offset,raw_payload,raw_record,created_at,replayed,replay_attempts)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d["dlq_id"], job_id, d.get("tenant", "default"), d.get("stage"),
                     d.get("error_code"), d.get("error_message"), d.get("source_file"),
                     d.get("source_offset"), (d.get("raw_payload") or "")[:1024],
                     json.dumps(d.get("raw_record"), ensure_ascii=False),
                     d.get("created_at") or ts, 1 if d.get("replayed") else 0,
                     int(d.get("replay_attempts", 0))),
                )
            self.conn.execute(
                "UPDATE jobs SET total_records=total_records+?, valid_records=valid_records+?,"
                " duplicate_records=duplicate_records+?, dlq_records=dlq_records+?,"
                " next_part=next_part+?, updated_at=? WHERE job_id=?",
                (delta_total, delta_valid, delta_dup, delta_dlq, advanced_parts, ts, job_id),
            )
            for sf, cnt in processed_updates.items():
                self.conn.execute(
                    "INSERT INTO checkpoints(job_id,source_file,processed_records) VALUES(?,?,?)"
                    " ON CONFLICT(job_id,source_file) DO UPDATE SET processed_records=excluded.processed_records",
                    (job_id, sf, cnt),
                )

    def finalize_file_stats(self, job_id: str, source_file: str, stats: dict) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO checkpoints(job_id,source_file,processed_records,total_frames,control_frames,"
                "corrupt_frames,encoding_fallbacks,finished) VALUES(?,?,?,?,?,?,?,1)"
                " ON CONFLICT(job_id,source_file) DO UPDATE SET"
                " total_frames=excluded.total_frames, control_frames=excluded.control_frames,"
                " corrupt_frames=excluded.corrupt_frames, encoding_fallbacks=excluded.encoding_fallbacks,"
                " finished=1",
                (job_id, source_file, int(stats.get("processed_records", 0)),
                 int(stats.get("total_frames", 0)), int(stats.get("control_frames", 0)),
                 int(stats.get("corrupt_frames", 0)), int(stats.get("encoding_fallbacks", 0))),
            )

    def structural_totals(self, job_id: str) -> dict:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(total_frames),0) tf, COALESCE(SUM(control_frames),0) cf,"
                " COALESCE(SUM(corrupt_frames),0) crf, COALESCE(SUM(encoding_fallbacks),0) ef"
                " FROM checkpoints WHERE job_id=? AND finished=1",
                (job_id,),
            ).fetchone()
        return {"total_frames": int(row["tf"]), "control_frames": int(row["cf"]),
                "corrupt_frames": int(row["crf"]), "encoding_fallbacks": int(row["ef"])}

    # ---- dedup -------------------------------------------------------------
    def dedup_existing(self, job_id: str, event_ids: list[str]) -> set[str]:
        if not event_ids:
            return set()
        found: set[str] = set()
        with self._lock:
            for i in range(0, len(event_ids), 500):
                chunk = event_ids[i:i + 500]
                ph = ",".join("?" for _ in chunk)
                rows = self.conn.execute(
                    f"SELECT event_id FROM dedup WHERE job_id=? AND event_id IN ({ph})",
                    [job_id] + chunk,
                ).fetchall()
                found.update(r[0] for r in rows)
        return found

    # ---- aggregates --------------------------------------------------------
    def aggregates_for(self, job_id: str) -> dict[str, dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT device_id,metric,unit,count,min,max,sum FROM aggregates WHERE job_id=?"
                " ORDER BY device_id, metric",
                (job_id,),
            ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            cnt = int(r["count"])
            sm = float(r["sum"]) if r["sum"] is not None else 0.0
            out[f"{r['device_id']}::{r['metric']}"] = {
                "device_id": r["device_id"],
                "metric": r["metric"],
                "unit": r["unit"],
                "count": cnt,
                "min": float(r["min"]) if r["min"] is not None else None,
                "max": float(r["max"]) if r["max"] is not None else None,
                "sum": round(sm, 6),
                "avg": round(sm / cnt, 6) if cnt else 0.0,
            }
        return out

    # ---- DLQ ---------------------------------------------------------------
    def query_dlq(self, job_id: str, *, error_code: str | None = None,
                  stage: str | None = None, limit: int = 100, offset: int = 0) -> tuple[int, list[dict]]:
        where = ["job_id=?"]
        args: list[Any] = [job_id]
        if error_code:
            where.append("error_code=?")
            args.append(error_code)
        if stage:
            where.append("stage=?")
            args.append(stage)
        wsql = " WHERE " + " AND ".join(where)
        with self._lock:
            total = self.conn.execute(f"SELECT COUNT(*) FROM dlq{wsql}", args).fetchone()[0]
            rows = self.conn.execute(
                f"SELECT * FROM dlq{wsql} ORDER BY created_at, dlq_id LIMIT ? OFFSET ?",
                args + [limit, offset],
            ).fetchall()
        return int(total), [self._dlq_row(r) for r in rows]

    @staticmethod
    def _dlq_row(r: sqlite3.Row) -> dict:
        try:
            raw_record = json.loads(r["raw_record"]) if r["raw_record"] else None
        except Exception:
            raw_record = None
        return {
            "dlq_id": r["dlq_id"], "job_id": r["job_id"], "tenant": r["tenant"], "stage": r["stage"],
            "error_code": r["error_code"], "error_message": r["error_message"],
            "source_file": r["source_file"], "source_offset": r["source_offset"],
            "raw_payload": r["raw_payload"], "raw_record": raw_record,
            "created_at": r["created_at"], "replayed": bool(r["replayed"]),
            "replay_attempts": int(r["replay_attempts"]),
        }

    def get_dlq_rows(self, job_id: str, *, error_code: str | None = None,
                     stage: str | None = None, dlq_ids: list[str] | None = None) -> list[dict]:
        where = ["job_id=?"]
        args: list[Any] = [job_id]
        if error_code:
            where.append("error_code=?")
            args.append(error_code)
        if stage:
            where.append("stage=?")
            args.append(stage)
        if dlq_ids:
            ph = ",".join("?" for _ in dlq_ids)
            where.append(f"dlq_id IN ({ph})")
            args.extend(dlq_ids)
        wsql = " WHERE " + " AND ".join(where)
        with self._lock:
            rows = self.conn.execute(f"SELECT * FROM dlq{wsql} ORDER BY created_at, dlq_id", args).fetchall()
        return [self._dlq_row(r) for r in rows]

    def bump_dlq_attempt(self, dlq_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("UPDATE dlq SET replay_attempts=replay_attempts+1 WHERE dlq_id=?", (dlq_id,))

    def mark_dlq_replayed(self, dlq_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("UPDATE dlq SET replayed=1, replay_attempts=replay_attempts+1 WHERE dlq_id=?",
                              (dlq_id,))

    def apply_replay_result(
        self,
        job_id: str,
        *,
        resolved_records: list[dict],
        delta_valid: int,
        delta_dup: int,
        delta_dlq: int,
        aggregates: dict[tuple[str, str], tuple[str, int, float, float, float]],
        new_dedup_event_ids: Iterable[str],
        replayed_dlq_ids: list[str],
        advanced_parts: int,
    ) -> None:
        ts = now_iso()
        ids = list(new_dedup_event_ids)
        with self._lock, self.conn:
            if ids:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO dedup(job_id,event_id) VALUES(?,?)",
                    [(job_id, e) for e in ids],
                )
            for (dev, metric), (unit, cnt, mn, mx, sm) in aggregates.items():
                self.conn.execute(
                    "INSERT INTO aggregates(job_id,device_id,metric,unit,count,min,max,sum)"
                    " VALUES(?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(job_id,device_id,metric) DO UPDATE SET"
                    " count=count+excluded.count, min=min(min,excluded.min),"
                    " max=max(max,excluded.max), sum=sum+excluded.sum",
                    (job_id, dev, metric, unit, cnt, mn, mx, sm),
                )
            for did in replayed_dlq_ids:
                self.conn.execute(
                    "UPDATE dlq SET replayed=1, replay_attempts=replay_attempts+1 WHERE dlq_id=?", (did,))
            self.conn.execute(
                "UPDATE jobs SET valid_records=valid_records+?, duplicate_records=duplicate_records+?,"
                " dlq_records=dlq_records+?, next_part=next_part+?, updated_at=? WHERE job_id=?",
                (delta_valid, delta_dup, delta_dlq, advanced_parts, ts, job_id),
            )
        _ = resolved_records  # records already persisted to object store by caller

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
