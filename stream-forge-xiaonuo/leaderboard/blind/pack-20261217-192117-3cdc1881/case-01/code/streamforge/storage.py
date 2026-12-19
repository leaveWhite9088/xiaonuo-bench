# -*- coding: utf-8 -*-
"""持久化状态存储层（SQLite WAL + 版本化 Schema + 原子检查点与有界内存去重）。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

SCHEMA_VERSION = 2

PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HubStorage:
    """单写入连接 + 线程锁封装的 SQLite WAL 持久化存储。

    设计要点：
    - PRAGMA journal_mode=WAL, synchronous=FULL 确保强杀不丢已提交检查点；
    - PRAGMA cache_size=-8192 (8 MiB) 与 mmap_size=0 保证高基数去重场景下内存严格有界；
    - seen_events 使用 WITHOUT ROWID 主键表，磁盘体积与 IO 减半；
    - clean_parts 与 pending_blobs 在同一事务落库，上传确认后再删除 blob，彻底消除崩溃丢片与分片号竞态；
    - jobs.rev 单调递增，用于版本化缓存防旧值回填竞态；
    - jobs.summary_dirty 标记汇总对象待刷新，支持故障重启自愈。
    """

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "streamforge.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._configure_and_migrate()

    def _configure_and_migrate(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
            self._conn.execute("PRAGMA busy_timeout = 15000")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA cache_size = -8192")  # <= 8 MiB page cache
            self._conn.execute("PRAGMA mmap_size = 0")
            self._conn.execute("PRAGMA temp_store = FILE")
            self._conn.execute("PRAGMA wal_autocheckpoint = 1000")

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            row = self._conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
            cur_ver = int(row["value"]) if row else 0

            if cur_ver < 1:
                self._apply_v1_schema()
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '1')"
                )
                cur_ver = 1

            if cur_ver < 2:
                self._apply_v2_migration()
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '2')"
                )

    def _table_columns(self, table_name: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(r["name"]) for r in rows}

    def _apply_v2_migration(self) -> None:
        """Stage 1 -> Stage 2 原地无损迁表：保留全部历史作业、去重、聚合与死信并自动归属 default 租户。"""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            job_cols = self._table_columns("jobs")
            if "tenant_id" not in job_cols:
                self._conn.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status_created ON jobs (tenant_id, status, created_at)"
            )

            ik_cols = self._table_columns("idempotency_keys")
            if "tenant_id" not in ik_cols:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS idempotency_keys_v2 (
                        tenant_id TEXT NOT NULL DEFAULT 'default',
                        idempotency_key TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        sources_hash TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, idempotency_key)
                    ) WITHOUT ROWID
                    """
                )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO idempotency_keys_v2 (tenant_id, idempotency_key, job_id, sources_hash, created_at)
                    SELECT COALESCE(j.tenant_id, 'default'), ik.idempotency_key, ik.job_id, ik.sources_hash, ik.created_at
                    FROM idempotency_keys ik
                    LEFT JOIN jobs j ON j.job_id = ik.job_id
                    """
                )
                self._conn.execute("DROP TABLE idempotency_keys")
                self._conn.execute("ALTER TABLE idempotency_keys_v2 RENAME TO idempotency_keys")

            dlq_cols = self._table_columns("dlq_entries")
            if "frame_tenant_id" not in dlq_cols:
                self._conn.execute("ALTER TABLE dlq_entries ADD COLUMN frame_tenant_id TEXT")

            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def _apply_v1_schema(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    sources_hash TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    idempotency_key TEXT,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    rev INTEGER NOT NULL DEFAULT 1,
                    summary_dirty INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs (status, created_at)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    idempotency_key TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    sources_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_sources (
                    job_id TEXT NOT NULL,
                    source_idx INTEGER NOT NULL,
                    abs_path TEXT NOT NULL,
                    rel_name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    byte_offset INTEGER NOT NULL DEFAULT 0,
                    line_offset INTEGER NOT NULL DEFAULT 1,
                    completed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (job_id, source_idx)
                ) WITHOUT ROWID
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_events (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY (job_id, event_id)
                ) WITHOUT ROWID
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS aggregates (
                    job_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL,
                    PRIMARY KEY (job_id, device_id, metric)
                ) WITHOUT ROWID
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dlq_entries (
                    dlq_id TEXT NOT NULL,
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
                    broker_published INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (job_id, dlq_id)
                ) WITHOUT ROWID
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dlq_job_filter ON dlq_entries (job_id, error_code, stage)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dlq_unpublished ON dlq_entries (job_id, broker_published) WHERE broker_published = 0"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS clean_parts (
                    job_id TEXT NOT NULL,
                    part_seq INTEGER NOT NULL,
                    object_key TEXT NOT NULL,
                    record_count INTEGER NOT NULL,
                    byte_size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    uploaded_at TEXT,
                    PRIMARY KEY (job_id, part_seq)
                ) WITHOUT ROWID
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_clean_parts_pending ON clean_parts (job_id, status) WHERE status = 'pending'"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_blobs (
                    job_id TEXT NOT NULL,
                    part_seq INTEGER NOT NULL,
                    body BLOB NOT NULL,
                    PRIMARY KEY (job_id, part_seq)
                ) WITHOUT ROWID
                """
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_job_dict(row: sqlite3.Row, *, degraded_cache: bool = False) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "tenant_id": str(row["tenant_id"]),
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
            "degraded_cache": bool(degraded_cache),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def check_idempotency(
        self,
        *,
        tenant_id: str = "default",
        job_id: str | None,
        idempotency_key: str | None,
        sources_hash: str,
    ) -> tuple[str, dict[str, Any] | None, int | None]:
        """按 (tenant_id, idempotency_key) 与 job_id 归属预检查幂等/冲突/越权（无副作用）。

        返回 (outcome, job_dict_or_none, rev_or_none):
        - ('miss', None, None)
        - ('hit', job_dict, rev)
        - ('conflict', None, None)
        - ('forbidden', None, None)
        """
        with self._lock:
            if idempotency_key:
                row = self._conn.execute(
                    "SELECT job_id, sources_hash FROM idempotency_keys WHERE tenant_id = ? AND idempotency_key = ?",
                    (tenant_id, idempotency_key),
                ).fetchone()
                if row:
                    if row["sources_hash"] != sources_hash:
                        return "conflict", None, None
                    jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
                    if jrow:
                        if str(jrow["tenant_id"]) != tenant_id:
                            return "forbidden", None, None
                        return "hit", self._row_to_job_dict(jrow), int(jrow["rev"])
            if job_id:
                jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if jrow:
                    if str(jrow["tenant_id"]) != tenant_id:
                        return "forbidden", None, None
                    if jrow["sources_hash"] != sources_hash:
                        return "conflict", None, None
                    return "hit", self._row_to_job_dict(jrow), int(jrow["rev"])
            return "miss", None, None

    def create_job_atomic(
        self,
        *,
        tenant_id: str = "default",
        job_id: str,
        sources: list[str],
        sources_hash: str,
        source_entries: list[tuple[str, str, str]],
        max_concurrency: int,
        priority: str,
        idempotency_key: str | None,
    ) -> tuple[str, dict[str, Any] | None, int | None]:
        """在 BEGIN IMMEDIATE 事务中原子检查租户幂等/越权并创建作业。

        返回 ('created' | 'hit' | 'conflict' | 'forbidden', job_dict, rev)。
        """
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if idempotency_key:
                    row = self._conn.execute(
                        "SELECT job_id, sources_hash FROM idempotency_keys WHERE tenant_id = ? AND idempotency_key = ?",
                        (tenant_id, idempotency_key),
                    ).fetchone()
                    if row:
                        if row["sources_hash"] != sources_hash:
                            self._conn.execute("ROLLBACK")
                            return "conflict", None, None
                        jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
                        self._conn.execute("COMMIT")
                        if jrow:
                            if str(jrow["tenant_id"]) != tenant_id:
                                return "forbidden", None, None
                            return "hit", self._row_to_job_dict(jrow), int(jrow["rev"])
                        return "conflict", None, None

                jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if jrow:
                    if str(jrow["tenant_id"]) != tenant_id:
                        self._conn.execute("ROLLBACK")
                        return "forbidden", None, None
                    if jrow["sources_hash"] != sources_hash:
                        self._conn.execute("ROLLBACK")
                        return "conflict", None, None
                    if idempotency_key:
                        self._conn.execute(
                            "INSERT OR IGNORE INTO idempotency_keys (tenant_id, idempotency_key, job_id, sources_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                            (tenant_id, idempotency_key, job_id, sources_hash, now),
                        )
                    self._conn.execute("COMMIT")
                    return "hit", self._row_to_job_dict(jrow), int(jrow["rev"])

                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, tenant_id, status, sources_json, sources_hash, max_concurrency, priority,
                        idempotency_key, rev, created_at, updated_at
                    ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        job_id,
                        tenant_id,
                        json.dumps(sources, ensure_ascii=False),
                        sources_hash,
                        max_concurrency,
                        priority,
                        idempotency_key,
                        now,
                        now,
                    ),
                )
                if idempotency_key:
                    self._conn.execute(
                        "INSERT INTO idempotency_keys (tenant_id, idempotency_key, job_id, sources_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                        (tenant_id, idempotency_key, job_id, sources_hash, now),
                    )
                for idx, (abs_path, rel_name, kind) in enumerate(source_entries):
                    self._conn.execute(
                        """
                        INSERT INTO job_sources (job_id, source_idx, abs_path, rel_name, kind, byte_offset, line_offset, completed)
                        VALUES (?, ?, ?, ?, ?, 0, 1, 0)
                        """,
                        (job_id, idx, abs_path, rel_name, kind),
                    )
                created = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                self._conn.execute("COMMIT")
                return "created", self._row_to_job_dict(created), int(created["rev"])
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_job_auth_and_rev(self, job_id: str) -> tuple[str, int] | None:
        with self._lock:
            row = self._conn.execute("SELECT tenant_id, rev FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return None
            return str(row["tenant_id"]), int(row["rev"])

    def get_job_rev(self, job_id: str) -> int | None:
        with self._lock:
            row = self._conn.execute("SELECT rev FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return int(row["rev"]) if row else None

    def get_job_with_rev(self, job_id: str) -> tuple[dict[str, Any], int] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return None
            return self._row_to_job_dict(row), int(row["rev"])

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
                total = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE tenant_id = ? AND status = ?",
                        (tenant_id, status),
                    ).fetchone()[0]
                )
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? AND status = ? ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                    (tenant_id, status, limit, offset),
                ).fetchall()
            else:
                total = int(
                    self._conn.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id = ?", (tenant_id,)).fetchone()[0]
                )
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                    (tenant_id, limit, offset),
                ).fetchall()
            return total, [self._row_to_job_dict(r) for r in rows]

    def get_job_counts_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            counts = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                counts[str(r["status"])] = int(r["cnt"])
            return counts

    def get_jobs_needing_recovery(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT j.* FROM jobs j
                LEFT JOIN clean_parts cp ON j.job_id = cp.job_id AND cp.status = 'pending'
                LEFT JOIN dlq_entries d ON j.job_id = d.job_id AND d.broker_published = 0
                WHERE j.status IN ('queued', 'running')
                   OR j.summary_dirty = 1
                   OR cp.part_seq IS NOT NULL
                   OR d.dlq_id IS NOT NULL
                ORDER BY j.created_at ASC
                """
            ).fetchall()
            return [
                {
                    "job_id": r["job_id"],
                    "tenant_id": str(r["tenant_id"]),
                    "status": r["status"],
                    "priority": r["priority"],
                    "max_concurrency": int(r["max_concurrency"]),
                    "summary_dirty": int(r["summary_dirty"]),
                }
                for r in rows
            ]

    def get_job_sources(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_sources WHERE job_id = ? ORDER BY source_idx ASC",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def set_job_status(self, job_id: str, status: str, *, error_message: str | None = None, completed: bool = False) -> tuple[int, int]:
        """更新作业状态并递增 rev，返回 (old_rev, new_rev)。"""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT rev FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if not row:
                    self._conn.execute("ROLLBACK")
                    return 0, 0
                old_rev = int(row["rev"])
                new_rev = old_rev + 1
                if completed:
                    self._conn.execute(
                        """
                        UPDATE jobs SET status = ?, error_message = ?, completed_at = ?, updated_at = ?, rev = ?, summary_dirty = 1
                        WHERE job_id = ?
                        """,
                        (status, error_message, now, now, new_rev, job_id),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE jobs SET status = ?, error_message = ?, updated_at = ?, rev = ?
                        WHERE job_id = ?
                        """,
                        (status, error_message, now, new_rev, job_id),
                    )
                self._conn.execute("COMMIT")
                return old_rev, new_rev
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_summary_dirty(self, job_id: str, dirty: bool) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET summary_dirty = ? WHERE job_id = ?",
                (1 if dirty else 0, job_id),
            )

    def commit_source_batch(
        self,
        *,
        job_id: str,
        source_idx: int,
        next_byte_offset: int,
        next_line_offset: int,
        source_completed: bool,
        frame_stats_delta: dict[str, int],
        cleaned_records: list[dict[str, Any]],
        dlq_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """单个原子事务完成：去重 + 聚合 + 死信写入 + 分片号分配与待上传 blob + 检查点推进 + 计数累加。"""
        import hashlib

        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                jrow = self._conn.execute(
                    "SELECT next_part_seq, rev FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if not jrow:
                    self._conn.execute("ROLLBACK")
                    raise KeyError(f"job not found: {job_id}")

                old_rev = int(jrow["rev"])
                next_part_seq = int(jrow["next_part_seq"])

                unique_lines: list[bytes] = []
                agg_deltas: dict[tuple[str, str], list[Any]] = {}
                valid_added = 0
                dup_added = 0

                for rec in cleaned_records:
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO seen_events (job_id, event_id) VALUES (?, ?)",
                        (job_id, rec["event_id"]),
                    )
                    if cur.rowcount == 1:
                        valid_added += 1
                        unique_lines.append((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
                        key = (rec["device_id"], rec["metric"])
                        val = float(rec["value"])
                        agg = agg_deltas.get(key)
                        if agg is None:
                            agg_deltas[key] = [rec["unit"], 1, val, val, val]
                        else:
                            agg[1] += 1
                            if val < agg[2]:
                                agg[2] = val
                            if val > agg[3]:
                                agg[3] = val
                            agg[4] += val
                    else:
                        dup_added += 1

                for (dev_id, metric), (unit, cnt, mn, mx, sm) in agg_deltas.items():
                    self._conn.execute(
                        """
                        INSERT INTO aggregates (job_id, device_id, metric, unit, count, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id, device_id, metric) DO UPDATE SET
                            unit = excluded.unit,
                            count = aggregates.count + excluded.count,
                            min_val = MIN(aggregates.min_val, excluded.min_val),
                            max_val = MAX(aggregates.max_val, excluded.max_val),
                            sum_val = aggregates.sum_val + excluded.sum_val
                        """,
                        (job_id, dev_id, metric, unit, cnt, mn, mx, sm),
                    )

                dlq_added = 0
                for d in dlq_items:
                    raw_rec_json = (
                        json.dumps(d["raw_record"], ensure_ascii=False) if d["raw_record"] is not None else None
                    )
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO dlq_entries (
                            dlq_id, job_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, broker_published, frame_tenant_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?)
                        """,
                        (
                            d["dlq_id"],
                            job_id,
                            d["stage"],
                            d["error_code"],
                            d["error_message"],
                            d["source_file"],
                            int(d["source_offset"]),
                            d["raw_payload"],
                            raw_rec_json,
                            d["created_at"],
                            d.get("frame_tenant_id"),
                        ),
                    )
                    if cur.rowcount == 1:
                        dlq_added += 1

                pending_part: dict[str, Any] | None = None
                if unique_lines:
                    body = b"".join(unique_lines)
                    sha256 = hashlib.sha256(body).hexdigest()
                    part_seq = next_part_seq
                    next_part_seq += 1
                    object_key = f"jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
                    self._conn.execute(
                        """
                        INSERT INTO clean_parts (
                            job_id, part_seq, object_key, record_count, byte_size, sha256, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                        """,
                        (job_id, part_seq, object_key, valid_added, len(body), sha256, now),
                    )
                    self._conn.execute(
                        "INSERT INTO pending_blobs (job_id, part_seq, body) VALUES (?, ?, ?)",
                        (job_id, part_seq, body),
                    )
                    pending_part = {
                        "part_seq": part_seq,
                        "object_key": object_key,
                        "byte_size": len(body),
                        "sha256": sha256,
                        "record_count": valid_added,
                    }

                total_records_added = valid_added + dup_added + dlq_added
                total_frames_d = int(frame_stats_delta.get("total_frames", 0))
                ctrl_frames_d = int(frame_stats_delta.get("control_frames", 0))
                corrupt_frames_d = int(frame_stats_delta.get("corrupt_frames", 0))
                enc_fb_d = int(frame_stats_delta.get("encoding_fallbacks", 0))

                self._conn.execute(
                    """
                    UPDATE job_sources
                    SET byte_offset = ?, line_offset = ?, completed = ?
                    WHERE job_id = ? AND source_idx = ?
                    """,
                    (next_byte_offset, next_line_offset, 1 if source_completed else 0, job_id, source_idx),
                )

                new_rev = old_rev + 1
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
                        next_part_seq = ?,
                        summary_dirty = CASE WHEN ? > 0 OR ? > 0 THEN 1 ELSE summary_dirty END,
                        rev = ?,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        total_frames_d,
                        ctrl_frames_d,
                        corrupt_frames_d,
                        enc_fb_d,
                        total_records_added,
                        valid_added,
                        dup_added,
                        dlq_added,
                        next_part_seq,
                        valid_added,
                        dlq_added,
                        new_rev,
                        now,
                        job_id,
                    ),
                )
                self._conn.execute("COMMIT")
                return {
                    "old_rev": old_rev,
                    "new_rev": new_rev,
                    "valid_added": valid_added,
                    "dup_added": dup_added,
                    "dlq_added": dlq_added,
                    "pending_part": pending_part,
                }
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_pending_clean_parts(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT cp.part_seq, cp.object_key, cp.record_count, cp.byte_size, cp.sha256, pb.body
                FROM clean_parts cp
                JOIN pending_blobs pb ON cp.job_id = pb.job_id AND cp.part_seq = pb.part_seq
                WHERE cp.job_id = ? AND cp.status = 'pending'
                ORDER BY cp.part_seq ASC
                """,
                (job_id,),
            ).fetchall()
            return [
                {
                    "part_seq": int(r["part_seq"]),
                    "object_key": r["object_key"],
                    "record_count": int(r["record_count"]),
                    "byte_size": int(r["byte_size"]),
                    "sha256": r["sha256"],
                    "body": bytes(r["body"]),
                }
                for r in rows
            ]

    def mark_clean_part_uploaded(self, job_id: str, part_seq: int) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "UPDATE clean_parts SET status = 'uploaded', uploaded_at = ? WHERE job_id = ? AND part_seq = ?",
                    (now, job_id, part_seq),
                )
                self._conn.execute(
                    "DELETE FROM pending_blobs WHERE job_id = ? AND part_seq = ?",
                    (job_id, part_seq),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_unpublished_dlq(self, job_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM dlq_entries
                WHERE job_id = ? AND broker_published = 0
                ORDER BY dlq_id ASC
                LIMIT ?
                """,
                (job_id, limit),
            ).fetchall()
            return [self._row_to_dlq_dict(r) for r in rows]

    def mark_dlq_published(self, job_id: str, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "UPDATE dlq_entries SET broker_published = 1 WHERE job_id = ? AND dlq_id = ?",
                    [(job_id, did) for did in dlq_ids],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_dlq_dict(row: sqlite3.Row) -> dict[str, Any]:
        raw_rec = json.loads(row["raw_record_json"]) if row["raw_record_json"] is not None else None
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

    def query_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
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
        where_sql = " AND ".join(clauses)

        with self._lock:
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM dlq_entries WHERE {where_sql}", params).fetchone()[0])
            rows = self._conn.execute(
                f"SELECT * FROM dlq_entries WHERE {where_sql} ORDER BY source_file ASC, source_offset ASC, dlq_id ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return total, [self._row_to_dlq_dict(r) for r in rows]

    def build_summary_with_rev(self, job_id: str, *, degraded_cache: bool = False) -> tuple[dict[str, Any], int] | None:
        with self._lock:
            jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not jrow:
                return None
            total_rec = int(jrow["total_records"])
            valid_rec = int(jrow["valid_records"])
            dup_rec = int(jrow["duplicate_records"])
            dlq_rec = int(jrow["dlq_records"])

            agg_rows = self._conn.execute(
                "SELECT * FROM aggregates WHERE job_id = ? ORDER BY device_id ASC, metric ASC",
                (job_id,),
            ).fetchall()
            aggregates: dict[str, dict[str, Any]] = {}
            for ar in agg_rows:
                cnt = int(ar["count"])
                sm = round(float(ar["sum_val"]), 4)
                avg = round(float(ar["sum_val"]) / cnt, 4) if cnt > 0 else 0.0
                mn = round(float(ar["min_val"]), 4)
                mx = round(float(ar["max_val"]), 4)
                aggregates[f"{ar['device_id']}::{ar['metric']}"] = {
                    "device_id": ar["device_id"],
                    "metric": ar["metric"],
                    "unit": ar["unit"],
                    "count": cnt,
                    "min": mn,
                    "max": mx,
                    "sum": sm,
                    "avg": avg,
                }
            summary = {
                "job_id": jrow["job_id"],
                "status": jrow["status"],
                "conservation": {
                    "total_records": total_rec,
                    "valid_records": valid_rec,
                    "duplicate_records": dup_rec,
                    "dlq_records": dlq_rec,
                    "balanced": total_rec == (valid_rec + dup_rec + dlq_rec),
                },
                "aggregates": aggregates,
                "degraded_cache": bool(degraded_cache),
            }
            return summary, int(jrow["rev"])

    def replay_dlq_atomic(
        self,
        *,
        job_id: str,
        tenant_id: str = "default",
        error_code: str | None,
        stage: str | None,
        dlq_ids: list[str] | None,
        override_fixes: dict[str, Any] | None,
        dry_run: bool,
        clean_fn,
        tenant_re,
    ) -> dict[str, Any]:
        """在 BEGIN IMMEDIATE 事务中串行执行幂等 DLQ 重放，校验租户归属并杜绝并发重复重放竞态。"""
        import hashlib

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
                return {
                    "result": {
                        "job_id": job_id,
                        "matched": 0,
                        "replayed": 0,
                        "resolved": 0,
                        "still_failed": 0,
                        "skipped_already_replayed": 0,
                        "dry_run": dry_run,
                    },
                    "old_rev": None,
                    "new_rev": None,
                    "changed": False,
                    "job_status": None,
                }
            placeholders = ",".join("?" for _ in dlq_ids)
            clauses.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)
        where_sql = " AND ".join(clauses)
        now = utc_now_iso()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                jrow = self._conn.execute(
                    "SELECT tenant_id, status, next_part_seq, rev FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if not jrow:
                    self._conn.execute("ROLLBACK")
                    raise KeyError(f"job not found: {job_id}")
                if str(jrow["tenant_id"]) != tenant_id:
                    self._conn.execute("ROLLBACK")
                    raise PermissionError(f"job {job_id} does not belong to tenant {tenant_id}")

                owner_tenant = str(jrow["tenant_id"])
                old_rev = int(jrow["rev"])
                next_part_seq = int(jrow["next_part_seq"])
                job_status = str(jrow["status"])

                rows = self._conn.execute(f"SELECT * FROM dlq_entries WHERE {where_sql}", params).fetchall()
                matched = len(rows)
                skipped = 0
                resolved = 0
                still_failed = 0
                valid_added = 0
                dup_added = 0
                unique_lines: list[bytes] = []
                agg_deltas: dict[tuple[str, str], list[Any]] = {}

                resolved_ids: list[str] = []
                failed_ids: list[str] = []

                for r in rows:
                    if int(r["replayed"]) == 1:
                        skipped += 1
                        continue
                    raw_rec = json.loads(r["raw_record_json"]) if r["raw_record_json"] is not None else None
                    if override_fixes:
                        merged = dict(raw_rec) if isinstance(raw_rec, dict) else {}
                        merged.update(override_fixes)
                    elif isinstance(raw_rec, dict):
                        merged = dict(raw_rec)
                    else:
                        merged = None

                    if merged is None:
                        still_failed += 1
                        failed_ids.append(r["dlq_id"])
                        continue

                    cleaned, err_code, _err_msg = clean_fn(merged)
                    if err_code is not None or cleaned is None:
                        still_failed += 1
                        failed_ids.append(r["dlq_id"])
                        continue

                    resolved += 1
                    resolved_ids.append(r["dlq_id"])
                    if not dry_run:
                        cur = self._conn.execute(
                            "INSERT OR IGNORE INTO seen_events (job_id, event_id) VALUES (?, ?)",
                            (job_id, cleaned["event_id"]),
                        )
                        if cur.rowcount == 1:
                            valid_added += 1
                            frame_tid = r["frame_tenant_id"]
                            rec_tid = merged.get("tenant_id")
                            if isinstance(frame_tid, str) and tenant_re.match(frame_tid):
                                cleaned["tenant_id"] = frame_tid
                            elif isinstance(rec_tid, str) and tenant_re.match(rec_tid.strip()):
                                cleaned["tenant_id"] = rec_tid.strip()
                            else:
                                cleaned["tenant_id"] = owner_tenant
                            unique_lines.append((json.dumps(cleaned, ensure_ascii=False) + "\n").encode("utf-8"))
                            key = (cleaned["device_id"], cleaned["metric"])
                            val = float(cleaned["value"])
                            agg = agg_deltas.get(key)
                            if agg is None:
                                agg_deltas[key] = [cleaned["unit"], 1, val, val, val]
                            else:
                                agg[1] += 1
                                if val < agg[2]:
                                    agg[2] = val
                                if val > agg[3]:
                                    agg[3] = val
                                agg[4] += val
                        else:
                            dup_added += 1

                changed = False
                new_rev = old_rev
                if not dry_run and (resolved_ids or failed_ids):
                    if resolved_ids:
                        self._conn.executemany(
                            "UPDATE dlq_entries SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE job_id = ? AND dlq_id = ?",
                            [(job_id, did) for did in resolved_ids],
                        )
                    if failed_ids:
                        self._conn.executemany(
                            "UPDATE dlq_entries SET replay_attempts = replay_attempts + 1 WHERE job_id = ? AND dlq_id = ?",
                            [(job_id, did) for did in failed_ids],
                        )

                    for (dev_id, metric), (unit, cnt, mn, mx, sm) in agg_deltas.items():
                        self._conn.execute(
                            """
                            INSERT INTO aggregates (job_id, device_id, metric, unit, count, min_val, max_val, sum_val)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(job_id, device_id, metric) DO UPDATE SET
                                unit = excluded.unit,
                                count = aggregates.count + excluded.count,
                                min_val = MIN(aggregates.min_val, excluded.min_val),
                                max_val = MAX(aggregates.max_val, excluded.max_val),
                                sum_val = aggregates.sum_val + excluded.sum_val
                            """,
                            (job_id, dev_id, metric, unit, cnt, mn, mx, sm),
                        )

                    if unique_lines:
                        body = b"".join(unique_lines)
                        sha256 = hashlib.sha256(body).hexdigest()
                        part_seq = next_part_seq
                        next_part_seq += 1
                        object_key = f"jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
                        self._conn.execute(
                            """
                            INSERT INTO clean_parts (
                                job_id, part_seq, object_key, record_count, byte_size, sha256, status, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                            """,
                            (job_id, part_seq, object_key, valid_added, len(body), sha256, now),
                        )
                        self._conn.execute(
                            "INSERT INTO pending_blobs (job_id, part_seq, body) VALUES (?, ?, ?)",
                            (job_id, part_seq, body),
                        )

                    dlq_delta = len(resolved_ids)
                    if dlq_delta > 0:
                        changed = True
                        new_rev = old_rev + 1
                        self._conn.execute(
                            """
                            UPDATE jobs SET
                                valid_records = valid_records + ?,
                                duplicate_records = duplicate_records + ?,
                                dlq_records = dlq_records - ?,
                                next_part_seq = ?,
                                summary_dirty = 1,
                                rev = ?,
                                updated_at = ?
                            WHERE job_id = ?
                            """,
                            (valid_added, dup_added, dlq_delta, next_part_seq, new_rev, now, job_id),
                        )

                self._conn.execute("COMMIT")
                return {
                    "result": {
                        "job_id": job_id,
                        "matched": matched,
                        "replayed": 0 if dry_run else (resolved + still_failed),
                        "resolved": resolved,
                        "still_failed": still_failed,
                        "skipped_already_replayed": skipped,
                        "dry_run": dry_run,
                    },
                    "old_rev": old_rev,
                    "new_rev": new_rev,
                    "changed": changed,
                    "job_status": job_status,
                }
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
