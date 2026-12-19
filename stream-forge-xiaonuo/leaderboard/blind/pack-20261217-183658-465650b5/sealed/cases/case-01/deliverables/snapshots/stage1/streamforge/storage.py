# -*- coding: utf-8 -*-
"""本地 SQLite 持久化状态管理（支持 WAL、版本化并发控制、检查点恢复与高基数去重）。"""
from __future__ import annotations

import asyncio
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
    raw = f"{job_id}::{source_file}::{source_offset}::{error_code}".encode("utf-8")
    return "dlq-" + hashlib.sha256(raw).hexdigest()[:24]


class StateStore:
    """基于 SQLite WAL 的持久化存储，所有同步 SQLite 操作通过单工作线程或锁保护，避免阻塞事件循环。"""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "streamforge.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    sources_sig TEXT NOT NULL,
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
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    version INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    idem_scope TEXT NOT NULL DEFAULT 'default',
                    idem_key TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    sources_sig TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (idem_scope, idem_key)
                );

                CREATE TABLE IF NOT EXISTS job_files (
                    job_id TEXT NOT NULL,
                    file_index INTEGER NOT NULL,
                    abs_path TEXT NOT NULL,
                    source_label TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    checkpoint_records INTEGER NOT NULL DEFAULT 0,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (job_id, file_index)
                );

                CREATE TABLE IF NOT EXISTS seen_events (
                    job_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    part_key TEXT NOT NULL,
                    PRIMARY KEY (job_id, event_id)
                );

                CREATE TABLE IF NOT EXISTS job_aggregates (
                    job_id TEXT NOT NULL,
                    agg_key TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (job_id, agg_key)
                );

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
                    replaying INTEGER NOT NULL DEFAULT 0,
                    published_broker INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_dlq_job_filter
                    ON dlq_records(job_id, error_code, stage);

                CREATE TABLE IF NOT EXISTS pending_parts (
                    job_id TEXT NOT NULL,
                    part_seq INTEGER NOT NULL,
                    object_key TEXT NOT NULL,
                    payload_ndjson TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'uploading',
                    PRIMARY KEY (job_id, part_seq)
                );
                """
            )
            self._conn.commit()

    async def run_async(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)

    @staticmethod
    def compute_sources_sig(sources: list[str]) -> str:
        # 保留规范化路径列表用于幂等比较
        normed = [str(Path(s).resolve()) for s in sources]
        return json.dumps(normed, ensure_ascii=False, separators=(",", ":"))

    def create_or_get_job(
        self,
        *,
        job_id: str | None,
        tenant_id: str,
        sources: list[str],
        max_concurrency: int,
        priority: str,
        idem_key: str | None,
        auto_job_id_fn: Any,
        can_enqueue_fn: Any,
    ) -> tuple[str, dict[str, Any]]:
        """
        原子执行幂等键与 job_id 冲突检测、背压准入判定与作业落库。
        返回 (outcome, job_dict_or_info)
        outcome 取值:
          - 'existing' : 幂等命中，直接返回已有作业 (HTTP 200)
          - 'conflict' : job_id 或 Idempotency-Key 相同但参数/sources 冲突 (HTTP 409)
          - 'backpressure' : 队列满，拒绝入队 (HTTP 429/503)
          - 'created' : 新建成功 (HTTP 202)
        """
        sources_sig = self.compute_sources_sig(sources)
        idem_scope = tenant_id or "default"
        now = utc_now_iso()

        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                # 1. 先检查 Idempotency-Key
                if idem_key:
                    row = cur.execute(
                        "SELECT job_id, sources_sig FROM idempotency_keys WHERE idem_scope = ? AND idem_key = ?",
                        (idem_scope, idem_key),
                    ).fetchone()
                    if row is not None:
                        existing_jid = row["job_id"]
                        if row["sources_sig"] != sources_sig:
                            self._conn.rollback()
                            return "conflict", {"message": "Idempotency-Key reused with different sources"}
                        if job_id and job_id != existing_jid:
                            self._conn.rollback()
                            return "conflict", {"message": "Idempotency-Key bound to a different job_id"}
                        jrow = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (existing_jid,)).fetchone()
                        self._conn.commit()
                        return "existing", self._row_to_job_dict(jrow)

                # 2. 再检查显式传入的 job_id
                if job_id:
                    jrow = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                    if jrow is not None:
                        if jrow["tenant_id"] != tenant_id or jrow["sources_sig"] != sources_sig:
                            self._conn.rollback()
                            return "conflict", {"message": f"job_id '{job_id}' already exists with different parameters"}
                        if idem_key:
                            cur.execute(
                                "INSERT OR IGNORE INTO idempotency_keys(idem_scope, idem_key, job_id, sources_sig, created_at) VALUES (?, ?, ?, ?, ?)",
                                (idem_scope, idem_key, job_id, sources_sig, now),
                            )
                        self._conn.commit()
                        return "existing", self._row_to_job_dict(jrow)

                # 3. 新作业需检查队列容量/背压
                if not can_enqueue_fn():
                    self._conn.rollback()
                    return "backpressure", {"message": "Job queue capacity reached"}

                final_job_id = job_id or auto_job_id_fn()
                while cur.execute("SELECT 1 FROM jobs WHERE job_id = ?", (final_job_id,)).fetchone() is not None:
                    final_job_id = auto_job_id_fn()

                cur.execute(
                    """
                    INSERT INTO jobs(
                        job_id, tenant_id, status, sources_json, sources_sig,
                        max_concurrency, priority, version, created_at, updated_at
                    ) VALUES (?, ?, 'queued', ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        final_job_id,
                        tenant_id,
                        json.dumps(sources, ensure_ascii=False),
                        sources_sig,
                        max_concurrency,
                        priority,
                        now,
                        now,
                    ),
                )
                if idem_key:
                    cur.execute(
                        """
                        INSERT INTO idempotency_keys(idem_scope, idem_key, job_id, sources_sig, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (idem_scope, idem_key, final_job_id, sources_sig, now),
                    )
                jrow = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (final_job_id,)).fetchone()
                self._conn.commit()
                return "created", self._row_to_job_dict(jrow)
            except Exception:
                self._conn.rollback()
                raise

    @staticmethod
    def _row_to_job_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "tenant_id": row["tenant_id"],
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
            "version": row["version"],
            "error_message": row["error_message"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job_dict(row) if row is not None else None

    def list_jobs(
        self,
        *,
        status: str | None = None,
        tenant_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) AS c FROM jobs {where_sql}", params).fetchone()["c"]
            rows = self._conn.execute(
                f"SELECT * FROM jobs {where_sql} ORDER BY created_at DESC, job_id ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return int(total), [self._row_to_job_dict(r) for r in rows]

    def get_unfinished_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at ASC, job_id ASC"
            ).fetchall()
            return [self._row_to_job_dict(r) for r in rows]

    def count_jobs_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
            res = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                res[r["status"]] = int(r["c"])
            return res

    def mark_job_status(
        self,
        job_id: str,
        status: str,
        *,
        error_message: str | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        with self._lock:
            cur = self._conn.cursor()
            if status == "completed":
                cur.execute(
                    """
                    UPDATE jobs
                    SET status = ?, completed_at = COALESCE(completed_at, ?), updated_at = ?, version = version + 1
                    WHERE job_id = ?
                    """,
                    (status, completed_at, now, job_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE jobs
                    SET status = ?, error_message = ?, updated_at = ?, version = version + 1
                    WHERE job_id = ?
                    """,
                    (status, error_message, now, job_id),
                )
            self._conn.commit()
            row = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job_dict(row) if row else None

    def register_job_files(self, job_id: str, expanded_files: list[tuple[Path, str, str]]) -> list[dict[str, Any]]:
        """幂等注册作业展开后的文件清单，保留已有文件进度检查点。"""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                for idx, (abs_path, label, kind) in enumerate(expanded_files):
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO job_files(job_id, file_index, abs_path, source_label, kind, status)
                        VALUES (?, ?, ?, ?, ?, 'pending')
                        """,
                        (job_id, idx, str(abs_path), label, kind),
                    )
                rows = cur.execute(
                    "SELECT * FROM job_files WHERE job_id = ? ORDER BY file_index ASC",
                    (job_id,),
                ).fetchall()
                self._conn.commit()
                return [dict(r) for r in rows]
            except Exception:
                self._conn.rollback()
                raise

    def get_pending_parts(self, job_id: str) -> list[dict[str, Any]]:
        """获取上次崩溃前尚未确认上传完成的暂存分片，用于重启后零丢失幂等补传。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pending_parts WHERE job_id = ? AND status != 'uploaded' ORDER BY part_seq ASC",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_part_uploaded(self, job_id: str, part_seq: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM pending_parts WHERE job_id = ? AND part_seq = ?",
                (job_id, part_seq),
            )
            self._conn.commit()

    def commit_batch(
        self,
        *,
        job_id: str,
        tenant_id: str,
        file_index: int | None,
        new_checkpoint_records: int | None,
        file_completed: bool,
        file_stats: dict[str, int] | None,
        candidates: list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]],
        object_key_template: str,
    ) -> dict[str, Any]:
        """
        原子提交一个微批（清洗记录 + 幂等去重 + 聚合累加 + 死信入库 + 分片序号分配 + 文件检查点推进）。
        candidates 中每项为:
          - ('valid_candidate', normalized_record, None)
          - ('dlq', None, dlq_item_dict)
        在数据库事务内做精确跨并发分片 seen_events 去重，若有新唯一洁净记录，原子自增 next_part_seq 并写入 pending_parts，
        确保多文件并发 + 强杀重启绝不发生分片序号冲突、重复计数或账目失衡！
        """
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                jrow = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if jrow is None:
                    raise KeyError(f"Job not found: {job_id}")

                part_seq = int(jrow["next_part_seq"])
                provisional_part_key = object_key_template.format(part_seq=part_seq)

                unique_clean_records: list[dict[str, Any]] = []
                dup_count = 0
                dlq_to_insert: list[dict[str, Any]] = []
                agg_deltas: dict[str, dict[str, Any]] = {}

                for kind, norm_rec, dlq_rec in candidates:
                    if kind == "dlq" and dlq_rec is not None:
                        # 死信幂等防重（按确定性 dlq_id）
                        cur.execute(
                            """
                            INSERT OR IGNORE INTO dlq_records(
                                dlq_id, job_id, tenant_id, stage, error_code, error_message,
                                source_file, source_offset, raw_payload, raw_record_json,
                                created_at, replayed, replay_attempts, replaying, published_broker
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0)
                            """,
                            (
                                dlq_rec["dlq_id"],
                                job_id,
                                tenant_id,
                                dlq_rec["stage"],
                                dlq_rec["error_code"],
                                dlq_rec["error_message"],
                                dlq_rec["source_file"],
                                int(dlq_rec["source_offset"]),
                                dlq_rec["raw_payload"],
                                json.dumps(dlq_rec["raw_record"], ensure_ascii=False)
                                if dlq_rec.get("raw_record") is not None
                                else None,
                                dlq_rec["created_at"],
                            ),
                        )
                        if cur.rowcount > 0:
                            dlq_to_insert.append(dlq_rec)
                    elif kind == "valid_candidate" and norm_rec is not None:
                        ev_id = norm_rec["event_id"]
                        cur.execute(
                            "INSERT OR IGNORE INTO seen_events(job_id, event_id, part_key) VALUES (?, ?, ?)",
                            (job_id, ev_id, provisional_part_key),
                        )
                        if cur.rowcount > 0:
                            unique_clean_records.append(norm_rec)
                            akey = f"{norm_rec['device_id']}::{norm_rec['metric']}"
                            v = float(norm_rec["value"])
                            ag = agg_deltas.get(akey)
                            if ag is None:
                                agg_deltas[akey] = {
                                    "device_id": norm_rec["device_id"],
                                    "metric": norm_rec["metric"],
                                    "unit": norm_rec["unit"],
                                    "count": 1,
                                    "min_val": v,
                                    "max_val": v,
                                    "sum_val": v,
                                }
                            else:
                                ag["count"] += 1
                                if v < ag["min_val"]:
                                    ag["min_val"] = v
                                if v > ag["max_val"]:
                                    ag["max_val"] = v
                                ag["sum_val"] += v
                        else:
                            dup_count += 1

                valid_count = len(unique_clean_records)
                dlq_count = len(dlq_to_insert)
                total_delta = valid_count + dup_count + dlq_count

                assigned_part: dict[str, Any] | None = None
                if valid_count > 0:
                    ndjson_body = "".join(
                        json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"
                        for r in unique_clean_records
                    )
                    sha256_hex = hashlib.sha256(ndjson_body.encode("utf-8")).hexdigest()
                    cur.execute(
                        """
                        INSERT INTO pending_parts(job_id, part_seq, object_key, payload_ndjson, content_sha256, status)
                        VALUES (?, ?, ?, ?, ?, 'uploading')
                        """,
                        (job_id, part_seq, provisional_part_key, ndjson_body, sha256_hex),
                    )
                    assigned_part = {
                        "part_seq": part_seq,
                        "object_key": provisional_part_key,
                        "payload_ndjson": ndjson_body,
                        "content_sha256": sha256_hex,
                    }
                    next_seq_val = part_seq + 1
                else:
                    next_seq_val = part_seq

                # 更新聚合表
                for akey, ag in agg_deltas.items():
                    cur.execute(
                        """
                        INSERT INTO job_aggregates(job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id, agg_key) DO UPDATE SET
                            count = count + excluded.count,
                            min_val = MIN(min_val, excluded.min_val),
                            max_val = MAX(max_val, excluded.max_val),
                            sum_val = sum_val + excluded.sum_val,
                            unit = CASE WHEN job_aggregates.unit = '' THEN excluded.unit ELSE job_aggregates.unit END
                        """,
                        (
                            job_id,
                            akey,
                            ag["device_id"],
                            ag["metric"],
                            ag["unit"],
                            ag["count"],
                            ag["min_val"],
                            ag["max_val"],
                            ag["sum_val"],
                        ),
                    )

                # 若是文件推进，更新文件检查点与帧级/编码回退统计差值
                frames_delta = 0
                ctrl_delta = 0
                corrupt_delta = 0
                enc_fb_delta = 0
                if file_index is not None:
                    frow = cur.execute(
                        "SELECT * FROM job_files WHERE job_id = ? AND file_index = ?",
                        (job_id, file_index),
                    ).fetchone()
                    if frow is not None and file_stats is not None:
                        new_tf = int(file_stats.get("total_frames", 0))
                        new_cf = int(file_stats.get("control_frames", 0))
                        new_corrupt = int(file_stats.get("corrupt_frames", 0))
                        new_efb = int(file_stats.get("encoding_fallbacks", 0))
                        # 单调不减更新，防止重启重扫前段时回退统计
                        eff_tf = max(int(frow["total_frames"]), new_tf)
                        eff_cf = max(int(frow["control_frames"]), new_cf)
                        eff_corrupt = max(int(frow["corrupt_frames"]), new_corrupt)
                        eff_efb = max(int(frow["encoding_fallbacks"]), new_efb)

                        frames_delta = eff_tf - int(frow["total_frames"])
                        ctrl_delta = eff_cf - int(frow["control_frames"])
                        corrupt_delta = eff_corrupt - int(frow["corrupt_frames"])
                        enc_fb_delta = eff_efb - int(frow["encoding_fallbacks"])

                        new_status = "completed" if file_completed else "running"
                        ckpt = (
                            max(int(frow["checkpoint_records"]), int(new_checkpoint_records))
                            if new_checkpoint_records is not None
                            else int(frow["checkpoint_records"])
                        )
                        cur.execute(
                            """
                            UPDATE job_files
                            SET status = ?, checkpoint_records = ?,
                                total_frames = ?, control_frames = ?, corrupt_frames = ?, encoding_fallbacks = ?
                            WHERE job_id = ? AND file_index = ?
                            """,
                            (new_status, ckpt, eff_tf, eff_cf, eff_corrupt, eff_efb, job_id, file_index),
                        )

                cur.execute(
                    """
                    UPDATE jobs
                    SET total_records = total_records + ?,
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records + ?,
                        total_frames = total_frames + ?,
                        control_frames = control_frames + ?,
                        corrupt_frames = corrupt_frames + ?,
                        encoding_fallbacks = encoding_fallbacks + ?,
                        next_part_seq = ?,
                        updated_at = ?,
                        version = version + 1
                    WHERE job_id = ?
                    """,
                    (
                        total_delta,
                        valid_count,
                        dup_count,
                        dlq_count,
                        frames_delta,
                        ctrl_delta,
                        corrupt_delta,
                        enc_fb_delta,
                        next_seq_val,
                        now,
                        job_id,
                    ),
                )
                new_ver = int(jrow["version"]) + 1
                self._conn.commit()
                return {
                    "assigned_part": assigned_part,
                    "dlq_inserted": dlq_to_insert,
                    "valid_count": valid_count,
                    "dup_count": dup_count,
                    "dlq_count": dlq_count,
                    "job_version": new_ver,
                }
            except Exception:
                self._conn.rollback()
                raise

    def get_unpublished_dlq(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dlq_records WHERE job_id = ? AND published_broker = 0 ORDER BY created_at ASC, dlq_id ASC",
                (job_id,),
            ).fetchall()
            return [self._row_to_dlq_dict(r) for r in rows]

    def mark_dlq_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            self._conn.executemany(
                "UPDATE dlq_records SET published_broker = 1 WHERE dlq_id = ?",
                [(did,) for did in dlq_ids],
            )
            self._conn.commit()

    @staticmethod
    def _row_to_dlq_dict(row: sqlite3.Row) -> dict[str, Any]:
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

    def query_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        include_replayed: bool = True,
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
        if not include_replayed:
            clauses.append("replayed = 0")
        where_sql = "WHERE " + " AND ".join(clauses)
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM dlq_records {where_sql}", params
            ).fetchone()["c"]
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records {where_sql} ORDER BY source_file ASC, source_offset ASC, dlq_id ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return int(total), [self._row_to_dlq_dict(r) for r in rows]

    def build_summary(self, job_id: str) -> tuple[dict[str, Any] | None, int]:
        """构建作业的 summary 对象并返回 (summary_dict, job_version)。"""
        with self._lock:
            jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if jrow is None:
                return None, 0
            arows = self._conn.execute(
                "SELECT * FROM job_aggregates WHERE job_id = ? ORDER BY agg_key ASC",
                (job_id,),
            ).fetchall()
            total_rec = int(jrow["total_records"])
            valid_rec = int(jrow["valid_records"])
            dup_rec = int(jrow["duplicate_records"])
            dlq_rec = int(jrow["dlq_records"])
            balanced = total_rec == (valid_rec + dup_rec + dlq_rec)

            aggregates: dict[str, Any] = {}
            for r in arows:
                cnt = int(r["count"])
                sval = round(float(r["sum_val"]), 4)
                avg_val = round(float(r["sum_val"]) / cnt, 4) if cnt > 0 else 0.0
                aggregates[r["agg_key"]] = {
                    "device_id": r["device_id"],
                    "metric": r["metric"],
                    "unit": r["unit"],
                    "count": cnt,
                    "min": round(float(r["min_val"]), 4),
                    "max": round(float(r["max_val"]), 4),
                    "sum": sval,
                    "avg": avg_val,
                }

            summary = {
                "job_id": jrow["job_id"],
                "status": jrow["status"],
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
            return summary, int(jrow["version"])

    def execute_dlq_replay(
        self,
        *,
        job_id: str,
        error_code: str | None,
        stage: str | None,
        dlq_ids: list[str] | None,
        dry_run: bool,
        override_fixes: dict[str, Any] | None,
        clean_fn: Any,
        parse_raw_fn: Any,
        object_key_template: str,
    ) -> dict[str, Any]:
        """
        在数据库互斥事务内执行死信重放，彻底消除并发重放同一条死信导致的双写或计数失真竞态！
        账目守恒更新规则：
        - 原本 1 条 DLQ 记录已计入 total_records (+1) 和 dlq_records (+1)。
        - 当重放成功（resolved）时：dlq_records -= 1，同时：
          - 若 event_id 首次出现：valid_records += 1（落新洁净分片并累加聚合）；
          - 若 event_id 已存在：duplicate_records += 1（不重复落盘）；
          此时 total_records 不变，valid + duplicate + dlq 依然严格等于 total_records！
        - 已 replayed == 1 的记录再次匹配到时：计入 skipped_already_replayed，不改变任何计数与分片。
        """
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                jrow = cur.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if jrow is None:
                    self._conn.rollback()
                    raise KeyError(f"Job not found: {job_id}")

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
                        self._conn.commit()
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
                            "assigned_part": None,
                        }
                    placeholders = ",".join("?" for _ in dlq_ids)
                    clauses.append(f"dlq_id IN ({placeholders})")
                    params.extend(dlq_ids)

                where_sql = "WHERE " + " AND ".join(clauses)
                rows = cur.execute(
                    f"SELECT * FROM dlq_records {where_sql} ORDER BY source_file ASC, source_offset ASC, dlq_id ASC",
                    params,
                ).fetchall()

                matched = len(rows)
                skipped_already = 0
                replayed_cnt = 0
                resolved_cnt = 0
                still_failed_cnt = 0

                part_seq = int(jrow["next_part_seq"])
                provisional_part_key = object_key_template.format(part_seq=part_seq)
                unique_clean_records: list[dict[str, Any]] = []
                dup_delta = 0
                dlq_resolved_delta = 0
                agg_deltas: dict[str, dict[str, Any]] = {}
                dry_seen_events: set[str] = set()

                for r in rows:
                    if int(r["replayed"]) == 1:
                        skipped_already += 1
                        continue

                    replayed_cnt += 1
                    base_raw: dict[str, Any] | None = (
                        json.loads(r["raw_record_json"]) if r["raw_record_json"] else None
                    )
                    if base_raw is None and r["raw_payload"]:
                        base_raw = parse_raw_fn(r["raw_payload"])

                    if base_raw is not None:
                        candidate_raw = dict(base_raw)
                        if override_fixes:
                            candidate_raw.update(override_fixes)
                    elif override_fixes:
                        candidate_raw = dict(override_fixes)
                    else:
                        candidate_raw = None

                    if candidate_raw is None:
                        still_failed_cnt += 1
                        if not dry_run:
                            cur.execute(
                                "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                                (r["dlq_id"],),
                            )
                        continue

                    norm_rec, err_code, err_msg = clean_fn(candidate_raw)
                    if norm_rec is None:
                        still_failed_cnt += 1
                        if not dry_run:
                            cur.execute(
                                """
                                UPDATE dlq_records
                                SET replay_attempts = replay_attempts + 1,
                                    error_code = ?,
                                    error_message = ?,
                                    raw_record_json = ?
                                WHERE dlq_id = ?
                                """,
                                (
                                    err_code or r["error_code"],
                                    err_msg or r["error_message"],
                                    json.dumps(candidate_raw, ensure_ascii=False),
                                    r["dlq_id"],
                                ),
                            )
                        continue

                    # 修复成功！
                    resolved_cnt += 1
                    if dry_run:
                        ev_id = norm_rec["event_id"]
                        exists = (
                            ev_id in dry_seen_events
                            or cur.execute(
                                "SELECT 1 FROM seen_events WHERE job_id = ? AND event_id = ?",
                                (job_id, ev_id),
                            ).fetchone()
                            is not None
                        )
                        if not exists:
                            dry_seen_events.add(ev_id)
                        continue

                    # 正式重放：标记 replayed = 1，扣减活跃 dlq_records，转入 valid 或 duplicate
                    cur.execute(
                        """
                        UPDATE dlq_records
                        SET replayed = 1,
                            replay_attempts = replay_attempts + 1,
                            raw_record_json = ?
                        WHERE dlq_id = ?
                        """,
                        (json.dumps(candidate_raw, ensure_ascii=False), r["dlq_id"]),
                    )
                    dlq_resolved_delta += 1
                    ev_id = norm_rec["event_id"]
                    cur.execute(
                        "INSERT OR IGNORE INTO seen_events(job_id, event_id, part_key) VALUES (?, ?, ?)",
                        (job_id, ev_id, provisional_part_key),
                    )
                    if cur.rowcount > 0:
                        unique_clean_records.append(norm_rec)
                        akey = f"{norm_rec['device_id']}::{norm_rec['metric']}"
                        v = float(norm_rec["value"])
                        ag = agg_deltas.get(akey)
                        if ag is None:
                            agg_deltas[akey] = {
                                "device_id": norm_rec["device_id"],
                                "metric": norm_rec["metric"],
                                "unit": norm_rec["unit"],
                                "count": 1,
                                "min_val": v,
                                "max_val": v,
                                "sum_val": v,
                            }
                        else:
                            ag["count"] += 1
                            if v < ag["min_val"]:
                                ag["min_val"] = v
                            if v > ag["max_val"]:
                                ag["max_val"] = v
                            ag["sum_val"] += v
                    else:
                        dup_delta += 1

                assigned_part: dict[str, Any] | None = None
                if not dry_run and (dlq_resolved_delta > 0 or replayed_cnt > 0):
                    valid_delta = len(unique_clean_records)
                    if valid_delta > 0:
                        ndjson_body = "".join(
                            json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
                            for rec in unique_clean_records
                        )
                        sha256_hex = hashlib.sha256(ndjson_body.encode("utf-8")).hexdigest()
                        cur.execute(
                            """
                            INSERT INTO pending_parts(job_id, part_seq, object_key, payload_ndjson, content_sha256, status)
                            VALUES (?, ?, ?, ?, ?, 'uploading')
                            """,
                            (job_id, part_seq, provisional_part_key, ndjson_body, sha256_hex),
                        )
                        assigned_part = {
                            "part_seq": part_seq,
                            "object_key": provisional_part_key,
                            "payload_ndjson": ndjson_body,
                            "content_sha256": sha256_hex,
                        }
                        next_seq_val = part_seq + 1
                    else:
                        next_seq_val = part_seq

                    for akey, ag in agg_deltas.items():
                        cur.execute(
                            """
                            INSERT INTO job_aggregates(job_id, agg_key, device_id, metric, unit, count, min_val, max_val, sum_val)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(job_id, agg_key) DO UPDATE SET
                                count = count + excluded.count,
                                min_val = MIN(min_val, excluded.min_val),
                                max_val = MAX(max_val, excluded.max_val),
                                sum_val = sum_val + excluded.sum_val,
                                unit = CASE WHEN job_aggregates.unit = '' THEN excluded.unit ELSE job_aggregates.unit END
                            """,
                            (
                                job_id,
                                akey,
                                ag["device_id"],
                                ag["metric"],
                                ag["unit"],
                                ag["count"],
                                ag["min_val"],
                                ag["max_val"],
                                ag["sum_val"],
                            ),
                        )

                    cur.execute(
                        """
                        UPDATE jobs
                        SET valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = dlq_records - ?,
                            next_part_seq = ?,
                            updated_at = ?,
                            version = version + 1
                        WHERE job_id = ?
                        """,
                        (valid_delta, dup_delta, dlq_resolved_delta, next_seq_val, now, job_id),
                    )

                self._conn.commit()
                return {
                    "result": {
                        "job_id": job_id,
                        "matched": matched,
                        "replayed": replayed_cnt,
                        "resolved": resolved_cnt,
                        "still_failed": still_failed_cnt,
                        "skipped_already_replayed": skipped_already,
                        "dry_run": dry_run,
                    },
                    "assigned_part": assigned_part,
                }
            except Exception:
                self._conn.rollback()
                raise
