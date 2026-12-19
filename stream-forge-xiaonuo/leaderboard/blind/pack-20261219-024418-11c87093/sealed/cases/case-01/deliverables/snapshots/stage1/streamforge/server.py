#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub HTTP 服务。"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time
from typing import Any
import uuid

import aiohttp
from aiohttp import web

from .clients import BrokerClient, CacheClient, ObjectStoreClient
from .pipeline import PipelineEngine, clean_record
from .storage import HubStore, compute_sources_hash, public_job_view

VALID_PRIORITIES = frozenset({"low", "normal", "high"})


def _error_response(status: int, code: str, message: str, *, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _validate_job_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or len(s) > 128:
        return None
    if any(ch in s for ch in ("/", "\\", "\x00")) or ".." in s:
        return None
    return s


def _parse_pagination(request: web.Request) -> tuple[int, int, str | None]:
    raw_limit = request.query.get("limit", "100")
    raw_offset = request.query.get("offset", "0")
    try:
        limit = int(raw_limit)
        offset = int(raw_offset)
    except ValueError:
        return 0, 0, "limit and offset must be integers"
    if limit < 1:
        return 0, 0, "limit must be >= 1"
    if offset < 0:
        return 0, 0, "offset must be >= 0"
    return min(limit, 1000), offset, None


class HubApp:
    """StreamForge Hub 应用容器。"""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.start_monotonic = time.monotonic()
        self.hub_store = HubStore(Path(args.state_dir))
        self.session: aiohttp.ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None
        self.engine: PipelineEngine | None = None
        self._submit_locks: dict[str, asyncio.Lock] = {}

    def _submit_lock(self, key: str) -> asyncio.Lock:
        lock = self._submit_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._submit_locks[key] = lock
        return lock

    async def on_startup(self, _app: web.Application) -> None:
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=32)
        self.session = aiohttp.ClientSession(connector=connector)
        self.broker = BrokerClient(self.args.broker_url, self.session)
        self.cache = CacheClient(self.args.cache_url, self.session)
        self.objectstore = ObjectStoreClient(self.args.objectstore_url, self.session)
        self.engine = PipelineEngine(
            hub_store=self.hub_store,
            broker=self.broker,
            cache=self.cache,
            objectstore=self.objectstore,
            bucket=self.args.bucket,
            max_concurrency=max(1, int(self.args.max_concurrency)),
            queue_capacity=max(1, int(self.args.queue_capacity)),
        )
        await self.engine.start()

    async def on_cleanup(self, _app: web.Application) -> None:
        if self.engine is not None:
            await self.engine.stop()
        if self.session is not None:
            await self.session.close()
        self.hub_store.close()

    async def handle_health(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore
        b_ok, c_ok, o_ok = await asyncio.gather(
            self.broker.health(),
            self.cache.health(),
            self.objectstore.health(),
        )
        components = {
            "broker": "ok" if b_ok else "down",
            "cache": "ok" if c_ok else "down",
            "objectstore": "ok" if o_ok else "down",
        }
        overall = "ok" if (b_ok and c_ok and o_ok) else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": components,
                "uptime_sec": round(time.monotonic() - self.start_monotonic, 3),
            },
            status=200,
        )

    async def handle_create_job(self, request: web.Request) -> web.Response:
        assert self.broker and self.engine
        try:
            body = await request.json()
        except Exception:
            return _error_response(400, "ERR_INVALID_JSON", "request body must be valid JSON")
        if not isinstance(body, dict):
            return _error_response(400, "ERR_INVALID_BODY", "request body must be a JSON object")

        raw_job_id = body.get("job_id")
        explicit_job_id: str | None = None
        if raw_job_id is not None:
            explicit_job_id = _validate_job_id(raw_job_id)
            if explicit_job_id is None:
                return _error_response(400, "ERR_INVALID_JOB_ID", "job_id must be a valid non-empty identifier")

        sources = body.get("sources")
        if not isinstance(sources, list) or len(sources) == 0:
            return _error_response(400, "ERR_INVALID_SOURCES", "sources must be a non-empty list of paths")
        norm_sources: list[str] = []
        for item in sources:
            if not isinstance(item, str) or not item.strip():
                return _error_response(400, "ERR_INVALID_SOURCES", "each source must be a non-empty path string")
            p = Path(item)
            if not p.exists():
                return _error_response(400, "ERR_SOURCE_NOT_FOUND", f"source path does not exist: {item}")
            norm_sources.append(str(p.resolve()))

        raw_mc = body.get("max_concurrency")
        if raw_mc is None:
            max_conc = max(1, min(64, int(self.args.max_concurrency)))
        elif isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or not (1 <= raw_mc <= 64):
            return _error_response(400, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")
        else:
            max_conc = raw_mc

        raw_prio = body.get("priority", "normal")
        if not isinstance(raw_prio, str) or raw_prio not in VALID_PRIORITIES:
            return _error_response(400, "ERR_INVALID_PRIORITY", "priority must be one of: low, normal, high")
        priority = raw_prio

        idem_header = request.headers.get("Idempotency-Key")
        idem_key = idem_header.strip() if idem_header and idem_header.strip() else None
        sources_hash = compute_sources_hash(norm_sources)

        lock_key = idem_key or explicit_job_id or f"__anon__{uuid.uuid4().hex}"
        loop = asyncio.get_running_loop()

        async with self._submit_lock(lock_key):
            # 若同时带 job_id 和 idem_key，也保护 job_id 检查
            def _lookup() -> tuple[str, dict[str, Any] | None]:
                return self.hub_store.lookup_existing_job(
                    job_id=explicit_job_id,
                    idem_key=idem_key,
                    sources_hash=sources_hash,
                )

            state, existing = await loop.run_in_executor(self.engine.executor, _lookup)
            if state == "conflict":
                return _error_response(409, "ERR_IDEMPOTENCY_CONFLICT", "job_id or Idempotency-Key conflicts with different sources")
            if state == "hit" and existing is not None:
                return web.json_response(public_job_view(existing, degraded_cache=False), status=200)

            if self.engine.is_queue_full():
                return _error_response(
                    429,
                    "ERR_QUEUE_FULL",
                    "local job queue is at capacity",
                    headers={"Retry-After": "1"},
                )

            final_job_id = explicit_job_id or f"job-{uuid.uuid4().hex[:12]}"
            b_status, b_info = await self.broker.publish(
                "jobs",
                {
                    "job_id": final_job_id,
                    "sources_count": len(norm_sources),
                    "priority": priority,
                },
                idempotency_key=f"sf:job-submit:{idem_key or final_job_id}",
                max_attempts=3,
                fail_fast_on_429=True,
            )
            if b_status == "backpressure":
                ra = str(max(1, int(b_info)))
                return _error_response(
                    429,
                    "ERR_BROKER_BACKPRESSURE",
                    "downstream broker is rate-limiting new submissions",
                    headers={"Retry-After": ra},
                )
            if b_status != "ok":
                return _error_response(
                    503,
                    "ERR_BROKER_UNAVAILABLE",
                    f"downstream broker unavailable: {b_info}",
                    headers={"Retry-After": "1"},
                )

            def _create() -> tuple[str, dict[str, Any] | None]:
                return self.hub_store.create_job(
                    job_id=final_job_id,
                    sources=norm_sources,
                    sources_hash=sources_hash,
                    max_concurrency=max_conc,
                    priority=priority,
                    idem_key=idem_key,
                )

            c_state, job = await loop.run_in_executor(self.engine.executor, _create)
            if c_state == "conflict":
                return _error_response(409, "ERR_IDEMPOTENCY_CONFLICT", "job_id or Idempotency-Key conflicts with different sources")
            if c_state == "hit" and job is not None:
                return web.json_response(public_job_view(job, degraded_cache=False), status=200)
            assert job is not None
            self.engine.enqueue(final_job_id)
            return web.json_response(public_job_view(job, degraded_cache=False), status=202)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        assert self.engine
        limit, offset, err = _parse_pagination(request)
        if err:
            return _error_response(400, "ERR_INVALID_QUERY", err)
        status_filter = request.query.get("status")
        if status_filter is not None and status_filter not in ("queued", "running", "completed", "failed"):
            return _error_response(400, "ERR_INVALID_QUERY", f"invalid status filter: {status_filter}")
        loop = asyncio.get_running_loop()
        total, items = await loop.run_in_executor(
            self.engine.executor,
            lambda: self.hub_store.list_jobs(status=status_filter, limit=limit, offset=offset),
        )
        return web.json_response(
            {
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": [public_job_view(j, degraded_cache=False) for j in items],
            },
            status=200,
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        assert self.cache and self.engine
        job_id = request.match_info["job_id"]
        cache_key = f"sf:job:{job_id}"
        min_ver = self.hub_store.get_cached_version(job_id)

        cached, hit, degraded = await self.cache.get_versioned(cache_key, min_version=min_ver)
        if hit and isinstance(cached, dict):
            resp = dict(cached)
            resp["degraded_cache"] = False
            return web.json_response(resp, status=200)

        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(self.engine.executor, self.hub_store.get_job, job_id)
        if job is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")

        view = public_job_view(job, degraded_cache=degraded)
        if not degraded:
            ok_put = await self.cache.put_versioned(
                cache_key,
                int(job["_state_version"]),
                public_job_view(job, degraded_cache=False),
                ttl_sec=60,
            )
            if not ok_put:
                view["degraded_cache"] = True
        return web.json_response(view, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        assert self.cache and self.engine
        job_id = request.match_info["job_id"]
        cache_key = f"sf:summary:{job_id}"
        min_ver = self.hub_store.get_cached_version(job_id)

        cached, hit, degraded = await self.cache.get_versioned(cache_key, min_version=min_ver)
        if hit and isinstance(cached, dict):
            resp = dict(cached)
            resp["degraded_cache"] = False
            return web.json_response(resp, status=200)

        loop = asyncio.get_running_loop()

        def _load() -> tuple[dict[str, Any] | None, int]:
            job = self.hub_store.get_job(job_id)
            if job is None:
                return None, 0
            js = self.engine.get_job_store(job_id)
            summary = js.build_summary(job["status"], degraded_cache=False)
            return summary, int(job["_state_version"])

        summary, ver = await loop.run_in_executor(self.engine.executor, _load)
        if summary is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")

        out = dict(summary)
        out["degraded_cache"] = degraded
        if not degraded:
            ok_put = await self.cache.put_versioned(cache_key, ver, summary, ttl_sec=60)
            if not ok_put:
                out["degraded_cache"] = True
        return web.json_response(out, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        assert self.engine
        job_id = request.match_info["job_id"]
        limit, offset, err = _parse_pagination(request)
        if err:
            return _error_response(400, "ERR_INVALID_QUERY", err)
        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None

        loop = asyncio.get_running_loop()

        def _query() -> tuple[bool, int, list[dict[str, Any]]]:
            if self.hub_store.get_job(job_id) is None:
                return False, 0, []
            js = self.engine.get_job_store(job_id)
            total, items = js.query_dlq(error_code=error_code, stage=stage, limit=limit, offset=offset)
            return True, total, items

        exists, total, items = await loop.run_in_executor(self.engine.executor, _query)
        if not exists:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        return web.json_response(
            {
                "job_id": job_id,
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": items,
            },
            status=200,
        )

    async def handle_dlq_replay(self, request: web.Request) -> web.Response:
        assert self.engine
        job_id = request.match_info["job_id"]
        raw_text = await request.text()
        if not raw_text.strip():
            body: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw_text)
            except Exception:
                return _error_response(400, "ERR_INVALID_JSON", "request body must be valid JSON")
            if not isinstance(parsed, dict):
                return _error_response(400, "ERR_INVALID_BODY", "request body must be a JSON object")
            body = parsed

        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = body.get("dry_run", False)
        override_fixes = body.get("override_fixes")

        if error_code is not None and not isinstance(error_code, str):
            return _error_response(400, "ERR_INVALID_BODY", "error_code must be a string")
        if stage is not None and not isinstance(stage, str):
            return _error_response(400, "ERR_INVALID_BODY", "stage must be a string")
        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return _error_response(400, "ERR_INVALID_BODY", "dlq_ids must be a list of strings")
        if not isinstance(dry_run, bool):
            return _error_response(400, "ERR_INVALID_BODY", "dry_run must be a boolean")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return _error_response(400, "ERR_INVALID_BODY", "override_fixes must be a JSON object")

        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(self.engine.executor, self.hub_store.get_job, job_id)
        if job is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")

        async with self.engine.job_lock(job_id):
            js = self.engine.get_job_store(job_id)

            def _do_replay() -> tuple[dict[str, Any], dict[str, int] | None, int | None, int, str]:
                res, counters, shard_seq = js.replay_dlq(
                    clean_fn=clean_record,
                    error_code=error_code,
                    stage=stage,
                    dlq_ids=dlq_ids,
                    dry_run=dry_run,
                    override_fixes=override_fixes,
                )
                cur_job = self.hub_store.get_job(job_id)
                cur_status = cur_job["status"] if cur_job is not None else "completed"
                new_ver = 0
                if not dry_run and counters is not None:
                    need_dirty = bool(shard_seq is not None or res.get("resolved", 0) > 0)
                    new_ver = self.hub_store.sync_job_counters(
                        job_id,
                        counters,
                        summary_dirty=need_dirty if need_dirty else None,
                    )
                return res, counters, shard_seq, new_ver, cur_status

            result, counters, shard_seq, new_ver, cur_status = await loop.run_in_executor(self.engine.executor, _do_replay)

            if not dry_run and new_ver > 0:
                await self.engine._invalidate_job_caches(job_id, new_ver)

            if not dry_run and (shard_seq is not None or result.get("resolved", 0) > 0):
                ok_s, err_s = await self.engine.flush_pending_shards(job_id, max_attempts_per_shard=8)
                if not ok_s:
                    return _error_response(503, "ERR_OBJECTSTORE_UNAVAILABLE", err_s, headers={"Retry-After": "1"})
                ok_sum, err_sum, _sum = await self.engine.upload_summary(job_id, cur_status)
                if not ok_sum:
                    return _error_response(503, "ERR_OBJECTSTORE_UNAVAILABLE", err_sum, headers={"Retry-After": "1"})

        return web.json_response(result, status=200)

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        assert self.engine
        job_id = request.match_info["job_id"]
        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(self.engine.executor, self.hub_store.get_job, job_id)
        if job is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if job["status"] == "completed":
            if job.get("_summary_dirty"):
                await self.engine._flush_dirty_job_artifacts(job_id)
            return web.json_response(public_job_view(job, degraded_cache=False), status=200)
        if job["status"] == "failed":
            ver = await loop.run_in_executor(self.engine.executor, lambda: self.hub_store.update_job_status(job_id, "queued"))
            await self.engine._invalidate_job_caches(job_id, ver)
            job = await loop.run_in_executor(self.engine.executor, self.hub_store.get_job, job_id)
        self.engine.enqueue(job_id)
        assert job is not None
        return web.json_response(public_job_view(job, degraded_cache=False), status=202)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore and self.engine
        loop = asyncio.get_running_loop()
        counts = await loop.run_in_executor(self.engine.executor, self.hub_store.count_jobs_by_status)
        cache_status = "down" if self.cache.is_circuit_open() else self.cache.status
        components = {
            "broker": {"status": self.broker.status, "errors": self.broker.errors},
            "cache": {"status": cache_status, "errors": self.cache.errors},
            "objectstore": {"status": self.objectstore.status, "errors": self.objectstore.errors},
        }
        degraded_mode = any(v["status"] != "ok" for v in components.values())
        return web.json_response(
            {
                "queue_depth": self.engine.queue_depth(),
                "queue_capacity": self.engine.queue_capacity,
                "active_jobs": self.engine.active_jobs_count(),
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.engine.stage_metrics.snapshot(),
                "components": components,
                "degraded_mode": degraded_mode,
            },
            status=200,
        )


def build_app(args: argparse.Namespace) -> web.Application:
    hub = HubApp(args)
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app["hub"] = hub
    app.on_startup.append(hub.on_startup)
    app.on_cleanup.append(hub.on_cleanup)
    app.router.add_get("/health", hub.handle_health)
    app.router.add_post("/api/v1/jobs", hub.handle_create_job)
    app.router.add_get("/api/v1/jobs", hub.handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", hub.handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", hub.handle_get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", hub.handle_get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", hub.handle_dlq_replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", hub.handle_resume_job)
    app.router.add_get("/api/v1/metrics", hub.handle_metrics)
    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="StreamForge Hub Server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--broker-url", required=True)
    ap.add_argument("--cache-url", required=True)
    ap.add_argument("--objectstore-url", required=True)
    ap.add_argument("--bucket", default="streamforge")
    ap.add_argument("--max-concurrency", type=int, default=4)
    ap.add_argument("--queue-capacity", type=int, default=16)
    args = ap.parse_args()

    app = build_app(args)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
