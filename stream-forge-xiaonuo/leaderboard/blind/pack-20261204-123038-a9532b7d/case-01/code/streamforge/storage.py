# -*- coding: utf-8 -*-
"""持久化状态存储（SQLite WAL · Stage 2）：多租户隔离、在线无损迁表、高基数去重与发件箱。"""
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


class StateStore:
    """线程安全的本地 SQLite WAL 状态引擎，支持从 Stage 1 老库原地无损在线升级至 Stage 2。"""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "hub_state.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_and_migrate_db()

    def _get_table_columns(self, table_name: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table_name});").fetchall()
        return {str(r["name"]) for r in rows}

    def _table_exists(self, table_name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def _init_and_migrate_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA cache_size=-8192;")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

            # 1. 创建基础结构（兼容全新库与已存在的 Stage 1 老库，严禁删表）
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
                    sources_fingerprint TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL,
                    priority TEXT NOT NULL,
                    bucket TEXT NOT NULL,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    idem_key TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    sources_fingerprint TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys_v2 (
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    idem_key TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    sources_fingerprint TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, idem_key)
                );

                CREATE TABLE IF NOT EXISTS file_checkpoints (
                    job_id TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    abs_path TEXT NOT NULL,
                    file_kind TEXT NOT NULL,
                    byte_offset INTEGER NOT NULL DEFAULT 0,
                    line_no INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, source_file)
                );

                CREATE TABLE IF NOT EXISTS seen_events (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY (job_id, event_id)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS job_aggregates (
                    job_id TEXT NOT NULL,
                    agg_key TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL,
                    PRIMARY KEY (job_id, agg_key)
                );

                CREATE TABLE IF NOT EXISTS dlq_records (
                    job_id TEXT NOT NULL,
                    dlq_id TEXT NOT NULL,
                    seq_order INTEGER PRIMARY KEY AUTOINCREMENT,
                    stage TEXT NOT NULL,
                    error_code TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    source_offset INTEGER NOT NULL,
                    raw_payload TEXT NOT NULL,
                    raw_record_json TEXT,
                    created_at TEXT NOT NULL,
                    replayed INTEGER NOT NULL DEFAULT 0,
                    replay_attempts INTEGER NOT NULL DEFAULT 0,
                    published INTEGER NOT NULL DEFAULT 0,
                    frame_tenant_id TEXT,
                    protocol_version INTEGER,
                    UNIQUE (job_id, dlq_id)
                );

                CREATE TABLE IF NOT EXISTS pending_uploads (
                    job_id TEXT NOT NULL,
                    object_key TEXT NOT NULL,
                    bucket TEXT NOT NULL,
                    body_bytes BLOB,
                    sha256_hex TEXT NOT NULL,
                    uploaded INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, object_key)
                );
                """
            )

            # 2. 原地无损增量升级 Stage 1 老表列与数据迁移
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                job_cols = self._get_table_columns("jobs")
                if "tenant_id" not in job_cols:
                    self._conn.execute(
                        "ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default';"
                    )

                dlq_cols = self._get_table_columns("dlq_records")
                if "frame_tenant_id" not in dlq_cols:
                    self._conn.execute("ALTER TABLE dlq_records ADD COLUMN frame_tenant_id TEXT;")
                if "protocol_version" not in dlq_cols:
                    self._conn.execute("ALTER TABLE dlq_records ADD COLUMN protocol_version INTEGER;")

                if self._table_exists("idempotency_keys"):
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO idempotency_keys_v2(
                            tenant_id, idem_key, job_id, sources_fingerprint, created_at
                        )
                        SELECT 'default', idem_key, job_id, sources_fingerprint, created_at
                        FROM idempotency_keys;
                        """
                    )

                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '2');"
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

            # 3. 索引补齐
            self._conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_jobs_status_created
                    ON jobs(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status
                    ON jobs(tenant_id, status, created_at);
                CREATE INDEX IF NOT EXISTS idx_dlq_job_filter
                    ON dlq_records(job_id, error_code, stage, seq_order);
                CREATE INDEX IF NOT EXISTS idx_dlq_unpublished
                    ON dlq_records(job_id, published);
                CREATE INDEX IF NOT EXISTS idx_pending_uploads_job
                    ON pending_uploads(job_id, uploaded);
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_job_dict(row: sqlite3.Row, degraded_cache: bool = False) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "tenant_id": row["tenant_id"] if "tenant_id" in row.keys() else "default",
            "status": row["status"],
            "sources": json.loads(row["sources_json"]),
            "max_concurrency": row["max_concurrency"],
            "priority": row["priority"],
            "total_frames": row["total_frames"],
            "control_frames": row["control_frames"],
            "corrupt_frames": row["corrupt_frames"],
            "encoding_fallbacks": row["encoding_fallbacks"],
            "total_records": row["total_records"],
            "valid_records": row["valid_records"],
            "duplicate_records": row["duplicate_records"],
            "dlq_records": row["dlq_records"],
            "degraded_cache": degraded_cache,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def check_existing_submission(
        self,
        tenant_id: str,
        requested_job_id: str | None,
        idem_key: str | None,
        sources_fingerprint: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """按 (tenant_id, idem_key) 与全局唯一 job_id 校验幂等与越权冲突。

        返回:
          - ("none", None): 全新提交
          - ("idempotent", job_dict): 同租户幂等命中 -> 200
          - ("conflict", None): 同租户源冲突 -> 409
          - ("forbidden_tenant", None): 请求的 job_id 已被其他租户占用 -> 403
        """
        with self._lock:
            if idem_key:
                idem_row = self._conn.execute(
                    """
                    SELECT job_id, sources_fingerprint
                    FROM idempotency_keys_v2
                    WHERE tenant_id = ? AND idem_key = ?
                    """,
                    (tenant_id, idem_key),
                ).fetchone()
                if idem_row is not None:
                    if idem_row["sources_fingerprint"] != sources_fingerprint:
                        return "conflict", None
                    if requested_job_id and requested_job_id != idem_row["job_id"]:
                        return "conflict", None
                    job_row = self._conn.execute(
                        "SELECT * FROM jobs WHERE job_id = ? AND tenant_id = ?",
                        (idem_row["job_id"], tenant_id),
                    ).fetchone()
                    if job_row is not None:
                        return "idempotent", self._row_to_job_dict(job_row)

            if requested_job_id:
                job_row = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (requested_job_id,),
                ).fetchone()
                if job_row is not None:
                    if str(job_row["tenant_id"]) != tenant_id:
                        return "forbidden_tenant", None
                    if job_row["sources_fingerprint"] != sources_fingerprint:
                        return "conflict", None
                    return "idempotent", self._row_to_job_dict(job_row)

            return "none", None

    def create_job_atomic(
        self,
        tenant_id: str,
        job_id: str,
        sources: list[str],
        sources_fingerprint: str,
        max_concurrency: int,
        priority: str,
        bucket: str,
        idem_key: str | None,
    ) -> tuple[str, dict[str, Any] | None]:
        """在单个 IMMEDIATE 事务中完成租户幂等复检与新作业入库。"""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                status_kind, existing = self.check_existing_submission(
                    tenant_id, job_id, idem_key, sources_fingerprint
                )
                if status_kind != "none":
                    if status_kind == "idempotent" and idem_key and existing is not None:
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO idempotency_keys_v2(
                                tenant_id, idem_key, job_id, sources_fingerprint, created_at
                            ) VALUES (?, ?, ?, ?, ?)
                            """,
                            (tenant_id, idem_key, existing["job_id"], sources_fingerprint, now),
                        )
                    self._conn.execute("COMMIT;")
                    return status_kind, existing

                self._conn.execute(
                    """
                    INSERT INTO jobs(
                        job_id, tenant_id, status, sources_json, sources_fingerprint,
                        max_concurrency, priority, bucket,
                        created_at, updated_at, state_version
                    ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        job_id,
                        tenant_id,
                        json.dumps(sources),
                        sources_fingerprint,
                        max_concurrency,
                        priority,
                        bucket,
                        now,
                        now,
                    ),
                )
                if idem_key:
                    self._conn.execute(
                        """
                        INSERT INTO idempotency_keys_v2(
                            tenant_id, idem_key, job_id, sources_fingerprint, created_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (tenant_id, idem_key, job_id, sources_fingerprint, now),
                    )
                row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                self._conn.execute("COMMIT;")
                return "created", self._row_to_job_dict(row)
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def get_job_meta(self, job_id: str) -> tuple[int, str, str, str] | None:
        """返回 (state_version, bucket, tenant_id, priority)；作业不存在返回 None。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT state_version, bucket, tenant_id, priority FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            return (
                int(row["state_version"]),
                str(row["bucket"]),
                str(row["tenant_id"]),
                str(row["priority"]),
            )

    def get_job_version(self, job_id: str) -> tuple[int, str] | None:
        meta = self.get_job_meta(job_id)
        if meta is None:
            return None
        return meta[0], meta[1]

    def get_job_with_version(self, job_id: str) -> tuple[dict[str, Any], int] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            return self._row_to_job_dict(row), int(row["state_version"])

    def get_summary_with_version(self, job_id: str) -> tuple[dict[str, Any], int] | None:
        with self._lock:
            jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if jrow is None:
                return None
            ver = int(jrow["state_version"])
            agg_rows = self._conn.execute(
                "SELECT * FROM job_aggregates WHERE job_id = ? ORDER BY agg_key ASC",
                (job_id,),
            ).fetchall()

        total_rec = int(jrow["total_records"])
        valid_rec = int(jrow["valid_records"])
        dup_rec = int(jrow["duplicate_records"])
        dlq_rec = int(jrow["dlq_records"])
        aggregates: dict[str, Any] = {}
        for r in agg_rows:
            cnt = int(r["count"])
            sum_v = round(float(r["sum_val"]), 4)
            avg_v = round(float(r["sum_val"]) / cnt, 4) if cnt > 0 else 0.0
            aggregates[r["agg_key"]] = {
                "device_id": r["device_id"],
                "metric": r["metric"],
                "unit": r["unit"],
                "count": cnt,
                "min": round(float(r["min_val"]), 4),
                "max": round(float(r["max_val"]), 4),
                "sum": sum_v,
                "avg": avg_v,
            }

        summary = {
            "job_id": job_id,
            "tenant_id": str(jrow["tenant_id"]),
            "status": jrow["status"],
            "conservation": {
                "total_records": total_rec,
                "valid_records": valid_rec,
                "duplicate_records": dup_rec,
                "dlq_records": dlq_rec,
                "balanced": total_rec == (valid_rec + dup_rec + dlq_rec),
            },
            "aggregates": aggregates,
            "degraded_cache": False,
        }
        return summary, ver

    def list_jobs(
        self,
        tenant_id: str = "default",
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            if status:
                total = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM jobs WHERE tenant_id = ? AND status = ?",
                    (tenant_id, status),
                ).fetchone()["c"]
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE tenant_id = ? AND status = ?
                    ORDER BY created_at DESC, job_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (tenant_id, status, limit, offset),
                ).fetchall()
            else:
                total = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM jobs WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchone()["c"]
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE tenant_id = ?
                    ORDER BY created_at DESC, job_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (tenant_id, limit, offset),
                ).fetchall()

        return {
            "tenant_id": tenant_id,
            "total": int(total),
            "offset": offset,
            "limit": limit,
            "items": [self._row_to_job_dict(r) for r in rows],
        }

    def get_job_counts_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"
            ).fetchall()
        counts = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
        for r in rows:
            counts[r["status"]] = int(r["c"])
        return counts

    def list_unfinished_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('queued', 'running')
                ORDER BY
                    CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END ASC,
                    created_at ASC
                """
            ).fetchall()
        return [self._row_to_job_dict(r) for r in rows]

    def set_job_status(self, job_id: str, status: str, error_message: str | None = None) -> None:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        error_message = COALESCE(?, error_message),
                        updated_at = ?,
                        completed_at = COALESCE(?, completed_at),
                        state_version = state_version + 1
                    WHERE job_id = ?
                    """,
                    (status, error_message, now, completed_at, job_id),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def init_or_get_checkpoints(
        self,
        job_id: str,
        expanded_files: list[tuple[Path, str, str]],
    ) -> list[dict[str, Any]]:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for abs_path, source_label, kind in expanded_files:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO file_checkpoints(
                            job_id, source_file, abs_path, file_kind, byte_offset, line_no, completed, updated_at
                        ) VALUES (?, ?, ?, ?, 0, 0, 0, ?)
                        """,
                        (job_id, source_label, str(abs_path), kind, now),
                    )
                rows = self._conn.execute(
                    """
                    SELECT * FROM file_checkpoints
                    WHERE job_id = ?
                    ORDER BY source_file ASC
                    """,
                    (job_id,),
                ).fetchall()
                self._conn.execute("COMMIT;")
                return [dict(r) for r in rows]
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def commit_pipeline_batch(
        self,
        job_id: str,
        bucket: str,
        source_file: str,
        next_offset: int,
        next_line: int,
        file_completed: bool,
        delta_stats: dict[str, int],
        cleaned_candidates: list[dict[str, Any]],
        dlq_candidates: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """单事务提交：幂等去重、聚合累加、DLQ 入库、洁净分片入发件箱、推进文件检查点。"""
        now = utc_now_iso()
        clean_to_emit: list[str] = []
        agg_updates: dict[str, tuple[str, str, str, int, float, float, float]] = {}
        valid_added = 0
        dup_added = 0
        dlq_added = 0
        dlq_to_publish: list[dict[str, Any]] = []
        upload_task: dict[str, Any] | None = None

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for norm in cleaned_candidates:
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO seen_events(job_id, event_id) VALUES (?, ?)",
                        (job_id, norm["event_id"]),
                    )
                    if cur.rowcount == 1:
                        valid_added += 1
                        clean_to_emit.append(json.dumps(norm, ensure_ascii=False))
                        dev = norm["device_id"]
                        met = norm["metric"]
                        unit = norm["unit"]
                        val = float(norm["value"])
                        agg_key = f"{dev}::{met}"
                        prev = agg_updates.get(agg_key)
                        if prev is None:
                            agg_updates[agg_key] = (dev, met, unit, 1, val, val, val)
                        else:
                            _, _, p_unit, c, mn, mx, sm = prev
                            agg_updates[agg_key] = (
                                dev,
                                met,
                                unit or p_unit,
                                c + 1,
                                min(mn, val),
                                max(mx, val),
                                sm + val,
                            )
                    else:
                        dup_added += 1

                for agg_key, (dev, met, unit, c, mn, mx, sm) in agg_updates.items():
                    self._conn.execute(
                        """
                        INSERT INTO job_aggregates(job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id, agg_key) DO UPDATE SET
                            unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE job_aggregates.unit END,
                            count = job_aggregates.count + excluded.count,
                            min_val = MIN(job_aggregates.min_val, excluded.min_val),
                            max_val = MAX(job_aggregates.max_val, excluded.max_val),
                            sum_val = job_aggregates.sum_val + excluded.sum_val
                        """,
                        (job_id, agg_key, dev, met, unit, c, mn, mx, sm),
                    )

                for d in dlq_candidates:
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records(
                            job_id, dlq_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, published,
                            frame_tenant_id, protocol_version
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)
                        """,
                        (
                            job_id,
                            d["dlq_id"],
                            d["stage"],
                            d["error_code"],
                            d["error_message"],
                            d["source_file"],
                            d["source_offset"],
                            d["raw_payload"],
                            json.dumps(d["raw_record"], ensure_ascii=False)
                            if d["raw_record"] is not None
                            else None,
                            d["created_at"],
                            d.get("frame_tenant_id"),
                            d.get("protocol_version"),
                        ),
                    )
                    if cur.rowcount == 1:
                        dlq_added += 1
                        pub_copy = {k: v for k, v in d.items() if k not in ("frame_tenant_id", "protocol_version")}
                        dlq_to_publish.append(pub_copy)

                if clean_to_emit:
                    seq_row = self._conn.execute(
                        "SELECT next_part_seq FROM jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    part_seq = int(seq_row["next_part_seq"])
                    self._conn.execute(
                        "UPDATE jobs SET next_part_seq = next_part_seq + 1 WHERE job_id = ?",
                        (job_id,),
                    )
                    object_key = f"jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
                    body_bytes = ("\n".join(clean_to_emit) + "\n").encode("utf-8")
                    sha256_hex = hashlib.sha256(body_bytes).hexdigest()
                    self._conn.execute(
                        """
                        INSERT INTO pending_uploads(job_id, object_key, bucket, body_bytes, sha256_hex, uploaded, created_at)
                        VALUES (?, ?, ?, ?, ?, 0, ?)
                        """,
                        (job_id, object_key, bucket, body_bytes, sha256_hex, now),
                    )
                    upload_task = {
                        "job_id": job_id,
                        "bucket": bucket,
                        "object_key": object_key,
                        "body_bytes": body_bytes,
                        "sha256_hex": sha256_hex,
                    }

                total_added = valid_added + dup_added + dlq_added
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET total_frames = total_frames + ?,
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
                        delta_stats.get("total_frames", 0),
                        delta_stats.get("control_frames", 0),
                        delta_stats.get("corrupt_frames", 0),
                        delta_stats.get("encoding_fallbacks", 0),
                        total_added,
                        valid_added,
                        dup_added,
                        dlq_added,
                        now,
                        job_id,
                    ),
                )

                self._conn.execute(
                    """
                    UPDATE file_checkpoints
                    SET byte_offset = ?,
                        line_no = ?,
                        completed = ?,
                        updated_at = ?
                    WHERE job_id = ? AND source_file = ?
                    """,
                    (
                        next_offset,
                        next_line,
                        1 if file_completed else 0,
                        now,
                        job_id,
                        source_file,
                    ),
                )

                self._conn.execute("COMMIT;")
                return upload_task, dlq_to_publish
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def get_pending_uploads(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT job_id, bucket, object_key, body_bytes, sha256_hex
                FROM pending_uploads
                WHERE job_id = ? AND uploaded = 0
                ORDER BY object_key ASC
                """,
                (job_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_upload_done(self, job_id: str, object_key: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE pending_uploads
                SET uploaded = 1, body_bytes = NULL
                WHERE job_id = ? AND object_key = ?
                """,
                (job_id, object_key),
            )

    def get_unpublished_dlq(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM dlq_records
                WHERE job_id = ? AND published = 0
                ORDER BY seq_order ASC
                """,
                (job_id,),
            ).fetchall()
        return [self._row_to_dlq_dict(r, include_internal=False) for r in rows]

    def mark_dlq_published(self, job_id: str, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.executemany(
                    "UPDATE dlq_records SET published = 1 WHERE job_id = ? AND dlq_id = ?",
                    [(job_id, did) for did in dlq_ids],
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _row_to_dlq_dict(row: sqlite3.Row, include_internal: bool = False) -> dict[str, Any]:
        raw_rec_json = row["raw_record_json"]
        out: dict[str, Any] = {
            "dlq_id": row["dlq_id"],
            "job_id": row["job_id"],
            "stage": row["stage"],
            "error_code": row["error_code"],
            "error_message": row["error_message"],
            "source_file": row["source_file"],
            "source_offset": int(row["source_offset"]),
            "raw_payload": row["raw_payload"],
            "raw_record": json.loads(raw_rec_json) if raw_rec_json is not None else None,
            "created_at": row["created_at"],
            "replayed": bool(row["replayed"]),
            "replay_attempts": int(row["replay_attempts"]),
        }
        if include_internal:
            keys = row.keys()
            out["frame_tenant_id"] = row["frame_tenant_id"] if "frame_tenant_id" in keys else None
            out["protocol_version"] = row["protocol_version"] if "protocol_version" in keys else None
        return out

    def query_dlq(
        self,
        job_id: str,
        error_code: str | None = None,
        stage: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any] | None:
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if exists is None:
                return None

            clauses = ["job_id = ?"]
            params: list[Any] = [job_id]
            if error_code:
                clauses.append("error_code = ?")
                params.append(error_code)
            if stage:
                clauses.append("stage = ?")
                params.append(stage)
            where_sql = " AND ".join(clauses)

            total = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM dlq_records WHERE {where_sql}",
                params,
            ).fetchone()["c"]
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records WHERE {where_sql} ORDER BY seq_order ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()

        return {
            "job_id": job_id,
            "total": int(total),
            "offset": offset,
            "limit": limit,
            "items": [self._row_to_dlq_dict(r, include_internal=False) for r in rows],
        }

    def select_dlq_for_replay(
        self,
        job_id: str,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
    ) -> list[dict[str, Any]] | None:
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if exists is None:
                return None

            clauses = ["job_id = ?"]
            params: list[Any] = [job_id]
            if error_code:
                clauses.append("error_code = ?")
                params.append(error_code)
            if stage:
                clauses.append("stage = ?")
                params.append(stage)
            if dlq_ids is not None:
                if len(dlq_ids) == 0:
                    return []
                placeholders = ",".join("?" for _ in dlq_ids)
                clauses.append(f"dlq_id IN ({placeholders})")
                params.extend(dlq_ids)

            where_sql = " AND ".join(clauses)
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records WHERE {where_sql} ORDER BY seq_order ASC",
                params,
            ).fetchall()
        return [self._row_to_dlq_dict(r, include_internal=True) for r in rows]

    def apply_dlq_replay_atomic(
        self,
        job_id: str,
        bucket: str,
        resolved_items: list[tuple[str, dict[str, Any]]],
        failed_dlq_ids: list[str],
    ) -> tuple[dict[str, Any] | None, int]:
        """在单个 IMMEDIATE 事务中应用死信重放结果并维护账目守恒。"""
        now = utc_now_iso()
        clean_lines: list[str] = []
        valid_added = 0
        dup_added = 0
        actually_resolved = 0
        upload_task: dict[str, Any] | None = None

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for dlq_id, norm in resolved_items:
                    row = self._conn.execute(
                        "SELECT replayed FROM dlq_records WHERE job_id = ? AND dlq_id = ?",
                        (job_id, dlq_id),
                    ).fetchone()
                    if row is None or int(row["replayed"]) == 1:
                        continue

                    actually_resolved += 1
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO seen_events(job_id, event_id) VALUES (?, ?)",
                        (job_id, norm["event_id"]),
                    )
                    if cur.rowcount == 1:
                        valid_added += 1
                        clean_lines.append(json.dumps(norm, ensure_ascii=False))
                        dev = norm["device_id"]
                        met = norm["metric"]
                        unit = norm["unit"]
                        val = float(norm["value"])
                        agg_key = f"{dev}::{met}"
                        self._conn.execute(
                            """
                            INSERT INTO job_aggregates(job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                            ON CONFLICT(job_id, agg_key) DO UPDATE SET
                                unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE job_aggregates.unit END,
                                count = job_aggregates.count + 1,
                                min_val = MIN(job_aggregates.min_val, excluded.min_val),
                                max_val = MAX(job_aggregates.max_val, excluded.max_val),
                                sum_val = job_aggregates.sum_val + excluded.sum_val
                            """,
                            (job_id, agg_key, dev, met, unit, val, val, val),
                        )
                    else:
                        dup_added += 1

                    self._conn.execute(
                        """
                        UPDATE dlq_records
                        SET replayed = 1, replay_attempts = replay_attempts + 1
                        WHERE job_id = ? AND dlq_id = ?
                        """,
                        (job_id, dlq_id),
                    )

                for dlq_id in failed_dlq_ids:
                    self._conn.execute(
                        """
                        UPDATE dlq_records
                        SET replay_attempts = replay_attempts + 1
                        WHERE job_id = ? AND dlq_id = ? AND replayed = 0
                        """,
                        (job_id, dlq_id),
                    )

                if clean_lines:
                    seq_row = self._conn.execute(
                        "SELECT next_part_seq FROM jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    part_seq = int(seq_row["next_part_seq"])
                    self._conn.execute(
                        "UPDATE jobs SET next_part_seq = next_part_seq + 1 WHERE job_id = ?",
                        (job_id,),
                    )
                    object_key = f"jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
                    body_bytes = ("\n".join(clean_lines) + "\n").encode("utf-8")
                    sha256_hex = hashlib.sha256(body_bytes).hexdigest()
                    self._conn.execute(
                        """
                        INSERT INTO pending_uploads(job_id, object_key, bucket, body_bytes, sha256_hex, uploaded, created_at)
                        VALUES (?, ?, ?, ?, ?, 0, ?)
                        """,
                        (job_id, object_key, bucket, body_bytes, sha256_hex, now),
                    )
                    upload_task = {
                        "job_id": job_id,
                        "bucket": bucket,
                        "object_key": object_key,
                        "body_bytes": body_bytes,
                        "sha256_hex": sha256_hex,
                    }

                if actually_resolved > 0 or failed_dlq_ids:
                    self._conn.execute(
                        """
                        UPDATE jobs
                        SET valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = dlq_records - ?,
                            updated_at = ?,
                            state_version = state_version + 1
                        WHERE job_id = ?
                        """,
                        (valid_added, dup_added, actually_resolved, now, job_id),
                    )

                self._conn.execute("COMMIT;")
                return upload_task, actually_resolved
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
