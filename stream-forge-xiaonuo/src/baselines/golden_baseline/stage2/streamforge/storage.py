# -*- coding: utf-8 -*-
"""持久化状态与原子检查点存储层（Stage 2 黄金基线 · xiaonuo-v5.0：双连接 WAL 读写分离 + 原地无损迁移 + 版本号 + 16B 哈希紧凑去重 + 原子幂等建单）。"""
from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _eid_hash(event_id: str) -> bytes:
    return hashlib.blake2b(event_id.encode("utf-8"), digest_size=16).digest()


class StateStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "streamforge_state.db"
        self._lock = threading.RLock()
        self._read_lock = threading.RLock()
        self._ver_lock = threading.Lock()
        self._job_versions: dict[str, int] = {}
        self._job_tenants: dict[str, str] = {}
        self._dedup_uses_hash = True

        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA cache_size=-400")
        self.conn.execute("PRAGMA temp_store=FILE")
        self.conn.execute("PRAGMA mmap_size=0")
        self.conn.execute("PRAGMA wal_autocheckpoint=400")
        self._init_and_migrate_schema()

        self.read_conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self.read_conn.row_factory = sqlite3.Row
        self.read_conn.execute("PRAGMA query_only=ON")
        self.read_conn.execute("PRAGMA cache_size=-200")
        self.read_conn.execute("PRAGMA mmap_size=0")
        self._load_versions()

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.close()
            except Exception:
                pass
        with self._read_lock:
            try:
                self.read_conn.close()
            except Exception:
                pass

    def _init_and_migrate_schema(self) -> None:
        """创建表并对 Stage 1 遗留数据库执行原地无损在线迁移（绝不删库、不丢历史作业与在途状态）。"""
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    idempotency_key TEXT,
                    sources_json TEXT NOT NULL,
                    max_concurrency INTEGER NOT NULL,
                    priority TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    next_replay_seq INTEGER NOT NULL DEFAULT 1,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS job_shards (
                    job_id TEXT NOT NULL,
                    shard_path TEXT NOT NULL,
                    shard_kind TEXT NOT NULL,
                    shard_idx INTEGER NOT NULL DEFAULT 0,
                    committed_offset INTEGER NOT NULL DEFAULT 0,
                    committed_lineno INTEGER NOT NULL DEFAULT 0,
                    committed_part_seq INTEGER NOT NULL DEFAULT 1,
                    done INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (job_id, shard_path)
                );

                CREATE TABLE IF NOT EXISTS dedup_events (
                    job_id TEXT NOT NULL,
                    event_hash BLOB NOT NULL,
                    PRIMARY KEY (job_id, event_hash)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS aggregates (
                    job_id TEXT NOT NULL,
                    agg_key TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    cnt INTEGER NOT NULL,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL,
                    PRIMARY KEY (job_id, agg_key)
                );

                CREATE TABLE IF NOT EXISTS dlq_entries (
                    job_id TEXT NOT NULL,
                    dlq_id TEXT NOT NULL,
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
                    PRIMARY KEY (job_id, dlq_id)
                );
                CREATE INDEX IF NOT EXISTS idx_dlq_job_code ON dlq_entries(job_id, error_code, stage);
                """
            )
            cols = {str(r["name"]) for r in self.conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "tenant_id" not in cols:
                self.conn.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            if "state_version" not in cols:
                self.conn.execute("ALTER TABLE jobs ADD COLUMN state_version INTEGER NOT NULL DEFAULT 1")

            shard_cols = {str(r["name"]) for r in self.conn.execute("PRAGMA table_info(job_shards)").fetchall()}
            if "shard_idx" not in shard_cols:
                self.conn.execute("ALTER TABLE job_shards ADD COLUMN shard_idx INTEGER NOT NULL DEFAULT 0")
                # 为历史老库分片回填确定性序号
                rows_j = self.conn.execute("SELECT DISTINCT job_id FROM job_shards").fetchall()
                for rj in rows_j:
                    jid = str(rj["job_id"])
                    srows = self.conn.execute(
                        "SELECT shard_path FROM job_shards WHERE job_id=? ORDER BY shard_path", (jid,)
                    ).fetchall()
                    for idx, sr in enumerate(srows):
                        self.conn.execute(
                            "UPDATE job_shards SET shard_idx=? WHERE job_id=? AND shard_path=?",
                            (idx, jid, str(sr["shard_path"])),
                        )
            if "committed_part_seq" not in shard_cols:
                self.conn.execute("ALTER TABLE job_shards ADD COLUMN committed_part_seq INTEGER NOT NULL DEFAULT 1")

            dedup_cols = {str(r["name"]) for r in self.conn.execute("PRAGMA table_info(dedup_events)").fetchall()}
            self._dedup_uses_hash = "event_hash" in dedup_cols

            self.conn.execute("DROP INDEX IF EXISTS idx_jobs_idem")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_tenant_idem "
                "ON jobs(tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant_created ON jobs(tenant_id, created_at)")
            self.conn.commit()

    def _load_versions(self) -> None:
        with self._read_lock:
            rows = self.read_conn.execute("SELECT job_id, tenant_id, state_version FROM jobs").fetchall()
        with self._ver_lock:
            for r in rows:
                jid = str(r["job_id"])
                self._job_versions[jid] = int(r["state_version"])
                self._job_tenants[jid] = str(r["tenant_id"] or "default")

    def get_job_meta_fast(self, job_id: str) -> tuple[str, int] | None:
        """纯内存 O(1) 查询 (tenant_id, state_version)，零线程池排队、防随机 ID 缓存穿透与跨租户洪泛。"""
        with self._ver_lock:
            v = self._job_versions.get(job_id)
            if v is None:
                return None
            return self._job_tenants.get(job_id, "default"), v

    def get_job_version_fast(self, job_id: str) -> int | None:
        with self._ver_lock:
            return self._job_versions.get(job_id)

    def _set_version(self, job_id: str, ver: int, tenant_id: str | None = None) -> None:
        with self._ver_lock:
            cur = self._job_versions.get(job_id, 0)
            self._job_versions[job_id] = max(cur, ver)
            if tenant_id is not None:
                self._job_tenants[job_id] = tenant_id

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._read_lock:
            row = self.read_conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def get_job_by_idem_key(self, tenant_id: str, idem_key: str) -> dict[str, Any] | None:
        with self._read_lock:
            row = self.read_conn.execute(
                "SELECT * FROM jobs WHERE tenant_id = ? AND idempotency_key = ?",
                (tenant_id, idem_key),
            ).fetchone()
            return self._row_to_job(row) if row else None

    def list_jobs(
        self,
        *,
        tenant_id: str,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        with self._read_lock:
            where = ["tenant_id = ?"]
            params: list[Any] = [tenant_id]
            if status:
                where.append("status = ?")
                params.append(status)
            wsql = " AND ".join(where)
            total = int(self.read_conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {wsql}", params).fetchone()[0])
            rows = self.read_conn.execute(
                f"SELECT * FROM jobs WHERE {wsql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, int(limit), int(offset)],
            ).fetchall()
            return total, [self._row_to_job(r) for r in rows]

    def list_incomplete_jobs(self) -> list[dict[str, Any]]:
        with self._read_lock:
            rows = self.read_conn.execute("SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at").fetchall()
            return [self._row_to_job(r) for r in rows]

    def job_counts(self) -> dict[str, int]:
        with self._read_lock:
            rows = self.read_conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
            out = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
            for r in rows:
                out[str(r["status"])] = int(r["c"])
            return out

    def create_job_idempotent(
        self,
        *,
        job_id: str,
        tenant_id: str = "default",
        sources: list[str],
        max_concurrency: int,
        priority: str,
        idempotency_key: str | None,
        shards: list[tuple[str, str]],
    ) -> tuple[dict[str, Any] | None, bool, int | None, str | None]:
        """原子幂等创建：彻底消除并发无 job_id 同幂等键冲突窗口。"""
        ts = now_iso()
        sources_json = json.dumps(sources, ensure_ascii=False)
        with self._lock:
            if idempotency_key:
                row = self.conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? AND idempotency_key = ?",
                    (tenant_id, idempotency_key),
                ).fetchone()
                if row is not None:
                    existing = self._row_to_job(row)
                    if existing["sources"] != sources:
                        return None, False, 409, "Idempotency-Key reused with different sources"
                    return existing, False, None, None

            row_j = self.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row_j is not None:
                existing = self._row_to_job(row_j)
                if existing["tenant_id"] != tenant_id:
                    return None, False, 403, f"job_id {job_id} belongs to another tenant"
                if existing["sources"] != sources:
                    return None, False, 409, f"job_id {job_id} already exists with different sources"
                return existing, False, None, None

            try:
                with self.conn:
                    self.conn.execute(
                        """
                        INSERT INTO jobs (job_id, tenant_id, idempotency_key, sources_json, max_concurrency, priority, status, state_version, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 'queued', 1, ?, ?)
                        """,
                        (job_id, tenant_id, idempotency_key, sources_json, max_concurrency, priority, ts, ts),
                    )
                    self.conn.executemany(
                        """
                        INSERT OR IGNORE INTO job_shards (job_id, shard_path, shard_kind, shard_idx, committed_offset, committed_lineno, committed_part_seq, done)
                        VALUES (?, ?, ?, ?, 0, 0, 1, 0)
                        """,
                        [(job_id, sp, sk, idx) for idx, (sp, sk) in enumerate(shards)],
                    )
                self._set_version(job_id, 1, tenant_id=tenant_id)
                row_new = self.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                return self._row_to_job(row_new), True, None, None  # type: ignore[arg-type]
            except sqlite3.IntegrityError:
                if idempotency_key:
                    row = self.conn.execute(
                        "SELECT * FROM jobs WHERE tenant_id = ? AND idempotency_key = ?",
                        (tenant_id, idempotency_key),
                    ).fetchone()
                    if row is not None:
                        existing = self._row_to_job(row)
                        if existing["sources"] != sources:
                            return None, False, 409, "Idempotency-Key reused with different sources"
                        return existing, False, None, None
                row_j = self.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if row_j is not None:
                    existing = self._row_to_job(row_j)
                    if existing["tenant_id"] != tenant_id:
                        return None, False, 403, f"job_id {job_id} belongs to another tenant"
                    if existing["sources"] != sources:
                        return None, False, 409, f"job_id {job_id} already exists with different sources"
                    return existing, False, None, None
                raise

    def set_job_status(self, job_id: str, status: str, error_message: str | None = None) -> int:
        ts = now_iso()
        comp = ts if status == "completed" else None
        with self._lock:
            with self.conn:
                if comp:
                    self.conn.execute(
                        "UPDATE jobs SET status=?, error_message=?, state_version=state_version+1, updated_at=?, completed_at=? WHERE job_id=?",
                        (status, error_message, ts, comp, job_id),
                    )
                else:
                    self.conn.execute(
                        "UPDATE jobs SET status=?, error_message=?, state_version=state_version+1, updated_at=? WHERE job_id=?",
                        (status, error_message, ts, job_id),
                    )
            row = self.conn.execute("SELECT state_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            ver = int(row["state_version"]) if row else 1
            self._set_version(job_id, ver)
            return ver

    def get_shards(self, job_id: str) -> list[dict[str, Any]]:
        with self._read_lock:
            rows = self.read_conn.execute(
                "SELECT shard_path, shard_kind, shard_idx, committed_offset, committed_lineno, committed_part_seq, done "
                "FROM job_shards WHERE job_id=? ORDER BY shard_idx, shard_path",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def has_event_id(self, job_id: str, event_id: str) -> bool:
        with self._read_lock:
            if self._dedup_uses_hash:
                row = self.read_conn.execute(
                    "SELECT 1 FROM dedup_events WHERE job_id=? AND event_hash=? LIMIT 1",
                    (job_id, _eid_hash(event_id)),
                ).fetchone()
            else:
                row = self.read_conn.execute(
                    "SELECT 1 FROM dedup_events WHERE job_id=? AND event_id=? LIMIT 1",
                    (job_id, event_id),
                ).fetchone()
            return row is not None

    def find_existing_hashes(self, job_id: str, hashes: list[bytes]) -> set[bytes]:
        if not hashes or not self._dedup_uses_hash:
            return set()
        found: set[bytes] = set()
        step = 450
        with self._read_lock:
            for i in range(0, len(hashes), step):
                chunk = hashes[i : i + step]
                marks = ",".join("?" for _ in chunk)
                rows = self.read_conn.execute(
                    f"SELECT event_hash FROM dedup_events WHERE job_id=? AND event_hash IN ({marks})",
                    [job_id, *chunk],
                ).fetchall()
                for r in rows:
                    found.add(bytes(r["event_hash"]))
        return found

    def find_existing_event_ids(self, job_id: str, event_ids: list[str]) -> set[str]:
        if not event_ids:
            return set()
        found: set[str] = set()
        step = 450
        with self._read_lock:
            if self._dedup_uses_hash:
                hash_to_eid = {_eid_hash(eid): eid for eid in event_ids}
                hashes = list(hash_to_eid.keys())
                for i in range(0, len(hashes), step):
                    chunk = hashes[i : i + step]
                    marks = ",".join("?" for _ in chunk)
                    rows = self.read_conn.execute(
                        f"SELECT event_hash FROM dedup_events WHERE job_id=? AND event_hash IN ({marks})",
                        [job_id, *chunk],
                    ).fetchall()
                    for r in rows:
                        eid = hash_to_eid.get(bytes(r["event_hash"]))
                        if eid is not None:
                            found.add(eid)
            else:
                for i in range(0, len(event_ids), step):
                    chunk = event_ids[i : i + step]
                    marks = ",".join("?" for _ in chunk)
                    rows = self.read_conn.execute(
                        f"SELECT event_id FROM dedup_events WHERE job_id=? AND event_id IN ({marks})",
                        [job_id, *chunk],
                    ).fetchall()
                    for r in rows:
                        found.add(str(r["event_id"]))
        return found

    def get_committed_part_seq(self, job_id: str) -> int:
        with self._read_lock:
            row = self.read_conn.execute("SELECT next_part_seq FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return int(row["next_part_seq"]) if row else 1

    def commit_batch_checkpoint(
        self,
        *,
        job_id: str,
        shard_path: str,
        committed_offset: int,
        committed_lineno: int = 0,
        shard_done: bool,
        new_shard_part_seq: int,
        valid_records: list[dict[str, Any]],
        valid_hashes: list[bytes] | None = None,
        dlq_records: list[dict[str, Any]],
        delta_total_records: int,
        delta_duplicates: int,
        delta_frames: dict[str, int],
    ) -> int:
        ts = now_iso()
        with self._lock:
            with self.conn:
                if valid_records:
                    if self._dedup_uses_hash:
                        h_list = valid_hashes if valid_hashes is not None else [_eid_hash(r["event_id"]) for r in valid_records]
                        self.conn.executemany(
                            "INSERT OR IGNORE INTO dedup_events (job_id, event_hash) VALUES (?, ?)",
                            [(job_id, h) for h in h_list],
                        )
                    else:
                        self.conn.executemany(
                            "INSERT OR IGNORE INTO dedup_events (job_id, event_id) VALUES (?, ?)",
                            [(job_id, r["event_id"]) for r in valid_records],
                        )
                    agg_delta: dict[str, list[Any]] = {}
                    for r in valid_records:
                        key = f"{r['device_id']}::{r['metric']}"
                        v = float(r["value"])
                        cur = agg_delta.get(key)
                        if cur is None:
                            agg_delta[key] = [r["device_id"], r["metric"], r["unit"], 1, v, v, v]
                        else:
                            cur[3] += 1
                            if v < cur[4]:
                                cur[4] = v
                            if v > cur[5]:
                                cur[5] = v
                            cur[6] += v
                    self.conn.executemany(
                        """
                        INSERT INTO aggregates (job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id, agg_key) DO UPDATE SET
                            cnt = aggregates.cnt + excluded.cnt,
                            min_val = MIN(aggregates.min_val, excluded.min_val),
                            max_val = MAX(aggregates.max_val, excluded.max_val),
                            sum_val = aggregates.sum_val + excluded.sum_val
                        """,
                        [(job_id, key, dev, met, unit, cnt, mn, mx, sm) for key, (dev, met, unit, cnt, mn, mx, sm) in agg_delta.items()],
                    )

                inserted_dlq = 0
                for d in dlq_records:
                    cur = self.conn.execute(
                        """
                        INSERT OR IGNORE INTO dlq_entries (
                            job_id, dlq_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            job_id,
                            d["dlq_id"],
                            d["stage"],
                            d["error_code"],
                            d["error_message"],
                            d["source_file"],
                            int(d["source_offset"]),
                            d["raw_payload"][:1024],
                            json.dumps(d.get("raw_record"), ensure_ascii=False) if d.get("raw_record") is not None else None,
                            d["created_at"],
                        ),
                    )
                    inserted_dlq += cur.rowcount

                self.conn.execute(
                    "UPDATE job_shards SET committed_offset=?, committed_lineno=?, committed_part_seq=MAX(committed_part_seq, ?), done=? "
                    "WHERE job_id=? AND shard_path=?",
                    (int(committed_offset), int(committed_lineno), int(new_shard_part_seq), 1 if shard_done else 0, job_id, shard_path),
                )
                self.conn.execute(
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
                        state_version = state_version + 1,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        int(delta_frames.get("total_frames", 0)),
                        int(delta_frames.get("control_frames", 0)),
                        int(delta_frames.get("corrupt_frames", 0)),
                        int(delta_frames.get("encoding_fallbacks", 0)),
                        int(delta_total_records),
                        len(valid_records),
                        int(delta_duplicates),
                        inserted_dlq,
                        ts,
                        job_id,
                    ),
                )
            row = self.conn.execute("SELECT state_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            ver = int(row["state_version"]) if row else 1
            self._set_version(job_id, ver)
            return ver

    def get_summary(self, job_id: str) -> dict[str, Any] | None:
        with self._read_lock:
            row_j = self.read_conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row_j:
                return None
            job = self._row_to_job(row_j)
            rows = self.read_conn.execute(
                "SELECT agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val FROM aggregates WHERE job_id=? ORDER BY agg_key",
                (job_id,),
            ).fetchall()
            aggs: dict[str, dict[str, Any]] = {}
            for r in rows:
                cnt = int(r["cnt"])
                sm = round(float(r["sum_val"]), 4)
                aggs[str(r["agg_key"])] = {
                    "device_id": r["device_id"],
                    "metric": r["metric"],
                    "unit": r["unit"],
                    "count": cnt,
                    "min": round(float(r["min_val"]), 4),
                    "max": round(float(r["max_val"]), 4),
                    "sum": sm,
                    "avg": round(sm / cnt, 4) if cnt > 0 else 0.0,
                }
            tot = job["total_records"]
            val = job["valid_records"]
            dup = job["duplicate_records"]
            dlq = job["dlq_records"]
            return {
                "job_id": job_id,
                "tenant_id": job["tenant_id"],
                "status": job["status"],
                "state_version": job["state_version"],
                "conservation": {
                    "total_records": tot,
                    "valid_records": val,
                    "duplicate_records": dup,
                    "dlq_records": dlq,
                    "balanced": (tot == val + dup + dlq),
                },
                "aggregates": aggs,
                "degraded_cache": False,
            }

    def query_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        with self._read_lock:
            where = ["job_id = ?"]
            params: list[Any] = [job_id]
            if error_code:
                where.append("error_code = ?")
                params.append(error_code)
            if stage:
                where.append("stage = ?")
                params.append(stage)
            if dlq_ids:
                marks = ",".join("?" for _ in dlq_ids)
                where.append(f"dlq_id IN ({marks})")
                params.extend(dlq_ids)
            wsql = " AND ".join(where)
            total = int(self.read_conn.execute(f"SELECT COUNT(*) FROM dlq_entries WHERE {wsql}", params).fetchone()[0])
            rows = self.read_conn.execute(
                f"SELECT * FROM dlq_entries WHERE {wsql} ORDER BY source_file, source_offset, dlq_id LIMIT ? OFFSET ?",
                [*params, int(limit), int(offset)],
            ).fetchall()
            items = []
            for r in rows:
                items.append(
                    {
                        "dlq_id": r["dlq_id"],
                        "job_id": r["job_id"],
                        "stage": r["stage"],
                        "error_code": r["error_code"],
                        "error_message": r["error_message"],
                        "source_file": r["source_file"],
                        "source_offset": int(r["source_offset"]),
                        "raw_payload": r["raw_payload"],
                        "raw_record": json.loads(r["raw_record_json"]) if r["raw_record_json"] else None,
                        "created_at": r["created_at"],
                        "replayed": bool(r["replayed"]),
                        "replay_attempts": int(r["replay_attempts"]),
                    }
                )
            return total, items

    def alloc_replay_seq(self, job_id: str) -> int:
        with self._read_lock:
            row = self.read_conn.execute("SELECT next_replay_seq FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return int(row["next_replay_seq"]) if row else 1

    def commit_replay_results(
        self,
        *,
        job_id: str,
        resolved_pairs: list[tuple[str, dict[str, Any]]],
        duplicate_dlq_ids: list[str],
        failed_dlq_ids: list[str],
        new_replay_seq: int,
    ) -> int:
        ts = now_iso()
        with self._lock:
            with self.conn:
                for dlq_id, rec in resolved_pairs:
                    if self._dedup_uses_hash:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO dedup_events (job_id, event_hash) VALUES (?, ?)",
                            (job_id, _eid_hash(rec["event_id"])),
                        )
                    else:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO dedup_events (job_id, event_id) VALUES (?, ?)",
                            (job_id, rec["event_id"]),
                        )
                    key = f"{rec['device_id']}::{rec['metric']}"
                    v = float(rec["value"])
                    self.conn.execute(
                        """
                        INSERT INTO aggregates (job_id, agg_key, device_id, metric, unit, cnt, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                        ON CONFLICT(job_id, agg_key) DO UPDATE SET
                            cnt = aggregates.cnt + 1,
                            min_val = MIN(aggregates.min_val, excluded.min_val),
                            max_val = MAX(aggregates.max_val, excluded.max_val),
                            sum_val = aggregates.sum_val + excluded.sum_val
                        """,
                        (job_id, key, rec["device_id"], rec["metric"], rec["unit"], v, v, v),
                    )
                    self.conn.execute(
                        "UPDATE dlq_entries SET replayed=1, replay_attempts=replay_attempts+1 WHERE job_id=? AND dlq_id=?",
                        (job_id, dlq_id),
                    )
                for dlq_id in duplicate_dlq_ids:
                    self.conn.execute(
                        "UPDATE dlq_entries SET replayed=1, replay_attempts=replay_attempts+1 WHERE job_id=? AND dlq_id=?",
                        (job_id, dlq_id),
                    )
                for dlq_id in failed_dlq_ids:
                    self.conn.execute(
                        "UPDATE dlq_entries SET replay_attempts=replay_attempts+1 WHERE job_id=? AND dlq_id=?",
                        (job_id, dlq_id),
                    )
                resolved_cnt = len(resolved_pairs)
                dup_cnt = len(duplicate_dlq_ids)
                if resolved_cnt or dup_cnt:
                    self.conn.execute(
                        """
                        UPDATE jobs SET
                            valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = MAX(0, dlq_records - ?),
                            next_replay_seq = MAX(next_replay_seq, ?),
                            state_version = state_version + 1,
                            updated_at = ?
                        WHERE job_id = ?
                        """,
                        (resolved_cnt, dup_cnt, resolved_cnt + dup_cnt, new_replay_seq, ts, job_id),
                    )
            row = self.conn.execute("SELECT state_version FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            ver = int(row["state_version"]) if row else 1
            self._set_version(job_id, ver)
            return ver

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "job_id": row["job_id"],
            "tenant_id": row["tenant_id"] if "tenant_id" in keys and row["tenant_id"] else "default",
            "sources": json.loads(row["sources_json"]),
            "max_concurrency": int(row["max_concurrency"]),
            "priority": row["priority"],
            "status": row["status"],
            "total_frames": int(row["total_frames"]),
            "control_frames": int(row["control_frames"]),
            "corrupt_frames": int(row["corrupt_frames"]),
            "encoding_fallbacks": int(row["encoding_fallbacks"]),
            "total_records": int(row["total_records"]),
            "valid_records": int(row["valid_records"]),
            "duplicate_records": int(row["duplicate_records"]),
            "dlq_records": int(row["dlq_records"]),
            "state_version": int(row["state_version"]) if "state_version" in keys else 1,
            "degraded_cache": False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }
