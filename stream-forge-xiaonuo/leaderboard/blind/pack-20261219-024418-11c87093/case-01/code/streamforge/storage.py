# -*- coding: utf-8 -*-
"""持久化存储层：Hub 中心库（hub.db）与每作业独立库（jobs/<hash>.db）。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any


HUB_SCHEMA_VERSION = "2"
JOB_SCHEMA_VERSION = "2"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_id(job_id: str, stage: str, source_file: str, source_offset: int, error_code: str) -> str:
    digest = hashlib.sha256(
        f"{job_id}|{stage}|{source_file}|{source_offset}|{error_code}".encode("utf-8")
    ).hexdigest()[:20]
    return f"dlq-{digest}"


def compute_sources_hash(sources: list[str]) -> str:
    normalized = [str(Path(s).resolve()) for s in sources]
    return hashlib.sha256(json.dumps(normalized, ensure_ascii=False).encode("utf-8")).hexdigest()


def _open_sqlite(path: Path, *, cache_kb: int = 4096) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(f"PRAGMA cache_size=-{cache_kb};")
    conn.execute("PRAGMA mmap_size=0;")
    conn.execute("PRAGMA temp_store=FILE;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def _job_db_filename(job_id: str) -> str:
    return hashlib.sha256(job_id.encode("utf-8")).hexdigest() + ".db"


class HubStore:
    """管理全局作业元数据与持久化幂等键（hub.db）。"""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir.resolve()
        self.jobs_dir = self.state_dir / "jobs"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "hub.db"
        self._lock = threading.RLock()
        self._conn = _open_sqlite(self.db_path, cache_kb=2048)
        self._job_meta: dict[str, tuple[str, int]] = {}
        self._init_schema()
        self._load_meta()

    def _table_columns(self, table_name: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table_name});").fetchall()
        return {str(r["name"]) for r in rows}

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL DEFAULT 'default',
                        status TEXT NOT NULL,
                        sources_json TEXT NOT NULL,
                        sources_hash TEXT NOT NULL,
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
                        error_message TEXT,
                        summary_dirty INTEGER NOT NULL DEFAULT 0,
                        state_version INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        completed_at TEXT,
                        db_file TEXT NOT NULL
                    );
                    """
                )
                # Stage 1 -> Stage 2 在线无损迁表：原地补齐 tenant_id 列，保留全部历史作业与在途进度
                job_cols = self._table_columns("jobs")
                if "tenant_id" not in job_cols:
                    self._conn.execute(
                        "ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default';"
                    )
                    self._conn.execute(
                        "UPDATE jobs SET tenant_id = 'default' WHERE tenant_id IS NULL OR tenant_id = '';"
                    )

                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS idempotency_keys (
                        tenant_id TEXT NOT NULL,
                        idem_key TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        sources_hash TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, idem_key)
                    );
                    """
                )
                # Stage 1 -> Stage 2 在线无损迁表：将幂等键从全局升级为 (tenant_id, idem_key) 联合主键
                idem_cols = self._table_columns("idempotency_keys")
                if "tenant_id" not in idem_cols:
                    self._conn.execute(
                        """
                        CREATE TABLE idempotency_keys_v2 (
                            tenant_id TEXT NOT NULL,
                            idem_key TEXT NOT NULL,
                            job_id TEXT NOT NULL,
                            sources_hash TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, idem_key)
                        );
                        """
                    )
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO idempotency_keys_v2 (tenant_id, idem_key, job_id, sources_hash, created_at)
                        SELECT 'default', idem_key, job_id, sources_hash, created_at FROM idempotency_keys;
                        """
                    )
                    self._conn.execute("DROP TABLE idempotency_keys;")
                    self._conn.execute("ALTER TABLE idempotency_keys_v2 RENAME TO idempotency_keys;")

                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status ON jobs(tenant_id, status);"
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?);",
                    (HUB_SCHEMA_VERSION,),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def _load_meta(self) -> None:
        with self._lock:
            rows = self._conn.execute("SELECT job_id, tenant_id, state_version FROM jobs;").fetchall()
            self._job_meta = {
                str(r["job_id"]): (str(r["tenant_id"] or "default"), int(r["state_version"]))
                for r in rows
            }

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_job_owner_and_version(self, job_id: str) -> tuple[str, int] | None:
        with self._lock:
            meta = self._job_meta.get(job_id)
            if meta is not None:
                return meta
            row = self._conn.execute(
                "SELECT tenant_id, state_version FROM jobs WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            val = (str(row["tenant_id"] or "default"), int(row["state_version"]))
            self._job_meta[job_id] = val
            return val

    def get_cached_version(self, job_id: str) -> int:
        info = self.get_job_owner_and_version(job_id)
        return info[1] if info is not None else 0

    def lookup_existing_job(
        self,
        *,
        tenant_id: str = "default",
        job_id: str | None,
        idem_key: str | None,
        sources_hash: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """按租户维度检查提交是否命中幂等、冲突或跨租户越权。

        返回:
          - ("new", None): 无冲突，可创建新作业
          - ("hit", job_dict): 同租户幂等命中已有作业
          - ("conflict", None): 同租户相同 job_id 或 Idempotency-Key 但 sources 不同
          - ("forbidden", None): job_id 已被其他租户占用
        """
        with self._lock:
            if idem_key:
                row = self._conn.execute(
                    "SELECT job_id, sources_hash FROM idempotency_keys WHERE tenant_id = ? AND idem_key = ?;",
                    (tenant_id, idem_key),
                ).fetchone()
                if row is not None:
                    if str(row["sources_hash"]) != sources_hash:
                        return "conflict", None
                    existing = self._get_job_unlocked(str(row["job_id"]))
                    if existing is not None:
                        if existing["tenant_id"] != tenant_id:
                            return "forbidden", None
                        return "hit", existing

            if job_id:
                jrow = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?;",
                    (job_id,),
                ).fetchone()
                if jrow is not None:
                    owner = str(jrow["tenant_id"] or "default")
                    if owner != tenant_id:
                        return "forbidden", None
                    if str(jrow["sources_hash"]) != sources_hash:
                        return "conflict", None
                    return "hit", self._row_to_job_dict(jrow)

            return "new", None

    def create_job(
        self,
        *,
        tenant_id: str = "default",
        job_id: str,
        sources: list[str],
        sources_hash: str,
        max_concurrency: int,
        priority: str,
        idem_key: str | None,
    ) -> tuple[str, dict[str, Any] | None]:
        """原子创建租户作业与 (tenant_id, idem_key) 幂等记录。

        返回 ("created", job_dict) | ("hit", existing_job_dict) | ("conflict", None) | ("forbidden", None)。
        """
        now = utc_now_iso()
        db_file = _job_db_filename(job_id)
        norm_sources = [str(Path(s).resolve()) for s in sources]

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                if idem_key:
                    row = self._conn.execute(
                        "SELECT job_id, sources_hash FROM idempotency_keys WHERE tenant_id = ? AND idem_key = ?;",
                        (tenant_id, idem_key),
                    ).fetchone()
                    if row is not None:
                        self._conn.execute("ROLLBACK;")
                        if str(row["sources_hash"]) != sources_hash:
                            return "conflict", None
                        existing = self.get_job(str(row["job_id"]))
                        if existing is None:
                            return "conflict", None
                        if existing["tenant_id"] != tenant_id:
                            return "forbidden", None
                        return "hit", existing

                jrow = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?;",
                    (job_id,),
                ).fetchone()
                if jrow is not None:
                    self._conn.execute("ROLLBACK;")
                    owner = str(jrow["tenant_id"] or "default")
                    if owner != tenant_id:
                        return "forbidden", None
                    if str(jrow["sources_hash"]) != sources_hash:
                        return "conflict", None
                    return "hit", self._row_to_job_dict(jrow)

                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, tenant_id, status, sources_json, sources_hash,
                        max_concurrency, priority, created_at, updated_at, db_file, state_version
                    ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, 1);
                    """,
                    (
                        job_id,
                        tenant_id,
                        json.dumps(norm_sources, ensure_ascii=False),
                        sources_hash,
                        max_concurrency,
                        priority,
                        now,
                        now,
                        db_file,
                    ),
                )
                if idem_key:
                    self._conn.execute(
                        """
                        INSERT INTO idempotency_keys (tenant_id, idem_key, job_id, sources_hash, created_at)
                        VALUES (?, ?, ?, ?, ?);
                        """,
                        (tenant_id, idem_key, job_id, sources_hash, now),
                    )
                self._conn.execute("COMMIT;")
                self._job_meta[job_id] = (tenant_id, 1)
                return "created", self._get_job_unlocked(job_id)
            except Exception:
                try:
                    self._conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise

    def _row_to_job_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": str(row["job_id"]),
            "tenant_id": str(row["tenant_id"] or "default"),
            "status": str(row["status"]),
            "sources": json.loads(str(row["sources_json"])),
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
            "degraded_cache": False,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "completed_at": row["completed_at"],
            "_state_version": int(row["state_version"]),
            "_db_file": str(row["db_file"]),
            "_summary_dirty": bool(row["summary_dirty"]),
            "_error_message": row["error_message"],
        }

    def _get_job_unlocked(self, job_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
        return self._row_to_job_dict(row) if row is not None else None

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._get_job_unlocked(job_id)

    def get_job_db_path(self, job_id: str) -> Path:
        with self._lock:
            row = self._conn.execute("SELECT db_file FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
            fname = str(row["db_file"]) if row is not None else _job_db_filename(job_id)
            return self.jobs_dir / fname

    def list_jobs(
        self,
        *,
        tenant_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM jobs {where};", params).fetchone()[0])
            rows = self._conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?;",
                [*params, limit, offset],
            ).fetchall()
            return total, [self._row_to_job_dict(r) for r in rows]

    def list_recoverable_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') OR summary_dirty = 1 ORDER BY created_at ASC;"
            ).fetchall()
            return [self._row_to_job_dict(r) for r in rows]

    def count_jobs_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status;").fetchall()
            counts = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                counts[str(r["status"])] = int(r["cnt"])
            return counts

    def update_job_status(
        self,
        job_id: str,
        status: str,
        *,
        error_message: str | None = None,
        completed_at: str | None = None,
        summary_dirty: bool | None = None,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                sets = ["status = ?", "updated_at = ?", "state_version = state_version + 1"]
                params: list[Any] = [status, now]
                if error_message is not None:
                    sets.append("error_message = ?")
                    params.append(error_message)
                elif status in ("queued", "running", "completed"):
                    sets.append("error_message = NULL")
                if completed_at is not None:
                    sets.append("completed_at = ?")
                    params.append(completed_at)
                if summary_dirty is not None:
                    sets.append("summary_dirty = ?")
                    params.append(1 if summary_dirty else 0)
                params.append(job_id)
                self._conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?;", params)
                row = self._conn.execute("SELECT tenant_id, state_version FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
                new_ver = int(row["state_version"]) if row is not None else 0
                owner = str(row["tenant_id"] or "default") if row is not None else "default"
                self._conn.execute("COMMIT;")
                if new_ver:
                    self._job_meta[job_id] = (owner, new_ver)
                return new_ver
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def sync_job_counters(
        self,
        job_id: str,
        counters: dict[str, int],
        *,
        status: str | None = None,
        completed_at: str | None = None,
        summary_dirty: bool | None = None,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                sets = [
                    "total_frames = ?",
                    "control_frames = ?",
                    "corrupt_frames = ?",
                    "encoding_fallbacks = ?",
                    "total_records = ?",
                    "valid_records = ?",
                    "duplicate_records = ?",
                    "dlq_records = ?",
                    "updated_at = ?",
                    "state_version = state_version + 1",
                ]
                params: list[Any] = [
                    int(counters["total_frames"]),
                    int(counters["control_frames"]),
                    int(counters["corrupt_frames"]),
                    int(counters["encoding_fallbacks"]),
                    int(counters["total_records"]),
                    int(counters["valid_records"]),
                    int(counters["duplicate_records"]),
                    int(counters["dlq_records"]),
                    now,
                ]
                if status is not None:
                    sets.append("status = ?")
                    params.append(status)
                if completed_at is not None:
                    sets.append("completed_at = ?")
                    params.append(completed_at)
                if summary_dirty is not None:
                    sets.append("summary_dirty = ?")
                    params.append(1 if summary_dirty else 0)
                params.append(job_id)
                self._conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?;", params)
                row = self._conn.execute("SELECT tenant_id, state_version FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
                new_ver = int(row["state_version"]) if row is not None else 0
                owner = str(row["tenant_id"] or "default") if row is not None else "default"
                self._conn.execute("COMMIT;")
                if new_ver:
                    self._job_meta[job_id] = (owner, new_ver)
                return new_ver
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def mark_summary_clean(self, job_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE jobs SET summary_dirty = 0 WHERE job_id = ?;", (job_id,))


def public_job_view(job: dict[str, Any], *, degraded_cache: bool) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "tenant_id": job.get("tenant_id", "default"),
        "status": job["status"],
        "sources": job["sources"],
        "total_frames": job["total_frames"],
        "control_frames": job["control_frames"],
        "corrupt_frames": job["corrupt_frames"],
        "encoding_fallbacks": job["encoding_fallbacks"],
        "total_records": job["total_records"],
        "valid_records": job["valid_records"],
        "duplicate_records": job["duplicate_records"],
        "dlq_records": job["dlq_records"],
        "degraded_cache": bool(degraded_cache),
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "completed_at": job["completed_at"],
    }


class JobStore:
    """管理单个作业的高基数幂等去重、进度检查点、分片 Outbox、死信与聚合。"""

    def __init__(self, db_path: Path, job_id: str, bucket: str) -> None:
        self.db_path = db_path
        self.job_id = job_id
        self.bucket = bucket
        self._lock = threading.RLock()
        self._conn = _open_sqlite(db_path, cache_kb=4096)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS files (
                        file_idx INTEGER PRIMARY KEY,
                        source_file TEXT NOT NULL,
                        abs_path TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        next_byte_offset INTEGER NOT NULL DEFAULT 0,
                        next_line_no INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'pending',
                        total_frames INTEGER NOT NULL DEFAULT 0,
                        control_frames INTEGER NOT NULL DEFAULT 0,
                        corrupt_frames INTEGER NOT NULL DEFAULT 0,
                        data_frames INTEGER NOT NULL DEFAULT 0,
                        encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                        total_lines INTEGER NOT NULL DEFAULT 0,
                        blank_or_comment_lines INTEGER NOT NULL DEFAULT 0,
                        parse_errors INTEGER NOT NULL DEFAULT 0,
                        total_records INTEGER NOT NULL DEFAULT 0,
                        valid_records INTEGER NOT NULL DEFAULT 0,
                        duplicate_records INTEGER NOT NULL DEFAULT 0,
                        dlq_records INTEGER NOT NULL DEFAULT 0
                    );
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS seen_events (
                        event_id TEXT PRIMARY KEY
                    ) WITHOUT ROWID;
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shards (
                        shard_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        object_key TEXT NOT NULL UNIQUE,
                        sha256 TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        payload_blob BLOB,
                        uploaded INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS dlq_records (
                        dlq_seq INTEGER PRIMARY KEY AUTOINCREMENT,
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
                        replay_attempts INTEGER NOT NULL DEFAULT 0,
                        broker_published INTEGER NOT NULL DEFAULT 0
                    );
                    """
                )
                self._conn.execute(
                    """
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
                    """
                )
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_shards_uploaded ON shards(uploaded);")
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_dlq_error ON dlq_records(error_code);")
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_dlq_stage ON dlq_records(stage);")
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_dlq_broker ON dlq_records(broker_published);")
                self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?);", (JOB_SCHEMA_VERSION,))
                self._conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('tenant_id', 'default');")
                self._conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('replay_valid_delta', '0');")
                self._conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('replay_dup_delta', '0');")
                self._conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('replay_dlq_delta', '0');")
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ensure_files(self, expanded: list[tuple[str, Path, str]]) -> None:
        with self._lock:
            existing = int(self._conn.execute("SELECT COUNT(*) FROM files;").fetchone()[0])
            if existing > 0:
                return
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for idx, (source_file, abs_path, kind) in enumerate(expanded):
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO files (file_idx, source_file, abs_path, kind)
                        VALUES (?, ?, ?, ?);
                        """,
                        (idx, source_file, str(abs_path), kind),
                    )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def list_pending_files(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM files WHERE status != 'done' ORDER BY file_idx ASC;"
            ).fetchall()
            return [dict(r) for r in rows]

    def _compute_counters_unlocked(self) -> dict[str, int]:
        row = self._conn.execute(
            """
            SELECT
                COALESCE(SUM(total_frames), 0) AS total_frames,
                COALESCE(SUM(control_frames), 0) AS control_frames,
                COALESCE(SUM(corrupt_frames), 0) AS corrupt_frames,
                COALESCE(SUM(encoding_fallbacks), 0) AS encoding_fallbacks,
                COALESCE(SUM(total_records), 0) AS total_records,
                COALESCE(SUM(valid_records), 0) AS valid_records,
                COALESCE(SUM(duplicate_records), 0) AS duplicate_records,
                COALESCE(SUM(dlq_records), 0) AS dlq_records
            FROM files;
            """
        ).fetchone()
        meta_rows = self._conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('replay_valid_delta', 'replay_dup_delta', 'replay_dlq_delta');"
        ).fetchall()
        meta = {str(r["key"]): int(r["value"]) for r in meta_rows}
        valid = int(row["valid_records"]) + meta.get("replay_valid_delta", 0)
        dup = int(row["duplicate_records"]) + meta.get("replay_dup_delta", 0)
        dlq = int(row["dlq_records"]) + meta.get("replay_dlq_delta", 0)
        return {
            "total_frames": int(row["total_frames"]),
            "control_frames": int(row["control_frames"]),
            "corrupt_frames": int(row["corrupt_frames"]),
            "encoding_fallbacks": int(row["encoding_fallbacks"]),
            "total_records": int(row["total_records"]),
            "valid_records": valid,
            "duplicate_records": dup,
            "dlq_records": dlq,
        }

    def get_counters(self) -> dict[str, int]:
        with self._lock:
            return self._compute_counters_unlocked()

    def _insert_shard_unlocked(self, clean_lines: list[str]) -> tuple[int, str, str, bytes]:
        payload_bytes = ("\n".join(clean_lines) + "\n").encode("utf-8")
        sha = hashlib.sha256(payload_bytes).hexdigest()
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO shards (object_key, sha256, size_bytes, payload_blob, uploaded, created_at)
            VALUES ('__pending__', ?, ?, ?, 0, ?);
            """,
            (sha, len(payload_bytes), payload_bytes, now),
        )
        shard_seq = int(cur.lastrowid)
        object_key = f"jobs/{self.job_id}/clean/part-{shard_seq:05d}.ndjson"
        self._conn.execute(
            "UPDATE shards SET object_key = ? WHERE shard_seq = ?;",
            (object_key, shard_seq),
        )
        return shard_seq, object_key, sha, payload_bytes

    def _apply_agg_deltas_unlocked(self, agg_deltas: dict[str, list[Any]]) -> None:
        for agg_key, vals in agg_deltas.items():
            device_id, metric, unit, count, min_v, max_v, sum_v = vals
            self._conn.execute(
                """
                INSERT INTO aggregates (agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(agg_key) DO UPDATE SET
                    count = count + excluded.count,
                    min_val = MIN(min_val, excluded.min_val),
                    max_val = MAX(max_val, excluded.max_val),
                    sum_val = sum_val + excluded.sum_val,
                    unit = CASE WHEN unit = '' THEN excluded.unit ELSE unit END;
                """,
                (agg_key, device_id, metric, unit, count, min_v, max_v, sum_v),
            )

    def commit_file_batch(
        self,
        *,
        file_idx: int,
        next_byte_offset: int,
        next_line_no: int,
        mark_done: bool,
        file_stats: dict[str, int],
        clean_records: list[dict[str, Any]],
        dlq_items: list[dict[str, Any]],
    ) -> tuple[dict[str, int], int | None, int, int, int]:
        """在同一 SQLite 事务中原子提交：去重、分片 Outbox、死信、聚合、文件断点与统计。

        返回 (job_counters, created_shard_seq_or_None, accepted_count, dup_count, dlq_count)。
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                accepted_lines: list[str] = []
                agg_deltas: dict[str, list[Any]] = {}
                accepted = 0
                dups = 0

                for rec in clean_records:
                    ev_id = rec["event_id"]
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO seen_events(event_id) VALUES (?);",
                        (ev_id,),
                    )
                    if cur.rowcount == 1:
                        accepted += 1
                        accepted_lines.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
                        agg_key = f"{rec['device_id']}::{rec['metric']}"
                        v = float(rec["value"])
                        cur_agg = agg_deltas.get(agg_key)
                        if cur_agg is None:
                            agg_deltas[agg_key] = [rec["device_id"], rec["metric"], rec["unit"], 1, v, v, v]
                        else:
                            cur_agg[3] += 1
                            if v < cur_agg[4]:
                                cur_agg[4] = v
                            if v > cur_agg[5]:
                                cur_agg[5] = v
                            cur_agg[6] += v
                            if not cur_agg[2] and rec["unit"]:
                                cur_agg[2] = rec["unit"]
                    else:
                        dups += 1

                dlq_added = 0
                for item in dlq_items:
                    raw_rec_json = (
                        json.dumps(item["raw_record"], ensure_ascii=False, separators=(",", ":"))
                        if item.get("raw_record") is not None
                        else None
                    )
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records (
                            dlq_id, job_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, broker_published
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0);
                        """,
                        (
                            item["dlq_id"],
                            item["job_id"],
                            item["stage"],
                            item["error_code"],
                            item["error_message"],
                            item["source_file"],
                            int(item["source_offset"]),
                            str(item["raw_payload"])[:1024],
                            raw_rec_json,
                            item["created_at"],
                        ),
                    )
                    if cur.rowcount == 1:
                        dlq_added += 1

                shard_seq: int | None = None
                if accepted_lines:
                    shard_seq, _obj_key, _sha, _blob = self._insert_shard_unlocked(accepted_lines)

                if agg_deltas:
                    self._apply_agg_deltas_unlocked(agg_deltas)

                batch_total = accepted + dups + dlq_added
                self._conn.execute(
                    """
                    UPDATE files SET
                        next_byte_offset = ?,
                        next_line_no = ?,
                        status = CASE WHEN ? = 1 THEN 'done' ELSE status END,
                        total_frames = ?,
                        control_frames = ?,
                        corrupt_frames = ?,
                        data_frames = ?,
                        encoding_fallbacks = ?,
                        total_lines = ?,
                        blank_or_comment_lines = ?,
                        parse_errors = ?,
                        total_records = total_records + ?,
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records + ?
                    WHERE file_idx = ?;
                    """,
                    (
                        int(next_byte_offset),
                        int(next_line_no),
                        1 if mark_done else 0,
                        int(file_stats.get("total_frames", 0)),
                        int(file_stats.get("control_frames", 0)),
                        int(file_stats.get("corrupt_frames", 0)),
                        int(file_stats.get("data_frames", 0)),
                        int(file_stats.get("encoding_fallbacks", 0)),
                        int(file_stats.get("total_lines", 0)),
                        int(file_stats.get("blank_or_comment_lines", 0)),
                        int(file_stats.get("parse_errors", 0)),
                        batch_total,
                        accepted,
                        dups,
                        dlq_added,
                        int(file_idx),
                    ),
                )

                counters = self._compute_counters_unlocked()
                self._conn.execute("COMMIT;")
                return counters, shard_seq, accepted, dups, dlq_added
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def fetch_one_pending_shard(self, exclude_seqs: set[int] | None = None) -> dict[str, Any] | None:
        with self._lock:
            if exclude_seqs:
                placeholders = ",".join("?" for _ in exclude_seqs)
                row = self._conn.execute(
                    f"""
                    SELECT shard_seq, object_key, sha256, size_bytes, payload_blob
                    FROM shards
                    WHERE uploaded = 0 AND shard_seq NOT IN ({placeholders})
                    ORDER BY shard_seq ASC LIMIT 1;
                    """,
                    list(exclude_seqs),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT shard_seq, object_key, sha256, size_bytes, payload_blob
                    FROM shards
                    WHERE uploaded = 0
                    ORDER BY shard_seq ASC LIMIT 1;
                    """
                ).fetchone()
            return dict(row) if row is not None else None

    def mark_shard_uploaded(self, shard_seq: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE shards SET uploaded = 1, payload_blob = NULL WHERE shard_seq = ?;",
                (int(shard_seq),),
            )

    def count_pending_shards(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM shards WHERE uploaded = 0;").fetchone()[0])

    def list_unpublished_dlq(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM dlq_records
                WHERE broker_published = 0
                ORDER BY dlq_seq ASC LIMIT ?;
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_dlq_dict(r) for r in rows]

    def mark_dlq_broker_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.executemany(
                    "UPDATE dlq_records SET broker_published = 1 WHERE dlq_id = ?;",
                    [(d,) for d in dlq_ids],
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def _row_to_dlq_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        raw_rec = json.loads(row["raw_record_json"]) if row["raw_record_json"] is not None else None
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
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM dlq_records {where};", params).fetchone()[0])
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records {where} ORDER BY dlq_seq ASC LIMIT ? OFFSET ?;",
                [*params, limit, offset],
            ).fetchall()
            return total, [self._row_to_dlq_dict(r) for r in rows]

    def build_summary(self, status: str, *, degraded_cache: bool = False) -> dict[str, Any]:
        with self._lock:
            counters = self._compute_counters_unlocked()
            total_rec = counters["total_records"]
            valid_rec = counters["valid_records"]
            dup_rec = counters["duplicate_records"]
            dlq_rec = counters["dlq_records"]
            rows = self._conn.execute("SELECT * FROM aggregates ORDER BY agg_key ASC;").fetchall()
            aggs: dict[str, dict[str, Any]] = {}
            for r in rows:
                cnt = int(r["count"])
                s_val = float(r["sum_val"])
                aggs[str(r["agg_key"])] = {
                    "device_id": str(r["device_id"]),
                    "metric": str(r["metric"]),
                    "unit": str(r["unit"]),
                    "count": cnt,
                    "min": round(float(r["min_val"]), 4),
                    "max": round(float(r["max_val"]), 4),
                    "sum": round(s_val, 4),
                    "avg": round(s_val / cnt, 4) if cnt > 0 else 0.0,
                }
            return {
                "job_id": self.job_id,
                "status": status,
                "conservation": {
                    "total_records": total_rec,
                    "valid_records": valid_rec,
                    "duplicate_records": dup_rec,
                    "dlq_records": dlq_rec,
                    "balanced": total_rec == (valid_rec + dup_rec + dlq_rec),
                },
                "aggregates": aggs,
                "degraded_cache": bool(degraded_cache),
            }

    def replay_dlq(
        self,
        *,
        clean_fn: Any,
        job_tenant_id: str = "default",
        tenant_validator: Any = None,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, int] | None, int | None]:
        """原子执行死信幂等重放，返回 (result_dict, updated_counters_or_None, created_shard_seq_or_None)。"""
        clauses: list[str] = []
        params: list[Any] = []
        if error_code:
            clauses.append("error_code = ?")
            params.append(error_code)
        if stage:
            clauses.append("stage = ?")
            params.append(stage)
        if dlq_ids is not None:
            if len(dlq_ids) == 0:
                return (
                    {
                        "job_id": self.job_id,
                        "matched": 0,
                        "replayed": 0,
                        "resolved": 0,
                        "still_failed": 0,
                        "skipped_already_replayed": 0,
                        "dry_run": dry_run,
                    },
                    None,
                    None,
                )
            placeholders = ",".join("?" for _ in dlq_ids)
            clauses.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;" if not dry_run else "BEGIN;")
            try:
                rows = self._conn.execute(
                    f"SELECT * FROM dlq_records {where} ORDER BY dlq_seq ASC;",
                    params,
                ).fetchall()

                matched = len(rows)
                replayed_count = 0
                resolved = 0
                still_failed = 0
                skipped = 0

                accepted_lines: list[str] = []
                agg_deltas: dict[str, list[Any]] = {}
                valid_delta = 0
                dup_delta = 0
                dlq_delta = 0

                for r in rows:
                    if int(r["replayed"]) == 1:
                        skipped += 1
                        continue

                    dlq_id = str(r["dlq_id"])
                    raw_rec = json.loads(r["raw_record_json"]) if r["raw_record_json"] is not None else None
                    candidate: dict[str, Any]
                    if isinstance(raw_rec, dict):
                        candidate = dict(raw_rec)
                    else:
                        candidate = {}
                    if isinstance(override_fixes, dict) and override_fixes:
                        candidate.update(override_fixes)

                    norm, err_code, _err_msg = clean_fn(candidate)
                    replayed_count += 1

                    if norm is None or err_code is not None:
                        still_failed += 1
                        if not dry_run:
                            self._conn.execute(
                                "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ?;",
                                (dlq_id,),
                            )
                        continue

                    resolved += 1
                    if dry_run:
                        continue

                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO seen_events(event_id) VALUES (?);",
                        (norm["event_id"],),
                    )
                    if cur.rowcount == 1:
                        valid_delta += 1
                        dlq_delta -= 1
                        rec_tenant = job_tenant_id or "default"
                        cand_t = candidate.get("tenant_id")
                        if isinstance(cand_t, str) and (
                            tenant_validator(cand_t) if tenant_validator is not None else bool(cand_t.strip())
                        ):
                            rec_tenant = cand_t.strip()
                        out_rec = dict(norm)
                        out_rec["tenant_id"] = rec_tenant
                        accepted_lines.append(json.dumps(out_rec, ensure_ascii=False, separators=(",", ":")))
                        agg_key = f"{norm['device_id']}::{norm['metric']}"
                        v = float(norm["value"])
                        cur_agg = agg_deltas.get(agg_key)
                        if cur_agg is None:
                            agg_deltas[agg_key] = [norm["device_id"], norm["metric"], norm["unit"], 1, v, v, v]
                        else:
                            cur_agg[3] += 1
                            if v < cur_agg[4]:
                                cur_agg[4] = v
                            if v > cur_agg[5]:
                                cur_agg[5] = v
                            cur_agg[6] += v
                            if not cur_agg[2] and norm["unit"]:
                                cur_agg[2] = norm["unit"]
                    else:
                        dup_delta += 1
                        dlq_delta -= 1

                    self._conn.execute(
                        "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?;",
                        (dlq_id,),
                    )

                created_shard_seq: int | None = None
                updated_counters: dict[str, int] | None = None
                if not dry_run:
                    if accepted_lines:
                        created_shard_seq, _obj_key, _sha, _blob = self._insert_shard_unlocked(accepted_lines)
                    if agg_deltas:
                        self._apply_agg_deltas_unlocked(agg_deltas)
                    if valid_delta or dup_delta or dlq_delta:
                        self._conn.execute(
                            "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT) WHERE key = 'replay_valid_delta';",
                            (valid_delta,),
                        )
                        self._conn.execute(
                            "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT) WHERE key = 'replay_dup_delta';",
                            (dup_delta,),
                        )
                        self._conn.execute(
                            "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT) WHERE key = 'replay_dlq_delta';",
                            (dlq_delta,),
                        )
                    updated_counters = self._compute_counters_unlocked()
                    self._conn.execute("COMMIT;")
                else:
                    self._conn.execute("COMMIT;")

                return (
                    {
                        "job_id": self.job_id,
                        "matched": matched,
                        "replayed": replayed_count,
                        "resolved": resolved,
                        "still_failed": still_failed,
                        "skipped_already_replayed": skipped,
                        "dry_run": dry_run,
                    },
                    updated_counters,
                    created_shard_seq,
                )
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
