# -*- coding: utf-8 -*-
"""持久化存储层：Hub 元数据注册库（hub.db，支持 Stage 1→Stage 2 在线无损迁移与多租户隔离）与单作业事务性外箱库（jobs/<hash>.db）。"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable
import zlib

from .parser import DEFAULT_TENANT, is_valid_tenant_id

SCHEMA_VERSION = 2


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_sources(sources: list[str]) -> str:
    norm = [str(Path(s).resolve()) for s in sources]
    return json.dumps(norm, ensure_ascii=False, separators=(",", ":"))


def make_dlq_id(job_id: str, source_file: str, source_offset: int, stage: str, error_code: str) -> str:
    raw = f"{job_id}|{source_file}|{source_offset}|{stage}|{error_code}".encode("utf-8")
    return "dlq-" + hashlib.sha256(raw).hexdigest()[:24]


def _job_db_path(state_dir: Path, job_id: str) -> Path:
    digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:32]
    return state_dir / "jobs" / f"{digest}.db"


def _connect_sqlite(db_path: Path, cache_kb: int = 2000) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.execute(f"PRAGMA cache_size = -{cache_kb};")
    conn.execute("PRAGMA mmap_size = 0;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


class JobStore:
    """单作业原子状态库：检查点、有界去重表、聚合表、死信表与待上传分片外箱全部在单库事务内原子提交。"""

    def __init__(self, db_path: Path, job_id: str) -> None:
        self.db_path = db_path
        self.job_id = job_id
        self._lock = threading.RLock()
        self._conn = _connect_sqlite(db_path, cache_kb=2000)
        self._init_and_migrate_schema()

    def _init_and_migrate_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS job_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    job_id TEXT NOT NULL,
                    initialized INTEGER NOT NULL DEFAULT 0,
                    next_part_seq INTEGER NOT NULL DEFAULT 1,
                    next_dlq_seq INTEGER NOT NULL DEFAULT 1,
                    total_frames INTEGER NOT NULL DEFAULT 0,
                    control_frames INTEGER NOT NULL DEFAULT 0,
                    corrupt_frames INTEGER NOT NULL DEFAULT 0,
                    encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                    total_records INTEGER NOT NULL DEFAULT 0,
                    valid_records INTEGER NOT NULL DEFAULT 0,
                    duplicate_records INTEGER NOT NULL DEFAULT 0,
                    dlq_records INTEGER NOT NULL DEFAULT 0,
                    state_version INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS file_checkpoints (
                    file_index INTEGER PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    byte_offset INTEGER NOT NULL DEFAULT 0,
                    line_no INTEGER NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS seen_events (
                    event_id TEXT PRIMARY KEY
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS aggregates (
                    device_id TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    cnt INTEGER NOT NULL,
                    min_val REAL NOT NULL,
                    max_val REAL NOT NULL,
                    sum_val REAL NOT NULL,
                    PRIMARY KEY (device_id, metric)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS dlq_records (
                    dlq_id TEXT PRIMARY KEY,
                    seq INTEGER NOT NULL,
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
                    tenant_id TEXT NOT NULL DEFAULT 'default'
                );
                CREATE INDEX IF NOT EXISTS idx_dlq_seq ON dlq_records(seq ASC);
                CREATE INDEX IF NOT EXISTS idx_dlq_filter ON dlq_records(error_code, stage, seq ASC);
                CREATE INDEX IF NOT EXISTS idx_dlq_unpub ON dlq_records(broker_published);

                CREATE TABLE IF NOT EXISTS pending_parts (
                    part_key TEXT PRIMARY KEY,
                    content_sha256 TEXT NOT NULL,
                    payload_zlib BLOB NOT NULL,
                    record_count INTEGER NOT NULL
                );
                """
            )
            # Stage 1 老作业库原地无损增量补齐 dlq_records.tenant_id 列
            dlq_cols = _table_columns(self._conn, "dlq_records")
            if "tenant_id" not in dlq_cols:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if "tenant_id" not in _table_columns(self._conn, "dlq_records"):
                        self._conn.execute(
                            "ALTER TABLE dlq_records ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
                        )
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise

            self._conn.execute(
                "INSERT OR IGNORE INTO job_meta (id, job_id) VALUES (1, ?)",
                (self.job_id,),
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None  # type: ignore[assignment]

    def ensure_files(self, expanded_files: list[tuple[Path, str, str]]) -> list[dict[str, Any]]:
        """首次初始化文件检查点清单（若已初始化则直接返回持久化的检查点列表，保证重启续传确定性）。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                meta = self._conn.execute("SELECT initialized FROM job_meta WHERE id = 1").fetchone()
                if meta["initialized"] == 0:
                    for idx, (abs_path, source_label, kind) in enumerate(expanded_files):
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO file_checkpoints
                                (file_index, source_path, source_file, kind, byte_offset, line_no, done)
                            VALUES (?, ?, ?, ?, 0, 0, 0)
                            """,
                            (idx, str(abs_path), source_label, kind),
                        )
                    self._conn.execute("UPDATE job_meta SET initialized = 1 WHERE id = 1")
                rows = self._conn.execute(
                    "SELECT * FROM file_checkpoints ORDER BY file_index ASC"
                ).fetchall()
                self._conn.execute("COMMIT")
                return [dict(r) for r in rows]
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_meta(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM job_meta WHERE id = 1").fetchone()
            return dict(row) if row is not None else {}

    def commit_batch(
        self,
        *,
        file_index: int,
        expected_byte_offset: int,
        next_byte_offset: int,
        next_line_no: int,
        is_eof: bool,
        valid_candidates: list[dict[str, Any]],
        dlq_candidates: list[dict[str, Any]],
        delta_total_frames: int,
        delta_control_frames: int,
        delta_corrupt_frames: int,
        delta_encoding_fallbacks: int,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
        """单事务原子提交一批记录：去重 + 聚合 + 死信 + 待上传洁净分片外箱 + 文件检查点 + 统计计数。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cp = self._conn.execute(
                    "SELECT byte_offset, done FROM file_checkpoints WHERE file_index = ?",
                    (file_index,),
                ).fetchone()
                if cp is None:
                    raise RuntimeError(f"missing checkpoint for file_index={file_index}")
                if cp["done"] == 1 or cp["byte_offset"] > expected_byte_offset:
                    meta_row = self._conn.execute("SELECT * FROM job_meta WHERE id = 1").fetchone()
                    self._conn.execute("COMMIT")
                    return None, [], dict(meta_row)

                # 1) 批内 + 跨批持久化去重
                batch_seen: set[str] = set()
                unique_candidates: list[dict[str, Any]] = []
                dup_count = 0
                for rec in valid_candidates:
                    eid = rec["event_id"]
                    if eid in batch_seen:
                        dup_count += 1
                    else:
                        batch_seen.add(eid)
                        unique_candidates.append(rec)

                existing_ids: set[str] = set()
                if unique_candidates:
                    eids = [r["event_id"] for r in unique_candidates]
                    for start in range(0, len(eids), 400):
                        chunk = eids[start : start + 400]
                        placeholders = ",".join("?" for _ in chunk)
                        rows = self._conn.execute(
                            f"SELECT event_id FROM seen_events WHERE event_id IN ({placeholders})",
                            chunk,
                        ).fetchall()
                        for r in rows:
                            existing_ids.add(r["event_id"])

                new_valid: list[dict[str, Any]] = []
                for rec in unique_candidates:
                    if rec["event_id"] in existing_ids:
                        dup_count += 1
                    else:
                        new_valid.append(rec)

                if new_valid:
                    self._conn.executemany(
                        "INSERT INTO seen_events (event_id) VALUES (?)",
                        [(r["event_id"],) for r in new_valid],
                    )

                # 2) 增量聚合更新
                if new_valid:
                    agg_batch: dict[tuple[str, str], list[Any]] = {}
                    for r in new_valid:
                        k = (r["device_id"], r["metric"])
                        val = float(r["value"])
                        cur = agg_batch.get(k)
                        if cur is None:
                            agg_batch[k] = [r["unit"], 1, val, val, val]
                        else:
                            cur[1] += 1
                            if val < cur[2]:
                                cur[2] = val
                            if val > cur[3]:
                                cur[3] = val
                            cur[4] += val
                    self._conn.executemany(
                        """
                        INSERT INTO aggregates (device_id, metric, unit, cnt, min_val, max_val, sum_val)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(device_id, metric) DO UPDATE SET
                            cnt = aggregates.cnt + excluded.cnt,
                            min_val = MIN(aggregates.min_val, excluded.min_val),
                            max_val = MAX(aggregates.max_val, excluded.max_val),
                            sum_val = aggregates.sum_val + excluded.sum_val
                        """,
                        [
                            (dev, met, v[0], v[1], v[2], v[3], v[4])
                            for (dev, met), v in agg_batch.items()
                        ],
                    )

                meta_row = self._conn.execute("SELECT * FROM job_meta WHERE id = 1").fetchone()
                next_part_seq = int(meta_row["next_part_seq"])
                next_dlq_seq = int(meta_row["next_dlq_seq"])

                # 3) 持久化待上传洁净分片外箱
                part_info: dict[str, Any] | None = None
                if new_valid:
                    part_key = f"jobs/{self.job_id}/clean/part-{next_part_seq:05d}.ndjson"
                    next_part_seq += 1
                    ndjson_bytes = (
                        "\n".join(
                            json.dumps(r, ensure_ascii=False, separators=(",", ":"))
                            for r in new_valid
                        )
                        + "\n"
                    ).encode("utf-8")
                    sha256_hex = hashlib.sha256(ndjson_bytes).hexdigest()
                    compressed = zlib.compress(ndjson_bytes, level=1)
                    self._conn.execute(
                        """
                        INSERT INTO pending_parts (part_key, content_sha256, payload_zlib, record_count)
                        VALUES (?, ?, ?, ?)
                        """,
                        (part_key, sha256_hex, sqlite3.Binary(compressed), len(new_valid)),
                    )
                    part_info = {
                        "part_key": part_key,
                        "content_sha256": sha256_hex,
                        "payload_bytes": ndjson_bytes,
                        "record_count": len(new_valid),
                    }

                # 4) 写入死信记录
                dlq_to_publish: list[dict[str, Any]] = []
                inserted_dlq = 0
                now_iso = utc_now_iso()
                for item in dlq_candidates:
                    dlq_id = make_dlq_id(
                        self.job_id,
                        item["source_file"],
                        int(item["source_offset"]),
                        item["stage"],
                        item["error_code"],
                    )
                    raw_rec_json = (
                        json.dumps(item["raw_record"], ensure_ascii=False, separators=(",", ":"))
                        if item["raw_record"] is not None
                        else None
                    )
                    rec_tenant = str(item.get("tenant_id") or DEFAULT_TENANT)
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO dlq_records (
                            dlq_id, seq, job_id, stage, error_code, error_message,
                            source_file, source_offset, raw_payload, raw_record_json,
                            created_at, replayed, replay_attempts, broker_published, tenant_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?)
                        """,
                        (
                            dlq_id,
                            next_dlq_seq,
                            self.job_id,
                            item["stage"],
                            item["error_code"],
                            item["error_message"],
                            item["source_file"],
                            int(item["source_offset"]),
                            item["raw_payload"],
                            raw_rec_json,
                            now_iso,
                            rec_tenant,
                        ),
                    )
                    if cur.rowcount == 1:
                        next_dlq_seq += 1
                        inserted_dlq += 1
                        dlq_to_publish.append(
                            {
                                "dlq_id": dlq_id,
                                "job_id": self.job_id,
                                "stage": item["stage"],
                                "error_code": item["error_code"],
                                "error_message": item["error_message"],
                                "source_file": item["source_file"],
                                "source_offset": int(item["source_offset"]),
                                "raw_payload": item["raw_payload"],
                                "raw_record": item["raw_record"],
                                "created_at": now_iso,
                                "replayed": False,
                                "replay_attempts": 0,
                            }
                        )

                # 5) 更新文件检查点与作业统计计数
                self._conn.execute(
                    """
                    UPDATE file_checkpoints
                    SET byte_offset = ?, line_no = ?, done = ?
                    WHERE file_index = ?
                    """,
                    (next_byte_offset, next_line_no, 1 if is_eof else 0, file_index),
                )

                delta_valid = len(new_valid)
                delta_total = delta_valid + dup_count + inserted_dlq

                self._conn.execute(
                    """
                    UPDATE job_meta SET
                        next_part_seq = ?,
                        next_dlq_seq = ?,
                        total_frames = total_frames + ?,
                        control_frames = control_frames + ?,
                        corrupt_frames = corrupt_frames + ?,
                        encoding_fallbacks = encoding_fallbacks + ?,
                        total_records = total_records + ?,
                        valid_records = valid_records + ?,
                        duplicate_records = duplicate_records + ?,
                        dlq_records = dlq_records + ?,
                        state_version = state_version + 1
                    WHERE id = 1
                    """,
                    (
                        next_part_seq,
                        next_dlq_seq,
                        delta_total_frames,
                        delta_control_frames,
                        delta_corrupt_frames,
                        delta_encoding_fallbacks,
                        delta_total,
                        delta_valid,
                        dup_count,
                        inserted_dlq,
                    ),
                )
                updated_meta = dict(
                    self._conn.execute("SELECT * FROM job_meta WHERE id = 1").fetchone()
                )
                self._conn.execute("COMMIT")
                return part_info, dlq_to_publish, updated_meta
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_pending_parts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT part_key, content_sha256, payload_zlib, record_count FROM pending_parts ORDER BY part_key ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "part_key": r["part_key"],
                        "content_sha256": r["content_sha256"],
                        "payload_bytes": zlib.decompress(bytes(r["payload_zlib"])),
                        "record_count": int(r["record_count"]),
                    }
                )
            return out

    def delete_pending_part(self, part_key: str) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM pending_parts WHERE part_key = ?", (part_key,))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_unpublished_dlq(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dlq_records WHERE broker_published = 0 ORDER BY seq ASC"
            ).fetchall()
            return [self._row_to_dlq_dict(r) for r in rows]

    def mark_dlq_published(self, dlq_ids: list[str]) -> None:
        if not dlq_ids:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "UPDATE dlq_records SET broker_published = 1 WHERE dlq_id = ?",
                    [(d,) for d in dlq_ids],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_dlq_dict(r: sqlite3.Row) -> dict[str, Any]:
        raw_rec = json.loads(r["raw_record_json"]) if r["raw_record_json"] is not None else None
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

    def query_dlq(
        self,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        where: list[str] = []
        params: list[Any] = []
        if error_code is not None:
            where.append("error_code = ?")
            params.append(error_code)
        if stage is not None:
            where.append("stage = ?")
            params.append(stage)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) AS c FROM dlq_records {where_sql}", params
                ).fetchone()["c"]
            )
            rows = self._conn.execute(
                f"SELECT * FROM dlq_records {where_sql} ORDER BY seq ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return total, [self._row_to_dlq_dict(r) for r in rows]

    def get_aggregates(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT device_id, metric, unit, cnt, min_val, max_val, sum_val FROM aggregates ORDER BY device_id ASC, metric ASC"
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                cnt = int(r["cnt"])
                sum_v = round(float(r["sum_val"]), 6)
                avg_v = round(sum_v / cnt, 6) if cnt > 0 else 0.0
                key = f"{r['device_id']}::{r['metric']}"
                out[key] = {
                    "device_id": r["device_id"],
                    "metric": r["metric"],
                    "unit": r["unit"],
                    "count": cnt,
                    "min": round(float(r["min_val"]), 6),
                    "max": round(float(r["max_val"]), 6),
                    "sum": sum_v,
                    "avg": avg_v,
                }
            return out

    def apply_dlq_replay(
        self,
        *,
        clean_fn: Callable[[dict[str, Any]], tuple[dict[str, Any] | None, str | None, str | None]],
        job_tenant_id: str = DEFAULT_TENANT,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
        """原子化执行死信幂等重放（dry_run=True 不落库不发包；False 时原子入外箱并同步统计与聚合）。"""
        where: list[str] = []
        params: list[Any] = []
        if error_code is not None:
            where.append("error_code = ?")
            params.append(error_code)
        if stage is not None:
            where.append("stage = ?")
            params.append(stage)
        if dlq_ids is not None:
            if not dlq_ids:
                meta = self.get_meta()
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
                    meta,
                )
            placeholders = ",".join("?" for _ in dlq_ids)
            where.append(f"dlq_id IN ({placeholders})")
            params.extend(dlq_ids)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE" if not dry_run else "BEGIN")
            try:
                rows = self._conn.execute(
                    f"SELECT * FROM dlq_records {where_sql} ORDER BY seq ASC",
                    params,
                ).fetchall()

                matched = len(rows)
                replayed = 0
                resolved = 0
                still_failed = 0
                skipped_already_replayed = 0

                new_valid: list[dict[str, Any]] = []
                replay_seen: set[str] = set()
                delta_valid = 0
                delta_dup = 0
                delta_dlq = 0

                for r in rows:
                    if int(r["replayed"]) == 1:
                        skipped_already_replayed += 1
                        continue
                    replayed += 1
                    raw_rec = (
                        json.loads(r["raw_record_json"])
                        if r["raw_record_json"] is not None
                        else None
                    )
                    if not isinstance(raw_rec, dict):
                        still_failed += 1
                        if not dry_run:
                            self._conn.execute(
                                "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                                (r["dlq_id"],),
                            )
                        continue

                    merged = dict(raw_rec)
                    if override_fixes:
                        merged.update(override_fixes)

                    cleaned, err_code, _err_msg = clean_fn(merged)
                    if cleaned is None or err_code is not None:
                        still_failed += 1
                        if not dry_run:
                            self._conn.execute(
                                "UPDATE dlq_records SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                                (r["dlq_id"],),
                            )
                        continue

                    # 沿用 DLQ 原始记录/帧头中的合法租户标识，否则归属作业租户
                    stored_tid = r["tenant_id"] if "tenant_id" in r.keys() else None
                    rec_raw_tid = merged.get("tenant_id")
                    if isinstance(stored_tid, str) and stored_tid != DEFAULT_TENANT and is_valid_tenant_id(stored_tid):
                        cleaned["tenant_id"] = stored_tid
                    elif isinstance(rec_raw_tid, str) and is_valid_tenant_id(rec_raw_tid):
                        cleaned["tenant_id"] = rec_raw_tid
                    else:
                        cleaned["tenant_id"] = job_tenant_id

                    resolved += 1
                    eid = cleaned["event_id"]
                    is_dup = eid in replay_seen
                    if not is_dup:
                        exists = self._conn.execute(
                            "SELECT 1 FROM seen_events WHERE event_id = ?",
                            (eid,),
                        ).fetchone()
                        is_dup = exists is not None

                    if is_dup:
                        delta_dup += 1
                        delta_dlq -= 1
                    else:
                        replay_seen.add(eid)
                        new_valid.append(cleaned)
                        delta_valid += 1
                        delta_dlq -= 1

                    if not dry_run:
                        self._conn.execute(
                            "UPDATE dlq_records SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                            (r["dlq_id"],),
                        )

                part_info: dict[str, Any] | None = None
                if not dry_run and resolved > 0:
                    meta_row = self._conn.execute("SELECT * FROM job_meta WHERE id = 1").fetchone()
                    next_part_seq = int(meta_row["next_part_seq"])

                    if new_valid:
                        self._conn.executemany(
                            "INSERT INTO seen_events (event_id) VALUES (?)",
                            [(rec["event_id"],) for rec in new_valid],
                        )
                        agg_batch: dict[tuple[str, str], list[Any]] = {}
                        for rec in new_valid:
                            k = (rec["device_id"], rec["metric"])
                            val = float(rec["value"])
                            cur = agg_batch.get(k)
                            if cur is None:
                                agg_batch[k] = [rec["unit"], 1, val, val, val]
                            else:
                                cur[1] += 1
                                if val < cur[2]:
                                    cur[2] = val
                                if val > cur[3]:
                                    cur[3] = val
                                cur[4] += val
                        self._conn.executemany(
                            """
                            INSERT INTO aggregates (device_id, metric, unit, cnt, min_val, max_val, sum_val)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(device_id, metric) DO UPDATE SET
                                cnt = aggregates.cnt + excluded.cnt,
                                min_val = MIN(aggregates.min_val, excluded.min_val),
                                max_val = MAX(aggregates.max_val, excluded.max_val),
                                sum_val = aggregates.sum_val + excluded.sum_val
                            """,
                            [
                                (dev, met, v[0], v[1], v[2], v[3], v[4])
                                for (dev, met), v in agg_batch.items()
                            ],
                        )
                        part_key = f"jobs/{self.job_id}/clean/part-{next_part_seq:05d}.ndjson"
                        next_part_seq += 1
                        ndjson_bytes = (
                            "\n".join(
                                json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
                                for rec in new_valid
                            )
                            + "\n"
                        ).encode("utf-8")
                        sha256_hex = hashlib.sha256(ndjson_bytes).hexdigest()
                        compressed = zlib.compress(ndjson_bytes, level=1)
                        self._conn.execute(
                            """
                            INSERT INTO pending_parts (part_key, content_sha256, payload_zlib, record_count)
                            VALUES (?, ?, ?, ?)
                            """,
                            (part_key, sha256_hex, sqlite3.Binary(compressed), len(new_valid)),
                        )
                        part_info = {
                            "part_key": part_key,
                            "content_sha256": sha256_hex,
                            "payload_bytes": ndjson_bytes,
                            "record_count": len(new_valid),
                        }

                    self._conn.execute(
                        """
                        UPDATE job_meta SET
                            next_part_seq = ?,
                            valid_records = valid_records + ?,
                            duplicate_records = duplicate_records + ?,
                            dlq_records = dlq_records + ?,
                            state_version = state_version + 1
                        WHERE id = 1
                        """,
                        (next_part_seq, delta_valid, delta_dup, delta_dlq),
                    )

                updated_meta = dict(
                    self._conn.execute("SELECT * FROM job_meta WHERE id = 1").fetchone()
                )
                self._conn.execute("COMMIT")
                result = {
                    "job_id": self.job_id,
                    "matched": matched,
                    "replayed": replayed,
                    "resolved": resolved,
                    "still_failed": still_failed,
                    "skipped_already_replayed": skipped_already_replayed,
                    "dry_run": dry_run,
                }
                return result, part_info, updated_meta
            except Exception:
                self._conn.execute("ROLLBACK")
                raise


class HubStore:
    """Hub 全局注册库与单作业库连接池：支持 Stage 1→Stage 2 原地无损升级与严格多租户隔离。"""

    def __init__(self, state_dir: Path, max_open_job_stores: int = 16) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "jobs").mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = _connect_sqlite(self.state_dir / "hub.db", cache_kb=4000)
        self._job_stores: OrderedDict[str, JobStore] = OrderedDict()
        self._job_store_refs: dict[str, int] = {}
        self._max_open_job_stores = max(4, max_open_job_stores)
        self._init_and_migrate_schema()

    def _init_and_migrate_schema(self) -> None:
        with self._lock:
            # 1) 全新部署直接创建 v2 表结构；已存在的 Stage 1 老表保持原样等待下方原子迁移
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    seq INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    sources_canonical TEXT NOT NULL,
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
                    state_version INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_status_seq ON jobs(status, seq DESC);
                CREATE INDEX IF NOT EXISTS idx_jobs_seq ON jobs(seq DESC);

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    idem_key TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    sources_canonical TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, idem_key)
                );
                """
            )

            # 2) 检测 Stage 1 老库并在单事务内执行原地无损升级（绝不清空历史表）
            jobs_cols = _table_columns(self._conn, "jobs")
            idem_cols = _table_columns(self._conn, "idempotency_keys")
            need_jobs_migration = "tenant_id" not in jobs_cols
            need_idem_migration = "tenant_id" not in idem_cols

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if need_jobs_migration:
                    self._conn.execute(
                        "ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
                    )

                if need_idem_migration:
                    self._conn.execute(
                        """
                        CREATE TABLE idempotency_keys_v2 (
                            tenant_id TEXT NOT NULL DEFAULT 'default',
                            idem_key TEXT NOT NULL,
                            job_id TEXT NOT NULL,
                            sources_canonical TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, idem_key)
                        )
                        """
                    )
                    self._conn.execute(
                        """
                        INSERT INTO idempotency_keys_v2 (tenant_id, idem_key, job_id, sources_canonical, created_at)
                        SELECT 'default', idem_key, job_id, sources_canonical, created_at FROM idempotency_keys
                        """
                    )
                    self._conn.execute("DROP TABLE idempotency_keys")
                    self._conn.execute("ALTER TABLE idempotency_keys_v2 RENAME TO idempotency_keys")

                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_seq ON jobs(tenant_id, seq DESC)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_tenant_status_seq ON jobs(tenant_id, status, seq DESC)"
                )
                self._conn.execute(
                    """
                    INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(SCHEMA_VERSION),),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('next_job_seq', '1')"
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            for js in self._job_stores.values():
                js.close()
            self._job_stores.clear()
            self._job_store_refs.clear()
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None  # type: ignore[assignment]

    def acquire_job_store(self, job_id: str) -> JobStore:
        with self._lock:
            js = self._job_stores.get(job_id)
            if js is not None:
                self._job_stores.move_to_end(job_id)
                self._job_store_refs[job_id] = self._job_store_refs.get(job_id, 0) + 1
                return js
            self._evict_idle_job_stores_locked()
            js = JobStore(_job_db_path(self.state_dir, job_id), job_id)
            self._job_stores[job_id] = js
            self._job_store_refs[job_id] = 1
            return js

    def release_job_store(self, job_id: str) -> None:
        with self._lock:
            cnt = self._job_store_refs.get(job_id, 0)
            if cnt <= 1:
                self._job_store_refs.pop(job_id, None)
            else:
                self._job_store_refs[job_id] = cnt - 1
            self._evict_idle_job_stores_locked()

    def _evict_idle_job_stores_locked(self) -> None:
        while len(self._job_stores) > self._max_open_job_stores:
            evicted = False
            for jid in list(self._job_stores.keys()):
                if self._job_store_refs.get(jid, 0) == 0:
                    store = self._job_stores.pop(jid)
                    store.close()
                    evicted = True
                    break
            if not evicted:
                break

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

    def check_existing_submission(
        self,
        *,
        tenant_id: str,
        job_id: str | None,
        idem_key: str | None,
        sources_canon: str,
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        """按租户维度检查是否命中已有幂等键、冲突或跨租户越权占用：
        返回 ('new'|'existing'|'conflict'|'forbidden', job_dict, reason)。
        """
        with self._lock:
            if idem_key:
                ik = self._conn.execute(
                    "SELECT job_id, sources_canonical FROM idempotency_keys WHERE tenant_id = ? AND idem_key = ?",
                    (tenant_id, idem_key),
                ).fetchone()
                if ik is not None:
                    existing_jid = ik["job_id"]
                    if job_id is not None and job_id != existing_jid:
                        return "conflict", None, f"Idempotency-Key already bound to different job_id '{existing_jid}'"
                    if ik["sources_canonical"] != sources_canon:
                        return "conflict", None, "Idempotency-Key reused with different sources"
                    jrow = self._conn.execute(
                        "SELECT * FROM jobs WHERE job_id = ? AND tenant_id = ?",
                        (existing_jid, tenant_id),
                    ).fetchone()
                    if jrow is not None:
                        return "existing", self._row_to_job_dict(jrow), None

            if job_id:
                jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if jrow is not None:
                    if jrow["tenant_id"] != tenant_id:
                        return "forbidden", None, f"job_id '{job_id}' is owned by another tenant"
                    if jrow["sources_canonical"] != sources_canon:
                        return "conflict", None, f"job_id '{job_id}' already exists with different sources"
                    return "existing", self._row_to_job_dict(jrow), None

            return "new", None, None

    def create_job_atomic(
        self,
        *,
        tenant_id: str,
        job_id: str,
        explicit_job_id: bool,
        sources: list[str],
        sources_canon: str,
        max_concurrency: int,
        priority: str,
        idem_key: str | None,
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        """原子创建多租户作业（按 (tenant_id, idem_key) 判重，跨租户 job_id 占用直接拒绝）。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if idem_key:
                    ik = self._conn.execute(
                        "SELECT job_id, sources_canonical FROM idempotency_keys WHERE tenant_id = ? AND idem_key = ?",
                        (tenant_id, idem_key),
                    ).fetchone()
                    if ik is not None:
                        existing_jid = ik["job_id"]
                        if explicit_job_id and job_id != existing_jid:
                            self._conn.execute("ROLLBACK")
                            return "conflict", None, f"Idempotency-Key already bound to different job_id '{existing_jid}'"
                        if ik["sources_canonical"] != sources_canon:
                            self._conn.execute("ROLLBACK")
                            return "conflict", None, "Idempotency-Key reused with different sources"
                        jrow = self._conn.execute(
                            "SELECT * FROM jobs WHERE job_id = ? AND tenant_id = ?",
                            (existing_jid, tenant_id),
                        ).fetchone()
                        self._conn.execute("COMMIT")
                        return "existing", self._row_to_job_dict(jrow), None

                jrow = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if jrow is not None:
                    if jrow["tenant_id"] != tenant_id:
                        self._conn.execute("ROLLBACK")
                        return "forbidden", None, f"job_id '{job_id}' is owned by another tenant"
                    if jrow["sources_canonical"] != sources_canon:
                        self._conn.execute("ROLLBACK")
                        return "conflict", None, f"job_id '{job_id}' already exists with different sources"
                    if idem_key:
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO idempotency_keys
                                (tenant_id, idem_key, job_id, sources_canonical, created_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (tenant_id, idem_key, job_id, sources_canon, utc_now_iso()),
                        )
                    self._conn.execute("COMMIT")
                    return "existing", self._row_to_job_dict(jrow), None

                seq_row = self._conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'next_job_seq'"
                ).fetchone()
                seq = int(seq_row["value"]) if seq_row else 1
                self._conn.execute(
                    "UPDATE schema_meta SET value = ? WHERE key = 'next_job_seq'",
                    (str(seq + 1),),
                )

                now_iso = utc_now_iso()
                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, tenant_id, seq, status, sources_json, sources_canonical,
                        max_concurrency, priority, idempotency_key,
                        state_version, created_at, updated_at, completed_at
                    ) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, 1, ?, ?, NULL)
                    """,
                    (
                        job_id,
                        tenant_id,
                        seq,
                        json.dumps(sources, ensure_ascii=False),
                        sources_canon,
                        max_concurrency,
                        priority,
                        idem_key,
                        now_iso,
                        now_iso,
                    ),
                )
                if idem_key:
                    self._conn.execute(
                        """
                        INSERT INTO idempotency_keys
                            (tenant_id, idem_key, job_id, sources_canonical, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (tenant_id, idem_key, job_id, sources_canon, now_iso),
                    )
                created = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                self._conn.execute("COMMIT")
                return "created", self._row_to_job_dict(created), None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_job_owner_and_version(self, job_id: str) -> tuple[str | None, int]:
        """快速查询作业归属租户与当前状态版本号，用于缓存前严控跨租户越权。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT tenant_id, state_version FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return None, 0
            return str(row["tenant_id"]), int(row["state_version"])

    def get_job_with_version(self, job_id: str) -> tuple[dict[str, Any] | None, int]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None, 0
            return self._row_to_job_dict(row), int(row["state_version"])

    def get_job_record_full(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row is not None else None

    def get_state_version(self, job_id: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return int(row["state_version"]) if row is not None else None

    def list_jobs(
        self,
        *,
        tenant_id: str = DEFAULT_TENANT,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        if status is not None:
            where_sql = "WHERE tenant_id = ? AND status = ?"
            params: list[Any] = [tenant_id, status]
        else:
            where_sql = "WHERE tenant_id = ?"
            params = [tenant_id]
        with self._lock:
            total = int(
                self._conn.execute(f"SELECT COUNT(*) AS c FROM jobs {where_sql}", params).fetchone()["c"]
            )
            rows = self._conn.execute(
                f"SELECT * FROM jobs {where_sql} ORDER BY seq DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return total, [self._row_to_job_dict(r) for r in rows]

    def update_job_status(
        self,
        job_id: str,
        status: str,
        *,
        error_message: str | None = None,
        completed: bool = False,
    ) -> int:
        now_iso = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if completed:
                    self._conn.execute(
                        """
                        UPDATE jobs SET
                            status = ?,
                            error_message = ?,
                            updated_at = ?,
                            completed_at = COALESCE(completed_at, ?),
                            state_version = state_version + 1
                        WHERE job_id = ?
                        """,
                        (status, error_message, now_iso, now_iso, job_id),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE jobs SET
                            status = ?,
                            error_message = ?,
                            updated_at = ?,
                            state_version = state_version + 1
                        WHERE job_id = ?
                        """,
                        (status, error_message, now_iso, job_id),
                    )
                row = self._conn.execute(
                    "SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                self._conn.execute("COMMIT")
                return int(row["state_version"]) if row is not None else 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def sync_job_stats(self, job_id: str, meta: dict[str, Any]) -> int:
        now_iso = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE jobs SET
                        total_frames = ?,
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
                        int(meta.get("total_frames", 0)),
                        int(meta.get("control_frames", 0)),
                        int(meta.get("corrupt_frames", 0)),
                        int(meta.get("encoding_fallbacks", 0)),
                        int(meta.get("total_records", 0)),
                        int(meta.get("valid_records", 0)),
                        int(meta.get("duplicate_records", 0)),
                        int(meta.get("dlq_records", 0)),
                        now_iso,
                        job_id,
                    ),
                )
                row = self._conn.execute(
                    "SELECT state_version FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                self._conn.execute("COMMIT")
                return int(row["state_version"]) if row is not None else 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_unfinished_jobs(self) -> list[dict[str, Any]]:
        """启动恢复：扫描所有未终态作业（含 Stage 1 遗留在途作业）并同步最新单作业库计数。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY seq ASC"
            ).fetchall()
            jobs = [dict(r) for r in rows]

        for j in jobs:
            db_p = _job_db_path(self.state_dir, j["job_id"])
            if db_p.exists():
                js = self.acquire_job_store(j["job_id"])
                try:
                    meta = js.get_meta()
                    if meta:
                        self.sync_job_stats(j["job_id"], meta)
                finally:
                    self.release_job_store(j["job_id"])
        return jobs

    def count_jobs_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"
            ).fetchall()
            return {r["status"]: int(r["c"]) for r in rows}

    def build_summary(self, job_id: str) -> tuple[dict[str, Any] | None, int, bool]:
        job, version = self.get_job_with_version(job_id)
        if job is None:
            return None, 0, False

        db_p = _job_db_path(self.state_dir, job_id)
        aggs: dict[str, dict[str, Any]] = {}
        cacheable = True
        if db_p.exists():
            js = self.acquire_job_store(job_id)
            try:
                aggs = js.get_aggregates()
                meta = js.get_meta()
                if meta:
                    if (
                        int(meta["total_records"]) != int(job["total_records"])
                        or int(meta["valid_records"]) != int(job["valid_records"])
                        or int(meta["dlq_records"]) != int(job["dlq_records"])
                    ):
                        cacheable = False
                    job["total_records"] = int(meta["total_records"])
                    job["valid_records"] = int(meta["valid_records"])
                    job["duplicate_records"] = int(meta["duplicate_records"])
                    job["dlq_records"] = int(meta["dlq_records"])
            finally:
                self.release_job_store(job_id)

        if self.get_state_version(job_id) != version:
            cacheable = False

        tot = int(job["total_records"])
        val = int(job["valid_records"])
        dup = int(job["duplicate_records"])
        dlq = int(job["dlq_records"])
        summary = {
            "job_id": job_id,
            "status": job["status"],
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
        return summary, version, cacheable
