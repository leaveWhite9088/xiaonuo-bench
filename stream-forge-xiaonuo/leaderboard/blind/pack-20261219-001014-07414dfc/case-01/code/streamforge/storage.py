# -*- coding: utf-8 -*-
"""持久化状态存储（SQLite WAL 模式）：作业、幂等键、去重集合、聚合、死信、检查点与分片意图。"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from streamforge.pipeline import utc_now_iso


class JobConflictError(Exception):
    def __init__(self, message: str):
        super().__init__(message)


class TenantForbiddenError(Exception):
    def __init__(self, message: str):
        super().__init__(message)


class StateStore:
    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "streamforge.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=FULL;")
            cur.execute("PRAGMA busy_timeout=15000;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    idempotency_key TEXT,
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    sources_norm TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL DEFAULT 4,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    degraded_cache INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    UNIQUE (tenant_id, idempotency_key)
                );

                CREATE TABLE IF NOT EXISTS dedup (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY (job_id, event_id)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS dedup_claims (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    batch_index INTEGER NOT NULL,
                    PRIMARY KEY (job_id, event_id)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS aggregates (
                    job_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL DEFAULT '',
                    count INTEGER NOT NULL DEFAULT 0,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL,
                    PRIMARY KEY (job_id, device_id, metric)
                ) WITHOUT ROWID;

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
                    replay_attempts INTEGER NOT NULL DEFAULT 0,
                    broker_published INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_dlq_job ON dlq_records(job_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_dlq_job_filter ON dlq_records(job_id, error_code, stage);

                CREATE TABLE IF NOT EXISTS file_progress (
                    job_id TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    abs_path TEXT NOT NULL,
                    committed_batches INTEGER NOT NULL DEFAULT 0,
                    committed_records INTEGER NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL DEFAULT 0,
                    frame_stats_done INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (job_id, source_file)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS batch_intents (
                    job_id TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    batch_index INTEGER NOT NULL,
                    part_key TEXT NOT NULL,
                    part_seq INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    PRIMARY KEY (job_id, source_file, batch_index)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS replay_parts (
                    job_id TEXT NOT NULL,
                    replay_key TEXT PRIMARY KEY,
                    part_key TEXT NOT NULL,
                    part_seq INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending'
                );
                """
            )
            self._migrate_stage1_to_stage2()

    def _migrate_stage1_to_stage2(self) -> None:
        """原地无损升级 Stage 1 老库至 Stage 2 多租户 schema（绝不删库、不丢历史记录）。"""
        cur = self._conn.cursor()
        cols = {
            row["name"]
            for row in cur.execute("PRAGMA table_info(jobs)").fetchall()
        }
        table_sql_row = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
        table_sql = str(table_sql_row["sql"]) if table_sql_row and table_sql_row["sql"] else ""

        needs_tenant_col = "tenant_id" not in cols
        needs_idem_composite = "idempotency_key TEXT UNIQUE" in table_sql

        if needs_tenant_col or needs_idem_composite:
            cur.execute("BEGIN IMMEDIATE")
            try:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs_v2 (
                        job_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL DEFAULT 'default',
                        idempotency_key TEXT,
                        status TEXT NOT NULL,
                        sources_json TEXT NOT NULL,
                        sources_norm TEXT NOT NULL,
                        max_concurrency INTEGER NOT NULL DEFAULT 4,
                        priority TEXT NOT NULL DEFAULT 'normal',
                        total_frames INTEGER NOT NULL DEFAULT 0,
                        control_frames INTEGER NOT NULL DEFAULT 0,
                        corrupt_frames INTEGER NOT NULL DEFAULT 0,
                        encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                        total_records INTEGER NOT NULL DEFAULT 0,
                        valid_records INTEGER NOT NULL DEFAULT 0,
                        duplicate_records INTEGER NOT NULL DEFAULT 0,
                        dlq_records INTEGER NOT NULL DEFAULT 0,
                        degraded_cache INTEGER NOT NULL DEFAULT 0,
                        error_message TEXT,
                        next_part_seq INTEGER NOT NULL DEFAULT 1,
                        version INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        completed_at TEXT,
                        UNIQUE (tenant_id, idempotency_key)
                    )
                    """
                )
                tenant_expr = "COALESCE(NULLIF(tenant_id, ''), 'default')" if not needs_tenant_col else "'default'"
                cur.execute(
                    f"""
                    INSERT INTO jobs_v2 (
                        job_id, tenant_id, idempotency_key, status, sources_json, sources_norm,
                        max_concurrency, priority, total_frames, control_frames, corrupt_frames,
                        encoding_fallbacks, total_records, valid_records, duplicate_records,
                        dlq_records, degraded_cache, error_message, next_part_seq, version,
                        created_at, updated_at, completed_at
                    )
                    SELECT
                        job_id, {tenant_expr}, idempotency_key, status, sources_json, sources_norm,
                        max_concurrency, priority, total_frames, control_frames, corrupt_frames,
                        encoding_fallbacks, total_records, valid_records, duplicate_records,
                        dlq_records, degraded_cache, error_message, next_part_seq, version,
                        created_at, updated_at, completed_at
                    FROM jobs
                    """
                )
                cur.execute("DROP TABLE jobs")
                cur.execute("ALTER TABLE jobs_v2 RENAME TO jobs")
                cur.execute("COMMIT")
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise

        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs(tenant_id, status, created_at)")

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        tenant_id = "default"
        if "tenant_id" in row.keys() and row["tenant_id"]:
            tenant_id = str(row["tenant_id"])
        return {
            "job_id": row["job_id"],
            "tenant_id": tenant_id,
            "idempotency_key": row["idempotency_key"],
            "status": row["status"],
            "sources": json.loads(row["sources_json"]),
            "total_frames": row["total_frames"],
            "control_frames": row["control_frames"],
            "corrupt_frames": row["corrupt_frames"],
            "encoding_fallbacks": row["encoding_fallbacks"],
            "total_records": row["total_records"],
            "valid_records": row["valid_records"],
            "duplicate_records": row["duplicate_records"],
            "dlq_records": row["dlq_records"],
            "degraded_cache": bool(row["degraded_cache"]),
            "error_message": row["error_message"],
            "version": row["version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
            "max_concurrency": row["max_concurrency"],
            "priority": row["priority"],
        }

    def create_or_get_job(
        self,
        *,
        job_id: str,
        tenant_id: str = "default",
        idempotency_key: str | None,
        sources: list[str],
        sources_norm: str,
        max_concurrency: int,
        priority: str,
    ) -> tuple[dict[str, Any], bool]:
        """原子创建或返回幂等作业（按租户隔离）。

        返回 (job_dict, created)。若跨租户占用 job_id 抛出 TenantForbiddenError；
        若同租户冲突抛出 JobConflictError。
        """
        now = utc_now_iso()
        sources_json = json.dumps(sources, ensure_ascii=False)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                if idempotency_key:
                    row_idem = cur.execute(
                        "SELECT * FROM jobs WHERE tenant_id = ? AND idempotency_key = ?",
                        (tenant_id, idempotency_key),
                    ).fetchone()
                    if row_idem is not None:
                        if row_idem["sources_norm"] != sources_norm:
                            cur.execute("ROLLBACK")
                            raise JobConflictError(
                                f"Idempotency-Key '{idempotency_key}' 已绑定不同 sources"
                            )
                        cur.execute("COMMIT")
                        return self._row_to_job(row_idem), False

                row_id = cur.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if row_id is not None:
                    existing_tenant = str(row_id["tenant_id"] or "default")
                    if existing_tenant != tenant_id:
                        cur.execute("ROLLBACK")
                        raise TenantForbiddenError(f"job_id '{job_id}' 已被其他租户占用")
                    if row_id["sources_norm"] != sources_norm:
                        cur.execute("ROLLBACK")
                        raise JobConflictError(f"job_id '{job_id}' 已存在且 sources 不一致")
                    cur.execute("COMMIT")
                    return self._row_to_job(row_id), False

                cur.execute(
                    """
                    INSERT INTO jobs (
                        job_id, tenant_id, idempotency_key, status, sources_json, sources_norm,
                        max_concurrency, priority, created_at, updated_at
                    ) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        tenant_id,
                        idempotency_key,
                        sources_json,
                        sources_norm,
                        max_concurrency,
                        priority,
                        now,
                        now,
                    ),
                )
                row = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                cur.execute("COMMIT")
                return self._row_to_job(row), True
            except (JobConflictError, TenantForbiddenError):
                raise
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def get_job_by_tenant_and_idem(self, tenant_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE tenant_id = ? AND idempotency_key = ?",
                (tenant_id, idempotency_key),
            ).fetchone()
            return self._row_to_job(row) if row else None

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
                    "SELECT COUNT(*) FROM jobs WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchone()[0]
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE tenant_id = ?
                    ORDER BY created_at DESC, job_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (tenant_id, limit, offset),
                ).fetchall()
            return int(total), [self._row_to_job(r) for r in rows]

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
            return [self._row_to_job(r) for r in rows]

    def get_job_counts_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"
            ).fetchall()
            out = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                out[r["status"]] = int(r["c"])
            return out

    def set_job_status(self, job_id: str, status: str, error_message: str | None = None) -> int:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            if completed_at is not None:
                cur.execute(
                    """
                    UPDATE jobs SET status = ?, error_message = ?, updated_at = ?,
                        completed_at = COALESCE(completed_at, ?), version = version + 1
                    WHERE job_id = ?
                    """,
                    (status, error_message, now, completed_at, job_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE jobs SET status = ?, error_message = ?, updated_at = ?, version = version + 1
                    WHERE job_id = ?
                    """,
                    (status, error_message, now, job_id),
                )
            row = cur.execute("SELECT version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            cur.execute("COMMIT")
            return int(row["version"]) if row else 0

    def ensure_file_progress(self, job_id: str, files: list[tuple[str, str]]) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            for abs_path, label in files:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO file_progress (job_id, source_file, abs_path)
                    VALUES (?, ?, ?)
                    """,
                    (job_id, label, abs_path),
                )
            cur.execute("COMMIT")

    def get_file_progress(self, job_id: str, source_file: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM file_progress WHERE job_id = ? AND source_file = ?",
                (job_id, source_file),
            ).fetchone()
            if row is None:
                return {
                    "committed_batches": 0,
                    "committed_records": 0,
                    "done": False,
                    "frame_stats_done": False,
                }
            return {
                "committed_batches": int(row["committed_batches"]),
                "committed_records": int(row["committed_records"]),
                "done": bool(row["done"]),
                "frame_stats_done": bool(row["frame_stats_done"]),
            }

    def claim_event_ids(
        self,
        job_id: str,
        source_file: str,
        batch_index: int,
        event_ids: list[str],
    ) -> set[str]:
        """原子预占一批 event_id 所有权，防止并发多文件把同一 event_id 重复写入 ObjectStore。

        返回由当前 (source_file, batch_index) 成功持有的 event_id 集合；
        故障恢复重试同一批次时，已归属本批次的 claim 会被幂等识别为持有。
        """
        if not event_ids:
            return set()
        unique_ids = list(dict.fromkeys(event_ids))
        owned: set[str] = set()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                for eid in unique_ids:
                    if cur.execute(
                        "SELECT 1 FROM dedup WHERE job_id = ? AND event_id = ?",
                        (job_id, eid),
                    ).fetchone() is not None:
                        continue
                    row = cur.execute(
                        "SELECT source_file, batch_index FROM dedup_claims WHERE job_id = ? AND event_id = ?",
                        (job_id, eid),
                    ).fetchone()
                    if row is None:
                        cur.execute(
                            """
                            INSERT INTO dedup_claims (job_id, event_id, source_file, batch_index)
                            VALUES (?, ?, ?, ?)
                            """,
                            (job_id, eid, source_file, batch_index),
                        )
                        owned.add(eid)
                    elif row["source_file"] == source_file and int(row["batch_index"]) == batch_index:
                        owned.add(eid)
                cur.execute("COMMIT")
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        return owned

    def filter_new_event_ids(self, job_id: str, event_ids: list[str]) -> set[str]:
        """返回在 dedup 表中尚不存在的 event_id 集合（不修改表）。"""
        if not event_ids:
            return set()
        unique_ids = list(dict.fromkeys(event_ids))
        existing: set[str] = set()
        with self._lock:
            # SQLite parameter limit safety: chunk by 500
            for i in range(0, len(unique_ids), 500):
                chunk = unique_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT event_id FROM dedup WHERE job_id = ? AND event_id IN ({placeholders})",
                    [job_id, *chunk],
                ).fetchall()
                for r in rows:
                    existing.add(r["event_id"])
        return {eid for eid in unique_ids if eid not in existing}

    def reserve_batch_part_key(self, job_id: str, source_file: str, batch_index: int) -> str:
        """原子预留或复用 (job_id, source_file, batch_index) 的唯一 ObjectStore 分片键。"""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                """
                SELECT part_key FROM batch_intents
                WHERE job_id = ? AND source_file = ? AND batch_index = ?
                """,
                (job_id, source_file, batch_index),
            ).fetchone()
            if row is not None:
                cur.execute("COMMIT")
                return str(row["part_key"])
            seq_row = cur.execute(
                "SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            seq = int(seq_row["next_part_seq"]) if seq_row else 1
            part_key = f"jobs/{job_id}/clean/part-{seq:05d}.ndjson"
            cur.execute(
                "UPDATE jobs SET next_part_seq = ? WHERE job_id = ?",
                (seq + 1, job_id),
            )
            cur.execute(
                """
                INSERT INTO batch_intents (job_id, source_file, batch_index, part_key, part_seq, state)
                VALUES (?, ?, ?, ?, ?, 'pending')
                """,
                (job_id, source_file, batch_index, part_key, seq),
            )
            cur.execute("COMMIT")
            return part_key

    def reserve_replay_part_key(self, job_id: str, replay_key: str) -> str:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT part_key FROM replay_parts WHERE replay_key = ?", (replay_key,)
            ).fetchone()
            if row is not None:
                cur.execute("COMMIT")
                return str(row["part_key"])
            seq_row = cur.execute(
                "SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            seq = int(seq_row["next_part_seq"]) if seq_row else 1
            part_key = f"jobs/{job_id}/clean/part-{seq:05d}.ndjson"
            cur.execute(
                "UPDATE jobs SET next_part_seq = ? WHERE job_id = ?",
                (seq + 1, job_id),
            )
            cur.execute(
                """
                INSERT INTO replay_parts (job_id, replay_key, part_key, part_seq, state)
                VALUES (?, ?, ?, ?, 'pending')
                """,
                (job_id, replay_key, part_key, seq),
            )
            cur.execute("COMMIT")
            return part_key

    def commit_batch(
        self,
        *,
        job_id: str,
        source_file: str,
        batch_index: int,
        batch_record_count: int,
        clean_records: list[dict[str, Any]],
        dup_count: int,
        dlq_items: list[dict[str, Any]],
        has_part: bool,
    ) -> int:
        """原子提交一个处理批次到 SQLite，返回新的 job version。"""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                # 防止重复提交同一批次
                fp = cur.execute(
                    "SELECT committed_batches FROM file_progress WHERE job_id = ? AND source_file = ?",
                    (job_id, source_file),
                ).fetchone()
                if fp is not None and int(fp["committed_batches"]) > batch_index:
                    row = cur.execute("SELECT version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                    cur.execute("COMMIT")
                    return int(row["version"]) if row else 0

                actual_valid = 0
                actual_dup = dup_count
                agg_deltas: dict[tuple[str, str], dict[str, Any]] = {}

                for rec in clean_records:
                    eid = rec["event_id"]
                    cur.execute(
                        "INSERT OR IGNORE INTO dedup (job_id, event_id) VALUES (?, ?)",
                        (job_id, eid),
                    )
                    if cur.rowcount == 1:
                        actual_valid += 1
                        key = (rec["device_id"], rec["metric"])
                        val = float(rec["value"])
                        agg = agg_deltas.get(key)
                        if agg is None:
                            agg_deltas[key] = {
                                "unit": rec["unit"],
                                "count": 1,
                                "min_val": val,
                                "max_val": val,
                                "sum_val": val,
                            }
                        else:
                            agg["count"] += 1
                            if val < agg["min_val"]:
                                agg["min_val"] = val
                            if val > agg["max_val"]:
                                agg["max_val"] = val
                            agg["sum_val"] += val
                    else:
                        actual_dup += 1

                for (device_id, metric), d in agg_deltas.items():
                    cur.execute(
                        """
                        INSERT INTO aggregates (job_id, device_id, metric, unit, count, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id, device_id, metric) DO UPDATE SET
                            unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE aggregates.unit END,
                            count = aggregates.count + excluded.count,
                            min_val = MIN(aggregates.min_val, excluded.min_val),
                            max_val = MAX(aggregates.max_val, excluded.max_val),
                            sum_val = aggregates.sum_val + excluded.sum_val
                        """,
                        (job_id, device_id, metric, d["unit"], d["count"], d["min_val"], d["max_val"], d["sum_val"]),
                    )

                actual_dlq = 0
                for item in dlq_items:
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records (
                            dlq_id, job_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, broker_published
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
                        """,
                        (
                            item["dlq_id"],
                            job_id,
                            item["stage"],
                            item["error_code"],
                            item["error_message"],
                            item["source_file"],
                            item["source_offset"],
                            item["raw_payload"],
                            json.dumps(item["raw_record"], ensure_ascii=False)
                            if item.get("raw_record") is not None
                            else None,
                            item["created_at"],
                        ),
                    )
                    if cur.rowcount == 1:
                        actual_dlq += 1

                cur.execute(
                    """
                    DELETE FROM dedup_claims
                    WHERE job_id = ? AND source_file = ? AND batch_index = ?
                    """,
                    (job_id, source_file, batch_index),
                )

                if has_part:
                    cur.execute(
                        """
                        UPDATE batch_intents SET state = 'committed'
                        WHERE job_id = ? AND source_file = ? AND batch_index = ?
                        """,
                        (job_id, source_file, batch_index),
                    )

                cur.execute(
                    """
                    UPDATE file_progress
                    SET committed_batches = ?,
                        committed_records = committed_records + ?
                    WHERE job_id = ? AND source_file = ?
                    """,
                    (batch_index + 1, batch_record_count, job_id, source_file),
                )

                cur.execute(
                    """
                    UPDATE jobs
                    SET total_records = total_records + ?,
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records + ?,
                        updated_at = ?,
                        version = version + 1
                    WHERE job_id = ?
                    """,
                    (
                        actual_valid + actual_dup + actual_dlq,
                        actual_valid,
                        actual_dup,
                        actual_dlq,
                        now,
                        job_id,
                    ),
                )
                row = cur.execute("SELECT version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                cur.execute("COMMIT")
                return int(row["version"]) if row else 0
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def mark_file_done(
        self,
        *,
        job_id: str,
        source_file: str,
        total_frames_delta: int = 0,
        control_frames_delta: int = 0,
        corrupt_frames_delta: int = 0,
        encoding_fallbacks_delta: int = 0,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            fp = cur.execute(
                "SELECT frame_stats_done FROM file_progress WHERE job_id = ? AND source_file = ?",
                (job_id, source_file),
            ).fetchone()
            already_stats = bool(fp["frame_stats_done"]) if fp else False
            if not already_stats:
                cur.execute(
                    """
                    UPDATE jobs
                    SET total_frames = total_frames + ?,
                        control_frames = control_frames + ?,
                        corrupt_frames = corrupt_frames + ?,
                        encoding_fallbacks = encoding_fallbacks + ?,
                        updated_at = ?,
                        version = version + 1
                    WHERE job_id = ?
                    """,
                    (
                        total_frames_delta,
                        control_frames_delta,
                        corrupt_frames_delta,
                        encoding_fallbacks_delta,
                        now,
                        job_id,
                    ),
                )
            cur.execute(
                """
                UPDATE file_progress
                SET done = 1, frame_stats_done = 1
                WHERE job_id = ? AND source_file = ?
                """,
                (job_id, source_file),
            )
            cur.execute("COMMIT")

    def mark_dlq_broker_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            for i in range(0, len(dlq_ids), 500):
                chunk = dlq_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                cur.execute(
                    f"UPDATE dlq_records SET broker_published = 1 WHERE dlq_id IN ({ph})",
                    chunk,
                )
            cur.execute("COMMIT")

    def get_unpublished_dlq(self, job_id: str, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM dlq_records
                WHERE job_id = ? AND broker_published = 0
                ORDER BY created_at ASC, dlq_id ASC
                LIMIT ?
                """,
                (job_id, limit),
            ).fetchall()
            return [self._row_to_dlq(r) for r in rows]

    @staticmethod
    def _row_to_dlq(row: sqlite3.Row) -> dict[str, Any]:
        raw_rec = None
        if row["raw_record_json"]:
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
            "source_offset": row["source_offset"],
            "raw_payload": row["raw_payload"],
            "raw_record": raw_rec,
            "created_at": row["created_at"],
            "replayed": bool(row["replayed"]),
            "replay_attempts": int(row["replay_attempts"]),
        }

    def list_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        where = ["job_id = ?"]
        params: list[Any] = [job_id]
        if error_code:
            where.append("error_code = ?")
            params.append(error_code)
        if stage:
            where.append("stage = ?")
            params.append(stage)
        if dlq_ids is not None:
            if not dlq_ids:
                return 0, []
            ph = ",".join("?" for _ in dlq_ids)
            where.append(f"dlq_id IN ({ph})")
            params.extend(dlq_ids)

        where_sql = " AND ".join(where)
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) FROM dlq_records WHERE {where_sql}", params
            ).fetchone()[0]
            rows = self._conn.execute(
                f"""
                SELECT * FROM dlq_records WHERE {where_sql}
                ORDER BY source_file ASC, source_offset ASC, dlq_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return int(total), [self._row_to_dlq(r) for r in rows]

    def get_summary(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job is None:
                return None
            aggs = self._conn.execute(
                "SELECT * FROM aggregates WHERE job_id = ? ORDER BY device_id ASC, metric ASC",
                (job_id,),
            ).fetchall()

        total_r = int(job["total_records"])
        valid_r = int(job["valid_records"])
        dup_r = int(job["duplicate_records"])
        dlq_r = int(job["dlq_records"])

        agg_map: dict[str, Any] = {}
        for a in aggs:
            key = f"{a['device_id']}::{a['metric']}"
            cnt = int(a["count"])
            s = float(a["sum_val"])
            agg_map[key] = {
                "device_id": a["device_id"],
                "metric": a["metric"],
                "unit": a["unit"],
                "count": cnt,
                "min": round(float(a["min_val"]), 4),
                "max": round(float(a["max_val"]), 4),
                "sum": round(s, 4),
                "avg": round(s / cnt, 4) if cnt > 0 else 0.0,
            }

        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "conservation": {
                "total_records": total_r,
                "valid_records": valid_r,
                "duplicate_records": dup_r,
                "dlq_records": dlq_r,
                "balanced": (total_r == valid_r + dup_r + dlq_r),
            },
            "aggregates": agg_map,
            "degraded_cache": False,
        }

    def apply_dlq_replay_results(
        self,
        *,
        job_id: str,
        replay_key: str | None,
        resolved_records: list[tuple[str, dict[str, Any]]],
        duplicate_dlq_ids: list[str],
        failed_dlq_ids: list[str],
    ) -> tuple[int, int, int]:
        """原子更新死信重放结果并保持账目守恒。

        返回 (resolved_count, duplicate_count, still_failed_count)。
        """
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            actual_resolved = 0
            actual_dup = 0
            agg_deltas: dict[tuple[str, str], dict[str, Any]] = {}

            for dlq_id, rec in resolved_records:
                row = cur.execute(
                    "SELECT replayed FROM dlq_records WHERE dlq_id = ?", (dlq_id,)
                ).fetchone()
                if row is None or bool(row["replayed"]):
                    continue
                cur.execute(
                    "INSERT OR IGNORE INTO dedup (job_id, event_id) VALUES (?, ?)",
                    (job_id, rec["event_id"]),
                )
                if cur.rowcount == 1:
                    actual_resolved += 1
                    key = (rec["device_id"], rec["metric"])
                    val = float(rec["value"])
                    agg = agg_deltas.get(key)
                    if agg is None:
                        agg_deltas[key] = {
                            "unit": rec["unit"],
                            "count": 1,
                            "min_val": val,
                            "max_val": val,
                            "sum_val": val,
                        }
                    else:
                        agg["count"] += 1
                        if val < agg["min_val"]:
                            agg["min_val"] = val
                        if val > agg["max_val"]:
                            agg["max_val"] = val
                        agg["sum_val"] += val
                    cur.execute(
                        "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (dlq_id,),
                    )
                else:
                    actual_dup += 1
                    cur.execute(
                        "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (dlq_id,),
                    )

            for dlq_id in duplicate_dlq_ids:
                row = cur.execute(
                    "SELECT replayed FROM dlq_records WHERE dlq_id = ?", (dlq_id,)
                ).fetchone()
                if row is None or bool(row["replayed"]):
                    continue
                actual_dup += 1
                cur.execute(
                    "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                    (dlq_id,),
                )

            still_failed = 0
            for dlq_id in failed_dlq_ids:
                row = cur.execute(
                    "SELECT replayed FROM dlq_records WHERE dlq_id = ?", (dlq_id,)
                ).fetchone()
                if row is None or bool(row["replayed"]):
                    continue
                still_failed += 1
                cur.execute(
                    "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                    (dlq_id,),
                )

            for (device_id, metric), d in agg_deltas.items():
                cur.execute(
                    """
                    INSERT INTO aggregates (job_id, device_id, metric, unit, count, min_val, max_val, sum_val)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id, device_id, metric) DO UPDATE SET
                        unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE aggregates.unit END,
                        count = aggregates.count + excluded.count,
                        min_val = MIN(aggregates.min_val, excluded.min_val),
                        max_val = MAX(aggregates.max_val, excluded.max_val),
                        sum_val = aggregates.sum_val + excluded.sum_val
                    """,
                    (job_id, device_id, metric, d["unit"], d["count"], d["min_val"], d["max_val"], d["sum_val"]),
                )

            # 死信被修复为 valid 或 duplicate 时，从 dlq_records 计数迁出，确保账目守恒
            moved_from_dlq = actual_resolved + actual_dup
            if moved_from_dlq > 0:
                cur.execute(
                    """
                    UPDATE jobs
                    SET valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = MAX(0, dlq_records - ?),
                        updated_at = ?,
                        version = version + 1
                    WHERE job_id = ?
                    """,
                    (actual_resolved, actual_dup, moved_from_dlq, now, job_id),
                )

            if replay_key:
                cur.execute(
                    "UPDATE replay_parts SET state = 'committed' WHERE replay_key = ?",
                    (replay_key,),
                )
            cur.execute("COMMIT")
            return actual_resolved, actual_dup, still_failed
