# -*- coding: utf-8 -*-
"""持久化状态存储层（streamforge.storage · Stage 2 在线无损演进）。

基于 SQLite WAL + 单写者线程 + 并发只读池 + Write-Ahead Outbox（pending_sinks）：
- 支持 Stage 1（user_version=1）老库原地无损在线升级至 Stage 2（user_version=2）：
  自动增量补齐 jobs.tenant_id（历史作业统一归属 'default'）并将 idempotency_keys 平滑迁移至 (tenant_id, idem_key) 复合主键，
  零删库、零丢数据、完整保留历史汇总/去重表/死信与在途文件检查点
- 严格有界内存（PRAGMA cache_size = -16000，无内存全量去重表）
- 事务级原子提交：seen_events + job_aggregates + dlq_records + pending_sinks + job_files 检查点 + jobs 计数
- 内存镜像 job_versions & job_tenants，配合租户命名空间版本缓存键彻底杜绝跨租户缓存泄露与旧值回填
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any
import zlib

SCHEMA_VERSION = 2


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_dlq_id(job_id: str, stage: str, source_file: str, source_offset: int, error_code: str) -> str:
    raw = f"{job_id}|{stage}|{source_file}|{source_offset}|{error_code}"
    return "dlq-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _configure_connection(conn: sqlite3.Connection, *, read_only: bool = False) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA cache_size = -16000")
    conn.execute("PRAGMA temp_store = FILE")
    conn.execute("PRAGMA foreign_keys = ON")
    if read_only:
        conn.execute("PRAGMA query_only = ON")
    else:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")


class StateStore:
    """线程安全、异步非阻塞的 SQLite 状态与检查点存储引擎（支持 Stage 1 -> Stage 2 原地迁表）。"""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "hub.db"

        self._write_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sf-db-writer")
        self._read_exec = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sf-db-reader")
        self._wconn: sqlite3.Connection | None = None
        self._rlocal = threading.local()
        self._rconns: list[sqlite3.Connection] = []
        self._rconns_lock = threading.Lock()

        # 内存镜像：O(1) 读取版本键与作业归属租户
        self._job_versions: dict[str, int] = {}
        self._job_tenants: dict[str, str] = {}
        self._closed = False

    def _get_wconn(self) -> sqlite3.Connection:
        if self._wconn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            _configure_connection(conn, read_only=False)
            self._wconn = conn
        return self._wconn

    def _get_rconn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._rlocal, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            _configure_connection(conn, read_only=True)
            self._rlocal.conn = conn
            with self._rconns_lock:
                self._rconns.append(conn)
        return conn

    async def init(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._write_exec, self._init_sync)

    def _init_sync(self) -> None:
        conn = self._get_wconn()
        # 1) 创建缺失的基础表（新库直接带 Stage 2 结构；老库保持原表不动）
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                status TEXT NOT NULL,
                sources_json TEXT NOT NULL,
                canonical_sources_json TEXT NOT NULL,
                max_concurrency INTEGER NOT NULL,
                priority TEXT NOT NULL DEFAULT 'normal',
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
                tenant_id TEXT NOT NULL DEFAULT 'default',
                idem_key TEXT NOT NULL,
                job_id TEXT NOT NULL,
                canonical_sources_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, idem_key),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS job_files (
                job_id TEXT NOT NULL,
                file_index INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                source_file TEXT NOT NULL,
                file_type TEXT NOT NULL,
                current_offset INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (job_id, file_index),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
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
                cnt INTEGER NOT NULL DEFAULT 0,
                min_val REAL NOT NULL,
                max_val REAL NOT NULL,
                sum_val REAL NOT NULL,
                PRIMARY KEY (job_id, agg_key),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            ) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS dlq_records (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                UNIQUE (job_id, dlq_id),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_dlq_job_filter
                ON dlq_records(job_id, stage, error_code, seq_id);
            CREATE INDEX IF NOT EXISTS idx_dlq_job_unpublished
                ON dlq_records(job_id, broker_published);

            CREATE TABLE IF NOT EXISTS pending_sinks (
                sink_id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                object_key TEXT NOT NULL,
                payload_gz BLOB NOT NULL,
                payload_sha256 TEXT NOT NULL,
                payload_len INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (job_id, object_key),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_pending_sinks_job
                ON pending_sinks(job_id, sink_id);
            """
        )

        # 2) 原地无损迁表检测（Stage 1 老库 -> Stage 2）
        jobs_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        idem_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(idempotency_keys)").fetchall()}

        if "tenant_id" not in jobs_cols or "tenant_id" not in idem_cols:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if "tenant_id" not in jobs_cols:
                    conn.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")

                if "tenant_id" not in idem_cols:
                    conn.execute(
                        """
                        CREATE TABLE idempotency_keys_v2 (
                            tenant_id TEXT NOT NULL DEFAULT 'default',
                            idem_key TEXT NOT NULL,
                            job_id TEXT NOT NULL,
                            canonical_sources_json TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, idem_key),
                            FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
                        )
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO idempotency_keys_v2(tenant_id, idem_key, job_id, canonical_sources_json, created_at)
                        SELECT 'default', idem_key, job_id, canonical_sources_json, created_at
                        FROM idempotency_keys
                        """
                    )
                    conn.execute("DROP TABLE idempotency_keys")
                    conn.execute("ALTER TABLE idempotency_keys_v2 RENAME TO idempotency_keys")

                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status ON jobs(tenant_id, status, created_at DESC)"
        )

        cur_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        if cur_ver < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

        # 3) 预热所有已知作业（含 Stage 1 历史作业）的 state_version 与 tenant_id
        rows = conn.execute("SELECT job_id, tenant_id, state_version FROM jobs").fetchall()
        for r in rows:
            jid = str(r["job_id"])
            self._job_versions[jid] = int(r["state_version"])
            self._job_tenants[jid] = str(r["tenant_id"] or "default")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        loop = asyncio.get_running_loop()

        def _close_writer() -> None:
            if self._wconn is not None:
                try:
                    self._wconn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except Exception:
                    pass
                try:
                    self._wconn.close()
                except Exception:
                    pass
                self._wconn = None

        await loop.run_in_executor(self._write_exec, _close_writer)
        with self._rconns_lock:
            for c in self._rconns:
                try:
                    c.close()
                except Exception:
                    pass
            self._rconns.clear()
        self._write_exec.shutdown(wait=True)
        self._read_exec.shutdown(wait=True)

    def get_cached_version(self, job_id: str) -> int | None:
        return self._job_versions.get(job_id)

    def get_cached_tenant(self, job_id: str) -> str | None:
        return self._job_tenants.get(job_id)

    @staticmethod
    def _row_to_job_dict(row: sqlite3.Row) -> dict[str, Any]:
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
            "degraded_cache": False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    # --- 作业查询与创建 ---

    async def lookup_submission(
        self,
        tenant_id: str,
        job_id: str | None,
        idem_key: str | None,
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None, str | None]:
        """按 (tenant_id, idem_key) 与全局 job_id 查询已存在记录及其规范 sources_json。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._read_exec,
            self._lookup_submission_sync,
            tenant_id,
            job_id,
            idem_key,
        )

    def _lookup_submission_sync(
        self,
        tenant_id: str,
        job_id: str | None,
        idem_key: str | None,
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None, str | None]:
        conn = self._get_rconn()
        idem_job = None
        idem_canon = None
        if idem_key:
            row = conn.execute(
                """
                SELECT k.canonical_sources_json AS k_canon, j.*
                FROM idempotency_keys k
                JOIN jobs j ON j.job_id = k.job_id
                WHERE k.tenant_id = ? AND k.idem_key = ?
                """,
                (tenant_id, idem_key),
            ).fetchone()
            if row is not None:
                idem_job = self._row_to_job_dict(row)
                idem_canon = str(row["k_canon"])

        id_job = None
        id_canon = None
        if job_id:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is not None:
                id_job = self._row_to_job_dict(row)
                id_canon = str(row["canonical_sources_json"])

        return idem_job, idem_canon, id_job, id_canon

    async def create_job(
        self,
        *,
        tenant_id: str = "default",
        job_id: str,
        idem_key: str | None,
        sources: list[str],
        canonical_sources_json: str,
        max_concurrency: int,
        priority: str,
        expanded_files: list[tuple[Path, str, str]],
    ) -> tuple[str, dict[str, Any]]:
        """原子创建作业与文件清单；返回 ('created'|'idempotent'|'conflict'|'forbidden', job_dict)。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._write_exec,
            self._create_job_sync,
            tenant_id,
            job_id,
            idem_key,
            sources,
            canonical_sources_json,
            max_concurrency,
            priority,
            expanded_files,
        )

    def _create_job_sync(
        self,
        tenant_id: str,
        job_id: str,
        idem_key: str | None,
        sources: list[str],
        canonical_sources_json: str,
        max_concurrency: int,
        priority: str,
        expanded_files: list[tuple[Path, str, str]],
    ) -> tuple[str, dict[str, Any]]:
        conn = self._get_wconn()
        now = utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if idem_key:
                krow = conn.execute(
                    """
                    SELECT k.canonical_sources_json AS k_canon, j.*
                    FROM idempotency_keys k
                    JOIN jobs j ON j.job_id = k.job_id
                    WHERE k.tenant_id = ? AND k.idem_key = ?
                    """,
                    (tenant_id, idem_key),
                ).fetchone()
                if krow is not None:
                    conn.execute("ROLLBACK")
                    existing = self._row_to_job_dict(krow)
                    if str(krow["k_canon"]) != canonical_sources_json or (
                        job_id and existing["job_id"] != job_id
                    ):
                        return "conflict", existing
                    return "idempotent", existing

            jrow = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if jrow is not None:
                conn.execute("ROLLBACK")
                existing = self._row_to_job_dict(jrow)
                if str(jrow["tenant_id"]) != tenant_id:
                    return "forbidden", existing
                if str(jrow["canonical_sources_json"]) != canonical_sources_json:
                    return "conflict", existing
                return "idempotent", existing

            conn.execute(
                """
                INSERT INTO jobs(
                    job_id, tenant_id, status, sources_json, canonical_sources_json,
                    max_concurrency, priority, created_at, updated_at
                ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    tenant_id,
                    json.dumps(sources, ensure_ascii=False),
                    canonical_sources_json,
                    max_concurrency,
                    priority,
                    now,
                    now,
                ),
            )
            if idem_key:
                conn.execute(
                    """
                    INSERT INTO idempotency_keys(tenant_id, idem_key, job_id, canonical_sources_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (tenant_id, idem_key, job_id, canonical_sources_json, now),
                )

            if expanded_files:
                conn.executemany(
                    """
                    INSERT INTO job_files(job_id, file_index, file_path, source_file, file_type, current_offset, completed)
                    VALUES (?, ?, ?, ?, ?, 0, 0)
                    """,
                    [
                        (job_id, idx, str(p), label, ftype)
                        for idx, (p, label, ftype) in enumerate(expanded_files)
                    ],
                )

            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            self._job_versions[job_id] = int(row["state_version"])
            self._job_tenants[job_id] = tenant_id
            return "created", self._row_to_job_dict(row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    async def get_job(self, job_id: str) -> tuple[dict[str, Any] | None, int, str | None]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._get_job_sync, job_id)

    def _get_job_sync(self, job_id: str) -> tuple[dict[str, Any] | None, int, str | None]:
        conn = self._get_rconn()
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            return None, 0, None
        ver = int(row["state_version"])
        tid = str(row["tenant_id"] or "default")
        self._job_versions[job_id] = ver
        self._job_tenants[job_id] = tid
        return self._row_to_job_dict(row), ver, tid

    async def get_job_meta(self, job_id: str) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._get_job_meta_sync, job_id)

    def _get_job_meta_sync(self, job_id: str) -> dict[str, Any] | None:
        conn = self._get_rconn()
        row = conn.execute(
            "SELECT job_id, tenant_id, status, max_concurrency, priority, state_version FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        self._job_versions[job_id] = int(d["state_version"])
        self._job_tenants[job_id] = str(d["tenant_id"] or "default")
        return d

    async def list_jobs(
        self,
        *,
        tenant_id: str = "default",
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._list_jobs_sync, tenant_id, status, limit, offset)

    def _list_jobs_sync(
        self,
        tenant_id: str,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[int, list[dict[str, Any]]]:
        conn = self._get_rconn()
        if status:
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE tenant_id = ? AND status = ?",
                    (tenant_id, status),
                ).fetchone()[0]
            )
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE tenant_id = ? AND status = ?
                ORDER BY created_at DESC, job_id DESC
                LIMIT ? OFFSET ?
                """,
                (tenant_id, status, limit, offset),
            ).fetchall()
        else:
            total = int(
                conn.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id = ?", (tenant_id,)).fetchone()[0]
            )
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE tenant_id = ?
                ORDER BY created_at DESC, job_id DESC
                LIMIT ? OFFSET ?
                """,
                (tenant_id, limit, offset),
            ).fetchall()
        return total, [self._row_to_job_dict(r) for r in rows]

    async def list_incomplete_jobs(self) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._list_incomplete_jobs_sync)

    def _list_incomplete_jobs_sync(self) -> list[dict[str, Any]]:
        conn = self._get_rconn()
        rows = conn.execute(
            """
            SELECT job_id, tenant_id, status, priority, max_concurrency, created_at
            FROM jobs
            WHERE status IN ('queued', 'running')
            ORDER BY
                CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END ASC,
                created_at ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    async def count_job_statuses(self) -> dict[str, int]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._count_job_statuses_sync)

    def _count_job_statuses_sync(self) -> dict[str, int]:
        conn = self._get_rconn()
        rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
        out = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
        for r in rows:
            out[str(r["status"])] = int(r["cnt"])
        return out

    async def set_job_status(
        self,
        job_id: str,
        status: str,
        *,
        error_message: str | None = None,
    ) -> int:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._write_exec, self._set_job_status_sync, job_id, status, error_message)

    def _set_job_status_sync(self, job_id: str, status: str, error_message: str | None) -> int:
        conn = self._get_wconn()
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        conn.execute("BEGIN IMMEDIATE")
        try:
            if status == "completed":
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, updated_at = ?, completed_at = ?, error_message = NULL,
                        state_version = state_version + 1
                    WHERE job_id = ?
                    """,
                    (status, now, completed_at, job_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, updated_at = ?, error_message = ?,
                        state_version = state_version + 1
                    WHERE job_id = ?
                    """,
                    (status, now, error_message, job_id),
                )
            row = conn.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            ver = int(row["state_version"]) if row else 0
            if row:
                self._job_versions[job_id] = ver
            return ver
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    # --- 文件检查点与原子批次提交 ---

    async def get_pending_files(self, job_id: str) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._get_pending_files_sync, job_id)

    def _get_pending_files_sync(self, job_id: str) -> list[dict[str, Any]]:
        conn = self._get_rconn()
        rows = conn.execute(
            """
            SELECT job_id, file_index, file_path, source_file, file_type, current_offset, completed
            FROM job_files
            WHERE job_id = ? AND completed = 0
            ORDER BY file_index ASC
            """,
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    async def commit_batch(
        self,
        *,
        job_id: str,
        file_index: int,
        expected_offset: int,
        new_offset: int,
        file_completed: bool,
        cleaned_candidates: list[dict[str, Any]],
        dlq_items: list[dict[str, Any]],
        delta_total_frames: int = 0,
        delta_control_frames: int = 0,
        delta_corrupt_frames: int = 0,
        delta_encoding_fallbacks: int = 0,
    ) -> dict[str, Any]:
        """在单个 ACID SQLite 事务中完成去重、聚合更新、DLQ 持久化、Outbox 落盘与文件检查点推进。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._write_exec,
            self._commit_batch_sync,
            job_id,
            file_index,
            expected_offset,
            new_offset,
            file_completed,
            cleaned_candidates,
            dlq_items,
            delta_total_frames,
            delta_control_frames,
            delta_corrupt_frames,
            delta_encoding_fallbacks,
        )

    def _commit_batch_sync(
        self,
        job_id: str,
        file_index: int,
        expected_offset: int,
        new_offset: int,
        file_completed: bool,
        cleaned_candidates: list[dict[str, Any]],
        dlq_items: list[dict[str, Any]],
        delta_total_frames: int,
        delta_control_frames: int,
        delta_corrupt_frames: int,
        delta_encoding_fallbacks: int,
    ) -> dict[str, Any]:
        conn = self._get_wconn()
        now = utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
            frow = conn.execute(
                "SELECT current_offset, completed FROM job_files WHERE job_id = ? AND file_index = ?",
                (job_id, file_index),
            ).fetchone()
            if frow is None or int(frow["completed"]) != 0 or int(frow["current_offset"]) != expected_offset:
                conn.execute("ROLLBACK")
                return {
                    "skipped": True,
                    "sink": None,
                    "dlq_to_publish": [],
                    "valid_added": 0,
                    "dup_added": 0,
                    "dlq_added": 0,
                }

            valid_records: list[dict[str, Any]] = []
            dup_count = 0
            batch_seen: set[str] = set()

            cur = conn.cursor()
            for rec in cleaned_candidates:
                eid = rec["event_id"]
                if eid in batch_seen:
                    dup_count += 1
                    continue
                batch_seen.add(eid)
                cur.execute(
                    "INSERT OR IGNORE INTO seen_events(job_id, event_id) VALUES (?, ?)",
                    (job_id, eid),
                )
                if cur.rowcount == 1:
                    valid_records.append(rec)
                else:
                    dup_count += 1

            if valid_records:
                agg_batch: dict[str, list[Any]] = {}
                for rec in valid_records:
                    akey = f"{rec['device_id']}::{rec['metric']}"
                    val = float(rec["value"])
                    entry = agg_batch.get(akey)
                    if entry is None:
                        agg_batch[akey] = [rec["device_id"], rec["metric"], rec["unit"], 1, val, val, val]
                    else:
                        entry[3] += 1
                        if val < entry[4]:
                            entry[4] = val
                        if val > entry[5]:
                            entry[5] = val
                        entry[6] += val
                        if not entry[2] and rec["unit"]:
                            entry[2] = rec["unit"]

                cur.executemany(
                    """
                    INSERT INTO job_aggregates(job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id, agg_key) DO UPDATE SET
                        cnt = cnt + excluded.cnt,
                        min_val = MIN(min_val, excluded.min_val),
                        max_val = MAX(max_val, excluded.max_val),
                        sum_val = sum_val + excluded.sum_val,
                        unit = CASE WHEN unit = '' THEN excluded.unit ELSE unit END
                    """,
                    [
                        (job_id, akey, v[0], v[1], v[2], v[3], v[4], v[5], v[6])
                        for akey, v in agg_batch.items()
                    ],
                )

            dlq_inserted: list[dict[str, Any]] = []
            for item in dlq_items:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO dlq_records(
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
                        json.dumps(item["raw_record"], ensure_ascii=False) if item["raw_record"] is not None else None,
                        item["created_at"],
                    ),
                )
                if cur.rowcount == 1:
                    dlq_inserted.append(item)

            sink_info: dict[str, Any] | None = None
            part_seq_inc = 0
            if valid_records:
                seq_row = cur.execute("SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                part_seq = int(seq_row["next_part_seq"])
                object_key = f"jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
                ndjson_bytes = (
                    "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in valid_records) + "\n"
                ).encode("utf-8")
                sha256 = hashlib.sha256(ndjson_bytes).hexdigest()
                payload_gz = zlib.compress(ndjson_bytes, level=1)
                cur.execute(
                    """
                    INSERT INTO pending_sinks(job_id, object_key, payload_gz, payload_sha256, payload_len, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (job_id, object_key, payload_gz, sha256, len(ndjson_bytes), now),
                )
                sink_id = int(cur.lastrowid)
                part_seq_inc = 1
                sink_info = {
                    "sink_id": sink_id,
                    "object_key": object_key,
                    "payload_bytes": ndjson_bytes,
                    "payload_sha256": sha256,
                }

            valid_added = len(valid_records)
            dlq_added = len(dlq_inserted)
            total_added = valid_added + dup_count + dlq_added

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
                    next_part_seq = next_part_seq + ?,
                    state_version = state_version + 1,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (
                    delta_total_frames,
                    delta_control_frames,
                    delta_corrupt_frames,
                    delta_encoding_fallbacks,
                    total_added,
                    valid_added,
                    dup_count,
                    dlq_added,
                    part_seq_inc,
                    now,
                    job_id,
                ),
            )
            cur.execute(
                """
                UPDATE job_files
                SET current_offset = ?, completed = ?
                WHERE job_id = ? AND file_index = ?
                """,
                (new_offset, 1 if file_completed else 0, job_id, file_index),
            )
            ver = int(
                cur.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()["state_version"]
            )
            conn.execute("COMMIT")
            self._job_versions[job_id] = ver
            return {
                "skipped": False,
                "sink": sink_info,
                "dlq_to_publish": dlq_inserted,
                "valid_added": valid_added,
                "dup_added": dup_count,
                "dlq_added": dlq_added,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    # --- Outbox（pending_sinks & 未发布 DLQ） ---

    async def list_pending_sinks(self, job_id: str) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._list_pending_sinks_sync, job_id)

    def _list_pending_sinks_sync(self, job_id: str) -> list[dict[str, Any]]:
        conn = self._get_rconn()
        rows = conn.execute(
            """
            SELECT sink_id, job_id, object_key, payload_gz, payload_sha256, payload_len
            FROM pending_sinks
            WHERE job_id = ?
            ORDER BY sink_id ASC
            """,
            (job_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "sink_id": int(r["sink_id"]),
                    "job_id": r["job_id"],
                    "object_key": r["object_key"],
                    "payload_bytes": zlib.decompress(r["payload_gz"]),
                    "payload_sha256": r["payload_sha256"],
                }
            )
        return out

    async def delete_pending_sink(self, sink_id: int) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._write_exec, self._delete_pending_sink_sync, sink_id)

    def _delete_pending_sink_sync(self, sink_id: int) -> None:
        conn = self._get_wconn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM pending_sinks WHERE sink_id = ?", (sink_id,))
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    async def list_unpublished_dlq(self, job_id: str, limit: int = 500) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._list_unpublished_dlq_sync, job_id, limit)

    def _list_unpublished_dlq_sync(self, job_id: str, limit: int) -> list[dict[str, Any]]:
        conn = self._get_rconn()
        rows = conn.execute(
            """
            SELECT * FROM dlq_records
            WHERE job_id = ? AND broker_published = 0
            ORDER BY seq_id ASC
            LIMIT ?
            """,
            (job_id, limit),
        ).fetchall()
        return [self._row_to_dlq_dict(r) for r in rows]

    async def mark_dlq_published(self, job_id: str, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._write_exec, self._mark_dlq_published_sync, job_id, dlq_ids)

    def _mark_dlq_published_sync(self, job_id: str, dlq_ids: list[str]) -> None:
        conn = self._get_wconn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "UPDATE dlq_records SET broker_published = 1 WHERE job_id = ? AND dlq_id = ?",
                [(job_id, did) for did in dlq_ids],
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    # --- 汇总与 DLQ 查询 ---

    @staticmethod
    def _row_to_dlq_dict(row: sqlite3.Row) -> dict[str, Any]:
        raw_rec_json = row["raw_record_json"]
        return {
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

    async def get_summary(self, job_id: str) -> tuple[dict[str, Any] | None, int, str | None]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_exec, self._get_summary_sync, job_id)

    def _get_summary_sync(self, job_id: str) -> tuple[dict[str, Any] | None, int, str | None]:
        conn = self._get_rconn()
        jrow = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if jrow is None:
            return None, 0, None

        ver = int(jrow["state_version"])
        tid = str(jrow["tenant_id"] or "default")
        self._job_versions[job_id] = ver
        self._job_tenants[job_id] = tid

        total_rec = int(jrow["total_records"])
        valid_rec = int(jrow["valid_records"])
        dup_rec = int(jrow["duplicate_records"])
        dlq_rec = int(jrow["dlq_records"])

        agg_rows = conn.execute(
            """
            SELECT agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val
            FROM job_aggregates
            WHERE job_id = ?
            ORDER BY agg_key ASC
            """,
            (job_id,),
        ).fetchall()

        aggregates: dict[str, dict[str, Any]] = {}
        for r in agg_rows:
            cnt = int(r["cnt"])
            s_val = float(r["sum_val"])
            aggregates[str(r["agg_key"])] = {
                "device_id": r["device_id"],
                "metric": r["metric"],
                "unit": r["unit"],
                "count": cnt,
                "min": round(float(r["min_val"]), 4),
                "max": round(float(r["max_val"]), 4),
                "sum": round(s_val, 4),
                "avg": round(s_val / cnt, 4) if cnt > 0 else 0.0,
            }

        summary = {
            "job_id": job_id,
            "tenant_id": tid,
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
        return summary, ver, tid

    async def query_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        limit: int | None = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._read_exec,
            self._query_dlq_sync,
            job_id,
            error_code,
            stage,
            dlq_ids,
            limit,
            offset,
        )

    def _query_dlq_sync(
        self,
        job_id: str,
        error_code: str | None,
        stage: str | None,
        dlq_ids: list[str] | None,
        limit: int | None,
        offset: int,
    ) -> tuple[int, list[dict[str, Any]]]:
        conn = self._get_rconn()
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
            placeholders = ",".join("?" for _ in dlq_ids)
            where.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)

        where_sql = " AND ".join(where)
        total = int(conn.execute(f"SELECT COUNT(*) FROM dlq_records WHERE {where_sql}", params).fetchone()[0])

        sql = f"SELECT * FROM dlq_records WHERE {where_sql} ORDER BY seq_id ASC"
        q_params = list(params)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            q_params.extend([limit, offset])

        rows = conn.execute(sql, q_params).fetchall()
        return total, [self._row_to_dlq_dict(r) for r in rows]

    async def commit_dlq_replay(
        self,
        *,
        job_id: str,
        resolved_pairs: list[tuple[str, dict[str, Any]]],
        failed_dlq_ids: list[str],
    ) -> dict[str, Any]:
        """原子提交死信重放结果：幂等二次校验 replayed=0、去重落盘 Outbox、更新聚合与账目计数。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._write_exec,
            self._commit_dlq_replay_sync,
            job_id,
            resolved_pairs,
            failed_dlq_ids,
        )

    def _commit_dlq_replay_sync(
        self,
        job_id: str,
        resolved_pairs: list[tuple[str, dict[str, Any]]],
        failed_dlq_ids: list[str],
    ) -> dict[str, Any]:
        conn = self._get_wconn()
        now = utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.cursor()
            valid_records: list[dict[str, Any]] = []
            dup_count = 0
            resolved_count = 0
            skipped_race = 0

            for dlq_id, norm_rec in resolved_pairs:
                cur.execute(
                    """
                    UPDATE dlq_records
                    SET replayed = 1, replay_attempts = replay_attempts + 1
                    WHERE job_id = ? AND dlq_id = ? AND replayed = 0
                    """,
                    (job_id, dlq_id),
                )
                if cur.rowcount != 1:
                    skipped_race += 1
                    continue

                resolved_count += 1
                cur.execute(
                    "INSERT OR IGNORE INTO seen_events(job_id, event_id) VALUES (?, ?)",
                    (job_id, norm_rec["event_id"]),
                )
                if cur.rowcount == 1:
                    valid_records.append(norm_rec)
                else:
                    dup_count += 1

            for dlq_id in failed_dlq_ids:
                cur.execute(
                    """
                    UPDATE dlq_records
                    SET replay_attempts = replay_attempts + 1
                    WHERE job_id = ? AND dlq_id = ? AND replayed = 0
                    """,
                    (job_id, dlq_id),
                )

            if valid_records:
                agg_batch: dict[str, list[Any]] = {}
                for rec in valid_records:
                    akey = f"{rec['device_id']}::{rec['metric']}"
                    val = float(rec["value"])
                    entry = agg_batch.get(akey)
                    if entry is None:
                        agg_batch[akey] = [rec["device_id"], rec["metric"], rec["unit"], 1, val, val, val]
                    else:
                        entry[3] += 1
                        if val < entry[4]:
                            entry[4] = val
                        if val > entry[5]:
                            entry[5] = val
                        entry[6] += val
                        if not entry[2] and rec["unit"]:
                            entry[2] = rec["unit"]

                cur.executemany(
                    """
                    INSERT INTO job_aggregates(job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id, agg_key) DO UPDATE SET
                        cnt = cnt + excluded.cnt,
                        min_val = MIN(min_val, excluded.min_val),
                        max_val = MAX(max_val, excluded.max_val),
                        sum_val = sum_val + excluded.sum_val,
                        unit = CASE WHEN unit = '' THEN excluded.unit ELSE unit END
                    """,
                    [
                        (job_id, akey, v[0], v[1], v[2], v[3], v[4], v[5], v[6])
                        for akey, v in agg_batch.items()
                    ],
                )

            sink_info: dict[str, Any] | None = None
            part_seq_inc = 0
            if valid_records:
                seq_row = cur.execute("SELECT next_part_seq FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                part_seq = int(seq_row["next_part_seq"])
                object_key = f"jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
                ndjson_bytes = (
                    "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in valid_records) + "\n"
                ).encode("utf-8")
                sha256 = hashlib.sha256(ndjson_bytes).hexdigest()
                payload_gz = zlib.compress(ndjson_bytes, level=1)
                cur.execute(
                    """
                    INSERT INTO pending_sinks(job_id, object_key, payload_gz, payload_sha256, payload_len, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (job_id, object_key, payload_gz, sha256, len(ndjson_bytes), now),
                )
                sink_id = int(cur.lastrowid)
                part_seq_inc = 1
                sink_info = {
                    "sink_id": sink_id,
                    "object_key": object_key,
                    "payload_bytes": ndjson_bytes,
                    "payload_sha256": sha256,
                }

            valid_added = len(valid_records)
            if resolved_count > 0 or failed_dlq_ids:
                cur.execute(
                    """
                    UPDATE jobs SET
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records - ?,
                        next_part_seq = next_part_seq + ?,
                        state_version = state_version + 1,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (valid_added, dup_count, resolved_count, part_seq_inc, now, job_id),
                )

            jrow = cur.execute("SELECT status, state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            if jrow:
                self._job_versions[job_id] = int(jrow["state_version"])
            return {
                "sink": sink_info,
                "resolved_count": resolved_count,
                "skipped_race": skipped_race,
                "job_status": str(jrow["status"]) if jrow else "unknown",
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
