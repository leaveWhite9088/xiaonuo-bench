# -*- coding: utf-8 -*-
"""模块二（持久化部分）：检查点会话、高基数有界去重存储与源偏移进度（SQLite 落盘）。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    job_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY (job_id, event_id)
);
CREATE TABLE IF NOT EXISTS dlq_seen (
    job_id TEXT NOT NULL,
    dlq_id TEXT NOT NULL,
    PRIMARY KEY (job_id, dlq_id)
);
CREATE TABLE IF NOT EXISTS progress (
    job_id TEXT NOT NULL,
    source_file TEXT NOT NULL,
    offset INTEGER NOT NULL,
    PRIMARY KEY (job_id, source_file)
);
CREATE TABLE IF NOT EXISTS job_state (
    job_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
"""


def atomic_write_json(path: Path, payload: dict[str, Any], *, durable: bool = True) -> None:
    """原子落盘 JSON：写临时文件后 replace，杜绝半写状态。

    ``durable=True`` 时额外 fsync（用于关键检查点）；``False`` 用于高频可重建的视图文件，
    避免每次批次刷盘都把端到端耗时拖慢（权威状态始终在 SQLite 事务中）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(data)
        if durable:
            fh.flush()
            os.fsync(fh.fileno())
    os.replace(tmp, path)


class DedupStore:
    """基于 SQLite 的去重、死信索引与源偏移进度：内存占用与事件基数无关（有界）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._tx = 0

    # ---------- 事务 ----------
    @contextmanager
    def transaction(self) -> Iterator["DedupStore"]:
        """批量提交：一个事务内完成「洁净记录落盘 + 去重标记 + 偏移推进」，保证原子一致。"""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def commit(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("COMMIT")

    def begin(self) -> None:
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")

    def rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    # ---------- 去重 ----------
    def mark_event(self, job_id: str, event_id: str) -> bool:
        """首次出现返回 True（有效），已存在返回 False（重复）。"""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO events(job_id, event_id) VALUES(?, ?)", (job_id, event_id)
        )
        return cur.rowcount == 1

    def has_event(self, job_id: str, event_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM events WHERE job_id=? AND event_id=? LIMIT 1", (job_id, event_id)
        ).fetchone()
        return row is not None

    # ---------- 死信索引 ----------
    def mark_dlq(self, job_id: str, dlq_id: str) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO dlq_seen(job_id, dlq_id) VALUES(?, ?)", (job_id, dlq_id)
        )
        return cur.rowcount == 1

    # ---------- 源偏移进度（断点续跑） ----------
    def set_progress(self, job_id: str, source_file: str, offset: int) -> None:
        self.conn.execute(
            "INSERT INTO progress(job_id, source_file, offset) VALUES(?, ?, ?) "
            "ON CONFLICT(job_id, source_file) DO UPDATE SET offset=excluded.offset",
            (job_id, source_file, int(offset)),
        )

    def progress(self, job_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT source_file, offset FROM progress WHERE job_id=?", (job_id,)
        ).fetchall()
        return {str(sf): int(off) for sf, off in rows}

    # ---------- 作业状态快照（与去重/进度同事务，检查点原子） ----------
    def put_state(self, job_id: str, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO job_state(job_id, payload) VALUES(?, ?) "
            "ON CONFLICT(job_id) DO UPDATE SET payload=excluded.payload",
            (job_id, json.dumps(payload, ensure_ascii=False)),
        )

    def get_state(self, job_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT payload FROM job_state WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except Exception:
            return None

    def clear_job(self, job_id: str) -> None:
        self.conn.execute("DELETE FROM events WHERE job_id=?", (job_id,))
        self.conn.execute("DELETE FROM dlq_seen WHERE job_id=?", (job_id,))
        self.conn.execute("DELETE FROM progress WHERE job_id=?", (job_id,))
        self.conn.execute("DELETE FROM job_state WHERE job_id=?", (job_id,))

    def counts(self, job_id: str) -> tuple[int, int]:
        ev = self.conn.execute("SELECT COUNT(*) FROM events WHERE job_id=?", (job_id,)).fetchone()[0]
        dl = self.conn.execute("SELECT COUNT(*) FROM dlq_seen WHERE job_id=?", (job_id,)).fetchone()[0]
        return int(ev), int(dl)

    def close(self) -> None:
        try:
            self.commit()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass


def new_session(job_id: str, sources: list[str]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "job_id": job_id,
        "sources": sources,
        "status": "queued",
        "revision": 0,
        "counters": {
            "total_records": 0,
            "valid_records": 0,
            "duplicate_records": 0,
            "dlq_records": 0,
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "encoding_fallbacks": 0,
        },
        "aggregates": {},
        "part_seq": 0,
        "sink_objects": [],   # [{"key":..., "etag":..., "sha256":..., "records": n}]
        "dlq_published": [],
        "dlq_index": [],
        "created_at": None,
        "updated_at": None,
        "completed_at": None,
    }
