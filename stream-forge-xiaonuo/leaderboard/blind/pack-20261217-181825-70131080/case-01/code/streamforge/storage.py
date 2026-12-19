# -*- coding: utf-8 -*-
"""持久化状态存储（SQLite WAL）：作业元数据、高基数去重、聚合、死信与断点续传。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_id(job_id: str, source_file: str, source_offset: int, error_code: str) -> str:
    raw = f"{job_id}|{source_file}|{source_offset}|{error_code}".encode("utf-8")
    return "dlq-" + hashlib.sha256(raw).hexdigest()[:20]


class StateStore:
    """线程安全的 SQLite 状态存储，支持跨进程重启的精确断点续传。"""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "hub.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA busy_timeout=15000;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL,
                    priority TEXT NOT NULL,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    replay_seq INTEGER NOT NULL DEFAULT 0,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS job_files (
                    job_id TEXT NOT NULL,
                    file_index INTEGER NOT NULL,
                    file_path TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    last_offset INTEGER NOT NULL DEFAULT -1,
                    next_batch_seq INTEGER NOT NULL DEFAULT 1,
                    done INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (job_id, file_index)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_events (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY (job_id, event_id)
                ) WITHOUT ROWID;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS aggregates (
                    job_id TEXT NOT NULL,
                    agg_key TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    cnt INTEGER NOT NULL,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL,
                    PRIMARY KEY (job_id, agg_key)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dlq_records (
                    dlq_id TEXT PRIMARY KEY,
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
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_dlq_job ON dlq_records(job_id, stage, error_code);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);")
            self._migrate_stage2(cur)

    def _migrate_stage2(self, cur: sqlite3.Cursor) -> None:
        """Stage 1 -> Stage 2 老库原地无损升级：增量补齐 tenant_id 与租户级幂等表。"""
        cols = {str(r["name"]) for r in cur.execute("PRAGMA table_info(jobs)").fetchall()}
        if "tenant_id" not in cols:
            cur.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default';")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status ON jobs(tenant_id, status, created_at);")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS job_idempotency (
                tenant_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                job_id TEXT NOT NULL,
                PRIMARY KEY (tenant_id, idempotency_key)
            ) WITHOUT ROWID;
            """
        )
        # 无损回填 Stage 1 历史幂等键（归属 default 租户）
        cur.execute(
            """
            INSERT OR IGNORE INTO job_idempotency (tenant_id, idempotency_key, job_id)
            SELECT tenant_id, idempotency_key, job_id
            FROM jobs
            WHERE idempotency_key IS NOT NULL
            """
        )

    # ---------------- Job CRUD & Idempotency ----------------

    def create_or_get_job(
        self,
        *,
        tenant_id: str = "default",
        job_id: str | None,
        idempotency_key: str | None,
        sources: list[str],
        max_concurrency: int,
        priority: str,
        expanded_files: list[tuple[str, str]],
    ) -> tuple[str, dict[str, Any]]:
        """原子创建或幂等复用作业（按 tenant_id 隔离）。
        返回 (outcome, job_dict): outcome in {"created", "existing", "conflict", "forbidden"}。
        """
        sources_json = json.dumps(sources, ensure_ascii=False)
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if idempotency_key:
                    idem_row = self._conn.execute(
                        "SELECT job_id FROM job_idempotency WHERE tenant_id = ? AND idempotency_key = ?",
                        (tenant_id, idempotency_key),
                    ).fetchone()
                    if idem_row is not None:
                        row = self._conn.execute(
                            "SELECT * FROM jobs WHERE job_id = ?",
                            (idem_row["job_id"],),
                        ).fetchone()
                        if row is not None:
                            if row["sources_json"] == sources_json and (job_id is None or row["job_id"] == job_id):
                                self._conn.execute("COMMIT")
                                return "existing", self._row_to_job(row)
                            self._conn.execute("ROLLBACK")
                            return "conflict", self._row_to_job(row)

                if job_id is not None:
                    row = self._conn.execute(
                        "SELECT * FROM jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    if row is not None:
                        if str(row["tenant_id"]) != tenant_id:
                            self._conn.execute("ROLLBACK")
                            return "forbidden", self._row_to_job(row)
                        if row["sources_json"] == sources_json:
                            self._conn.execute("COMMIT")
                            return "existing", self._row_to_job(row)
                        self._conn.execute("ROLLBACK")
                        return "conflict", self._row_to_job(row)
                else:
                    import uuid
                    job_id = f"job-{uuid.uuid4().hex[:12]}"

                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, tenant_id, idempotency_key, status, sources_json,
                        max_concurrency, priority, created_at, updated_at
                    ) VALUES (?, ?, NULL, 'queued', ?, ?, ?, ?, ?)
                    """,
                    (job_id, tenant_id, sources_json, max_concurrency, priority, now, now),
                )
                if idempotency_key:
                    self._conn.execute(
                        "INSERT INTO job_idempotency (tenant_id, idempotency_key, job_id) VALUES (?, ?, ?)",
                        (tenant_id, idempotency_key, job_id),
                    )
                for idx, (fpath, label) in enumerate(expanded_files):
                    self._conn.execute(
                        """
                        INSERT INTO job_files (job_id, file_index, file_path, source_file)
                        VALUES (?, ?, ?, ?)
                        """,
                        (job_id, idx, fpath, label),
                    )
                row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                self._conn.execute("COMMIT")
                return "created", self._row_to_job(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row is not None else None

    def get_job_owner_and_version(self, job_id: str) -> tuple[str, int] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT tenant_id, state_version FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            return str(row["tenant_id"]), int(row["state_version"])

    def get_job_version(self, job_id: str) -> int | None:
        with self._lock:
            row = self._conn.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return int(row["state_version"]) if row is not None else None

    def list_jobs(
        self,
        *,
        tenant_id: str = "default",
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        with self._lock:
            if status:
                total = self._conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE tenant_id = ? AND status = ?",
                    (tenant_id, status),
                ).fetchone()[0]
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? AND status = ? ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                    (tenant_id, status, limit, offset),
                ).fetchall()
            else:
                total = self._conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchone()[0]
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                    (tenant_id, limit, offset),
                ).fetchall()
            return int(total), [self._row_to_job(r) for r in rows]

    def list_incomplete_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at ASC"
            ).fetchall()
            return [self._row_to_job(r) for r in rows]

    def count_jobs_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
            return {str(r["status"]): int(r["c"]) for r in rows}

    def set_job_status(self, job_id: str, status: str, error_message: str | None = None) -> int:
        now = utc_now_iso()
        completed_at = now if status in ("completed", "failed") else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, error_message = COALESCE(?, error_message),
                        updated_at = ?, completed_at = COALESCE(?, completed_at),
                        state_version = state_version + 1
                    WHERE job_id = ?
                    """,
                    (status, error_message, now, completed_at, job_id),
                )
                ver = self._conn.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()[0]
                self._conn.execute("COMMIT")
                return int(ver)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_job_files(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_files WHERE job_id = ? ORDER BY file_index ASC",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------------- Batch Dedup & Checkpoint ----------------

    def filter_unseen_events(self, job_id: str, event_ids: list[str]) -> set[str]:
        """只读预检：返回当前数据库中已存在的 event_id 集合。"""
        if not event_ids:
            return set()
        existing: set[str] = set()
        with self._lock:
            for i in range(0, len(event_ids), 500):
                chunk = event_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT event_id FROM seen_events WHERE job_id = ? AND event_id IN ({placeholders})",
                    [job_id, *chunk],
                ).fetchall()
                for r in rows:
                    existing.add(str(r[0]))
        return existing

    def commit_batch(
        self,
        *,
        job_id: str,
        file_index: int,
        last_offset: int,
        next_batch_seq: int,
        file_done: bool,
        valid_records: list[dict[str, Any]],
        duplicate_count: int,
        dlq_items: list[dict[str, Any]],
        frame_stats_delta: dict[str, int],
    ) -> tuple[list[dict[str, Any]], int]:
        """原子提交一个批次的去重、聚合、死信与文件偏移。
        若并发文件 worker 间出现跨文件同批次 event_id 碰撞，此处通过 seen_events 主键仲裁，
        返回 (actually_inserted_records, new_state_version)。
        """
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                inserted_valid: list[dict[str, Any]] = []
                extra_dups = 0
                for rec in valid_records:
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO seen_events (job_id, event_id) VALUES (?, ?)",
                        (job_id, rec["event_id"]),
                    )
                    if cur.rowcount == 1:
                        inserted_valid.append(rec)
                    else:
                        extra_dups += 1

                # 更新聚合表
                for rec in inserted_valid:
                    agg_key = f"{rec['device_id']}::{rec['metric']}"
                    val = float(rec["value"])
                    self._conn.execute(
                        """
                        INSERT INTO aggregates (job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                        ON CONFLICT(job_id, agg_key) DO UPDATE SET
                            cnt = cnt + 1,
                            min_val = CASE WHEN excluded.min_val < min_val THEN excluded.min_val ELSE min_val END,
                            max_val = CASE WHEN excluded.max_val > max_val THEN excluded.max_val ELSE max_val END,
                            sum_val = sum_val + excluded.sum_val
                        """,
                        (job_id, agg_key, rec["device_id"], rec["metric"], rec["unit"], val, val, val),
                    )

                # 写入死信（幂等防重）
                inserted_dlq = 0
                for item in dlq_items:
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records (
                            dlq_id, job_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                        """,
                        (
                            item["dlq_id"],
                            job_id,
                            item["stage"],
                            item["error_code"],
                            item["error_message"],
                            item["source_file"],
                            int(item["source_offset"]),
                            item["raw_payload"],
                            json.dumps(item["raw_record"], ensure_ascii=False) if item.get("raw_record") is not None else None,
                            item["created_at"],
                        ),
                    )
                    if cur.rowcount == 1:
                        inserted_dlq += 1

                valid_delta = len(inserted_valid)
                dup_delta = duplicate_count + extra_dups
                total_delta = valid_delta + dup_delta + inserted_dlq

                self._conn.execute(
                    """
                    UPDATE jobs SET
                        total_frames = total_frames + ?,
                        control_frames = control_frames + ?,
                        corrupt_frames = corrupt_frames + ?,
                        encoding_fallbacks = encoding_fallbacks + ?,
                        total_records = total_records + ?,
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records + ?,
                        updated_at = ?,
                        state_version = state_version + 1
                    WHERE job_id = ?
                    """,
                    (
                        int(frame_stats_delta.get("total_frames", 0)),
                        int(frame_stats_delta.get("control_frames", 0)),
                        int(frame_stats_delta.get("corrupt_frames", 0)),
                        int(frame_stats_delta.get("encoding_fallbacks", 0)),
                        total_delta,
                        valid_delta,
                        dup_delta,
                        inserted_dlq,
                        now,
                        job_id,
                    ),
                )

                self._conn.execute(
                    """
                    UPDATE job_files
                    SET last_offset = ?, next_batch_seq = ?, done = ?
                    WHERE job_id = ? AND file_index = ?
                    """,
                    (last_offset, next_batch_seq, 1 if file_done else 0, job_id, file_index),
                )

                ver = self._conn.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()[0]
                self._conn.execute("COMMIT")
                return inserted_valid, int(ver)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # ---------------- Summary & DLQ ----------------

    def get_summary(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            aggs = self._conn.execute(
                "SELECT * FROM aggregates WHERE job_id = ? ORDER BY agg_key ASC",
                (job_id,),
            ).fetchall()
            agg_map: dict[str, Any] = {}
            for a in aggs:
                cnt = int(a["cnt"])
                s_val = float(a["sum_val"])
                agg_map[str(a["agg_key"])] = {
                    "device_id": str(a["device_id"]),
                    "metric": str(a["metric"]),
                    "unit": str(a["unit"]),
                    "count": cnt,
                    "min": round(float(a["min_val"]), 4),
                    "max": round(float(a["max_val"]), 4),
                    "sum": round(s_val, 4),
                    "avg": round(s_val / cnt, 4) if cnt > 0 else 0.0,
                }
            total = int(row["total_records"])
            valid = int(row["valid_records"])
            dup = int(row["duplicate_records"])
            dlq = int(row["dlq_records"])
            return {
                "job_id": str(row["job_id"]),
                "status": str(row["status"]),
                "conservation": {
                    "total_records": total,
                    "valid_records": valid,
                    "duplicate_records": dup,
                    "dlq_records": dlq,
                    "balanced": total == (valid + dup + dlq),
                },
                "aggregates": agg_map,
                "state_version": int(row["state_version"]),
            }

    def query_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses = ["job_id = ?"]
        params: list[Any] = [job_id]
        if error_code:
            clauses.append("error_code = ?")
            params.append(error_code)
        if stage:
            clauses.append("stage = ?")
            params.append(stage)
        if dlq_ids:
            placeholders = ",".join("?" for _ in dlq_ids)
            clauses.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)
        where_sql = " AND ".join(clauses)
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) FROM dlq_records WHERE {where_sql}", params).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records WHERE {where_sql} ORDER BY source_file ASC, source_offset ASC, dlq_id ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return int(total), [self._row_to_dlq(r) for r in rows]

    def allocate_replay_seq(self, job_id: str) -> int:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("UPDATE jobs SET replay_seq = replay_seq + 1 WHERE job_id = ?", (job_id,))
                seq = self._conn.execute("SELECT replay_seq FROM jobs WHERE job_id = ?", (job_id,)).fetchone()[0]
                self._conn.execute("COMMIT")
                return int(seq)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def apply_dlq_replay(
        self,
        *,
        job_id: str,
        resolved_items: list[tuple[str, dict[str, Any]]],
        still_failed_ids: list[str],
    ) -> tuple[list[dict[str, Any]], int, int]:
        """原子更新死信重放结果。返回 (newly_inserted_clean_records, duplicate_count, new_state_version)。"""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                inserted_valid: list[dict[str, Any]] = []
                dup_count = 0
                resolved_dlq_count = 0

                for dlq_id, rec in resolved_items:
                    # 再次检查 replayed 标志防止并发重放重复扣减
                    row = self._conn.execute(
                        "SELECT replayed FROM dlq_records WHERE dlq_id = ? AND job_id = ?",
                        (dlq_id, job_id),
                    ).fetchone()
                    if row is None or int(row["replayed"]) == 1:
                        continue
                    self._conn.execute(
                        "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (dlq_id,),
                    )
                    resolved_dlq_count += 1
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO seen_events (job_id, event_id) VALUES (?, ?)",
                        (job_id, rec["event_id"]),
                    )
                    if cur.rowcount == 1:
                        inserted_valid.append(rec)
                        agg_key = f"{rec['device_id']}::{rec['metric']}"
                        val = float(rec["value"])
                        self._conn.execute(
                            """
                            INSERT INTO aggregates (job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                            ON CONFLICT(job_id, agg_key) DO UPDATE SET
                                cnt = cnt + 1,
                                min_val = CASE WHEN excluded.min_val < min_val THEN excluded.min_val ELSE min_val END,
                                max_val = CASE WHEN excluded.max_val > max_val THEN excluded.max_val ELSE max_val END,
                                sum_val = sum_val + excluded.sum_val
                            """,
                            (job_id, agg_key, rec["device_id"], rec["metric"], rec["unit"], val, val, val),
                        )
                    else:
                        dup_count += 1

                for dlq_id in still_failed_ids:
                    self._conn.execute(
                        "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ? AND job_id = ? AND replayed = 0",
                        (dlq_id, job_id),
                    )

                if resolved_dlq_count > 0:
                    self._conn.execute(
                        """
                        UPDATE jobs SET
                            valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = dlq_records - ?,
                            updated_at = ?,
                            state_version = state_version + 1
                        WHERE job_id = ?
                        """,
                        (len(inserted_valid), dup_count, resolved_dlq_count, now, job_id),
                    )

                ver = self._conn.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()[0]
                self._conn.execute("COMMIT")
                return inserted_valid, dup_count, int(ver)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": str(row["job_id"]),
            "tenant_id": str(row["tenant_id"]),
            "status": str(row["status"]),
            "sources": json.loads(row["sources_json"]),
            "max_concurrency": int(row["max_concurrency"]),
            "priority": str(row["priority"]),
            "total_frames": int(row["total_frames"]),
            "control_frames": int(row["control_frames"]),
            "corrupt_frames": int(row["corrupt_frames"]),
            "encoding_fallbacks": int(row["encoding_fallbacks"]),
            "total_records": int(row["total_records"]),
            "valid_records": int(row["valid_records"]),
            "duplicate_records": int(row["duplicate_records"]),
            "dlq_records": int(row["dlq_records"]),
            "state_version": int(row["state_version"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "completed_at": row["completed_at"],
        }

    @staticmethod
    def _row_to_dlq(row: sqlite3.Row) -> dict[str, Any]:
        raw_rec = json.loads(row["raw_record_json"]) if row["raw_record_json"] else None
        return {
            "dlq_id": str(row["dlq_id"]),
            "job_id": str(row["job_id"]),
            "stage": str(row["stage"]),
            "error_code": str(row["error_code"]),
            "error_message": str(row["error_message"]),
            "source_file": str(row["source_file"]),
            "source_offset": int(row["source_offset"]),
            "raw_payload": str(row["raw_payload"]),
            "raw_record": raw_rec,
            "created_at": str(row["created_at"]),
            "replayed": bool(row["replayed"]),
            "replay_attempts": int(row["replay_attempts"]),
        }
