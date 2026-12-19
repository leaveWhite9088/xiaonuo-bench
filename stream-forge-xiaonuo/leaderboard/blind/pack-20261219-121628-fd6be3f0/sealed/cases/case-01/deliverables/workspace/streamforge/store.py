# -*- coding: utf-8 -*-
"""持久化状态库（SQLite/WAL）：作业、检查点、去重集合、聚合、死信。

- 单批次提交为一个事务（去重键、计数、聚合、死信、续跑游标原子落盘），强杀后零丢失零重复。
- 通过 schema_meta.version 做可演进迁移（仅增量加表/加列，不删旧表）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA_VERSION = 1

_DDL_V1 = [
    """CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL,
        idem_key TEXT,
        status TEXT NOT NULL,
        sources_json TEXT NOT NULL,
        files_json TEXT NOT NULL,
        max_concurrency INTEGER NOT NULL DEFAULT 4,
        priority TEXT NOT NULL DEFAULT 'normal',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        completed_at TEXT,
        error TEXT,
        stats_json TEXT NOT NULL DEFAULT '{}',
        cursor_json TEXT NOT NULL DEFAULT '[0,0,0]',
        part_no INTEGER NOT NULL DEFAULT 0,
        total_records INTEGER NOT NULL DEFAULT 0,
        valid_records INTEGER NOT NULL DEFAULT 0,
        duplicate_records INTEGER NOT NULL DEFAULT 0,
        dlq_records INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, seq)",
    "CREATE TABLE IF NOT EXISTS idem (idem_key TEXT PRIMARY KEY, job_id TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS seen (
        job_id TEXT NOT NULL, event_id TEXT NOT NULL,
        PRIMARY KEY (job_id, event_id)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS agg (
        job_id TEXT NOT NULL, agg_key TEXT NOT NULL,
        device_id TEXT NOT NULL, metric TEXT NOT NULL, unit TEXT NOT NULL,
        cnt INTEGER NOT NULL, vmin REAL NOT NULL, vmax REAL NOT NULL, vsum REAL NOT NULL,
        PRIMARY KEY (job_id, agg_key)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS dlq (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dlq_id TEXT NOT NULL UNIQUE,
        job_id TEXT NOT NULL,
        stage TEXT NOT NULL,
        error_code TEXT NOT NULL,
        error_message TEXT NOT NULL,
        source_file TEXT NOT NULL,
        source_offset INTEGER NOT NULL,
        raw_payload TEXT NOT NULL,
        raw_record TEXT,
        created_at TEXT NOT NULL,
        replayed INTEGER NOT NULL DEFAULT 0,
        replay_attempts INTEGER NOT NULL DEFAULT 0,
        published INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_dlq_job ON dlq(job_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_dlq_pub ON dlq(published)",
]

_JOB_COLS = (
    "job_id,seq,idem_key,status,sources_json,files_json,max_concurrency,priority,created_at,updated_at,"
    "completed_at,error,stats_json,cursor_json,part_no,total_records,valid_records,duplicate_records,dlq_records,"
    "tenant_id"
)


class StateStore:
    def __init__(self, state_dir: str | Path):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "streamforge_state.db"
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._migrate()

    # ---- 连接 ----
    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=60.0, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=60000")
            self._local.conn = c
        return c

    @contextmanager
    def txn(self) -> Iterator[sqlite3.Connection]:
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    # ---- 迁移 ----
    def _migrate(self) -> None:
        with self._init_lock:
            c = self._conn()
            c.execute("CREATE TABLE IF NOT EXISTS schema_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            row = c.execute("SELECT v FROM schema_meta WHERE k='version'").fetchone()
            ver = int(row["v"]) if row else 0
            has_jobs = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
            if ver < 1 or not has_jobs:
                with self.txn() as t:
                    for stmt in _DDL_V1:
                        t.execute(stmt)
                    t.execute("INSERT OR REPLACE INTO schema_meta(k,v) VALUES('version','1')")
            # v1 -> v2：原地增量升级（只加列/加表/加索引，不删除任何旧表或旧数据；幂等可重入）
            with self.txn() as t:
                def cols(tbl: str) -> set[str]:
                    return {r["name"] for r in t.execute(f"PRAGMA table_info({tbl})")}
                if "tenant_id" not in cols("jobs"):
                    t.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
                if "rec_tenant" not in cols("dlq"):
                    t.execute("ALTER TABLE dlq ADD COLUMN rec_tenant TEXT")
                t.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs(tenant_id, seq)")
                t.execute("""CREATE TABLE IF NOT EXISTS idem2 (
                    tenant_id TEXT NOT NULL, idem_key TEXT NOT NULL, job_id TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, idem_key)) WITHOUT ROWID""")
                t.execute("INSERT OR IGNORE INTO idem2(tenant_id,idem_key,job_id) "
                          "SELECT 'default', idem_key, job_id FROM idem")
                t.execute("INSERT OR REPLACE INTO schema_meta(k,v) VALUES('version','2')")

    # ---- 作业 ----
    @staticmethod
    def _row_to_job(r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        d["sources"] = json.loads(d["sources_json"])
        d["files"] = json.loads(d["files_json"])
        d["stats"] = json.loads(d["stats_json"])
        d["cursor"] = json.loads(d["cursor_json"])
        return d

    def create_job(self, job: dict) -> None:
        with self.txn() as c:
            seq = (c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM jobs").fetchone()[0])
            c.execute(
                "INSERT INTO jobs(job_id,seq,idem_key,status,sources_json,files_json,max_concurrency,priority,"
                "created_at,updated_at,tenant_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (job["job_id"], seq, job.get("idem_key"), "queued", json.dumps(job["sources"]),
                 json.dumps(job["files"]), job["max_concurrency"], job["priority"], job["now"], job["now"],
                 job["tenant_id"]),
            )
            if job.get("idem_key"):
                c.execute("INSERT OR IGNORE INTO idem2(tenant_id,idem_key,job_id) VALUES(?,?,?)",
                          (job["tenant_id"], job["idem_key"], job["job_id"]))

    def get_job(self, job_id: str) -> dict | None:
        r = self._conn().execute(f"SELECT {_JOB_COLS} FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._row_to_job(r)

    def job_by_idem(self, tenant: str, key: str) -> str | None:
        r = self._conn().execute("SELECT job_id FROM idem2 WHERE tenant_id=? AND idem_key=?",
                                 (tenant, key)).fetchone()
        return r["job_id"] if r else None

    def list_jobs(self, tenant: str, status: str | None, limit: int, offset: int) -> tuple[int, list[dict]]:
        c = self._conn()
        if status:
            total = c.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id=? AND status=?", (tenant, status)).fetchone()[0]
            rows = c.execute(f"SELECT {_JOB_COLS} FROM jobs WHERE tenant_id=? AND status=? ORDER BY seq LIMIT ? OFFSET ?",
                             (tenant, status, limit, offset)).fetchall()
        else:
            total = c.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id=?", (tenant,)).fetchone()[0]
            rows = c.execute(f"SELECT {_JOB_COLS} FROM jobs WHERE tenant_id=? ORDER BY seq LIMIT ? OFFSET ?",
                             (tenant, limit, offset)).fetchall()
        return total, [self._row_to_job(r) for r in rows]

    def unfinished_jobs(self) -> list[dict]:
        rows = self._conn().execute(
            f"SELECT {_JOB_COLS} FROM jobs WHERE status IN ('queued','running') ORDER BY seq").fetchall()
        return [self._row_to_job(r) for r in rows]

    def count_by_status(self) -> dict[str, int]:
        rows = self._conn().execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    def set_status(self, job_id: str, status: str, now: str, error: str | None = None,
                   completed_at: str | None = None) -> None:
        with self.txn() as c:
            c.execute("UPDATE jobs SET status=?, updated_at=?, error=?, completed_at=COALESCE(?, completed_at) "
                      "WHERE job_id=?", (status, now, error, completed_at, job_id))

    # ---- 去重 ----
    def seen_lookup(self, job_id: str, ids: list[str]) -> set[str]:
        c = self._conn()
        found: set[str] = set()
        uniq = list(set(ids))
        for i in range(0, len(uniq), 500):
            part = uniq[i:i + 500]
            q = ",".join("?" * len(part))
            for r in c.execute(f"SELECT event_id FROM seen WHERE job_id=? AND event_id IN ({q})", [job_id, *part]):
                found.add(r[0])
        return found

    # ---- 批次提交（原子） ----
    @staticmethod
    def _apply_agg(c: sqlite3.Connection, job_id: str, agg: dict[str, list]) -> None:
        c.executemany(
            "INSERT INTO agg(job_id,agg_key,device_id,metric,unit,cnt,vmin,vmax,vsum) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(job_id,agg_key) DO UPDATE SET cnt=cnt+excluded.cnt, "
            "vmin=MIN(vmin,excluded.vmin), vmax=MAX(vmax,excluded.vmax), vsum=vsum+excluded.vsum",
            [(job_id, k, a[0], a[1], a[2], a[3], a[4], a[5], a[6]) for k, a in agg.items()],
        )

    def commit_batch(self, job_id: str, now: str, *, total: int, valid: int, duplicate: int, dlq: int,
                     new_ids: list[str], agg: dict, dlq_rows: list[dict], published: bool,
                     cursor: list[int], stats: dict, part_no: int) -> None:
        with self.txn() as c:
            if new_ids:
                c.executemany("INSERT OR IGNORE INTO seen(job_id,event_id) VALUES(?,?)",
                              [(job_id, e) for e in new_ids])
            if agg:
                self._apply_agg(c, job_id, agg)
            if dlq_rows:
                c.executemany(
                    "INSERT OR IGNORE INTO dlq(dlq_id,job_id,stage,error_code,error_message,source_file,source_offset,"
                    "raw_payload,raw_record,created_at,replayed,replay_attempts,published,rec_tenant) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,0,0,?,?)",
                    [(d["dlq_id"], job_id, d["stage"], d["error_code"], d["error_message"], d["source_file"],
                      d["source_offset"], d["raw_payload"], json.dumps(d["raw_record"], ensure_ascii=False),
                      d["created_at"], 1 if published else 0, d.get("_rec_tenant")) for d in dlq_rows],
                )
            c.execute(
                "UPDATE jobs SET total_records=total_records+?, valid_records=valid_records+?, "
                "duplicate_records=duplicate_records+?, dlq_records=dlq_records+?, cursor_json=?, stats_json=?, "
                "part_no=?, updated_at=? WHERE job_id=?",
                (total, valid, duplicate, dlq, json.dumps(cursor), json.dumps(stats), part_no, now, job_id),
            )

    # ---- 聚合 ----
    def get_aggs(self, job_id: str) -> list[dict]:
        rows = self._conn().execute(
            "SELECT * FROM agg WHERE job_id=? ORDER BY agg_key", (job_id,)).fetchall()
        return [dict(r) for r in rows]

    # ---- 死信 ----
    @staticmethod
    def _dlq_row(r: sqlite3.Row) -> dict:
        rr = r["raw_record"]
        return {
            "dlq_id": r["dlq_id"], "job_id": r["job_id"], "stage": r["stage"], "error_code": r["error_code"],
            "error_message": r["error_message"], "source_file": r["source_file"],
            "source_offset": r["source_offset"], "raw_payload": r["raw_payload"],
            "raw_record": json.loads(rr) if rr else {}, "created_at": r["created_at"],
            "replayed": bool(r["replayed"]), "replay_attempts": r["replay_attempts"],
        }

    @staticmethod
    def _dlq_where(job_id: str, error_code: str | None, stage: str | None) -> tuple[str, list]:
        w, p = "job_id=?", [job_id]
        if error_code:
            w += " AND error_code=?"
            p.append(error_code)
        if stage:
            w += " AND stage=?"
            p.append(stage)
        return w, p

    def dlq_page(self, job_id: str, error_code: str | None, stage: str | None, limit: int, offset: int):
        w, p = self._dlq_where(job_id, error_code, stage)
        c = self._conn()
        total = c.execute(f"SELECT COUNT(*) FROM dlq WHERE {w}", p).fetchone()[0]
        rows = c.execute(f"SELECT * FROM dlq WHERE {w} ORDER BY id LIMIT ? OFFSET ?", [*p, limit, offset]).fetchall()
        return total, [self._dlq_row(r) for r in rows]

    def dlq_match_counts(self, job_id: str, error_code: str | None, stage: str | None,
                         ids: list[str] | None) -> tuple[int, int]:
        w, p = self._dlq_where(job_id, error_code, stage)
        c = self._conn()
        if ids is None:
            m = c.execute(f"SELECT COUNT(*) FROM dlq WHERE {w}", p).fetchone()[0]
            s = c.execute(f"SELECT COUNT(*) FROM dlq WHERE {w} AND replayed=1", p).fetchone()[0]
            return m, s
        m = s = 0
        uniq = list(dict.fromkeys(ids))
        for i in range(0, len(uniq), 500):
            part = uniq[i:i + 500]
            q = ",".join("?" * len(part))
            m += c.execute(f"SELECT COUNT(*) FROM dlq WHERE {w} AND dlq_id IN ({q})", [*p, *part]).fetchone()[0]
            s += c.execute(f"SELECT COUNT(*) FROM dlq WHERE {w} AND replayed=1 AND dlq_id IN ({q})",
                           [*p, *part]).fetchone()[0]
        return m, s

    def dlq_pending_chunk(self, job_id: str, error_code: str | None, stage: str | None,
                          ids: list[str] | None, after_id: int, limit: int) -> list[dict]:
        """取一块未重放的死信（带内部自增 id 用于分页游标）。"""
        w, p = self._dlq_where(job_id, error_code, stage)
        w += " AND replayed=0 AND id>?"
        p.append(after_id)
        if ids is not None:
            if not ids:
                return []
            q = ",".join("?" * len(ids))
            w += f" AND dlq_id IN ({q})"
            p.extend(ids)
        rows = self._conn().execute(f"SELECT * FROM dlq WHERE {w} ORDER BY id LIMIT ?", [*p, limit]).fetchall()
        out = []
        for r in rows:
            d = self._dlq_row(r)
            d["_id"] = r["id"]
            d["_rec_tenant"] = r["rec_tenant"]
            out.append(d)
        return out

    def commit_replay(self, job_id: str, now: str, *, resolved_ids: list[str], failed_ids: list[str],
                      valid: int, duplicate: int, new_ids: list[str], agg: dict, part_no: int) -> None:
        with self.txn() as c:
            if new_ids:
                c.executemany("INSERT OR IGNORE INTO seen(job_id,event_id) VALUES(?,?)", [(job_id, e) for e in new_ids])
            if agg:
                self._apply_agg(c, job_id, agg)
            if resolved_ids:
                c.executemany("UPDATE dlq SET replayed=1, replay_attempts=replay_attempts+1 WHERE dlq_id=?",
                              [(i,) for i in resolved_ids])
            if failed_ids:
                c.executemany("UPDATE dlq SET replay_attempts=replay_attempts+1 WHERE dlq_id=?",
                              [(i,) for i in failed_ids])
            n = valid + duplicate
            c.execute(
                "UPDATE jobs SET valid_records=valid_records+?, duplicate_records=duplicate_records+?, "
                "dlq_records=dlq_records-?, part_no=?, updated_at=? WHERE job_id=?",
                (valid, duplicate, n, part_no, now, job_id),
            )

    def unpublished_dlq(self, limit: int) -> list[dict]:
        rows = self._conn().execute("SELECT * FROM dlq WHERE published=0 ORDER BY id LIMIT ?", (limit,)).fetchall()
        return [self._dlq_row(r) for r in rows]

    def mark_published(self, dlq_ids: Iterable[str]) -> None:
        with self.txn() as c:
            c.executemany("UPDATE dlq SET published=1 WHERE dlq_id=?", [(i,) for i in dlq_ids])
