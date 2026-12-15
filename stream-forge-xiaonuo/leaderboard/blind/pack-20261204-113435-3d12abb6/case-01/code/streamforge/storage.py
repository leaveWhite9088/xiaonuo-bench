# -*- coding: utf-8 -*-
"""持久化状态存储（SQLite WAL）：作业元数据、高基数有界去重、检查点、死信与待上传分片。"""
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
    """线程安全的 SQLite WAL 状态存储。"""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "streamforge.db"
        self._lock = threading.Lock()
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
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA busy_timeout=10000;")
            cur.execute("PRAGMA cache_size=-16384;")
            cur.execute("PRAGMA temp_store=FILE;")

            cur.executescript(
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
                    idempotency_key TEXT,
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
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

                CREATE TABLE IF NOT EXISTS seen_events (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY (job_id, event_id)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS file_checkpoints (
                    job_id TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    last_offset INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (job_id, source_file)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS job_aggregates (
                    job_id TEXT NOT NULL,
                    agg_key TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    cnt INTEGER NOT NULL DEFAULT 0,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (job_id, agg_key)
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
                    published INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_dlq_job ON dlq_records(job_id, created_at);

                CREATE TABLE IF NOT EXISTS pending_parts (
                    job_id TEXT NOT NULL,
                    part_seq INTEGER NOT NULL,
                    object_key TEXT NOT NULL,
                    payload_bytes BLOB NOT NULL,
                    PRIMARY KEY (job_id, part_seq)
                ) WITHOUT ROWID;
                """
            )
            # Stage 1 -> Stage 2 原地在线无损升级（严禁删表）
            job_cols = {r["name"] for r in cur.execute("PRAGMA table_info(jobs)").fetchall()}
            if "tenant_id" not in job_cols:
                cur.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs(tenant_id, created_at DESC)")

            idem_cols = {r["name"] for r in cur.execute("PRAGMA table_info(idempotency_keys)").fetchall()}
            if "tenant_id" not in idem_cols:
                cur.execute("BEGIN IMMEDIATE;")
                try:
                    cur.execute("ALTER TABLE idempotency_keys RENAME TO idempotency_keys_v1")
                    cur.execute(
                        """
                        CREATE TABLE idempotency_keys (
                            tenant_id TEXT NOT NULL DEFAULT 'default',
                            idem_key TEXT NOT NULL,
                            job_id TEXT NOT NULL,
                            sources_json TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, idem_key)
                        )
                        """
                    )
                    cur.execute(
                        """
                        INSERT INTO idempotency_keys(tenant_id, idem_key, job_id, sources_json, created_at)
                        SELECT 'default', idem_key, job_id, sources_json, created_at FROM idempotency_keys_v1
                        """
                    )
                    cur.execute("DROP TABLE idempotency_keys_v1")
                    cur.execute("COMMIT;")
                except Exception:
                    cur.execute("ROLLBACK;")
                    raise

            cur.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '2')"
            )

    def create_or_get_job(
        self,
        *,
        job_id: str,
        tenant_id: str,
        sources: list[str],
        max_concurrency: int,
        priority: str,
        idempotency_key: str | None,
    ) -> tuple[str, dict[str, Any]]:
        """创建新作业或按 (tenant_id, idempotency_key) / job_id 校验。
        返回 (outcome, job_dict):
          - outcome: "created" | "existing" | "conflict" | "forbidden"
        """
        sources_json = json.dumps(sources, ensure_ascii=False)
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                if idempotency_key:
                    row = cur.execute(
                        "SELECT job_id, sources_json FROM idempotency_keys WHERE tenant_id = ? AND idem_key = ?",
                        (tenant_id, idempotency_key),
                    ).fetchone()
                    if row is not None:
                        if row["sources_json"] != sources_json:
                            cur.execute("ROLLBACK;")
                            return "conflict", {}
                        existing = cur.execute(
                            "SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)
                        ).fetchone()
                        cur.execute("COMMIT;")
                        return "existing", self._row_to_job(existing)

                existing_job = cur.execute(
                    "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                if existing_job is not None:
                    if existing_job["tenant_id"] != tenant_id:
                        cur.execute("ROLLBACK;")
                        return "forbidden", {}
                    if existing_job["sources_json"] != sources_json:
                        cur.execute("ROLLBACK;")
                        return "conflict", {}
                    if idempotency_key:
                        cur.execute(
                            "INSERT OR IGNORE INTO idempotency_keys(tenant_id, idem_key, job_id, sources_json, created_at) VALUES (?, ?, ?, ?, ?)",
                            (tenant_id, idempotency_key, job_id, sources_json, now),
                        )
                    cur.execute("COMMIT;")
                    return "existing", self._row_to_job(existing_job)

                cur.execute(
                    """
                    INSERT INTO jobs(
                        job_id, tenant_id, status, sources_json, max_concurrency, priority,
                        idempotency_key, created_at, updated_at
                    ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                    """,
                    (job_id, tenant_id, sources_json, max_concurrency, priority, idempotency_key, now, now),
                )
                if idempotency_key:
                    cur.execute(
                        "INSERT INTO idempotency_keys(tenant_id, idem_key, job_id, sources_json, created_at) VALUES (?, ?, ?, ?, ?)",
                        (tenant_id, idempotency_key, job_id, sources_json, now),
                    )
                created = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                cur.execute("COMMIT;")
                return "created", self._row_to_job(created)
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row is not None else None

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
                    "SELECT COUNT(*) FROM jobs WHERE tenant_id = ?", (tenant_id,)
                ).fetchone()[0]
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                    (tenant_id, limit, offset),
                ).fetchall()
            return int(total), [self._row_to_job(r) for r in rows]

    def list_unfinished_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at ASC"
            ).fetchall()
            return [self._row_to_job(r) for r in rows]

    def get_job_counts_summary(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"
            ).fetchall()
            counts = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                counts[r["status"]] = int(r["c"])
            return counts

    def set_job_status(self, job_id: str, status: str, error_message: str | None = None) -> dict[str, Any] | None:
        now = utc_now_iso()
        completed_at = now if status in ("completed", "failed") else None
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        error_message = COALESCE(?, error_message),
                        updated_at = ?,
                        completed_at = COALESCE(?, completed_at)
                    WHERE job_id = ?
                    """,
                    (status, error_message, now, completed_at, job_id),
                )
                row = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                cur.execute("COMMIT;")
                return self._row_to_job(row) if row is not None else None
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def get_file_checkpoint(self, job_id: str, source_file: str) -> tuple[int, bool]:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_offset, completed FROM file_checkpoints WHERE job_id = ? AND source_file = ?",
                (job_id, source_file),
            ).fetchone()
            if row is None:
                return 0, False
            return int(row["last_offset"]), bool(row["completed"])

    def mark_file_completed(
        self,
        job_id: str,
        source_file: str,
        source_path: str,
        last_offset: int,
        delta_stats: dict[str, int],
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    """
                    INSERT INTO file_checkpoints(job_id, source_file, source_path, last_offset, completed)
                    VALUES (?, ?, ?, ?, 1)
                    ON CONFLICT(job_id, source_file) DO UPDATE SET
                        last_offset = MAX(last_offset, excluded.last_offset),
                        completed = 1
                    """,
                    (job_id, source_file, source_path, last_offset),
                )
                cur.execute(
                    """
                    UPDATE jobs SET
                        total_frames = total_frames + ?,
                        control_frames = control_frames + ?,
                        corrupt_frames = corrupt_frames + ?,
                        encoding_fallbacks = encoding_fallbacks + ?,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        delta_stats.get("total_frames", 0),
                        delta_stats.get("control_frames", 0),
                        delta_stats.get("corrupt_frames", 0),
                        delta_stats.get("encoding_fallbacks", 0),
                        now,
                        job_id,
                    ),
                )
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def commit_batch(
        self,
        *,
        job_id: str,
        clean_records: list[dict[str, Any]],
        dlq_items: list[dict[str, Any]],
        source_file: str,
        source_path: str,
        last_offset: int,
        delta_stats: dict[str, int],
    ) -> tuple[tuple[int, str, bytes] | None, list[dict[str, Any]]]:
        """原子提交一批清洗记录与死信，返回 (pending_part_tuple_or_none, newly_inserted_dlq_items)。"""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                accepted_clean: list[dict[str, Any]] = []
                dup_count = 0

                for rec in clean_records:
                    cur.execute(
                        "INSERT OR IGNORE INTO seen_events(job_id, event_id) VALUES (?, ?)",
                        (job_id, rec["event_id"]),
                    )
                    if cur.rowcount == 1:
                        accepted_clean.append(rec)
                    else:
                        dup_count += 1

                inserted_dlq: list[dict[str, Any]] = []
                for d in dlq_items:
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records(
                            dlq_id, job_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, published
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
                        """,
                        (
                            d["dlq_id"],
                            job_id,
                            d["stage"],
                            d["error_code"],
                            d["error_message"],
                            d["source_file"],
                            d["source_offset"],
                            d["raw_payload"],
                            json.dumps(d["raw_record"], ensure_ascii=False) if d["raw_record"] is not None else None,
                            d["created_at"],
                        ),
                    )
                    if cur.rowcount == 1:
                        inserted_dlq.append(d)

                pending_part: tuple[int, str, bytes] | None = None
                if accepted_clean:
                    row = cur.execute(
                        "SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,)
                    ).fetchone()
                    part_seq = int(row["next_part_seq"])
                    object_key = f"jobs/{job_id}/clean/part-{part_seq:06d}.ndjson"
                    payload_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False) for r in accepted_clean) + "\n"
                    ).encode("utf-8")
                    cur.execute(
                        "INSERT INTO pending_parts(job_id, part_seq, object_key, payload_bytes) VALUES (?, ?, ?, ?)",
                        (job_id, part_seq, object_key, payload_bytes),
                    )
                    cur.execute(
                        "UPDATE jobs SET next_part_seq = next_part_seq + 1 WHERE job_id = ?",
                        (job_id,),
                    )
                    pending_part = (part_seq, object_key, payload_bytes)

                    # 增量更新聚合统计
                    agg_batch: dict[str, dict[str, Any]] = {}
                    for r in accepted_clean:
                        ak = f"{r['device_id']}::{r['metric']}"
                        val = float(r["value"])
                        if ak not in agg_batch:
                            agg_batch[ak] = {
                                "device_id": r["device_id"],
                                "metric": r["metric"],
                                "unit": r["unit"],
                                "cnt": 1,
                                "min_val": val,
                                "max_val": val,
                                "sum_val": val,
                            }
                        else:
                            ab = agg_batch[ak]
                            ab["cnt"] += 1
                            if val < ab["min_val"]:
                                ab["min_val"] = val
                            if val > ab["max_val"]:
                                ab["max_val"] = val
                            ab["sum_val"] += val
                            if not ab["unit"] and r["unit"]:
                                ab["unit"] = r["unit"]

                    for ak, ab in agg_batch.items():
                        cur.execute(
                            """
                            INSERT INTO job_aggregates(
                                job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(job_id, agg_key) DO UPDATE SET
                                unit = CASE WHEN job_aggregates.unit = '' THEN excluded.unit ELSE job_aggregates.unit END,
                                cnt = job_aggregates.cnt + excluded.cnt,
                                min_val = MIN(job_aggregates.min_val, excluded.min_val),
                                max_val = MAX(job_aggregates.max_val, excluded.max_val),
                                sum_val = job_aggregates.sum_val + excluded.sum_val
                            """,
                            (
                                job_id,
                                ak,
                                ab["device_id"],
                                ab["metric"],
                                ab["unit"],
                                ab["cnt"],
                                ab["min_val"],
                                ab["max_val"],
                                ab["sum_val"],
                            ),
                        )

                total_added = len(accepted_clean) + dup_count + len(inserted_dlq)
                cur.execute(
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
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        delta_stats.get("total_frames", 0),
                        delta_stats.get("control_frames", 0),
                        delta_stats.get("corrupt_frames", 0),
                        delta_stats.get("encoding_fallbacks", 0),
                        total_added,
                        len(accepted_clean),
                        dup_count,
                        len(inserted_dlq),
                        now,
                        job_id,
                    ),
                )

                cur.execute(
                    """
                    INSERT INTO file_checkpoints(job_id, source_file, source_path, last_offset, completed)
                    VALUES (?, ?, ?, ?, 0)
                    ON CONFLICT(job_id, source_file) DO UPDATE SET
                        last_offset = MAX(last_offset, excluded.last_offset)
                    """,
                    (job_id, source_file, source_path, last_offset),
                )
                cur.execute("COMMIT;")
                return pending_part, inserted_dlq
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def mark_part_uploaded(self, job_id: str, part_seq: int) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "DELETE FROM pending_parts WHERE job_id = ? AND part_seq = ?",
                (job_id, part_seq),
            )

    def mark_dlq_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.executemany(
                    "UPDATE dlq_records SET published = 1 WHERE dlq_id = ?",
                    [(did,) for did in dlq_ids],
                )
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def get_pending_parts(self, job_id: str) -> list[tuple[int, str, bytes]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT part_seq, object_key, payload_bytes FROM pending_parts WHERE job_id = ? ORDER BY part_seq ASC",
                (job_id,),
            ).fetchall()
            return [(int(r["part_seq"]), r["object_key"], bytes(r["payload_bytes"])) for r in rows]

    def get_unpublished_dlq(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dlq_records WHERE job_id = ? AND published = 0 ORDER BY created_at ASC",
                (job_id,),
            ).fetchall()
            return [self._row_to_dlq(r) for r in rows]

    def list_dlq(
        self,
        job_id: str,
        error_code: str | None = None,
        stage: str | None = None,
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
        where_sql = " AND ".join(where)

        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) FROM dlq_records WHERE {where_sql}", params
            ).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records WHERE {where_sql} ORDER BY created_at ASC, dlq_id ASC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
            return int(total), [self._row_to_dlq(r) for r in rows]

    def query_dlq_for_replay(
        self,
        job_id: str,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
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
                return []
            placeholders = ",".join("?" for _ in dlq_ids)
            where.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)
        where_sql = " AND ".join(where)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records WHERE {where_sql} ORDER BY created_at ASC, dlq_id ASC",
                params,
            ).fetchall()
            return [self._row_to_dlq(r) for r in rows]

    def apply_dlq_replay_results(
        self,
        *,
        job_id: str,
        resolved_records: list[tuple[str, dict[str, Any]]],
        failed_dlq_ids: list[str],
    ) -> tuple[tuple[int, str, bytes] | None, int, int]:
        """原子提交 DLQ 重放结果。
        返回 (pending_part_or_none, newly_valid_count, newly_dup_count)。
        """
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                accepted_clean: list[dict[str, Any]] = []
                dup_count = 0
                actually_resolved_ids: list[str] = []

                for dlq_id, rec in resolved_records:
                    # 二次防重：事务内确认 replayed == 0
                    row = cur.execute(
                        "SELECT replayed FROM dlq_records WHERE dlq_id = ? AND job_id = ?",
                        (dlq_id, job_id),
                    ).fetchone()
                    if row is None or int(row["replayed"]) == 1:
                        continue

                    actually_resolved_ids.append(dlq_id)
                    cur.execute(
                        "INSERT OR IGNORE INTO seen_events(job_id, event_id) VALUES (?, ?)",
                        (job_id, rec["event_id"]),
                    )
                    if cur.rowcount == 1:
                        accepted_clean.append(rec)
                    else:
                        dup_count += 1

                    cur.execute(
                        "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (dlq_id,),
                    )

                for dlq_id in failed_dlq_ids:
                    cur.execute(
                        "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ? AND replayed = 0",
                        (dlq_id,),
                    )

                pending_part: tuple[int, str, bytes] | None = None
                if accepted_clean:
                    row = cur.execute("SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                    part_seq = int(row["next_part_seq"])
                    object_key = f"jobs/{job_id}/clean/part-{part_seq:06d}.ndjson"
                    payload_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False) for r in accepted_clean) + "\n"
                    ).encode("utf-8")
                    cur.execute(
                        "INSERT INTO pending_parts(job_id, part_seq, object_key, payload_bytes) VALUES (?, ?, ?, ?)",
                        (job_id, part_seq, object_key, payload_bytes),
                    )
                    cur.execute(
                        "UPDATE jobs SET next_part_seq = next_part_seq + 1 WHERE job_id = ?",
                        (job_id,),
                    )
                    pending_part = (part_seq, object_key, payload_bytes)

                    for r in accepted_clean:
                        ak = f"{r['device_id']}::{r['metric']}"
                        val = float(r["value"])
                        cur.execute(
                            """
                            INSERT INTO job_aggregates(
                                job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val
                            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                            ON CONFLICT(job_id, agg_key) DO UPDATE SET
                                unit = CASE WHEN job_aggregates.unit = '' THEN excluded.unit ELSE job_aggregates.unit END,
                                cnt = job_aggregates.cnt + 1,
                                min_val = MIN(job_aggregates.min_val, excluded.min_val),
                                max_val = MAX(job_aggregates.max_val, excluded.max_val),
                                sum_val = job_aggregates.sum_val + excluded.sum_val
                            """,
                            (job_id, ak, r["device_id"], r["metric"], r["unit"], val, val, val),
                        )

                resolved_total = len(actually_resolved_ids)
                if resolved_total > 0:
                    cur.execute(
                        """
                        UPDATE jobs SET
                            valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = MAX(0, dlq_records - ?),
                            updated_at = ?
                        WHERE job_id = ?
                        """,
                        (len(accepted_clean), dup_count, resolved_total, now, job_id),
                    )

                cur.execute("COMMIT;")
                return pending_part, len(accepted_clean), dup_count
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def get_job_summary(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job_row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job_row is None:
                return None
            agg_rows = self._conn.execute(
                "SELECT * FROM job_aggregates WHERE job_id = ? ORDER BY agg_key ASC",
                (job_id,),
            ).fetchall()

        total_rec = int(job_row["total_records"])
        valid_rec = int(job_row["valid_records"])
        dup_rec = int(job_row["duplicate_records"])
        dlq_rec = int(job_row["dlq_records"])
        balanced = total_rec == (valid_rec + dup_rec + dlq_rec)

        aggregates: dict[str, Any] = {}
        for r in agg_rows:
            cnt = int(r["cnt"])
            sum_val = round(float(r["sum_val"]), 4)
            avg_val = round(sum_val / cnt, 4) if cnt > 0 else 0.0
            aggregates[r["agg_key"]] = {
                "device_id": r["device_id"],
                "metric": r["metric"],
                "unit": r["unit"],
                "count": cnt,
                "min": round(float(r["min_val"]), 4),
                "max": round(float(r["max_val"]), 4),
                "sum": sum_val,
                "avg": avg_val,
            }

        return {
            "job_id": job_row["job_id"],
            "status": job_row["status"],
            "conservation": {
                "total_records": total_rec,
                "valid_records": valid_rec,
                "duplicate_records": dup_rec,
                "dlq_records": dlq_rec,
                "balanced": balanced,
            },
            "aggregates": aggregates,
            "degraded_cache": False,
        }

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        tenant_id = row["tenant_id"] if "tenant_id" in keys else "default"
        return {
            "job_id": row["job_id"],
            "tenant_id": tenant_id,
            "status": row["status"],
            "sources": json.loads(row["sources_json"]),
            "max_concurrency": int(row["max_concurrency"]),
            "priority": row["priority"],
            "total_frames": int(row["total_frames"]),
            "control_frames": int(row["control_frames"]),
            "corrupt_frames": int(row["corrupt_frames"]),
            "encoding_fallbacks": int(row["encoding_fallbacks"]),
            "total_records": int(row["total_records"]),
            "valid_records": int(row["valid_records"]),
            "duplicate_records": int(row["duplicate_records"]),
            "dlq_records": int(row["dlq_records"]),
            "degraded_cache": False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    @staticmethod
    def _row_to_dlq(row: sqlite3.Row) -> dict[str, Any]:
        raw_rec = json.loads(row["raw_record_json"]) if row["raw_record_json"] else None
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
