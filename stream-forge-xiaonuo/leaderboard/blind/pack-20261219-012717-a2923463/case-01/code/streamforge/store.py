# -*- coding: utf-8 -*-
"""持久化状态存储层（SQLite WAL + 单写线程异步桥接 · Stage 2）。

保障：
- 所有磁盘 I/O 在专属工作线程执行，绝不阻塞 aiohttp 事件循环；
- Stage 1 -> Stage 2 老库在线无损迁移：不删表、不丢数据，历史作业/死信/幂等键全部自动归属 'default' 租户，
  idempotency_keys 平滑升级为 (tenant_id, idem_key) 联合主键；
- 幂等键、作业元数据、文件游标、去重集合（WITHOUT ROWID）、聚合状态、
  分片序号分配（clean_chunks）、死信记录全部在同一 SQLite 事务中原子提交；
- state_version 单调递增，为上层 Cache 提供版本化防旧值回填依据；
- pending_chunks 先落本地临时文件并原子重命名，再入库提交，彻底消除强杀丢数据与分片序号竞态。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, TypeVar
from uuid import uuid4

from .parser import is_valid_tenant_id
from .pipeline import clean_record, make_dlq_id, utc_now_iso

T = TypeVar("T")

SCHEMA_VERSION = "2"


def _compute_sources_fingerprint(sources: list[str]) -> str:
    canonical = sorted(str(Path(s).resolve()) for s in sources)
    raw = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid4().hex[:8]}.tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _resolve_clean_tenant_id(
    *,
    protocol_version: int | None,
    frame_tenant_id: str | None,
    raw_record: dict[str, Any] | None,
    job_tenant_id: str,
) -> str:
    """按 CONTRACT_STAGE2.md §1.1 决定洁净记录附带的 tenant_id。"""
    if protocol_version == 2 and is_valid_tenant_id(frame_tenant_id):
        return str(frame_tenant_id)
    if isinstance(raw_record, dict):
        rt = raw_record.get("tenant_id")
        if is_valid_tenant_id(rt):
            return str(rt)
    if is_valid_tenant_id(job_tenant_id):
        return job_tenant_id
    return "default"


class StateStore:
    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "streamforge.db"
        self.pending_dir = self.state_dir / "pending_chunks"
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sf-db")
        self._conn: sqlite3.Connection | None = None
        self._job_versions: dict[str, int] = {}
        self._job_tenants: dict[str, str] = {}

    async def open(self) -> None:
        await self._run(self._open_sync)

    async def close(self) -> None:
        try:
            await self._run(self._close_sync)
        finally:
            self._executor.shutdown(wait=True)

    async def _run(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs))

    def _open_sync(self) -> None:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16384")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        self._conn = conn
        self._init_schema_sync()
        self._migrate_schema_sync()
        self._load_caches_sync()
        self._cleanup_orphan_tmp_sync()

    def _close_sync(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("StateStore 尚未打开")
        return self._conn

    def _table_columns(self, table: str) -> set[str]:
        rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]) for r in rows}

    def _init_schema_sync(self) -> None:
        c = self.conn
        c.executescript(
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
                next_chunk_seq INTEGER NOT NULL DEFAULT 0,
                state_version INTEGER NOT NULL DEFAULT 1,
                summary_dirty INTEGER NOT NULL DEFAULT 0,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

            CREATE TABLE IF NOT EXISTS idempotency_keys (
                tenant_id TEXT NOT NULL DEFAULT 'default',
                idem_key TEXT NOT NULL,
                job_id TEXT NOT NULL,
                sources_fingerprint TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, idem_key)
            );

            CREATE TABLE IF NOT EXISTS job_sources (
                job_id TEXT NOT NULL,
                file_idx INTEGER NOT NULL,
                source_path TEXT NOT NULL,
                source_file TEXT NOT NULL,
                file_type TEXT NOT NULL,
                byte_offset INTEGER NOT NULL DEFAULT 0,
                line_offset INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                PRIMARY KEY (job_id, file_idx)
            );

            CREATE TABLE IF NOT EXISTS dedup_events (
                job_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                PRIMARY KEY (job_id, event_id)
            ) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS aggregates (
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
            ) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS clean_chunks (
                job_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                object_key TEXT NOT NULL,
                local_file TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                record_count INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                PRIMARY KEY (job_id, seq)
            );

            CREATE INDEX IF NOT EXISTS idx_clean_chunks_status ON clean_chunks(job_id, status);

            CREATE TABLE IF NOT EXISTS dlq_records (
                dlq_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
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

            CREATE INDEX IF NOT EXISTS idx_dlq_job_err ON dlq_records(job_id, error_code);
            CREATE INDEX IF NOT EXISTS idx_dlq_job_stage ON dlq_records(job_id, stage);
            CREATE INDEX IF NOT EXISTS idx_dlq_job_pub ON dlq_records(job_id, broker_published);
            """
        )

    def _migrate_schema_sync(self) -> None:
        """Stage 1 老库原地无损升级至 Stage 2 结构（幂等可重入，严禁清空历史数据）。"""
        c = self.conn

        # 1. jobs 表增量补齐 tenant_id 列及索引
        job_cols = self._table_columns("jobs")
        if "tenant_id" not in job_cols:
            c.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
        c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status ON jobs(tenant_id, status)")

        # 2. dlq_records 表增量补齐 tenant_id 列
        dlq_cols = self._table_columns("dlq_records")
        if "tenant_id" not in dlq_cols:
            c.execute("ALTER TABLE dlq_records ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")

        # 3. idempotency_keys 从单列主键 idem_key 平滑升级为联合主键 (tenant_id, idem_key)
        idem_cols = self._table_columns("idempotency_keys")
        if "tenant_id" not in idem_cols:
            c.execute("BEGIN IMMEDIATE")
            try:
                c.execute(
                    """
                    CREATE TABLE IF NOT EXISTS idempotency_keys_v2 (
                        tenant_id TEXT NOT NULL DEFAULT 'default',
                        idem_key TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        sources_fingerprint TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, idem_key)
                    )
                    """
                )
                c.execute(
                    """
                    INSERT OR IGNORE INTO idempotency_keys_v2(tenant_id, idem_key, job_id, sources_fingerprint, created_at)
                    SELECT 'default', idem_key, job_id, sources_fingerprint, created_at
                    FROM idempotency_keys
                    """
                )
                c.execute("DROP TABLE idempotency_keys")
                c.execute("ALTER TABLE idempotency_keys_v2 RENAME TO idempotency_keys")
                c.execute("COMMIT")
            except Exception:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise

        # 4. 更新 schema_version
        c.execute(
            "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SCHEMA_VERSION,),
        )

    def _load_caches_sync(self) -> None:
        rows = self.conn.execute("SELECT job_id, tenant_id, state_version FROM jobs").fetchall()
        self._job_versions = {str(r["job_id"]): int(r["state_version"]) for r in rows}
        self._job_tenants = {str(r["job_id"]): str(r["tenant_id"] or "default") for r in rows}

    def _cleanup_orphan_tmp_sync(self) -> None:
        for p in self.pending_dir.rglob("*.tmp"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        referenced = {
            str(r["local_file"])
            for r in self.conn.execute("SELECT local_file FROM clean_chunks WHERE status='pending'").fetchall()
        }
        for p in self.pending_dir.rglob("*.ndjson"):
            if str(p.resolve()) not in referenced and p.name not in referenced:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    def get_job_version_fast(self, job_id: str) -> int:
        return self._job_versions.get(job_id, 0)

    def get_job_tenant_fast(self, job_id: str) -> str | None:
        return self._job_tenants.get(job_id)

    def _set_job_version(self, job_id: str, ver: int) -> None:
        prev = self._job_versions.get(job_id, 0)
        if ver > prev:
            self._job_versions[job_id] = ver

    def _row_to_job(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        tenant_id = str(row["tenant_id"] or "default") if "tenant_id" in keys else "default"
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
            "state_version": int(row["state_version"]),
            "summary_dirty": bool(row["summary_dirty"]),
            "error_message": row["error_message"],
            "degraded_cache": False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    # ---------- 租户归属校验与作业查询 ----------

    async def get_job_owner(self, job_id: str) -> str | None:
        cached = self._job_tenants.get(job_id)
        if cached is not None:
            return cached
        return await self._run(self._get_job_owner_sync, job_id)

    def _get_job_owner_sync(self, job_id: str) -> str | None:
        row = self.conn.execute("SELECT tenant_id FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return None
        tid = str(row["tenant_id"] or "default")
        self._job_tenants[job_id] = tid
        return tid

    async def check_existing_job_or_idem(
        self,
        job_id: str | None,
        idem_key: str | None,
        sources: list[str],
        tenant_id: str = "default",
    ) -> tuple[str, dict[str, Any] | None]:
        """返回 ('new', None) | ('duplicate', job_dict) | ('conflict', info) | ('forbidden', info)。"""
        return await self._run(self._check_existing_sync, job_id, idem_key, sources, tenant_id)

    def _check_existing_sync(
        self,
        job_id: str | None,
        idem_key: str | None,
        sources: list[str],
        tenant_id: str,
    ) -> tuple[str, dict[str, Any] | None]:
        fp = _compute_sources_fingerprint(sources)
        c = self.conn
        if idem_key:
            row = c.execute(
                "SELECT job_id, sources_fingerprint FROM idempotency_keys WHERE tenant_id=? AND idem_key=?",
                (tenant_id, idem_key),
            ).fetchone()
            if row is not None:
                if row["sources_fingerprint"] != fp:
                    return "conflict", {"reason": "Idempotency-Key 已绑定不同的 sources"}
                jrow = c.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
                if jrow is not None:
                    return "duplicate", self._row_to_job(jrow)
        if job_id:
            jrow = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if jrow is not None:
                owner = str(jrow["tenant_id"] or "default")
                if owner != tenant_id:
                    return "forbidden", {"reason": f"job_id {job_id!r} 已被其他租户占用"}
                if jrow["sources_fingerprint"] != fp:
                    return "conflict", {"reason": f"job_id {job_id!r} 已存在且 sources 不一致"}
                return "duplicate", self._row_to_job(jrow)
        return "new", None

    async def create_job(
        self,
        *,
        job_id: str,
        tenant_id: str = "default",
        idem_key: str | None,
        sources: list[str],
        expanded_sources: list[tuple[Path, str, str]],
        max_concurrency: int,
        priority: str,
    ) -> tuple[str, dict[str, Any]]:
        """原子创建作业并注册源列表与租户维度幂等键。"""
        return await self._run(
            self._create_job_sync,
            job_id,
            tenant_id,
            idem_key,
            sources,
            expanded_sources,
            max_concurrency,
            priority,
        )

    def _create_job_sync(
        self,
        job_id: str,
        tenant_id: str,
        idem_key: str | None,
        sources: list[str],
        expanded_sources: list[tuple[Path, str, str]],
        max_concurrency: int,
        priority: str,
    ) -> tuple[str, dict[str, Any]]:
        fp = _compute_sources_fingerprint(sources)
        now = utc_now_iso()
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            if idem_key:
                row = c.execute(
                    "SELECT job_id, sources_fingerprint FROM idempotency_keys WHERE tenant_id=? AND idem_key=?",
                    (tenant_id, idem_key),
                ).fetchone()
                if row is not None:
                    if row["sources_fingerprint"] != fp:
                        c.execute("ROLLBACK")
                        return "conflict", {"reason": "Idempotency-Key 已绑定不同的 sources"}
                    jrow = c.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
                    c.execute("COMMIT")
                    return "duplicate", self._row_to_job(jrow)

            jrow = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if jrow is not None:
                owner = str(jrow["tenant_id"] or "default")
                if owner != tenant_id:
                    c.execute("ROLLBACK")
                    return "forbidden", {"reason": f"job_id {job_id!r} 已被其他租户占用"}
                if jrow["sources_fingerprint"] != fp:
                    c.execute("ROLLBACK")
                    return "conflict", {"reason": f"job_id {job_id!r} 已存在且 sources 不一致"}
                if idem_key:
                    c.execute(
                        "INSERT OR IGNORE INTO idempotency_keys(tenant_id, idem_key, job_id, sources_fingerprint, created_at) VALUES (?,?,?,?,?)",
                        (tenant_id, idem_key, job_id, fp, now),
                    )
                c.execute("COMMIT")
                return "duplicate", self._row_to_job(jrow)

            c.execute(
                """
                INSERT INTO jobs(
                    job_id, tenant_id, status, sources_json, sources_fingerprint,
                    max_concurrency, priority, state_version, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,1,?,?)
                """,
                (
                    job_id,
                    tenant_id,
                    "queued",
                    json.dumps(sources, ensure_ascii=False),
                    fp,
                    int(max_concurrency),
                    priority,
                    now,
                    now,
                ),
            )
            if idem_key:
                c.execute(
                    "INSERT INTO idempotency_keys(tenant_id, idem_key, job_id, sources_fingerprint, created_at) VALUES (?,?,?,?,?)",
                    (tenant_id, idem_key, job_id, fp, now),
                )
            for idx, (fp_path, label, ftype) in enumerate(expanded_sources):
                c.execute(
                    """
                    INSERT INTO job_sources(job_id, file_idx, source_path, source_file, file_type, byte_offset, line_offset, status)
                    VALUES (?,?,?,?,?,0,0,'pending')
                    """,
                    (job_id, idx, str(fp_path), label, ftype),
                )
            c.execute("COMMIT")
            self._set_job_version(job_id, 1)
            self._job_tenants[job_id] = tenant_id
            jrow = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return "created", self._row_to_job(jrow)
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        return await self._run(self._get_job_sync, job_id)

    def _get_job_sync(self, job_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return None
        job = self._row_to_job(row)
        self._set_job_version(job_id, job["state_version"])
        self._job_tenants[job_id] = job["tenant_id"]
        return job

    async def list_jobs(
        self,
        *,
        tenant_id: str = "default",
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        return await self._run(self._list_jobs_sync, tenant_id, status, limit, offset)

    def _list_jobs_sync(self, tenant_id: str, status: str | None, limit: int, offset: int) -> dict[str, Any]:
        c = self.conn
        if status:
            total = int(
                c.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id=? AND status=?", (tenant_id, status)).fetchone()[0]
            )
            rows = c.execute(
                "SELECT * FROM jobs WHERE tenant_id=? AND status=? ORDER BY created_at DESC, job_id DESC LIMIT ? OFFSET ?",
                (tenant_id, status, limit, offset),
            ).fetchall()
        else:
            total = int(c.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id=?", (tenant_id,)).fetchone()[0])
            rows = c.execute(
                "SELECT * FROM jobs WHERE tenant_id=? ORDER BY created_at DESC, job_id DESC LIMIT ? OFFSET ?",
                (tenant_id, limit, offset),
            ).fetchall()
        return {
            "tenant_id": tenant_id,
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": [self._row_to_job(r) for r in rows],
        }

    async def get_job_counts_by_status(self) -> dict[str, int]:
        return await self._run(self._get_job_counts_sync)

    def _get_job_counts_sync(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
        return {str(r["status"]): int(r["cnt"]) for r in rows}

    async def get_unfinished_jobs(self) -> list[dict[str, Any]]:
        return await self._run(self._get_unfinished_jobs_sync)

    def _get_unfinished_jobs_sync(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM jobs
            WHERE status IN ('queued', 'running')
               OR summary_dirty = 1
               OR EXISTS (SELECT 1 FROM clean_chunks cc WHERE cc.job_id = jobs.job_id AND cc.status = 'pending')
               OR EXISTS (SELECT 1 FROM dlq_records d WHERE d.job_id = jobs.job_id AND d.broker_published = 0)
            ORDER BY created_at ASC, job_id ASC
            """
        ).fetchall()
        return [self._row_to_job(r) for r in rows]

    async def set_job_status(self, job_id: str, status: str, error_message: str | None = None) -> int:
        return await self._run(self._set_job_status_sync, job_id, status, error_message)

    def _set_job_status_sync(self, job_id: str, status: str, error_message: str | None) -> int:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            if status == "completed":
                c.execute(
                    """
                    UPDATE jobs
                    SET status=?, error_message=NULL, updated_at=?, completed_at=?, state_version=state_version+1
                    WHERE job_id=?
                    """,
                    (status, now, completed_at, job_id),
                )
            elif status == "failed":
                c.execute(
                    """
                    UPDATE jobs
                    SET status=?, error_message=?, updated_at=?, state_version=state_version+1
                    WHERE job_id=?
                    """,
                    (status, error_message, now, job_id),
                )
            else:
                c.execute(
                    """
                    UPDATE jobs
                    SET status=?, updated_at=?, state_version=state_version+1
                    WHERE job_id=?
                    """,
                    (status, now, job_id),
                )
            row = c.execute("SELECT state_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            c.execute("COMMIT")
            ver = int(row["state_version"]) if row else 0
            self._set_job_version(job_id, ver)
            return ver
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    async def clear_summary_dirty(self, job_id: str) -> None:
        await self._run(self._clear_summary_dirty_sync, job_id)

    def _clear_summary_dirty_sync(self, job_id: str) -> None:
        self.conn.execute("UPDATE jobs SET summary_dirty=0 WHERE job_id=?", (job_id,))

    # ---------- 源游标 ----------

    async def get_job_sources(self, job_id: str) -> list[dict[str, Any]]:
        return await self._run(self._get_job_sources_sync, job_id)

    def _get_job_sources_sync(self, job_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM job_sources WHERE job_id=? ORDER BY file_idx ASC",
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------- 微批原子提交 ----------

    async def commit_source_batch(
        self,
        *,
        job_id: str,
        job_tenant_id: str = "default",
        file_idx: int,
        source_file: str,
        byte_offset: int,
        line_offset: int,
        source_completed: bool,
        records: list[dict[str, Any]],
        delta_total_frames: int,
        delta_control_frames: int,
        delta_corrupt_frames: int,
        delta_encoding_fallbacks: int,
    ) -> dict[str, Any]:
        return await self._run(
            self._commit_source_batch_sync,
            job_id,
            job_tenant_id,
            file_idx,
            source_file,
            byte_offset,
            line_offset,
            source_completed,
            records,
            delta_total_frames,
            delta_control_frames,
            delta_corrupt_frames,
            delta_encoding_fallbacks,
        )

    def _commit_source_batch_sync(
        self,
        job_id: str,
        job_tenant_id: str,
        file_idx: int,
        source_file: str,
        byte_offset: int,
        line_offset: int,
        source_completed: bool,
        records: list[dict[str, Any]],
        delta_total_frames: int,
        delta_control_frames: int,
        delta_corrupt_frames: int,
        delta_encoding_fallbacks: int,
    ) -> dict[str, Any]:
        now = utc_now_iso()

        prepared: list[tuple[str, Any]] = []
        for rec in records:
            parse_error = rec.get("parse_error")
            src_offset = int(rec.get("source_offset", 0))
            raw_payload = str(rec.get("raw_payload", ""))[:1024]
            raw_record = rec.get("raw_record")
            rec_tenant = _resolve_clean_tenant_id(
                protocol_version=rec.get("protocol_version"),
                frame_tenant_id=rec.get("tenant_id"),
                raw_record=raw_record if isinstance(raw_record, dict) else None,
                job_tenant_id=job_tenant_id,
            )
            if parse_error:
                prepared.append(
                    (
                        "dlq",
                        {
                            "dlq_id": make_dlq_id(job_id, "parse", source_file, src_offset, str(parse_error)),
                            "tenant_id": rec_tenant,
                            "stage": "parse",
                            "error_code": str(parse_error),
                            "error_message": f"解析失败: {parse_error}",
                            "source_file": source_file,
                            "source_offset": src_offset,
                            "raw_payload": raw_payload,
                            "raw_record_json": json.dumps(raw_record, ensure_ascii=False) if isinstance(raw_record, dict) else None,
                        },
                    )
                )
            else:
                norm, err_code, err_msg = clean_record(raw_record)  # type: ignore[arg-type]
                if err_code is not None or norm is None:
                    code = err_code or "ERR_INVALID_RECORD"
                    prepared.append(
                        (
                            "dlq",
                            {
                                "dlq_id": make_dlq_id(job_id, "clean", source_file, src_offset, code),
                                "tenant_id": rec_tenant,
                                "stage": "clean",
                                "error_code": code,
                                "error_message": err_msg or code,
                                "source_file": source_file,
                                "source_offset": src_offset,
                                "raw_payload": raw_payload,
                                "raw_record_json": json.dumps(raw_record, ensure_ascii=False) if isinstance(raw_record, dict) else None,
                            },
                        )
                    )
                else:
                    norm["tenant_id"] = rec_tenant
                    prepared.append(("valid", norm))

        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        pending_file_path: Path | None = None
        try:
            d_valid = 0
            d_dup = 0
            d_dlq = 0
            clean_lines: list[str] = []
            agg_deltas: dict[str, list[Any]] = {}

            for kind, item in prepared:
                if kind == "dlq":
                    cur = c.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records(
                            dlq_id, job_id, tenant_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, broker_published
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,0,0)
                        """,
                        (
                            item["dlq_id"],
                            job_id,
                            item["tenant_id"],
                            item["stage"],
                            item["error_code"],
                            item["error_message"],
                            item["source_file"],
                            item["source_offset"],
                            item["raw_payload"],
                            item["raw_record_json"],
                            now,
                        ),
                    )
                    if cur.rowcount == 1:
                        d_dlq += 1
                else:
                    cur = c.execute(
                        "INSERT OR IGNORE INTO dedup_events(job_id, event_id) VALUES (?,?)",
                        (job_id, item["event_id"]),
                    )
                    if cur.rowcount == 1:
                        d_valid += 1
                        clean_lines.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
                        agg_key = f"{item['device_id']}::{item['metric']}"
                        val = float(item["value"])
                        agg = agg_deltas.get(agg_key)
                        if agg is None:
                            agg_deltas[agg_key] = [item["device_id"], item["metric"], item["unit"], 1, val, val, val]
                        else:
                            agg[3] += 1
                            if val < agg[4]:
                                agg[4] = val
                            if val > agg[5]:
                                agg[5] = val
                            agg[6] += val
                            if item["unit"]:
                                agg[2] = item["unit"]
                    else:
                        d_dup += 1

            for agg_key, (dev_id, metric, unit, cnt, mn, mx, sm) in agg_deltas.items():
                c.execute(
                    """
                    INSERT INTO aggregates(job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                    VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(job_id, agg_key) DO UPDATE SET
                        unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE aggregates.unit END,
                        count = aggregates.count + excluded.count,
                        min_val = MIN(aggregates.min_val, excluded.min_val),
                        max_val = MAX(aggregates.max_val, excluded.max_val),
                        sum_val = aggregates.sum_val + excluded.sum_val
                    """,
                    (job_id, agg_key, dev_id, metric, unit, cnt, mn, mx, sm),
                )

            chunk_info: dict[str, Any] | None = None
            if clean_lines:
                payload_bytes = ("\n".join(clean_lines) + "\n").encode("utf-8")
                sha = hashlib.sha256(payload_bytes).hexdigest()
                row = c.execute("SELECT next_chunk_seq FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                seq = int(row["next_chunk_seq"]) + 1
                object_key = f"jobs/{job_id}/clean/part-{seq:05d}.ndjson"
                pending_file_path = self.pending_dir / job_id / f"part-{seq:05d}.ndjson"
                _atomic_write_bytes(pending_file_path, payload_bytes)
                c.execute("UPDATE jobs SET next_chunk_seq=? WHERE job_id=?", (seq, job_id))
                c.execute(
                    """
                    INSERT INTO clean_chunks(
                        job_id, seq, object_key, local_file, sha256, size, record_count, status, created_at
                    ) VALUES (?,?,?,?,?,?,?,'pending',?)
                    """,
                    (job_id, seq, object_key, str(pending_file_path.resolve()), sha, len(payload_bytes), len(clean_lines), now),
                )
                chunk_info = {
                    "seq": seq,
                    "object_key": object_key,
                    "local_file": str(pending_file_path.resolve()),
                    "sha256": sha,
                    "size": len(payload_bytes),
                    "record_count": len(clean_lines),
                }

            new_src_status = "completed" if source_completed else "running"
            c.execute(
                """
                UPDATE job_sources
                SET byte_offset=?, line_offset=?, status=?
                WHERE job_id=? AND file_idx=?
                """,
                (int(byte_offset), int(line_offset), new_src_status, job_id, int(file_idx)),
            )

            d_total = d_valid + d_dup + d_dlq
            c.execute(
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
                    summary_dirty = CASE WHEN ? > 0 THEN 1 ELSE summary_dirty END,
                    updated_at = ?,
                    state_version = state_version + 1
                WHERE job_id=?
                """,
                (
                    int(delta_total_frames),
                    int(delta_control_frames),
                    int(delta_corrupt_frames),
                    int(delta_encoding_fallbacks),
                    d_total,
                    d_valid,
                    d_dup,
                    d_dlq,
                    d_total,
                    now,
                    job_id,
                ),
            )
            ver_row = c.execute("SELECT state_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            c.execute("COMMIT")
            ver = int(ver_row["state_version"]) if ver_row else 0
            self._set_job_version(job_id, ver)
            return {
                "valid": d_valid,
                "dup": d_dup,
                "dlq": d_dlq,
                "chunk": chunk_info,
                "state_version": ver,
            }
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            if pending_file_path is not None:
                try:
                    pending_file_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    # ---------- pending chunks ----------

    async def get_pending_chunks(self, job_id: str) -> list[dict[str, Any]]:
        return await self._run(self._get_pending_chunks_sync, job_id)

    def _get_pending_chunks_sync(self, job_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM clean_chunks WHERE job_id=? AND status='pending' ORDER BY seq ASC",
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    async def mark_chunk_uploaded(self, job_id: str, seq: int, local_file: str) -> None:
        await self._run(self._mark_chunk_uploaded_sync, job_id, seq, local_file)

    def _mark_chunk_uploaded_sync(self, job_id: str, seq: int, local_file: str) -> None:
        self.conn.execute(
            "UPDATE clean_chunks SET status='uploaded' WHERE job_id=? AND seq=?",
            (job_id, int(seq)),
        )
        try:
            Path(local_file).unlink(missing_ok=True)
        except OSError:
            pass

    # ---------- 汇总 ----------

    async def get_job_summary(self, job_id: str) -> dict[str, Any] | None:
        return await self._run(self._get_job_summary_sync, job_id)

    def _get_job_summary_sync(self, job_id: str) -> dict[str, Any] | None:
        c = self.conn
        jrow = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if jrow is None:
            return None
        total = int(jrow["total_records"])
        valid = int(jrow["valid_records"])
        dup = int(jrow["duplicate_records"])
        dlq = int(jrow["dlq_records"])
        agg_rows = c.execute(
            "SELECT * FROM aggregates WHERE job_id=? ORDER BY agg_key ASC",
            (job_id,),
        ).fetchall()
        aggregates: dict[str, dict[str, Any]] = {}
        for r in agg_rows:
            cnt = int(r["count"])
            sm = float(r["sum_val"])
            aggregates[str(r["agg_key"])] = {
                "device_id": r["device_id"],
                "metric": r["metric"],
                "unit": r["unit"],
                "count": cnt,
                "min": round(float(r["min_val"]), 4),
                "max": round(float(r["max_val"]), 4),
                "sum": round(sm, 4),
                "avg": round(sm / cnt, 4) if cnt > 0 else 0.0,
            }
        ver = int(jrow["state_version"])
        self._set_job_version(job_id, ver)
        return {
            "job_id": job_id,
            "tenant_id": str(jrow["tenant_id"] or "default"),
            "status": jrow["status"],
            "conservation": {
                "total_records": total,
                "valid_records": valid,
                "duplicate_records": dup,
                "dlq_records": dlq,
                "balanced": (total == valid + dup + dlq),
            },
            "aggregates": aggregates,
            "degraded_cache": False,
        }

    # ---------- 死信查询、发布标记与幂等重放 ----------

    async def get_unpublished_dlq(self, job_id: str, limit: int = 200) -> list[dict[str, Any]]:
        return await self._run(self._get_unpublished_dlq_sync, job_id, limit)

    def _get_unpublished_dlq_sync(self, job_id: str, limit: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM dlq_records WHERE job_id=? AND broker_published=0 ORDER BY rowid ASC LIMIT ?",
            (job_id, int(limit)),
        ).fetchall()
        return [self._row_to_dlq(r) for r in rows]

    async def mark_dlq_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        await self._run(self._mark_dlq_published_sync, dlq_ids)

    def _mark_dlq_published_sync(self, dlq_ids: list[str]) -> None:
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            c.executemany(
                "UPDATE dlq_records SET broker_published=1 WHERE dlq_id=?",
                [(d,) for d in dlq_ids],
            )
            c.execute("COMMIT")
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    def _row_to_dlq(self, r: sqlite3.Row) -> dict[str, Any]:
        raw_rec = None
        if r["raw_record_json"]:
            try:
                raw_rec = json.loads(r["raw_record_json"])
            except ValueError:
                raw_rec = None
        return {
            "dlq_id": r["dlq_id"],
            "job_id": r["job_id"],
            "stage": r["stage"],
            "error_code": r["error_code"],
            "error_message": r["error_message"],
            "source_file": r["source_file"],
            "source_offset": int(r["source_offset"]),
            "raw_payload": r["raw_payload"],
            "raw_record": raw_rec,
            "created_at": r["created_at"],
            "replayed": bool(r["replayed"]),
            "replay_attempts": int(r["replay_attempts"]),
        }

    async def query_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        return await self._run(self._query_dlq_sync, job_id, error_code, stage, limit, offset)

    def _query_dlq_sync(
        self,
        job_id: str,
        error_code: str | None,
        stage: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        clauses = ["job_id=?"]
        params: list[Any] = [job_id]
        if error_code:
            clauses.append("error_code=?")
            params.append(error_code)
        if stage:
            clauses.append("stage=?")
            params.append(stage)
        where = " AND ".join(clauses)
        c = self.conn
        total = int(c.execute(f"SELECT COUNT(*) FROM dlq_records WHERE {where}", params).fetchone()[0])
        rows = c.execute(
            f"SELECT * FROM dlq_records WHERE {where} ORDER BY source_file ASC, source_offset ASC, dlq_id ASC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return {
            "job_id": job_id,
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": [self._row_to_dlq(r) for r in rows],
        }

    async def replay_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._run(
            self._replay_dlq_sync,
            job_id,
            error_code,
            stage,
            dlq_ids,
            dry_run,
            override_fixes,
        )

    def _replay_dlq_sync(
        self,
        job_id: str,
        error_code: str | None,
        stage: str | None,
        dlq_ids: list[str] | None,
        dry_run: bool,
        override_fixes: dict[str, Any] | None,
    ) -> dict[str, Any]:
        clauses = ["job_id=?"]
        params: list[Any] = [job_id]
        if error_code:
            clauses.append("error_code=?")
            params.append(error_code)
        if stage:
            clauses.append("stage=?")
            params.append(stage)
        if dlq_ids is not None:
            if not dlq_ids:
                return {
                    "job_id": job_id,
                    "matched": 0,
                    "replayed": 0,
                    "resolved": 0,
                    "still_failed": 0,
                    "skipped_already_replayed": 0,
                    "dry_run": dry_run,
                    "chunk": None,
                    "state_version": self.get_job_version_fast(job_id),
                }
            placeholders = ",".join("?" for _ in dlq_ids)
            clauses.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)

        where = " AND ".join(clauses)
        c = self.conn
        now = utc_now_iso()
        c.execute("BEGIN IMMEDIATE")
        pending_file_path: Path | None = None
        try:
            jrow_meta = c.execute("SELECT tenant_id, next_chunk_seq FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            job_tenant = str(jrow_meta["tenant_id"] or "default") if jrow_meta else "default"

            rows = c.execute(
                f"SELECT * FROM dlq_records WHERE {where} ORDER BY source_file ASC, source_offset ASC, dlq_id ASC",
                params,
            ).fetchall()

            matched = len(rows)
            replayed_cnt = 0
            resolved_cnt = 0
            still_failed_cnt = 0
            skipped_cnt = 0

            d_valid = 0
            d_dup = 0
            d_dlq_resolved = 0
            clean_lines: list[str] = []
            agg_deltas: dict[str, list[Any]] = {}

            for r in rows:
                if int(r["replayed"]) == 1:
                    skipped_cnt += 1
                    continue

                replayed_cnt += 1
                raw_rec: dict[str, Any] = {}
                if r["raw_record_json"]:
                    try:
                        parsed = json.loads(r["raw_record_json"])
                        if isinstance(parsed, dict):
                            raw_rec = parsed
                    except ValueError:
                        raw_rec = {}
                if override_fixes:
                    merged = dict(raw_rec)
                    merged.update(override_fixes)
                    candidate = merged
                else:
                    candidate = raw_rec

                norm, err_c, _err_m = clean_record(candidate) if candidate else (None, "ERR_BAD_PAYLOAD", "无原始对象")

                if dry_run:
                    if err_c is None and norm is not None:
                        resolved_cnt += 1
                    else:
                        still_failed_cnt += 1
                    continue

                if err_c is not None or norm is None:
                    still_failed_cnt += 1
                    c.execute(
                        "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id=?",
                        (r["dlq_id"],),
                    )
                    continue

                upd = c.execute(
                    "UPDATE dlq_records SET replayed=1, replay_attempts=replay_attempts+1 WHERE dlq_id=? AND replayed=0",
                    (r["dlq_id"],),
                )
                if upd.rowcount != 1:
                    replayed_cnt -= 1
                    skipped_cnt += 1
                    continue

                resolved_cnt += 1
                d_dlq_resolved += 1

                ins = c.execute(
                    "INSERT OR IGNORE INTO dedup_events(job_id, event_id) VALUES (?,?)",
                    (job_id, norm["event_id"]),
                )
                if ins.rowcount == 1:
                    d_valid += 1
                    rec_tenant = str(r["tenant_id"] or job_tenant) if "tenant_id" in r.keys() else job_tenant
                    if not is_valid_tenant_id(rec_tenant):
                        rec_tenant = job_tenant
                    norm["tenant_id"] = rec_tenant
                    clean_lines.append(json.dumps(norm, ensure_ascii=False, separators=(",", ":")))
                    agg_key = f"{norm['device_id']}::{norm['metric']}"
                    val = float(norm["value"])
                    agg = agg_deltas.get(agg_key)
                    if agg is None:
                        agg_deltas[agg_key] = [norm["device_id"], norm["metric"], norm["unit"], 1, val, val, val]
                    else:
                        agg[3] += 1
                        if val < agg[4]:
                            agg[4] = val
                        if val > agg[5]:
                            agg[5] = val
                        agg[6] += val
                        if norm["unit"]:
                            agg[2] = norm["unit"]
                else:
                    d_dup += 1

            chunk_info: dict[str, Any] | None = None
            state_ver = self.get_job_version_fast(job_id)

            if not dry_run:
                for agg_key, (dev_id, metric, unit, cnt, mn, mx, sm) in agg_deltas.items():
                    c.execute(
                        """
                        INSERT INTO aggregates(job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                        VALUES (?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(job_id, agg_key) DO UPDATE SET
                            unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE aggregates.unit END,
                            count = aggregates.count + excluded.count,
                            min_val = MIN(aggregates.min_val, excluded.min_val),
                            max_val = MAX(aggregates.max_val, excluded.max_val),
                            sum_val = aggregates.sum_val + excluded.sum_val
                        """,
                        (job_id, agg_key, dev_id, metric, unit, cnt, mn, mx, sm),
                    )

                if clean_lines:
                    payload_bytes = ("\n".join(clean_lines) + "\n").encode("utf-8")
                    sha = hashlib.sha256(payload_bytes).hexdigest()
                    jrow = c.execute("SELECT next_chunk_seq FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                    seq = int(jrow["next_chunk_seq"]) + 1
                    object_key = f"jobs/{job_id}/clean/part-{seq:05d}.ndjson"
                    pending_file_path = self.pending_dir / job_id / f"part-{seq:05d}.ndjson"
                    _atomic_write_bytes(pending_file_path, payload_bytes)
                    c.execute("UPDATE jobs SET next_chunk_seq=? WHERE job_id=?", (seq, job_id))
                    c.execute(
                        """
                        INSERT INTO clean_chunks(
                            job_id, seq, object_key, local_file, sha256, size, record_count, status, created_at
                        ) VALUES (?,?,?,?,?,?,?,'pending',?)
                        """,
                        (job_id, seq, object_key, str(pending_file_path.resolve()), sha, len(payload_bytes), len(clean_lines), now),
                    )
                    chunk_info = {
                        "seq": seq,
                        "object_key": object_key,
                        "local_file": str(pending_file_path.resolve()),
                        "sha256": sha,
                        "size": len(payload_bytes),
                        "record_count": len(clean_lines),
                    }

                if d_dlq_resolved > 0 or still_failed_cnt > 0:
                    c.execute(
                        """
                        UPDATE jobs SET
                            valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = CASE WHEN dlq_records - ? < 0 THEN 0 ELSE dlq_records - ? END,
                            summary_dirty = CASE WHEN ? > 0 THEN 1 ELSE summary_dirty END,
                            updated_at = ?,
                            state_version = state_version + 1
                        WHERE job_id=?
                        """,
                        (d_valid, d_dup, d_dlq_resolved, d_dlq_resolved, d_dlq_resolved, now, job_id),
                    )
                    vrow = c.execute("SELECT state_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                    if vrow is not None:
                        state_ver = int(vrow["state_version"])
                        self._set_job_version(job_id, state_ver)

            c.execute("COMMIT")
            return {
                "job_id": job_id,
                "matched": matched,
                "replayed": replayed_cnt,
                "resolved": resolved_cnt,
                "still_failed": still_failed_cnt,
                "skipped_already_replayed": skipped_cnt,
                "dry_run": dry_run,
                "chunk": chunk_info,
                "state_version": state_ver,
            }
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            if pending_file_path is not None:
                try:
                    pending_file_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
