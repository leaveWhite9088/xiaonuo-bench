from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from streamforge.parser import iter_source_records
from streamforge.pipeline import JobDatabase, clean_record, make_dlq_id, utc_now_iso

TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}


def json_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


class ComponentClients:
    """HTTP clients for Broker, Cache, and ObjectStore with retry and circuit/degradation handling."""

    def __init__(
        self,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str,
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.cache_url = cache_url.rstrip("/")
        self.objectstore_url = objectstore_url.rstrip("/")
        self.bucket = bucket
        self.session: aiohttp.ClientSession | None = None

        self.broker_status = "ok"
        self.cache_status = "ok"
        self.objectstore_status = "ok"

        self.broker_errors = 0
        self.cache_errors = 0
        self.objectstore_errors = 0
        self.broker_congested_until = 0.0

    async def start(self) -> None:
        timeout = aiohttp.ClientTimeout(total=10.0, connect=2.0)
        self.session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        if self.session:
            await self.session.close()
            self.session = None

    async def check_health(self) -> dict[str, str]:
        assert self.session is not None
        results: dict[str, str] = {}
        for name, base_url in (
            ("broker", self.broker_url),
            ("cache", self.cache_url),
            ("objectstore", self.objectstore_url),
        ):
            try:
                async with self.session.get(
                    f"{base_url}/health", timeout=aiohttp.ClientTimeout(total=0.5)
                ) as resp:
                    results[name] = "ok" if resp.status == 200 else "down"
            except Exception:
                results[name] = "down"
        self.broker_status = results["broker"]
        self.cache_status = results["cache"]
        self.objectstore_status = results["objectstore"]
        return results

    async def cache_get(self, key: str) -> tuple[Any | None, bool]:
        """Returns (value_or_None, degraded)."""
        assert self.session is not None
        try:
            async with self.session.get(
                f"{self.cache_url}/kv/{key}",
                timeout=aiohttp.ClientTimeout(total=0.35),
            ) as resp:
                self.cache_status = "ok"
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("value"), False
                return None, False
        except Exception:
            self.cache_status = "down"
            self.cache_errors += 1
            return None, True

    async def cache_put(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        assert self.session is not None
        try:
            async with self.session.put(
                f"{self.cache_url}/kv/{key}",
                json={"value": value, "ttl_sec": ttl_sec},
                timeout=aiohttp.ClientTimeout(total=0.35),
            ) as resp:
                if resp.status == 200:
                    self.cache_status = "ok"
                    return True
                return False
        except Exception:
            self.cache_status = "down"
            self.cache_errors += 1
            return False

    async def cache_delete(self, key: str) -> None:
        assert self.session is not None
        try:
            async with self.session.delete(
                f"{self.cache_url}/kv/{key}",
                timeout=aiohttp.ClientTimeout(total=0.35),
            ) as resp:
                if resp.status == 200:
                    self.cache_status = "ok"
        except Exception:
            self.cache_status = "down"
            self.cache_errors += 1

    async def put_object(self, key: str, data: bytes, idempotency_key: str) -> dict[str, Any]:
        assert self.session is not None
        url = f"{self.objectstore_url}/buckets/{self.bucket}/objects/{key}"
        delay = 0.05
        for attempt in range(6):
            try:
                async with self.session.put(
                    url,
                    data=data,
                    headers={"Idempotency-Key": idempotency_key},
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.objectstore_status = "ok"
                        return await resp.json()
                    if resp.status in (429, 500, 502, 503, 504):
                        self.objectstore_errors += 1
                        ra = resp.headers.get("Retry-After")
                        wait = float(ra) if ra and ra.isdigit() else delay
                        await asyncio.sleep(min(wait, 1.0))
                    else:
                        text = await resp.text()
                        raise RuntimeError(f"ObjectStore PUT {key} failed: {resp.status} {text}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.objectstore_errors += 1
                self.objectstore_status = "down"
                if attempt == 5:
                    raise RuntimeError(f"ObjectStore PUT {key} unreachable: {exc}") from exc
                await asyncio.sleep(delay)
            delay = min(delay * 2, 1.0)
        raise RuntimeError(f"ObjectStore PUT {key} exhausted retries")

    async def publish_dlq(self, topic: str, payload: dict[str, Any], idempotency_key: str) -> None:
        assert self.session is not None
        url = f"{self.broker_url}/topics/{topic}/publish"
        delay = 0.05
        for attempt in range(6):
            try:
                async with self.session.post(
                    url,
                    json={"payload": payload},
                    headers={"Idempotency-Key": idempotency_key},
                    timeout=aiohttp.ClientTimeout(total=3.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.broker_status = "ok"
                        return
                    if resp.status == 429:
                        self.broker_errors += 1
                        ra = resp.headers.get("Retry-After")
                        wait = float(ra) if ra and ra.isdigit() else 0.2
                        self.broker_congested_until = time.monotonic() + max(wait, 0.5)
                        await asyncio.sleep(min(wait, 1.0))
                    elif resp.status in (500, 502, 503, 504):
                        self.broker_errors += 1
                        await asyncio.sleep(delay)
                    else:
                        return
            except (aiohttp.ClientError, asyncio.TimeoutError):
                self.broker_errors += 1
                self.broker_status = "down"
                if attempt == 5:
                    return
                await asyncio.sleep(delay)
            delay = min(delay * 2, 1.0)


class HubStateStore:
    """Global SQLite store for jobs and idempotency keys."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.state_dir / "hub.db"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                status TEXT NOT NULL,
                sources_json TEXT NOT NULL,
                max_concurrency INTEGER NOT NULL,
                priority TEXT NOT NULL,
                idempotency_key TEXT,
                total_frames INTEGER NOT NULL DEFAULT 0,
                control_frames INTEGER NOT NULL DEFAULT 0,
                corrupt_frames INTEGER NOT NULL DEFAULT 0,
                encoding_fallbacks INTEGER NOT NULL DEFAULT 0,
                total_records INTEGER NOT NULL DEFAULT 0,
                valid_records INTEGER NOT NULL DEFAULT 0,
                duplicate_records INTEGER NOT NULL DEFAULT 0,
                dlq_records INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS idempotency (
                idem_key TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                sources_json TEXT NOT NULL
            );
            """
        )
        # Online schema migration for Stage 1 -> Stage 2
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "tenant_id" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs(tenant_id, created_at)")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            return None
        return self._row_to_dict(row)

    def get_by_idempotency(self, tenant_id: str, idem_key: str) -> dict[str, Any] | None:
        scoped_key = f"{tenant_id}:{idem_key}"
        row = self.conn.execute(
            "SELECT job_id, sources_json FROM idempotency WHERE idem_key = ?", (scoped_key,)
        ).fetchone()
        if not row:
            return None
        return {"job_id": row["job_id"], "sources": json.loads(row["sources_json"])}

    def create_job(
        self,
        job_id: str,
        tenant_id: str,
        sources: list[str],
        max_concurrency: int,
        priority: str,
        idem_key: str | None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        sources_json = json.dumps(sources, ensure_ascii=False)
        self.conn.execute(
            """
            INSERT INTO jobs (job_id, tenant_id, status, sources_json, max_concurrency, priority, idempotency_key, created_at, updated_at)
            VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?)
            """,
            (job_id, tenant_id, sources_json, max_concurrency, priority, idem_key, now, now),
        )
        if idem_key:
            scoped_key = f"{tenant_id}:{idem_key}"
            self.conn.execute(
                "INSERT OR IGNORE INTO idempotency (idem_key, job_id, sources_json) VALUES (?, ?, ?)",
                (scoped_key, job_id, sources_json),
            )
        self.conn.commit()
        return self.get_job(job_id)  # type: ignore[return-value]

    def update_job_stats(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        self.conn.execute(f"UPDATE jobs SET {cols} WHERE job_id = ?", vals)
        self.conn.commit()

    def list_jobs(
        self,
        tenant_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        where_parts: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            where_parts.append("tenant_id = ?")
            params.append(tenant_id)
        if status:
            where_parts.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        total = self.conn.execute(f"SELECT COUNT(*) AS c FROM jobs {where}", params).fetchone()["c"]
        rows = self.conn.execute(
            f"SELECT * FROM jobs {where} ORDER BY created_at DESC, job_id LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        return int(total), [self._row_to_dict(r) for r in rows]

    def list_unfinished_jobs(self) -> list[tuple[str, str]]:
        rows = self.conn.execute(
            "SELECT job_id, priority FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at"
        ).fetchall()
        return [(r["job_id"], r["priority"]) for r in rows]

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "tenant_id": row["tenant_id"] if "tenant_id" in row.keys() else "default",
            "status": row["status"],
            "sources": json.loads(row["sources_json"]),
            "total_frames": row["total_frames"],
            "control_frames": row["control_frames"],
            "corrupt_frames": row["corrupt_frames"],
            "encoding_fallbacks": row["encoding_fallbacks"],
            "total_records": row["total_records"],
            "valid_records": row["valid_records"],
            "duplicate_records": row["duplicate_records"],
            "dlq_records": row["dlq_records"],
            "degraded_cache": False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }


class StreamForgeHub:
    def __init__(
        self,
        state_dir: Path,
        clients: ComponentClients,
        max_concurrency: int,
        queue_capacity: int,
    ) -> None:
        self.state_dir = state_dir
        self.clients = clients
        self.max_concurrency = max_concurrency
        self.queue_capacity = queue_capacity
        self.store = HubStateStore(state_dir)
        self.start_time = time.monotonic()

        self.queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue(
            maxsize=queue_capacity
        )
        self._enqueue_seq = itertools.count()
        self.workers: list[asyncio.Task[Any]] = []
        self.active_jobs: set[str] = set()
        self.job_dbs: dict[str, JobDatabase] = {}

        self.stages = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def get_job_db(self, job_id: str) -> JobDatabase:
        if job_id not in self.job_dbs:
            self.job_dbs[job_id] = JobDatabase(self.state_dir / "jobs" / f"{job_id}.db")
        return self.job_dbs[job_id]

    def enqueue_job_nowait(self, job_id: str, priority: str) -> None:
        rank = PRIORITY_RANK.get(priority, 1)
        self.queue.put_nowait((rank, next(self._enqueue_seq), job_id))

    async def start(self) -> None:
        await self.clients.start()
        for _ in range(self.max_concurrency):
            self.workers.append(asyncio.create_task(self._worker_loop()))
        for job_id, priority in self.store.list_unfinished_jobs():
            rank = PRIORITY_RANK.get(priority, 1)
            await self.queue.put((rank, next(self._enqueue_seq), job_id))

    async def stop(self) -> None:
        for w in self.workers:
            w.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        for db in self.job_dbs.values():
            db.close()
        self.store.close()
        await self.clients.close()

    async def _worker_loop(self) -> None:
        while True:
            _rank, _seq, job_id = await self.queue.get()
            try:
                self.active_jobs.add(job_id)
                await self._run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.store.update_job_stats(job_id, status="failed")
            finally:
                self.active_jobs.discard(job_id)
                self.queue.task_done()

    async def _flush_clean_batch(
        self, job_id: str, db: JobDatabase, batch: list[dict[str, Any]]
    ) -> None:
        if not batch:
            return
        self.stages["aggregate_sink"]["inflight"] += len(batch)
        try:
            part_seq = int(db.get_meta("part_seq", "0") or "0") + 1
            key = f"jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
            body = ("\n".join(json.dumps(r, ensure_ascii=False) for r in batch) + "\n").encode("utf-8")
            await self.clients.put_object(key, body, idempotency_key=f"{job_id}:{key}")
            db.set_meta("part_seq", str(part_seq))
            self.stages["aggregate_sink"]["processed"] += len(batch)
        finally:
            self.stages["aggregate_sink"]["inflight"] -= len(batch)

    async def _run_job(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if not job or job["status"] == "completed":
            return

        self.store.update_job_stats(job_id, status="running")
        db = self.get_job_db(job_id)

        total_frames = int(db.get_meta("total_frames", "0") or "0")
        control_frames = int(db.get_meta("control_frames", "0") or "0")
        corrupt_frames = int(db.get_meta("corrupt_frames", "0") or "0")
        encoding_fallbacks = int(db.get_meta("encoding_fallbacks", "0") or "0")
        total_records = int(db.get_meta("total_records", "0") or "0")
        valid_records = int(db.get_meta("valid_records", "0") or "0")
        duplicate_records = int(db.get_meta("duplicate_records", "0") or "0")
        dlq_records = int(db.get_meta("dlq_records", "0") or "0")

        parse_stats: dict[str, int] = {}
        clean_batch: list[dict[str, Any]] = []
        last_file: str | None = None
        last_ckpt: int = -1

        for rec in iter_source_records(job["sources"], stats=parse_stats):
            src_file = rec["source_file"]
            src_offset = int(rec["source_offset"])
            if src_file != last_file:
                last_file = src_file
                last_ckpt = db.get_checkpoint(src_file)

            if src_offset <= last_ckpt:
                continue

            self.stages["ingest"]["processed"] += 1
            self.stages["parse"]["processed"] += 1
            self.stages["clean_dedup"]["inflight"] += 1
            try:
                total_records += 1
                if rec.get("parse_error"):
                    err_code = str(rec["parse_error"])
                    dlq_id = make_dlq_id(job_id, src_file, src_offset, err_code)
                    dlq_entry = {
                        "dlq_id": dlq_id,
                        "job_id": job_id,
                        "stage": "parse",
                        "error_code": err_code,
                        "error_message": f"parse error: {err_code}",
                        "source_file": src_file,
                        "source_offset": src_offset,
                        "raw_payload": rec.get("raw_payload", "")[:1024],
                        "raw_record": rec.get("raw_record"),
                        "created_at": utc_now_iso(),
                        "replayed": False,
                        "replay_attempts": 0,
                    }
                    if db.insert_dlq(dlq_entry):
                        dlq_records += 1
                        await self.clients.publish_dlq(
                            f"dlq:{job_id}", dlq_entry, idempotency_key=dlq_id
                        )
                else:
                    cleaned, err_code, err_msg = clean_record(rec["raw_record"] or {})
                    if err_code is not None or cleaned is None:
                        dlq_id = make_dlq_id(job_id, src_file, src_offset, err_code or "ERR_CLEAN")
                        dlq_entry = {
                            "dlq_id": dlq_id,
                            "job_id": job_id,
                            "stage": "clean",
                            "error_code": err_code or "ERR_CLEAN",
                            "error_message": err_msg or "validation failed",
                            "source_file": src_file,
                            "source_offset": src_offset,
                            "raw_payload": rec.get("raw_payload", "")[:1024],
                            "raw_record": rec.get("raw_record"),
                            "created_at": utc_now_iso(),
                            "replayed": False,
                            "replay_attempts": 0,
                        }
                        if db.insert_dlq(dlq_entry):
                            dlq_records += 1
                            await self.clients.publish_dlq(
                                f"dlq:{job_id}", dlq_entry, idempotency_key=dlq_id
                            )
                    else:
                        if db.try_insert_event(cleaned["event_id"]):
                            valid_records += 1
                            db.update_aggregate(cleaned)
                            rec_tenant = job.get("tenant_id", "default")
                            if rec.get("protocol_version") == 2 and rec.get("tenant_id"):
                                rec_tenant = rec["tenant_id"]
                            else:
                                raw_t = (rec.get("raw_record") or {}).get("tenant_id")
                                if isinstance(raw_t, str) and TENANT_RE.match(raw_t):
                                    rec_tenant = raw_t
                            cleaned["tenant_id"] = rec_tenant
                            clean_batch.append(cleaned)
                        else:
                            duplicate_records += 1

                db.set_checkpoint(src_file, src_offset)
                self.stages["clean_dedup"]["processed"] += 1
            finally:
                self.stages["clean_dedup"]["inflight"] -= 1

            if len(clean_batch) >= 500:
                await self._flush_clean_batch(job_id, db, clean_batch)
                clean_batch.clear()
                db.commit()
                await asyncio.sleep(0)

        await self._flush_clean_batch(job_id, db, clean_batch)
        clean_batch.clear()

        total_frames = parse_stats.get("total_frames", total_frames)
        control_frames = parse_stats.get("control_frames", control_frames)
        corrupt_frames = parse_stats.get("corrupt_frames", corrupt_frames)
        encoding_fallbacks = parse_stats.get("encoding_fallbacks", encoding_fallbacks)

        for k, v in (
            ("total_frames", total_frames),
            ("control_frames", control_frames),
            ("corrupt_frames", corrupt_frames),
            ("encoding_fallbacks", encoding_fallbacks),
            ("total_records", total_records),
            ("valid_records", valid_records),
            ("duplicate_records", duplicate_records),
            ("dlq_records", dlq_records),
        ):
            db.set_meta(k, str(v))
        db.commit()

        completed_at = utc_now_iso()
        self.store.update_job_stats(
            job_id,
            status="completed",
            total_frames=total_frames,
            control_frames=control_frames,
            corrupt_frames=corrupt_frames,
            encoding_fallbacks=encoding_fallbacks,
            total_records=total_records,
            valid_records=valid_records,
            duplicate_records=duplicate_records,
            dlq_records=dlq_records,
            completed_at=completed_at,
        )

        summary = self.build_summary(job_id, degraded_cache=False)
        await self.clients.put_object(
            f"jobs/{job_id}/summary.json",
            json.dumps(summary, ensure_ascii=False).encode("utf-8"),
            idempotency_key=f"{job_id}:summary",
        )
        await self.clients.cache_delete(f"job:{job['tenant_id']}:{job_id}")
        await self.clients.cache_delete(f"summary:{job['tenant_id']}:{job_id}")

    def build_summary(self, job_id: str, degraded_cache: bool) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        assert job is not None
        db = self.get_job_db(job_id)
        tot = int(job["total_records"])
        val = int(job["valid_records"])
        dup = int(job["duplicate_records"])
        dlq = int(job["dlq_records"])
        return {
            "job_id": job_id,
            "status": job["status"],
            "conservation": {
                "total_records": tot,
                "valid_records": val,
                "duplicate_records": dup,
                "dlq_records": dlq,
                "balanced": tot == (val + dup + dlq),
            },
            "aggregates": db.get_aggregates(),
            "degraded_cache": degraded_cache,
        }


def _resolve_tenant(request: web.Request, body_tenant: Any = None) -> tuple[str | None, web.Response | None]:
    hdr = request.headers.get("X-Tenant-ID")
    if hdr is not None:
        hdr = hdr.strip()
        if not TENANT_RE.match(hdr):
            return None, json_error(400, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")
    if body_tenant is not None:
        if not isinstance(body_tenant, str) or not TENANT_RE.match(body_tenant.strip()):
            return None, json_error(422, "ERR_INVALID_TENANT", "invalid tenant_id in body")
        body_tenant = body_tenant.strip()
    if hdr is not None and body_tenant is not None and hdr != body_tenant:
        return None, json_error(400, "ERR_TENANT_MISMATCH", "X-Tenant-ID and body tenant_id mismatch")
    return hdr or body_tenant or "default", None


def build_app(hub: StreamForgeHub) -> web.Application:
    app = web.Application()
    app["hub"] = hub

    async def on_startup(_app: web.Application) -> None:
        await hub.start()

    async def on_cleanup(_app: web.Application) -> None:
        await hub.stop()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def handle_health(_request: web.Request) -> web.Response:
        comps = await hub.clients.check_health()
        overall = "ok" if all(v == "ok" for v in comps.values()) else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": comps,
                "uptime_sec": round(time.monotonic() - hub.start_time, 3),
            }
        )

    async def handle_create_job(request: web.Request) -> web.Response:
        if hub.queue.full() or time.monotonic() < hub.clients.broker_congested_until:
            return json_error(
                429,
                "ERR_BACKPRESSURE",
                "hub queue or downstream broker congested",
                headers={"Retry-After": "1"},
            )
        try:
            body = await request.json()
        except Exception:
            return json_error(400, "ERR_INVALID_JSON", "invalid JSON body")
        if not isinstance(body, dict):
            return json_error(400, "ERR_INVALID_BODY", "body must be JSON object")

        sources = body.get("sources")
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
            return json_error(422, "ERR_INVALID_SOURCES", "sources must be a non-empty list of paths")
        for s in sources:
            if not Path(s).exists():
                return json_error(422, "ERR_SOURCE_NOT_FOUND", f"source path not found: {s}")

        mc = body.get("max_concurrency", hub.max_concurrency)
        if isinstance(mc, bool) or not isinstance(mc, int) or not (1 <= mc <= 64):
            return json_error(422, "ERR_INVALID_CONCURRENCY", "max_concurrency must be int in [1, 64]")

        priority = body.get("priority", "normal")
        if priority not in ("low", "normal", "high"):
            return json_error(422, "ERR_INVALID_PRIORITY", "priority must be low, normal, or high")

        tenant_id, err_resp = _resolve_tenant(request, body.get("tenant_id"))
        if err_resp is not None:
            return err_resp
        assert tenant_id is not None

        idem_key = request.headers.get("Idempotency-Key")
        if idem_key:
            existing_idem = hub.store.get_by_idempotency(tenant_id, idem_key)
            if existing_idem:
                if existing_idem["sources"] != sources:
                    return json_error(409, "ERR_IDEMPOTENCY_CONFLICT", "Idempotency-Key conflict with different sources")
                return web.json_response(hub.store.get_job(existing_idem["job_id"]), status=200)

        job_id = body.get("job_id")
        if job_id is not None:
            if not isinstance(job_id, str) or not job_id.strip():
                return json_error(422, "ERR_INVALID_JOB_ID", "job_id must be non-empty string")
            job_id = job_id.strip()
            existing = hub.store.get_job(job_id)
            if existing:
                if existing.get("tenant_id", "default") != tenant_id:
                    return json_error(403, "ERR_FORBIDDEN", "job_id belongs to another tenant")
                if existing["sources"] != sources:
                    return json_error(409, "ERR_JOB_CONFLICT", "job_id already exists with different sources")
                return web.json_response(existing, status=200)
        else:
            job_id = f"job-{uuid.uuid4().hex[:12]}"

        job = hub.store.create_job(job_id, tenant_id, sources, mc, priority, idem_key)
        try:
            hub.enqueue_job_nowait(job_id, priority)
        except asyncio.QueueFull:
            return json_error(
                429,
                "ERR_BACKPRESSURE",
                "hub queue full",
                headers={"Retry-After": "1"},
            )
        return web.json_response(job, status=202)

    async def handle_list_jobs(request: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(request)
        if err_resp is not None:
            return err_resp
        assert tenant_id is not None
        status = request.query.get("status")
        try:
            limit = min(max(int(request.query.get("limit", "100")), 1), 1000)
            offset = max(int(request.query.get("offset", "0")), 0)
        except ValueError:
            return json_error(400, "ERR_INVALID_PAGINATION", "invalid limit or offset")
        total, items = hub.store.list_jobs(tenant_id=tenant_id, status=status, limit=limit, offset=offset)
        return web.json_response({"tenant_id": tenant_id, "total": total, "offset": offset, "limit": limit, "items": items})

    async def handle_get_job(request: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(request)
        if err_resp is not None:
            return err_resp
        assert tenant_id is not None
        job_id = request.match_info["job_id"]
        cached, degraded = await hub.clients.cache_get(f"job:{tenant_id}:{job_id}")
        if cached is not None and isinstance(cached, dict):
            if cached.get("tenant_id", "default") != tenant_id:
                return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")
            cached["degraded_cache"] = degraded
            return web.json_response(cached)
        job = hub.store.get_job(job_id)
        if not job:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id", "default") != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")
        job["degraded_cache"] = degraded
        if not degraded and job["status"] == "completed":
            await hub.clients.cache_put(f"job:{tenant_id}:{job_id}", job, ttl_sec=60)
        return web.json_response(job)

    async def handle_get_summary(request: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(request)
        if err_resp is not None:
            return err_resp
        assert tenant_id is not None
        job_id = request.match_info["job_id"]
        cached, degraded = await hub.clients.cache_get(f"summary:{tenant_id}:{job_id}")
        if cached is not None and isinstance(cached, dict):
            cached["degraded_cache"] = degraded
            return web.json_response(cached)
        job = hub.store.get_job(job_id)
        if not job:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id", "default") != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")
        summary = hub.build_summary(job_id, degraded_cache=degraded)
        if not degraded and job["status"] == "completed":
            await hub.clients.cache_put(f"summary:{tenant_id}:{job_id}", summary, ttl_sec=60)
        return web.json_response(summary)

    async def handle_get_dlq(request: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(request)
        if err_resp is not None:
            return err_resp
        job_id = request.match_info["job_id"]
        job = hub.store.get_job(job_id)
        if not job:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id", "default") != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")
        error_code = request.query.get("error_code")
        stage = request.query.get("stage")
        try:
            limit = min(max(int(request.query.get("limit", "100")), 1), 1000)
            offset = max(int(request.query.get("offset", "0")), 0)
        except ValueError:
            return json_error(400, "ERR_INVALID_PAGINATION", "invalid limit or offset")
        db = hub.get_job_db(job_id)
        total, items = db.query_dlq(error_code=error_code, stage=stage, limit=limit, offset=offset)
        return web.json_response(
            {"job_id": job_id, "total": total, "offset": offset, "limit": limit, "items": items}
        )

    async def handle_replay_dlq(request: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(request)
        if err_resp is not None:
            return err_resp
        job_id = request.match_info["job_id"]
        job = hub.store.get_job(job_id)
        if not job:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id", "default") != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return json_error(400, "ERR_INVALID_BODY", "body must be JSON object")

        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = bool(body.get("dry_run", False))
        override_fixes = body.get("override_fixes") or {}

        db = hub.get_job_db(job_id)
        _, items = db.query_dlq(error_code=error_code, stage=stage, limit=10000, offset=0)
        if dlq_ids is not None:
            id_set = set(dlq_ids)
            items = [it for it in items if it["dlq_id"] in id_set]

        matched = len(items)
        replayed = 0
        resolved = 0
        still_failed = 0
        skipped_already_replayed = 0

        resolved_batch: list[dict[str, Any]] = []
        valid_delta = 0
        dup_delta = 0
        dlq_delta = 0

        for it in items:
            if it["replayed"]:
                skipped_already_replayed += 1
                continue
            replayed += 1
            raw_rec = dict(it["raw_record"] or {})
            if isinstance(override_fixes, dict):
                raw_rec.update(override_fixes)
            cleaned, err_code, _ = clean_record(raw_rec)
            if err_code is not None or cleaned is None:
                still_failed += 1
                if not dry_run:
                    db.conn.execute(
                        "UPDATE dlq SET replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (it["dlq_id"],),
                    )
            else:
                resolved += 1
                if not dry_run:
                    db.conn.execute(
                        "UPDATE dlq SET replayed = 1, replay_attempts = replay_attempts + 1 WHERE dlq_id = ?",
                        (it["dlq_id"],),
                    )
                    dlq_delta -= 1
                    if db.try_insert_event(cleaned["event_id"]):
                        valid_delta += 1
                        db.update_aggregate(cleaned)
                        resolved_batch.append(cleaned)
                    else:
                        dup_delta += 1

        if not dry_run and replayed > 0:
            if resolved_batch:
                await hub._flush_clean_batch(job_id, db, resolved_batch)
            db.commit()
            new_valid = int(job["valid_records"]) + valid_delta
            new_dup = int(job["duplicate_records"]) + dup_delta
            new_dlq = max(0, int(job["dlq_records"]) + dlq_delta)
            hub.store.update_job_stats(
                job_id,
                valid_records=new_valid,
                duplicate_records=new_dup,
                dlq_records=new_dlq,
            )
            summary = hub.build_summary(job_id, degraded_cache=False)
            await hub.clients.put_object(
                f"jobs/{job_id}/summary.json",
                json.dumps(summary, ensure_ascii=False).encode("utf-8"),
                idempotency_key=f"{job_id}:summary:replay:{time.time_ns()}",
            )
            await hub.clients.cache_delete(f"job:{job['tenant_id']}:{job_id}")
            await hub.clients.cache_delete(f"summary:{job['tenant_id']}:{job_id}")

        return web.json_response(
            {
                "job_id": job_id,
                "matched": matched,
                "replayed": replayed,
                "resolved": resolved,
                "still_failed": still_failed,
                "skipped_already_replayed": skipped_already_replayed,
                "dry_run": dry_run,
            }
        )

    async def handle_resume_job(request: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(request)
        if err_resp is not None:
            return err_resp
        job_id = request.match_info["job_id"]
        job = hub.store.get_job(job_id)
        if not job:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id", "default") != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")
        if job["status"] == "completed":
            return web.json_response(job, status=200)
        if job_id not in hub.active_jobs:
            hub.enqueue_job_nowait(job_id, job["priority"])
        return web.json_response(job, status=202)

    async def handle_metrics(_request: web.Request) -> web.Response:
        _, all_jobs = hub.store.list_jobs(limit=1000, offset=0)
        completed = sum(1 for j in all_jobs if j["status"] == "completed")
        failed = sum(1 for j in all_jobs if j["status"] == "failed")
        degraded = (
            hub.clients.broker_status != "ok"
            or hub.clients.cache_status != "ok"
            or hub.clients.objectstore_status != "ok"
        )
        return web.json_response(
            {
                "queue_depth": hub.queue.qsize(),
                "queue_capacity": hub.queue_capacity,
                "active_jobs": len(hub.active_jobs),
                "completed_jobs": completed,
                "failed_jobs": failed,
                "stages": hub.stages,
                "components": {
                    "broker": {"status": hub.clients.broker_status, "errors": hub.clients.broker_errors},
                    "cache": {"status": hub.clients.cache_status, "errors": hub.clients.cache_errors},
                    "objectstore": {
                        "status": hub.clients.objectstore_status,
                        "errors": hub.clients.objectstore_errors,
                    },
                },
                "degraded_mode": degraded,
            }
        )

    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/v1/jobs", handle_create_job)
    app.router.add_get("/api/v1/jobs", handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", handle_get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", handle_get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", handle_replay_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", handle_resume_job)
    app.router.add_get("/api/v1/metrics", handle_metrics)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="StreamForge Hub Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--broker-url", required=True)
    parser.add_argument("--cache-url", required=True)
    parser.add_argument("--objectstore-url", required=True)
    parser.add_argument("--bucket", default="streamforge")
    parser.add_argument("--max-concurrency", type=int, default=4)
    parser.add_argument("--queue-capacity", type=int, default=16)
    args = parser.parse_args()

    clients = ComponentClients(
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
    )
    hub = StreamForgeHub(
        state_dir=Path(args.state_dir),
        clients=clients,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = build_app(hub)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
