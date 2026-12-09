# -*- coding: utf-8 -*-
"""持久化存储层：hub.db（全局作业注册表与幂等键）+ per-job job.db（原子检查点、有界去重、聚合与死信）。"""
from __future__ import annotations

from collections import OrderedDict
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from streamforge.pipeline import utc_now_iso


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA cache_size=-4096;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    return conn


class JobStore:
    """单作业独立事务存储（jobs/{job_id}/job.db），保证每批次去重、检查点、聚合与死信单事务原子提交。"""

    def __init__(self, db_path: Path, hot_cache_cap: int = 16384) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = _connect(db_path)
        self._hot_cap = hot_cache_cap
        self._hot_seen: OrderedDict[str, None] = OrderedDict()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS job_progress (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    part_seq INTEGER NOT NULL DEFAULT 0,
                    state_seq INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS file_checkpoints (
                    file_idx INTEGER PRIMARY KEY,
                    file_path TEXT NOT NULL,
                    source_label TEXT NOT NULL,
                    committed_byte_offset INTEGER NOT NULL DEFAULT 0,
                    committed_line_no INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS seen_events (
                    event_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS job_aggregates (
                    agg_key TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    cnt INTEGER NOT NULL,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dlq_items (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    dlq_id TEXT NOT NULL UNIQUE,
                    job_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    error_code TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    source_offset INTEGER NOT NULL,
                    raw_payload TEXT NOT NULL,
                    raw_record_json TEXT,
                    created_at TEXT NOT NULL,
                    replayed INTEGER NOT NULL DEFAULT 0,
                    replay_attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_dlq_filter ON dlq_items(error_code, stage, seq_no);
                """
            )
            now = utc_now_iso()
            self._conn.execute(
                "INSERT OR IGNORE INTO job_progress (id, updated_at) VALUES (1, ?)",
                (now,),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ensure_files(self, expanded_files: list[tuple[Path, str]]) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT file_idx, file_path, source_label, committed_byte_offset, committed_line_no, completed "
                "FROM file_checkpoints ORDER BY file_idx"
            ).fetchall()
            if not rows and expanded_files:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO file_checkpoints "
                        "(file_idx, file_path, source_label, committed_byte_offset, committed_line_no, completed) "
                        "VALUES (?, ?, ?, 0, 0, 0)",
                        [(idx, str(fp), label) for idx, (fp, label) in enumerate(expanded_files)],
                    )
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
                rows = self._conn.execute(
                    "SELECT file_idx, file_path, source_label, committed_byte_offset, committed_line_no, completed "
                    "FROM file_checkpoints ORDER BY file_idx"
                ).fetchall()
            return [dict(r) for r in rows]

    def _remember_hot(self, event_ids: list[str]) -> None:
        for eid in event_ids:
            if eid in self._hot_seen:
                self._hot_seen.move_to_end(eid)
            else:
                self._hot_seen[eid] = None
                if len(self._hot_seen) > self._hot_cap:
                    self._hot_seen.popitem(last=False)

    def filter_unique_events(self, records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
        """在不提交写入的前提下过滤批次内及已落库重复 event_id，返回 (unique_records, dup_count, next_part_seq)。"""
        with self._lock:
            row = self._conn.execute("SELECT part_seq FROM job_progress WHERE id = 1").fetchone()
            next_part_seq = int(row["part_seq"]) + 1 if row else 1

            batch_seen: set[str] = set()
            candidates: list[dict[str, Any]] = []
            dup_count = 0

            for rec in records:
                eid = rec["event_id"]
                if eid in batch_seen or eid in self._hot_seen:
                    dup_count += 1
                    continue
                batch_seen.add(eid)
                candidates.append(rec)

            if not candidates:
                return [], dup_count, next_part_seq

            # 分块查询 SQLite seen_events
            existing: set[str] = set()
            cand_ids = [r["event_id"] for r in candidates]
            for i in range(0, len(cand_ids), 500):
                chunk = cand_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                q_rows = self._conn.execute(
                    f"SELECT event_id FROM seen_events WHERE event_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for qr in q_rows:
                    existing.add(qr["event_id"])

            if existing:
                self._remember_hot(list(existing))

            unique_records: list[dict[str, Any]] = []
            for rec in candidates:
                if rec["event_id"] in existing:
                    dup_count += 1
                else:
                    unique_records.append(rec)

            return unique_records, dup_count, next_part_seq

    def commit_batch(
        self,
        *,
        file_idx: int,
        end_byte_offset: int,
        end_line_no: int,
        file_completed: bool,
        stats_delta: dict[str, int],
        unique_records: list[dict[str, Any]],
        dup_count: int,
        dlq_records: list[dict[str, Any]],
        raw_parsed_count: int,
        used_part_seq: int | None,
    ) -> int:
        """单事务原子提交批处理进度、去重键、聚合指标与死信记录，返回最新 state_seq。"""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if unique_records:
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO seen_events (event_id) VALUES (?)",
                        [(r["event_id"],) for r in unique_records],
                    )
                    agg_updates: dict[str, tuple[str, str, str, int, float, float, float]] = {}
                    for r in unique_records:
                        key = f"{r['device_id']}::{r['metric']}"
                        val = float(r["value"])
                        prev = agg_updates.get(key)
                        if prev is None:
                            agg_updates[key] = (r["device_id"], r["metric"], r["unit"], 1, val, val, val)
                        else:
                            agg_updates[key] = (
                                prev[0],
                                prev[1],
                                r["unit"] or prev[2],
                                prev[3] + 1,
                                min(prev[4], val),
                                max(prev[5], val),
                                prev[6] + val,
                            )
                    self._conn.executemany(
                        """
                        INSERT INTO job_aggregates (agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(agg_key) DO UPDATE SET
                            unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE job_aggregates.unit END,
                            cnt = job_aggregates.cnt + excluded.cnt,
                            min_val = MIN(job_aggregates.min_val, excluded.min_val),
                            max_val = MAX(job_aggregates.max_val, excluded.max_val),
                            sum_val = job_aggregates.sum_val + excluded.sum_val
                        """,
                        [(k, *v) for k, v in agg_updates.items()],
                    )

                if dlq_records:
                    self._conn.executemany(
                        """
                        INSERT OR IGNORE INTO dlq_items (
                            dlq_id, job_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                d["dlq_id"],
                                d["job_id"],
                                d["stage"],
                                d["error_code"],
                                d["error_message"],
                                d["source_file"],
                                int(d["source_offset"]),
                                d["raw_payload"],
                                json.dumps(d["raw_record"], ensure_ascii=False)
                                if d["raw_record"] is not None
                                else None,
                                d["created_at"],
                                1 if d.get("replayed") else 0,
                                int(d.get("replay_attempts", 0)),
                            )
                            for d in dlq_records
                        ],
                    )

                self._conn.execute(
                    """
                    UPDATE file_checkpoints
                    SET committed_byte_offset = ?,
                        committed_line_no = ?,
                        completed = CASE WHEN ? THEN 1 ELSE completed END
                    WHERE file_idx = ?
                    """,
                    (end_byte_offset, end_line_no, 1 if file_completed else 0, file_idx),
                )

                self._conn.execute(
                    """
                    UPDATE job_progress
                    SET total_frames = total_frames + ?,
                        control_frames = control_frames + ?,
                        corrupt_frames = corrupt_frames + ?,
                        encoding_fallbacks = encoding_fallbacks + ?,
                        total_records = total_records + ?,
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records + ?,
                        part_seq = CASE WHEN ? IS NOT NULL THEN ? ELSE part_seq END,
                        state_seq = state_seq + 1,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (
                        int(stats_delta.get("total_frames", 0)),
                        int(stats_delta.get("control_frames", 0)),
                        int(stats_delta.get("corrupt_frames", 0)),
                        int(stats_delta.get("encoding_fallbacks", 0)),
                        int(raw_parsed_count),
                        len(unique_records),
                        int(dup_count),
                        len(dlq_records),
                        used_part_seq,
                        used_part_seq,
                        now,
                    ),
                )
                row = self._conn.execute("SELECT state_seq FROM job_progress WHERE id = 1").fetchone()
                self._conn.execute("COMMIT")
                if unique_records:
                    self._remember_hot([r["event_id"] for r in unique_records])
                return int(row["state_seq"]) if row else 1
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_progress(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM job_progress WHERE id = 1").fetchone()
            return dict(row) if row else {}

    def get_aggregates(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val "
                "FROM job_aggregates ORDER BY agg_key"
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                cnt = int(r["cnt"])
                s_val = round(float(r["sum_val"]), 6)
                out[r["agg_key"]] = {
                    "device_id": r["device_id"],
                    "metric": r["metric"],
                    "unit": r["unit"],
                    "count": cnt,
                    "min": float(r["min_val"]),
                    "max": float(r["max_val"]),
                    "sum": s_val,
                    "avg": round(s_val / cnt, 6) if cnt > 0 else 0.0,
                }
            return out

    def query_dlq(
        self,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses: list[str] = []
        params: list[Any] = []
        if error_code:
            clauses.append("error_code = ?")
            params.append(error_code)
        if stage:
            clauses.append("stage = ?")
            params.append(stage)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM dlq_items {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            rows = self._conn.execute(
                f"SELECT dlq_id, job_id, stage, error_code, error_message, source_file, source_offset, "
                f"raw_payload, raw_record_json, created_at, replayed, replay_attempts "
                f"FROM dlq_items {where_sql} ORDER BY seq_no LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return total, [self._row_to_dlq(r) for r in rows]

    def select_dlq_for_replay(
        self,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if error_code:
            clauses.append("error_code = ?")
            params.append(error_code)
        if stage:
            clauses.append("stage = ?")
            params.append(stage)
        if dlq_ids is not None:
            if not dlq_ids:
                return []
            placeholders = ",".join("?" for _ in dlq_ids)
            clauses.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT dlq_id, job_id, stage, error_code, error_message, source_file, source_offset, "
                f"raw_payload, raw_record_json, created_at, replayed, replay_attempts "
                f"FROM dlq_items {where_sql} ORDER BY seq_no",
                params,
            ).fetchall()
            return [self._row_to_dlq(r) for r in rows]

    def commit_replay(
        self,
        *,
        unique_records: list[dict[str, Any]],
        dup_resolved_count: int,
        resolved_dlq_ids: list[str],
        failed_updates: list[tuple[str, str, str]],
        used_part_seq: int | None,
    ) -> int:
        """原子提交死信重放结果（更新去重表、聚合、计数器与 dlq_items.replayed）。"""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if unique_records:
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO seen_events (event_id) VALUES (?)",
                        [(r["event_id"],) for r in unique_records],
                    )
                    agg_updates: dict[str, tuple[str, str, str, int, float, float, float]] = {}
                    for r in unique_records:
                        key = f"{r['device_id']}::{r['metric']}"
                        val = float(r["value"])
                        prev = agg_updates.get(key)
                        if prev is None:
                            agg_updates[key] = (r["device_id"], r["metric"], r["unit"], 1, val, val, val)
                        else:
                            agg_updates[key] = (
                                prev[0],
                                prev[1],
                                r["unit"] or prev[2],
                                prev[3] + 1,
                                min(prev[4], val),
                                max(prev[5], val),
                                prev[6] + val,
                            )
                    self._conn.executemany(
                        """
                        INSERT INTO job_aggregates (agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(agg_key) DO UPDATE SET
                            unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE job_aggregates.unit END,
                            cnt = job_aggregates.cnt + excluded.cnt,
                            min_val = MIN(job_aggregates.min_val, excluded.min_val),
                            max_val = MAX(job_aggregates.max_val, excluded.max_val),
                            sum_val = job_aggregates.sum_val + excluded.sum_val
                        """,
                        [(k, *v) for k, v in agg_updates.items()],
                    )

                if resolved_dlq_ids:
                    self._conn.executemany(
                        "UPDATE dlq_items SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        [(did,) for did in resolved_dlq_ids],
                    )

                if failed_updates:
                    self._conn.executemany(
                        "UPDATE dlq_items SET error_code = ?, error_message = ?, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        [(ec, em, did) for did, ec, em in failed_updates],
                    )

                total_resolved = len(resolved_dlq_ids)
                self._conn.execute(
                    """
                    UPDATE job_progress
                    SET valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records - ?,
                        part_seq = CASE WHEN ? IS NOT NULL THEN ? ELSE part_seq END,
                        state_seq = state_seq + 1,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (
                        len(unique_records),
                        int(dup_resolved_count),
                        total_resolved,
                        used_part_seq,
                        used_part_seq,
                        now,
                    ),
                )
                row = self._conn.execute("SELECT state_seq FROM job_progress WHERE id = 1").fetchone()
                self._conn.execute("COMMIT")
                if unique_records:
                    self._remember_hot([r["event_id"] for r in unique_records])
                return int(row["state_seq"]) if row else 1
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_dlq(row: sqlite3.Row) -> dict[str, Any]:
        raw_rec = None
        if row["raw_record_json"] is not None:
            try:
                raw_rec = json.loads(row["raw_record_json"])
            except Exception:
                raw_rec = None
        return {
            "dlq_id": row["dlq_id"],
            "job_id": row["job_id"],
            "stage": row["stage"],
            "error_code": row["error_code"],
            "error_message": row["error_message"],
            "source_file": row["source_file"],
            "source_offset": int(row["source_offset"]),
            "raw_payload": row["raw_payload"],
            "raw_record": raw_rec,
            "created_at": row["created_at"],
            "replayed": bool(row["replayed"]),
            "replay_attempts": int(row["replay_attempts"]),
        }


class HubStorage:
    """全局持久化管理（hub.db + per-job JobStore 缓存）。"""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = _connect(state_dir / "hub.db")
        self._job_stores: dict[str, JobStore] = {}
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL,
                    priority TEXT NOT NULL,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    idem_key TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, idem_key)
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at);
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('schema_version', '2')"
            )
            self._migrate_stage1_to_stage2_locked()

    def _migrate_stage1_to_stage2_locked(self) -> None:
        """原地无损迁移 Stage 1 老库到 Stage 2 多租户结构（不删库、不丢数据）。"""
        job_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "tenant_id" not in job_cols:
            self._conn.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")

        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status_created ON jobs(tenant_id, status, created_at)"
        )

        idem_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(idempotency_keys)").fetchall()}
        if "tenant_id" not in idem_cols:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    CREATE TABLE idempotency_keys_v2 (
                        tenant_id TEXT NOT NULL DEFAULT 'default',
                        idem_key TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        sources_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, idem_key)
                    )
                    """
                )
                self._conn.execute(
                    """
                    INSERT INTO idempotency_keys_v2 (tenant_id, idem_key, job_id, sources_json, created_at)
                    SELECT 'default', idem_key, job_id, sources_json, created_at FROM idempotency_keys
                    """
                )
                self._conn.execute("DROP TABLE idempotency_keys")
                self._conn.execute("ALTER TABLE idempotency_keys_v2 RENAME TO idempotency_keys")
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        self._conn.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '2')")

    def close(self) -> None:
        with self._lock:
            for js in self._job_stores.values():
                js.close()
            self._job_stores.clear()
            self._conn.close()

    def get_job_store(self, job_id: str) -> JobStore:
        with self._lock:
            js = self._job_stores.get(job_id)
            if js is None:
                js = JobStore(self.state_dir / "jobs" / job_id / "job.db")
                self._job_stores[job_id] = js
            return js

    def get_by_idempotency_key(self, tenant_id: str, idem_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT tenant_id, idem_key, job_id, sources_json FROM idempotency_keys WHERE tenant_id = ? AND idem_key = ?",
                (tenant_id, idem_key),
            ).fetchone()
            return dict(row) if row else None

    def get_job_meta(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def create_job(
        self,
        *,
        job_id: str,
        tenant_id: str,
        sources: list[str],
        max_concurrency: int,
        priority: str,
        idem_key: str | None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        sources_json = json.dumps(sources, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO jobs (job_id, tenant_id, status, sources_json, max_concurrency, priority, created_at, updated_at)
                    VALUES (?, ?, 'queued', ?, ?, ?, ?, ?)
                    """,
                    (job_id, tenant_id, sources_json, max_concurrency, priority, now, now),
                )
                if idem_key:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO idempotency_keys (tenant_id, idem_key, job_id, sources_json, created_at) VALUES (?, ?, ?, ?, ?)",
                        (tenant_id, idem_key, job_id, sources_json, now),
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        # 确保 job.db 初始化
        self.get_job_store(job_id)
        return self.build_job_dict(job_id) or {}

    def update_job_status(
        self,
        job_id: str,
        status: str,
        *,
        error_message: str | None = None,
        completed: bool = False,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            if completed:
                self._conn.execute(
                    "UPDATE jobs SET status = ?, error_message = ?, updated_at = ?, completed_at = ? WHERE job_id = ?",
                    (status, error_message, now, now, job_id),
                )
            else:
                self._conn.execute(
                    "UPDATE jobs SET status = ?, error_message = ?, updated_at = ? WHERE job_id = ?",
                    (status, error_message, now, job_id),
                )

    def list_unfinished_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_jobs(
        self,
        *,
        tenant_id: str = "default",
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses: list[str] = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        where_sql = "WHERE " + " AND ".join(clauses)
        with self._lock:
            total_row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM jobs {where_sql}", params).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            rows = self._conn.execute(
                f"SELECT job_id FROM jobs {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            jd = self.build_job_dict(r["job_id"])
            if jd is not None:
                items.append(jd)
        return total, items

    def count_jobs_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            counts = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                counts[r["status"]] = int(r["cnt"])
            return counts

    def build_job_dict(self, job_id: str, degraded_cache: bool = False) -> dict[str, Any] | None:
        meta = self.get_job_meta(job_id)
        if meta is None:
            return None
        js = self.get_job_store(job_id)
        prog = js.get_progress()
        updated_at = prog.get("updated_at") or meta["updated_at"]
        if meta["updated_at"] > updated_at:
            updated_at = meta["updated_at"]
        return {
            "job_id": meta["job_id"],
            "tenant_id": meta.get("tenant_id", "default"),
            "status": meta["status"],
            "sources": json.loads(meta["sources_json"]),
            "total_frames": int(prog.get("total_frames", 0)),
            "control_frames": int(prog.get("control_frames", 0)),
            "corrupt_frames": int(prog.get("corrupt_frames", 0)),
            "encoding_fallbacks": int(prog.get("encoding_fallbacks", 0)),
            "total_records": int(prog.get("total_records", 0)),
            "valid_records": int(prog.get("valid_records", 0)),
            "duplicate_records": int(prog.get("duplicate_records", 0)),
            "dlq_records": int(prog.get("dlq_records", 0)),
            "degraded_cache": degraded_cache,
            "created_at": meta["created_at"],
            "updated_at": updated_at,
            "completed_at": meta["completed_at"],
            "_state_seq": int(prog.get("state_seq", 1)),
        }

    def build_summary_dict(self, job_id: str, degraded_cache: bool = False) -> dict[str, Any] | None:
        meta = self.get_job_meta(job_id)
        if meta is None:
            return None
        js = self.get_job_store(job_id)
        prog = js.get_progress()
        total_rec = int(prog.get("total_records", 0))
        valid_rec = int(prog.get("valid_records", 0))
        dup_rec = int(prog.get("duplicate_records", 0))
        dlq_rec = int(prog.get("dlq_records", 0))
        return {
            "job_id": job_id,
            "status": meta["status"],
            "conservation": {
                "total_records": total_rec,
                "valid_records": valid_rec,
                "duplicate_records": dup_rec,
                "dlq_records": dlq_rec,
                "balanced": (total_rec == valid_rec + dup_rec + dlq_rec),
            },
            "aggregates": js.get_aggregates(),
            "degraded_cache": degraded_cache,
            "_state_seq": int(prog.get("state_seq", 1)),
        }
