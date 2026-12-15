# -*- coding: utf-8 -*-
"""持久化存储层（Stage 2：多租户严格隔离 + Stage 1 老库在线无损迁移 + 双阶段提交）。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def _ensure_column(conn: sqlite3.Connection, table: str, col_name: str, col_ddl: str) -> None:
    if col_name not in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_ddl}")


def _safe_db_filename(job_id: str) -> str:
    digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:16]
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in job_id)[:48]
    return f"{cleaned}_{digest}.db"


PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}


class SubmitConflictError(Exception):
    """同租户下幂等键或 job_id 冲突（sources 不一致）时抛出 409。"""


class TenantForbiddenError(Exception):
    """跨租户访问或抢占其他租户已有 job_id 时抛出 403/409。"""


class HubStore:
    """全局作业元数据与多租户幂等注册表（支持从 Stage 1 hub.db 原地无损升级）。"""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_db_dir = self.state_dir / "job_dbs"
        self.jobs_db_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "hub.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=15000")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL UNIQUE,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    sources_fingerprint TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL DEFAULT 4,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    priority_rank INTEGER NOT NULL DEFAULT 1,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
                """
            )
            # 在线非破坏式增量迁移：Stage 1 老表无 tenant_id 列时自动补齐并归属 'default' 租户
            _ensure_column(self._conn, "jobs", "tenant_id", "TEXT NOT NULL DEFAULT 'default'")
            _ensure_column(self._conn, "jobs", "state_version", "INTEGER NOT NULL DEFAULT 1")
            _ensure_column(self._conn, "jobs", "priority_rank", "INTEGER NOT NULL DEFAULT 1")
            _ensure_column(self._conn, "jobs", "error_message", "TEXT")
            self._conn.execute("UPDATE jobs SET tenant_id = 'default' WHERE tenant_id IS NULL OR tenant_id = ''")

            # 多租户复合主键幂等表，并无损吸收 Stage 1 的单键 idempotency_keys 历史数据（不删老表）
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency_keys_v2 (
                    tenant_id TEXT NOT NULL,
                    idem_key TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    sources_fingerprint TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, idem_key)
                )
                """
            )
            if _table_exists(self._conn, "idempotency_keys"):
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO idempotency_keys_v2(tenant_id, idem_key, job_id, sources_fingerprint, created_at)
                    SELECT 'default', idem_key, job_id, sources_fingerprint, created_at
                    FROM idempotency_keys
                    """
                )

            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, priority_rank, seq_id)")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status ON jobs(tenant_id, status, seq_id)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def job_db_path(self, job_id: str) -> Path:
        return self.jobs_db_dir / _safe_db_filename(job_id)

    @staticmethod
    def _row_to_job_dict(row: sqlite3.Row, degraded_cache: bool = False) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "tenant_id": row["tenant_id"] or "default",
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
        *,
        tenant_id: str,
        requested_job_id: str | None,
        idem_key: str | None,
        sources_fingerprint: str,
    ) -> dict[str, Any] | None:
        """按 (tenant_id, idem_key) 校验幂等性，并拦截跨租户 job_id 抢占。"""
        with self._lock:
            if idem_key:
                idem_row = self._conn.execute(
                    "SELECT job_id, sources_fingerprint FROM idempotency_keys_v2 WHERE tenant_id = ? AND idem_key = ?",
                    (tenant_id, idem_key),
                ).fetchone()
                if idem_row is not None:
                    if idem_row["sources_fingerprint"] != sources_fingerprint:
                        raise SubmitConflictError("Idempotency-Key conflict: sources mismatch")
                    if requested_job_id and requested_job_id != idem_row["job_id"]:
                        raise SubmitConflictError("Idempotency-Key conflict: job_id mismatch")
                    jrow = self._conn.execute(
                        "SELECT * FROM jobs WHERE job_id = ?", (idem_row["job_id"],)
                    ).fetchone()
                    if jrow is not None:
                        return self._row_to_job_dict(jrow)

            if requested_job_id:
                jrow = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?", (requested_job_id,)
                ).fetchone()
                if jrow is not None:
                    owner_tenant = jrow["tenant_id"] or "default"
                    if owner_tenant != tenant_id:
                        raise TenantForbiddenError("job_id is already owned by another tenant")
                    if jrow["sources_fingerprint"] != sources_fingerprint:
                        raise SubmitConflictError("job_id already exists with different sources")
                    if idem_key:
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO idempotency_keys_v2(tenant_id, idem_key, job_id, sources_fingerprint, created_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (tenant_id, idem_key, requested_job_id, sources_fingerprint, utc_now_iso()),
                        )
                        self._conn.commit()
                    return self._row_to_job_dict(jrow)
            return None

    def create_job(
        self,
        *,
        tenant_id: str,
        requested_job_id: str | None,
        idem_key: str | None,
        sources: list[str],
        sources_fingerprint: str,
        max_concurrency: int,
        priority: str,
    ) -> tuple[dict[str, Any], bool]:
        """在单个立即写事务内完成二次幂等/跨租户核验与新作业创建。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self.check_existing_submission(
                    tenant_id=tenant_id,
                    requested_job_id=requested_job_id,
                    idem_key=idem_key,
                    sources_fingerprint=sources_fingerprint,
                )
                if existing is not None:
                    self._conn.commit()
                    return existing, False

                job_id = requested_job_id or f"job-{uuid.uuid4().hex[:12]}"
                now = utc_now_iso()
                prank = PRIORITY_RANK.get(priority, 1)
                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, tenant_id, status, sources_json, sources_fingerprint,
                        max_concurrency, priority, priority_rank,
                        state_version, created_at, updated_at
                    ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        job_id,
                        tenant_id,
                        json.dumps(sources, ensure_ascii=False),
                        sources_fingerprint,
                        max_concurrency,
                        priority,
                        prank,
                        now,
                        now,
                    ),
                )
                if idem_key:
                    self._conn.execute(
                        """
                        INSERT INTO idempotency_keys_v2(tenant_id, idem_key, job_id, sources_fingerprint, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (tenant_id, idem_key, job_id, sources_fingerprint, now),
                    )
                jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                self._conn.commit()
                return self._row_to_job_dict(jrow), True
            except Exception:
                self._conn.rollback()
                raise

    def get_job_with_version(self, job_id: str) -> tuple[dict[str, Any] | None, int]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None, 0
            return self._row_to_job_dict(row), int(row["state_version"])

    def list_jobs(
        self,
        tenant_id: str,
        status: str | None,
        limit: int,
        offset: int,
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
                    "SELECT * FROM jobs WHERE tenant_id = ? AND status = ? ORDER BY seq_id DESC LIMIT ? OFFSET ?",
                    (tenant_id, status, limit, offset),
                ).fetchall()
            else:
                total = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE tenant_id = ?",
                        (tenant_id,),
                    ).fetchone()[0]
                )
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? ORDER BY seq_id DESC LIMIT ? OFFSET ?",
                    (tenant_id, limit, offset),
                ).fetchall()
            return total, [self._row_to_job_dict(r) for r in rows]

    def list_recoverable_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('running', 'queued') ORDER BY priority_rank ASC, seq_id ASC"
            ).fetchall()
            return [self._row_to_job_dict(r) for r in rows]

    def set_job_status(self, job_id: str, status: str, error_message: str | None = None) -> int:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        with self._lock:
            if status == "completed":
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, completed_at = ?, updated_at = ?, state_version = state_version + 1, error_message = NULL
                    WHERE job_id = ?
                    """,
                    (status, completed_at, now, job_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, updated_at = ?, state_version = state_version + 1, error_message = ?
                    WHERE job_id = ?
                    """,
                    (status, now, error_message, job_id),
                )
            self._conn.commit()
            row = self._conn.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return int(row["state_version"]) if row else 1

    def sync_job_counters(
        self,
        job_id: str,
        *,
        total_frames: int,
        control_frames: int,
        corrupt_frames: int,
        encoding_fallbacks: int,
        total_records: int,
        valid_records: int,
        duplicate_records: int,
        dlq_records: int,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE jobs
                SET total_frames = ?,
                    control_frames = ?,
                    corrupt_frames = ?,
                    encoding_fallbacks = ?,
                    total_records = ?,
                    valid_records = ?,
                    duplicate_records = ?,
                    dlq_records = ?,
                    updated_at = ?,
                    state_version = state_version + 1
                WHERE job_id = ?
                """,
                (
                    total_frames,
                    control_frames,
                    corrupt_frames,
                    encoding_fallbacks,
                    total_records,
                    valid_records,
                    duplicate_records,
                    dlq_records,
                    now,
                    job_id,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return int(row["state_version"]) if row else 1

    def status_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            res = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                res[str(r["status"])] = int(r["cnt"])
            return res


class JobStore:
    """单作业独立持久化数据库（兼容 Stage 1 老作业库原地无损打开与接管）。"""

    def __init__(self, db_path: Path, job_id: str) -> None:
        self.db_path = db_path
        self.job_id = job_id
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA cache_size=-4096")
            self._conn.execute("PRAGMA temp_store=FILE")
            self._conn.execute("PRAGMA busy_timeout=15000")

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_events (
                    event_id TEXT PRIMARY KEY
                ) WITHOUT ROWID
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_counters (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            self._conn.execute("INSERT OR IGNORE INTO job_counters(id) VALUES (1)")

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS source_checkpoints (
                    source_file TEXT PRIMARY KEY,
                    byte_offset INTEGER NOT NULL DEFAULT 0,
                    line_no INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0
                )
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
                    sum_scaled INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dlq_records (
                    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dlq_id TEXT NOT NULL UNIQUE,
                    stage TEXT NOT NULL,
                    error_code TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    source_offset INTEGER NOT NULL,
                    raw_payload TEXT NOT NULL,
                    raw_record_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    replayed INTEGER NOT NULL DEFAULT 0,
                    replay_attempts INTEGER NOT NULL DEFAULT 0,
                    broker_published INTEGER NOT NULL DEFAULT 0,
                    record_tenant_id TEXT
                )
                """
            )
            # 在线非破坏式补列：Stage 1 老 dlq_records 表自动增加 record_tenant_id 列
            _ensure_column(self._conn, "dlq_records", "record_tenant_id", "TEXT")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dlq_filter ON dlq_records(error_code, stage, seq_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dlq_unpub ON dlq_records(broker_published, seq_id)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_sinks (
                    part_seq INTEGER PRIMARY KEY,
                    object_key TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    sha256 TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_source_checkpoint(self, source_file: str) -> tuple[int, int, bool]:
        with self._lock:
            row = self._conn.execute(
                "SELECT byte_offset, line_no, completed FROM source_checkpoints WHERE source_file = ?",
                (source_file,),
            ).fetchone()
            if row is None:
                return 0, 0, False
            return int(row["byte_offset"]), int(row["line_no"]), bool(row["completed"])

    def get_counters(self) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM job_counters WHERE id = 1").fetchone()
            return {
                "next_part_seq": int(row["next_part_seq"]),
                "total_frames": int(row["total_frames"]),
                "control_frames": int(row["control_frames"]),
                "corrupt_frames": int(row["corrupt_frames"]),
                "encoding_fallbacks": int(row["encoding_fallbacks"]),
                "total_records": int(row["total_records"]),
                "valid_records": int(row["valid_records"]),
                "duplicate_records": int(row["duplicate_records"]),
                "dlq_records": int(row["dlq_records"]),
            }

    def get_pending_sinks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT part_seq, object_key, payload, sha256 FROM pending_sinks ORDER BY part_seq ASC"
            ).fetchall()
            return [
                {
                    "part_seq": int(r["part_seq"]),
                    "object_key": str(r["object_key"]),
                    "payload": bytes(r["payload"]),
                    "sha256": str(r["sha256"]),
                }
                for r in rows
            ]

    def delete_pending_sink(self, part_seq: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_sinks WHERE part_seq = ?", (part_seq,))
            self._conn.commit()

    def get_unpublished_dlqs(self, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dlq_records WHERE broker_published = 0 ORDER BY seq_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._dlq_row_to_dict(r, include_internal=False) for r in rows]

    def mark_dlqs_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            placeholders = ",".join("?" for _ in dlq_ids)
            self._conn.execute(
                f"UPDATE dlq_records SET broker_published = 1 WHERE dlq_id IN ({placeholders})",
                dlq_ids,
            )
            self._conn.commit()

    def commit_ingest_batch(
        self,
        *,
        object_prefix: str,
        cleaned_candidates: list[dict[str, Any]],
        dlq_items: list[dict[str, Any]],
        stats_delta: dict[str, int],
        checkpoint: tuple[str, int, int, bool] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, int]]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.cursor()
                unique_records: list[dict[str, Any]] = []
                dup_count = 0

                for rec in cleaned_candidates:
                    ev_id = rec["event_id"]
                    cur.execute("INSERT OR IGNORE INTO seen_events(event_id) VALUES (?)", (ev_id,))
                    if cur.rowcount == 1:
                        unique_records.append(rec)
                    else:
                        dup_count += 1

                if unique_records:
                    agg_batch: dict[str, list[Any]] = {}
                    for rec in unique_records:
                        dev = rec["device_id"]
                        met = rec["metric"]
                        akey = f"{dev}::{met}"
                        val = float(rec["value"])
                        v_scaled = int(round(val * 10000))
                        unit = rec["unit"]
                        entry = agg_batch.get(akey)
                        if entry is None:
                            agg_batch[akey] = [dev, met, unit, 1, val, val, v_scaled]
                        else:
                            if not entry[2] and unit:
                                entry[2] = unit
                            entry[3] += 1
                            if val < entry[4]:
                                entry[4] = val
                            if val > entry[5]:
                                entry[5] = val
                            entry[6] += v_scaled

                    for akey, (dev, met, unit, cnt, mn, mx, s_scaled) in agg_batch.items():
                        existing = cur.execute(
                            "SELECT unit, count, min_val, max_val, sum_scaled FROM aggregates WHERE agg_key = ?",
                            (akey,),
                        ).fetchone()
                        if existing is None:
                            cur.execute(
                                """
                                INSERT INTO aggregates(agg_key, device_id, metric, unit, count, min_val, max_val, sum_scaled)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (akey, dev, met, unit, cnt, mn, mx, s_scaled),
                            )
                        else:
                            merged_unit = existing["unit"] if existing["unit"] else unit
                            cur.execute(
                                """
                                UPDATE aggregates
                                SET unit = ?, count = ?, min_val = ?, max_val = ?, sum_scaled = ?
                                WHERE agg_key = ?
                                """,
                                (
                                    merged_unit,
                                    int(existing["count"]) + cnt,
                                    min(float(existing["min_val"]), mn),
                                    max(float(existing["max_val"]), mx),
                                    int(existing["sum_scaled"]) + s_scaled,
                                    akey,
                                ),
                            )

                inserted_dlq = 0
                for d in dlq_items:
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records (
                            dlq_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, broker_published, record_tenant_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?)
                        """,
                        (
                            d["dlq_id"],
                            d["stage"],
                            d["error_code"],
                            d["error_message"],
                            d["source_file"],
                            int(d["source_offset"]),
                            d["raw_payload"],
                            json.dumps(d["raw_record"] or {}, ensure_ascii=False),
                            d["created_at"],
                            d.get("record_tenant_id"),
                        ),
                    )
                    if cur.rowcount == 1:
                        inserted_dlq += 1

                pending_sink: dict[str, Any] | None = None
                if unique_records:
                    seq_row = cur.execute("SELECT next_part_seq FROM job_counters WHERE id = 1").fetchone()
                    part_seq = int(seq_row["next_part_seq"])
                    cur.execute(
                        "UPDATE job_counters SET next_part_seq = ? WHERE id = 1",
                        (part_seq + 1,),
                    )
                    lines_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in unique_records)
                        + "\n"
                    ).encode("utf-8")
                    sha256_hex = hashlib.sha256(lines_bytes).hexdigest()
                    object_key = f"{object_prefix.rstrip('/')}/part-{part_seq:05d}.ndjson"
                    cur.execute(
                        "INSERT INTO pending_sinks(part_seq, object_key, payload, sha256) VALUES (?, ?, ?, ?)",
                        (part_seq, object_key, lines_bytes, sha256_hex),
                    )
                    pending_sink = {
                        "part_seq": part_seq,
                        "object_key": object_key,
                        "payload": lines_bytes,
                        "sha256": sha256_hex,
                    }

                batch_total_records = len(unique_records) + dup_count + inserted_dlq
                cur.execute(
                    """
                    UPDATE job_counters
                    SET total_frames = total_frames + ?,
                        control_frames = control_frames + ?,
                        corrupt_frames = corrupt_frames + ?,
                        encoding_fallbacks = encoding_fallbacks + ?,
                        total_records = total_records + ?,
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records + ?
                    WHERE id = 1
                    """,
                    (
                        int(stats_delta.get("total_frames", 0)),
                        int(stats_delta.get("control_frames", 0)),
                        int(stats_delta.get("corrupt_frames", 0)),
                        int(stats_delta.get("encoding_fallbacks", 0)),
                        batch_total_records,
                        len(unique_records),
                        dup_count,
                        inserted_dlq,
                    ),
                )

                if checkpoint is not None:
                    src_file, byte_off, line_no, is_done = checkpoint
                    cur.execute(
                        """
                        INSERT INTO source_checkpoints(source_file, byte_offset, line_no, completed)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(source_file) DO UPDATE SET
                            byte_offset = excluded.byte_offset,
                            line_no = excluded.line_no,
                            completed = excluded.completed
                        """,
                        (src_file, int(byte_off), int(line_no), 1 if is_done else 0),
                    )

                self._conn.commit()
                return pending_sink, self.get_counters()
            except Exception:
                self._conn.rollback()
                raise

    def get_aggregates_dict(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM aggregates ORDER BY agg_key ASC").fetchall()
            result: dict[str, dict[str, Any]] = {}
            for r in rows:
                cnt = int(r["count"])
                s_val = round(int(r["sum_scaled"]) / 10000.0, 4)
                avg_val = round(s_val / cnt, 4) if cnt > 0 else 0.0
                result[str(r["agg_key"])] = {
                    "device_id": str(r["device_id"]),
                    "metric": str(r["metric"]),
                    "unit": str(r["unit"]),
                    "count": cnt,
                    "min": round(float(r["min_val"]), 4),
                    "max": round(float(r["max_val"]), 4),
                    "sum": s_val,
                    "avg": avg_val,
                }
            return result

    def _dlq_row_to_dict(self, row: sqlite3.Row, include_internal: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "dlq_id": str(row["dlq_id"]),
            "job_id": self.job_id,
            "stage": str(row["stage"]),
            "error_code": str(row["error_code"]),
            "error_message": str(row["error_message"]),
            "source_file": str(row["source_file"]),
            "source_offset": int(row["source_offset"]),
            "raw_payload": str(row["raw_payload"]),
            "raw_record": json.loads(row["raw_record_json"]),
            "created_at": str(row["created_at"]),
            "replayed": bool(row["replayed"]),
            "replay_attempts": int(row["replay_attempts"]),
        }
        if include_internal:
            out["_record_tenant_id"] = row["record_tenant_id"]
        return out

    def query_dlq(
        self,
        *,
        error_code: str | None,
        stage: str | None,
        limit: int,
        offset: int,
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
            total = int(
                self._conn.execute(f"SELECT COUNT(*) FROM dlq_records {where_sql}", params).fetchone()[0]
            )
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records {where_sql} ORDER BY seq_id ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return total, [self._dlq_row_to_dict(r, include_internal=False) for r in rows]

    def select_dlq_for_replay(
        self,
        *,
        error_code: str | None,
        stage: str | None,
        dlq_ids: list[str] | None,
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
            if len(dlq_ids) == 0:
                return []
            placeholders = ",".join("?" for _ in dlq_ids)
            clauses.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records {where_sql} ORDER BY seq_id ASC",
                params,
            ).fetchall()
            return [self._dlq_row_to_dict(r, include_internal=True) for r in rows]

    def apply_dlq_replay_tx(
        self,
        *,
        object_prefix: str,
        resolved_items: list[tuple[str, dict[str, Any]]],
        failed_dlq_ids: list[str],
    ) -> tuple[dict[str, Any] | None, dict[str, int]]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.cursor()
                unique_new: list[dict[str, Any]] = []
                dup_from_replay = 0

                for dlq_id, norm_rec in resolved_items:
                    drow = cur.execute(
                        "SELECT replayed FROM dlq_records WHERE dlq_id = ?", (dlq_id,)
                    ).fetchone()
                    if drow is None or int(drow["replayed"]) == 1:
                        continue
                    cur.execute(
                        "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (dlq_id,),
                    )
                    cur.execute(
                        "INSERT OR IGNORE INTO seen_events(event_id) VALUES (?)",
                        (norm_rec["event_id"],),
                    )
                    if cur.rowcount == 1:
                        unique_new.append(norm_rec)
                    else:
                        dup_from_replay += 1

                for dlq_id in failed_dlq_ids:
                    cur.execute(
                        "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ? AND replayed = 0",
                        (dlq_id,),
                    )

                if unique_new:
                    for rec in unique_new:
                        dev = rec["device_id"]
                        met = rec["metric"]
                        akey = f"{dev}::{met}"
                        val = float(rec["value"])
                        v_scaled = int(round(val * 10000))
                        unit = rec["unit"]
                        existing = cur.execute(
                            "SELECT unit, count, min_val, max_val, sum_scaled FROM aggregates WHERE agg_key = ?",
                            (akey,),
                        ).fetchone()
                        if existing is None:
                            cur.execute(
                                """
                                INSERT INTO aggregates(agg_key, device_id, metric, unit, count, min_val, max_val, sum_scaled)
                                VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                                """,
                                (akey, dev, met, unit, val, val, v_scaled),
                            )
                        else:
                            merged_unit = existing["unit"] if existing["unit"] else unit
                            cur.execute(
                                """
                                UPDATE aggregates
                                SET unit = ?, count = ?, min_val = ?, max_val = ?, sum_scaled = ?
                                WHERE agg_key = ?
                                """,
                                (
                                    merged_unit,
                                    int(existing["count"]) + 1,
                                    min(float(existing["min_val"]), val),
                                    max(float(existing["max_val"]), val),
                                    int(existing["sum_scaled"]) + v_scaled,
                                    akey,
                                ),
                            )

                pending_sink: dict[str, Any] | None = None
                if unique_new:
                    seq_row = cur.execute("SELECT next_part_seq FROM job_counters WHERE id = 1").fetchone()
                    part_seq = int(seq_row["next_part_seq"])
                    cur.execute(
                        "UPDATE job_counters SET next_part_seq = ? WHERE id = 1",
                        (part_seq + 1,),
                    )
                    lines_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in unique_new)
                        + "\n"
                    ).encode("utf-8")
                    sha256_hex = hashlib.sha256(lines_bytes).hexdigest()
                    object_key = f"{object_prefix.rstrip('/')}/part-{part_seq:05d}.ndjson"
                    cur.execute(
                        "INSERT INTO pending_sinks(part_seq, object_key, payload, sha256) VALUES (?, ?, ?, ?)",
                        (part_seq, object_key, lines_bytes, sha256_hex),
                    )
                    pending_sink = {
                        "part_seq": part_seq,
                        "object_key": object_key,
                        "payload": lines_bytes,
                        "sha256": sha256_hex,
                    }

                resolved_total = len(unique_new) + dup_from_replay
                if resolved_total > 0:
                    cur.execute(
                        """
                        UPDATE job_counters
                        SET valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = dlq_records - ?
                        WHERE id = 1
                        """,
                        (len(unique_new), dup_from_replay, resolved_total),
                    )

                self._conn.commit()
                return pending_sink, self.get_counters()
            except Exception:
                self._conn.rollback()
                raise
