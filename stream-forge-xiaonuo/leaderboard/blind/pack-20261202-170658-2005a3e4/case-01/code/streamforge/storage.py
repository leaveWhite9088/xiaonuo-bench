# -*- coding: utf-8 -*-
"""持久化状态存储层（SQLite WAL + Write-Ahead Outbox + Stage 1->2 原地无损升级）。

核心特性：
1. 有界内存（PRAGMA cache_size=-8000 + WITHOUT ROWID 索引去重表），支持百万级 event_id 去重。
2. 原子事务提交：文件检查点、去重键、聚合指标、DLQ 记录与待上传分片（pending_shards）在同一事务内落盘，
   彻底消除多文件并发分片序号竞态与强杀重启孤儿分片/重复落盘问题。
3. 作业状态单调版本号（state_version），防止并发读穿透时旧值回填缓存。
4. Stage 1 -> Stage 2 在线无损迁移：自动补齐 tenant_id 列（老作业默认 'default'）并将
   Idempotency-Key 唯一约束升级为 (tenant_id, idempotency_key) 租户维度隔离，绝不删库或丢数据。
"""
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
    return "dlq-" + hashlib.sha256(raw).hexdigest()[:24]


class StateStore:
    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "hub.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA cache_size=-8000;")
            cur.execute("PRAGMA temp_store=FILE;")
            cur.execute("PRAGMA busy_timeout=10000;")

            # 检查是否全新数据库还是 Stage 1 老库
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'")
            jobs_exists = cur.fetchone() is not None

            if not jobs_exists:
                cur.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS schema_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL DEFAULT 'default',
                        idempotency_key TEXT,
                        status TEXT NOT NULL,
                        sources_json TEXT NOT NULL,
                        normalized_sources_json TEXT NOT NULL,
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
                        next_part_seq INTEGER NOT NULL DEFAULT 1,
                        state_version INTEGER NOT NULL DEFAULT 1,
                        error_message TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        completed_at TEXT,
                        UNIQUE(tenant_id, idempotency_key)
                    );

                    CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status
                        ON jobs (tenant_id, status, created_at DESC);

                    CREATE TABLE IF NOT EXISTS job_files (
                        job_id TEXT NOT NULL,
                        file_idx INTEGER NOT NULL,
                        abs_path TEXT NOT NULL,
                        source_file TEXT NOT NULL,
                        is_binary INTEGER NOT NULL,
                        byte_offset INTEGER NOT NULL DEFAULT 0,
                        next_line_no INTEGER NOT NULL DEFAULT 1,
                        done INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (job_id, file_idx)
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

                    CREATE INDEX IF NOT EXISTS idx_dlq_job_filter
                        ON dlq_records (job_id, error_code, stage);

                    CREATE INDEX IF NOT EXISTS idx_dlq_job_pub
                        ON dlq_records (job_id, broker_published);

                    CREATE TABLE IF NOT EXISTS pending_shards (
                        job_id TEXT NOT NULL,
                        part_seq INTEGER NOT NULL,
                        object_key TEXT NOT NULL,
                        sha256 TEXT NOT NULL,
                        payload BLOB,
                        uploaded INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (job_id, part_seq)
                    );

                    INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '2');
                    """
                )
            else:
                self._migrate_if_needed(cur)

    def _migrate_if_needed(self, cur: sqlite3.Cursor) -> None:
        """原地无损升级 Stage 1 -> Stage 2：在单事务内保留全部历史表数据并升级 jobs 约束。"""
        cur.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        cur.execute("PRAGMA table_info(jobs)")
        cols = {str(r["name"]) for r in cur.fetchall()}

        cur.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'")
        row = cur.fetchone()
        ver = int(row["value"]) if row else 1

        if ver >= 2 and "tenant_id" in cols:
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status ON jobs (tenant_id, status, created_at DESC)"
            )
            return

        # 原子重建 jobs 表：保留所有历史行（归属 'default'），将 UNIQUE 约束从全局升级为 (tenant_id, idempotency_key)
        cur.execute("BEGIN IMMEDIATE")
        try:
            cur.execute(
                """
                CREATE TABLE jobs_v2 (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    idempotency_key TEXT,
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    normalized_sources_json TEXT NOT NULL,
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
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    UNIQUE(tenant_id, idempotency_key)
                )
                """
            )
            tenant_expr = "COALESCE(tenant_id, 'default')" if "tenant_id" in cols else "'default'"
            cur.execute(
                f"""
                INSERT INTO jobs_v2 (
                    job_id, tenant_id, idempotency_key, status, sources_json, normalized_sources_json,
                    max_concurrency, priority, total_frames, control_frames, corrupt_frames,
                    encoding_fallbacks, total_records, valid_records, duplicate_records, dlq_records,
                    next_part_seq, state_version, error_message, created_at, updated_at, completed_at
                )
                SELECT
                    job_id, {tenant_expr}, idempotency_key, status, sources_json, normalized_sources_json,
                    max_concurrency, priority, total_frames, control_frames, corrupt_frames,
                    encoding_fallbacks, total_records, valid_records, duplicate_records, dlq_records,
                    next_part_seq, state_version, error_message, created_at, updated_at, completed_at
                FROM jobs
                """
            )
            cur.execute("DROP TABLE jobs")
            cur.execute("ALTER TABLE jobs_v2 RENAME TO jobs")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status ON jobs (tenant_id, status, created_at DESC)"
            )
            cur.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '2')")
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_job_dict(self, row: sqlite3.Row, *, degraded_cache: bool = False) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "tenant_id": row["tenant_id"],
            "status": row["status"],
            "sources": json.loads(row["sources_json"]),
            "total_frames": int(row["total_frames"]),
            "control_frames": int(row["control_frames"]),
            "corrupt_frames": int(row["corrupt_frames"]),
            "encoding_fallbacks": int(row["encoding_fallbacks"]),
            "total_records": int(row["total_records"]),
            "valid_records": int(row["valid_records"]),
            "duplicate_records": int(row["duplicate_records"]),
            "dlq_records": int(row["dlq_records"]),
            "degraded_cache": degraded_cache,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def check_existing_job_for_tenant(
        self,
        *,
        tenant_id: str,
        requested_job_id: str | None,
        idempotency_key: str | None,
        normalized_sources: list[str],
    ) -> tuple[str, dict[str, Any] | None] | None:
        """预检查同租户幂等/冲突及跨租户 job_id 抢占。

        返回 None（可新建），或 ("idempotent", job_dict) / ("conflict", None) / ("forbidden", None)。
        """
        norm_json = json.dumps(normalized_sources, ensure_ascii=False)
        with self._lock:
            cur = self._conn.cursor()
            if idempotency_key is not None:
                cur.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? AND idempotency_key = ?",
                    (tenant_id, idempotency_key),
                )
                row = cur.fetchone()
                if row is not None:
                    if requested_job_id is not None and row["job_id"] != requested_job_id:
                        return "conflict", None
                    if row["normalized_sources_json"] != norm_json:
                        return "conflict", None
                    return "idempotent", self._row_to_job_dict(row)

            if requested_job_id is not None:
                cur.execute("SELECT * FROM jobs WHERE job_id = ?", (requested_job_id,))
                row = cur.fetchone()
                if row is not None:
                    if row["tenant_id"] != tenant_id:
                        return "forbidden", None
                    if row["normalized_sources_json"] != norm_json:
                        return "conflict", None
                    return "idempotent", self._row_to_job_dict(row)
            return None

    def create_or_get_job_atomic(
        self,
        *,
        tenant_id: str,
        requested_job_id: str | None,
        generated_job_id: str,
        idempotency_key: str | None,
        sources: list[str],
        normalized_sources: list[str],
        max_concurrency: int,
        priority: str,
        resolved_files: list[tuple[str, str, bool]],
    ) -> tuple[str, dict[str, Any] | None]:
        """原子校验多租户边界、幂等性与冲突并创建作业。

        返回 (outcome, job_dict):
        - ("created", job_dict)
        - ("idempotent", existing_job_dict)
        - ("conflict", None)
        - ("forbidden", None)
        """
        norm_json = json.dumps(normalized_sources, ensure_ascii=False)
        sources_json = json.dumps(sources, ensure_ascii=False)
        now = utc_now_iso()

        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                existing_by_idem = None
                if idempotency_key is not None:
                    cur.execute(
                        "SELECT * FROM jobs WHERE tenant_id = ? AND idempotency_key = ?",
                        (tenant_id, idempotency_key),
                    )
                    existing_by_idem = cur.fetchone()

                existing_by_id = None
                if requested_job_id is not None:
                    cur.execute("SELECT * FROM jobs WHERE job_id = ?", (requested_job_id,))
                    existing_by_id = cur.fetchone()

                if existing_by_idem is not None:
                    if requested_job_id is not None and existing_by_idem["job_id"] != requested_job_id:
                        cur.execute("ROLLBACK")
                        return "conflict", None
                    if existing_by_idem["normalized_sources_json"] != norm_json:
                        cur.execute("ROLLBACK")
                        return "conflict", None
                    cur.execute("COMMIT")
                    return "idempotent", self._row_to_job_dict(existing_by_idem)

                if existing_by_id is not None:
                    if existing_by_id["tenant_id"] != tenant_id:
                        cur.execute("ROLLBACK")
                        return "forbidden", None
                    if existing_by_id["normalized_sources_json"] != norm_json:
                        cur.execute("ROLLBACK")
                        return "conflict", None
                    cur.execute("COMMIT")
                    return "idempotent", self._row_to_job_dict(existing_by_id)

                job_id = requested_job_id if requested_job_id is not None else generated_job_id
                cur.execute(
                    """
                    INSERT INTO jobs (
                        job_id, tenant_id, idempotency_key, status, sources_json, normalized_sources_json,
                        max_concurrency, priority, created_at, updated_at
                    ) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        tenant_id,
                        idempotency_key,
                        sources_json,
                        norm_json,
                        max_concurrency,
                        priority,
                        now,
                        now,
                    ),
                )
                for idx, (abs_path, source_file, is_bin) in enumerate(resolved_files):
                    cur.execute(
                        """
                        INSERT INTO job_files (job_id, file_idx, abs_path, source_file, is_binary, byte_offset, next_line_no, done)
                        VALUES (?, ?, ?, ?, ?, 0, 1, 0)
                        """,
                        (job_id, idx, abs_path, source_file, 1 if is_bin else 0),
                    )
                cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,))
                row = cur.fetchone()
                cur.execute("COMMIT")
                return "created", self._row_to_job_dict(row)
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def get_job_with_version(self, job_id: str) -> tuple[dict[str, Any], int] | None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_job_dict(row), int(row["state_version"])

    def get_job_meta(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "SELECT job_id, tenant_id, status, max_concurrency, priority, state_version FROM jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None

    def list_jobs(
        self, *, tenant_id: str, status: str | None = None, limit: int = 100, offset: int = 0
    ) -> tuple[int, list[dict[str, Any]]]:
        with self._lock:
            cur = self._conn.cursor()
            if status:
                cur.execute(
                    "SELECT COUNT(*) FROM jobs WHERE tenant_id = ? AND status = ?",
                    (tenant_id, status),
                )
                total = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? AND status = ? ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                    (tenant_id, status, limit, offset),
                )
            else:
                cur.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id = ?", (tenant_id,))
                total = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                    (tenant_id, limit, offset),
                )
            items = [self._row_to_job_dict(r) for r in cur.fetchall()]
            return total, items

    def list_incomplete_job_ids(self) -> list[str]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT job_id FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at ASC")
            return [str(r["job_id"]) for r in cur.fetchall()]

    def count_jobs_by_status(self) -> dict[str, int]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status")
            res = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in cur.fetchall():
                res[str(r["status"])] = int(r["cnt"])
            return res

    def update_job_status(
        self, job_id: str, status: str, *, error_message: str | None = None
    ) -> int:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                if status == "completed":
                    cur.execute(
                        """
                        UPDATE jobs
                        SET status = ?, updated_at = ?, completed_at = COALESCE(completed_at, ?),
                            error_message = ?, state_version = state_version + 1
                        WHERE job_id = ?
                        """,
                        (status, now, completed_at, error_message, job_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE jobs
                        SET status = ?, updated_at = ?, error_message = ?,
                            state_version = state_version + 1
                        WHERE job_id = ?
                        """,
                        (status, now, error_message, job_id),
                    )
                cur.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,))
                row = cur.fetchone()
                cur.execute("COMMIT")
                return int(row["state_version"]) if row else 0
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def get_job_files(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "SELECT * FROM job_files WHERE job_id = ? ORDER BY file_idx ASC",
                (job_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def commit_batch(
        self,
        *,
        job_id: str,
        file_idx: int,
        new_byte_offset: int,
        new_line_no: int,
        file_done: bool,
        stats_delta: dict[str, int],
        cleaned_records: list[dict[str, Any]],
        dlq_items: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int]:
        """在单个 ACID 事务中完成：去重、聚合更新、DLQ 落盘、检查点推进与待上传分片序号分配。"""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                accepted: list[dict[str, Any]] = []
                dup_count = 0

                for rec in cleaned_records:
                    cur.execute(
                        "INSERT OR IGNORE INTO seen_events (job_id, event_id) VALUES (?, ?)",
                        (job_id, rec["event_id"]),
                    )
                    if cur.rowcount == 1:
                        accepted.append(rec)
                    else:
                        dup_count += 1

                if accepted:
                    batch_aggs: dict[str, list[Any]] = {}
                    for rec in accepted:
                        agg_key = f"{rec['device_id']}::{rec['metric']}"
                        val = float(rec["value"])
                        entry = batch_aggs.get(agg_key)
                        if entry is None:
                            batch_aggs[agg_key] = [
                                rec["device_id"],
                                rec["metric"],
                                rec["unit"],
                                1,
                                val,
                                val,
                                val,
                            ]
                        else:
                            entry[3] += 1
                            if val < entry[4]:
                                entry[4] = val
                            if val > entry[5]:
                                entry[5] = val
                            entry[6] += val

                    for agg_key, (dev_id, metric, unit, cnt, mn, mx, sm) in batch_aggs.items():
                        cur.execute(
                            """
                            INSERT INTO job_aggregates (job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(job_id, agg_key) DO UPDATE SET
                                count = count + excluded.count,
                                min_val = MIN(min_val, excluded.min_val),
                                max_val = MAX(max_val, excluded.max_val),
                                sum_val = sum_val + excluded.sum_val,
                                unit = CASE WHEN unit = '' THEN excluded.unit ELSE unit END
                            """,
                            (job_id, agg_key, dev_id, metric, unit, cnt, mn, mx, sm),
                        )

                inserted_dlq: list[dict[str, Any]] = []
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
                            int(item["source_offset"]),
                            item["raw_payload"],
                            json.dumps(item["raw_record"], ensure_ascii=False)
                            if item["raw_record"] is not None
                            else None,
                            item["created_at"],
                        ),
                    )
                    if cur.rowcount == 1:
                        inserted_dlq.append(item)

                pending_shard: dict[str, Any] | None = None
                if accepted:
                    cur.execute("SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,))
                    part_seq = int(cur.fetchone()["next_part_seq"])
                    object_key = f"jobs/{job_id}/clean/part-{part_seq:06d}.ndjson"
                    payload_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in accepted) + "\n"
                    ).encode("utf-8")
                    sha256_hex = hashlib.sha256(payload_bytes).hexdigest()
                    cur.execute(
                        """
                        INSERT INTO pending_shards (job_id, part_seq, object_key, sha256, payload, uploaded)
                        VALUES (?, ?, ?, ?, ?, 0)
                        """,
                        (job_id, part_seq, object_key, sha256_hex, payload_bytes),
                    )
                    cur.execute(
                        "UPDATE jobs SET next_part_seq = next_part_seq + 1 WHERE job_id = ?",
                        (job_id,),
                    )
                    pending_shard = {
                        "job_id": job_id,
                        "part_seq": part_seq,
                        "object_key": object_key,
                        "sha256": sha256_hex,
                        "payload": payload_bytes,
                    }

                cur.execute(
                    """
                    UPDATE job_files
                    SET byte_offset = ?, next_line_no = ?, done = ?
                    WHERE job_id = ? AND file_idx = ?
                    """,
                    (int(new_byte_offset), int(new_line_no), 1 if file_done else 0, job_id, int(file_idx)),
                )

                valid_delta = len(accepted)
                dlq_delta = len(inserted_dlq)
                total_rec_delta = valid_delta + dup_count + dlq_delta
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
                        updated_at = ?,
                        state_version = state_version + 1
                    WHERE job_id = ?
                    """,
                    (
                        int(stats_delta.get("total_frames", 0)),
                        int(stats_delta.get("control_frames", 0)),
                        int(stats_delta.get("corrupt_frames", 0)),
                        int(stats_delta.get("encoding_fallbacks", 0)),
                        total_rec_delta,
                        valid_delta,
                        dup_count,
                        dlq_delta,
                        now,
                        job_id,
                    ),
                )
                cur.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,))
                new_ver = int(cur.fetchone()["state_version"])
                cur.execute("COMMIT")
                return pending_shard, inserted_dlq, new_ver
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def mark_shard_uploaded(self, job_id: str, part_seq: int) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "UPDATE pending_shards SET uploaded = 1, payload = NULL WHERE job_id = ? AND part_seq = ?",
                (job_id, int(part_seq)),
            )

    def get_unuploaded_shards(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                SELECT job_id, part_seq, object_key, sha256, payload
                FROM pending_shards
                WHERE job_id = ? AND uploaded = 0
                ORDER BY part_seq ASC
                """,
                (job_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def mark_dlq_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                cur.executemany(
                    "UPDATE dlq_records SET broker_published = 1 WHERE dlq_id = ?",
                    [(did,) for did in dlq_ids],
                )
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def get_unpublished_dlq(self, job_id: str, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                SELECT * FROM dlq_records
                WHERE job_id = ? AND broker_published = 0
                ORDER BY created_at ASC, dlq_id ASC
                LIMIT ?
                """,
                (job_id, limit),
            )
            return [self._row_to_dlq_dict(r) for r in cur.fetchall()]

    def _row_to_dlq_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "dlq_id": r["dlq_id"],
            "job_id": r["job_id"],
            "stage": r["stage"],
            "error_code": r["error_code"],
            "error_message": r["error_message"],
            "source_file": r["source_file"],
            "source_offset": int(r["source_offset"]),
            "raw_payload": r["raw_payload"],
            "raw_record": json.loads(r["raw_record_json"]) if r["raw_record_json"] is not None else None,
            "created_at": r["created_at"],
            "replayed": bool(r["replayed"]),
            "replay_attempts": int(r["replay_attempts"]),
        }

    def query_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        limit: int | None = 100,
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
        if dlq_ids is not None:
            if not dlq_ids:
                return 0, []
            placeholders = ",".join("?" for _ in dlq_ids)
            clauses.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)

        where_sql = " AND ".join(clauses)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(f"SELECT COUNT(*) FROM dlq_records WHERE {where_sql}", params)
            total = int(cur.fetchone()[0])

            query = f"SELECT * FROM dlq_records WHERE {where_sql} ORDER BY source_file ASC, source_offset ASC, dlq_id ASC"
            qparams = list(params)
            if limit is not None:
                query += " LIMIT ? OFFSET ?"
                qparams.extend([int(limit), int(offset)])
            cur.execute(query, qparams)
            return total, [self._row_to_dlq_dict(r) for r in cur.fetchall()]

    def apply_dlq_replay(
        self,
        *,
        job_id: str,
        resolved_pairs: list[tuple[str, dict[str, Any]]],
        failed_ids: list[str],
    ) -> tuple[dict[str, Any] | None, int]:
        """原子提交 DLQ 重放结果：幂等去重、更新计数与聚合、写入待上传分片并递增 state_version。"""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                accepted: list[dict[str, Any]] = []
                dup_count = 0
                resolved_cnt = 0

                for dlq_id, rec in resolved_pairs:
                    cur.execute("SELECT replayed FROM dlq_records WHERE dlq_id = ? AND job_id = ?", (dlq_id, job_id))
                    row = cur.fetchone()
                    if row is None or int(row["replayed"]) == 1:
                        continue
                    cur.execute(
                        "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (dlq_id,),
                    )
                    resolved_cnt += 1
                    cur.execute(
                        "INSERT OR IGNORE INTO seen_events (job_id, event_id) VALUES (?, ?)",
                        (job_id, rec["event_id"]),
                    )
                    if cur.rowcount == 1:
                        accepted.append(rec)
                    else:
                        dup_count += 1

                for dlq_id in failed_ids:
                    cur.execute(
                        "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ? AND job_id = ? AND replayed = 0",
                        (dlq_id, job_id),
                    )

                if accepted:
                    for rec in accepted:
                        agg_key = f"{rec['device_id']}::{rec['metric']}"
                        val = float(rec["value"])
                        cur.execute(
                            """
                            INSERT INTO job_aggregates (job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                            ON CONFLICT(job_id, agg_key) DO UPDATE SET
                                count = count + 1,
                                min_val = MIN(min_val, excluded.min_val),
                                max_val = MAX(max_val, excluded.max_val),
                                sum_val = sum_val + excluded.sum_val,
                                unit = CASE WHEN unit = '' THEN excluded.unit ELSE unit END
                            """,
                            (job_id, agg_key, rec["device_id"], rec["metric"], rec["unit"], val, val, val),
                        )

                pending_shard: dict[str, Any] | None = None
                if accepted:
                    cur.execute("SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,))
                    part_seq = int(cur.fetchone()["next_part_seq"])
                    object_key = f"jobs/{job_id}/clean/part-{part_seq:06d}.ndjson"
                    payload_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in accepted) + "\n"
                    ).encode("utf-8")
                    sha256_hex = hashlib.sha256(payload_bytes).hexdigest()
                    cur.execute(
                        """
                        INSERT INTO pending_shards (job_id, part_seq, object_key, sha256, payload, uploaded)
                        VALUES (?, ?, ?, ?, ?, 0)
                        """,
                        (job_id, part_seq, object_key, sha256_hex, payload_bytes),
                    )
                    cur.execute(
                        "UPDATE jobs SET next_part_seq = next_part_seq + 1 WHERE job_id = ?",
                        (job_id,),
                    )
                    pending_shard = {
                        "job_id": job_id,
                        "part_seq": part_seq,
                        "object_key": object_key,
                        "sha256": sha256_hex,
                        "payload": payload_bytes,
                    }

                if resolved_cnt > 0:
                    cur.execute(
                        """
                        UPDATE jobs SET
                            valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = dlq_records - ?,
                            updated_at = ?,
                            state_version = state_version + 1
                        WHERE job_id = ?
                        """,
                        (len(accepted), dup_count, resolved_cnt, now, job_id),
                    )
                cur.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,))
                new_ver = int(cur.fetchone()["state_version"])
                cur.execute("COMMIT")
                return pending_shard, new_ver
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def get_summary_with_version(
        self, job_id: str, *, degraded_cache: bool = False
    ) -> tuple[dict[str, Any], int] | None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,))
            job = cur.fetchone()
            if job is None:
                return None
            total_r = int(job["total_records"])
            valid_r = int(job["valid_records"])
            dup_r = int(job["duplicate_records"])
            dlq_r = int(job["dlq_records"])
            balanced = total_r == (valid_r + dup_r + dlq_r)

            cur.execute(
                "SELECT * FROM job_aggregates WHERE job_id = ? ORDER BY agg_key ASC",
                (job_id,),
            )
            aggregates: dict[str, Any] = {}
            for row in cur.fetchall():
                cnt = int(row["count"])
                sm = round(float(row["sum_val"]), 4)
                avg = round(float(row["sum_val"]) / cnt, 4) if cnt > 0 else 0.0
                aggregates[row["agg_key"]] = {
                    "device_id": row["device_id"],
                    "metric": row["metric"],
                    "unit": row["unit"],
                    "count": cnt,
                    "min": round(float(row["min_val"]), 4),
                    "max": round(float(row["max_val"]), 4),
                    "sum": sm,
                    "avg": avg,
                }

            summary = {
                "job_id": job["job_id"],
                "tenant_id": job["tenant_id"],
                "status": job["status"],
                "conservation": {
                    "total_records": total_r,
                    "valid_records": valid_r,
                    "duplicate_records": dup_r,
                    "dlq_records": dlq_r,
                    "balanced": balanced,
                },
                "aggregates": aggregates,
                "degraded_cache": degraded_cache,
            }
            return summary, int(job["state_version"])
