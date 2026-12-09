#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""aiohttp service, downstream adapters and restartable job coordinator."""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import itertools
import json
import os
from pathlib import Path
import random
import re
import time
from typing import Any
from urllib.parse import quote
import uuid

import aiohttp
from aiohttp import web

from .pipeline import Aggregate, DurableStore, clean_pending, ingest_job, utc_now

_JOB_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_TENANT_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STATUSES = {"queued", "running", "completed", "failed"}


class DownstreamError(RuntimeError):
    def __init__(self, message: str, *, component: str = "", retry_after: int | None = None):
        super().__init__(message)
        self.component = component
        self.retry_after = retry_after


class Components:
    def __init__(self, broker_url: str, cache_url: str, objectstore_url: str, bucket: str):
        self.broker_url = broker_url.rstrip("/")
        self.cache_url = cache_url.rstrip("/")
        self.objectstore_url = objectstore_url.rstrip("/")
        self.bucket = bucket
        self._session: aiohttp.ClientSession | None = None
        self.errors = defaultdict(int)
        self.status = {"broker": "ok", "cache": "ok", "objectstore": "ok"}
        self.congested_until = 0.0
        self.retry_after = 1

    @property
    def session(self) -> aiohttp.ClientSession:
        # create_app is called before web.run_app installs its event loop.
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    @staticmethod
    def _retry_after(response: aiohttp.ClientResponse) -> int:
        try:
            return max(1, min(60, int(response.headers.get("Retry-After", "1"))))
        except (TypeError, ValueError):
            return 1

    async def health_one(self, name: str) -> str:
        base = getattr(self, f"{name}_url")
        timeout = 0.3 if name == "cache" else 0.8
        try:
            async with self.session.get(base + "/health", timeout=aiohttp.ClientTimeout(total=timeout)) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
            self.status[name] = "ok"
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
            self.status[name] = "down"
            self.errors[name] += 1
        return self.status[name]

    async def health(self) -> dict[str, str]:
        values = await asyncio.gather(*(self.health_one(name) for name in ("broker", "cache", "objectstore")))
        return dict(zip(("broker", "cache", "objectstore"), values))

    async def cache_get(self, key: str) -> tuple[Any | None, bool]:
        """Return value and degraded flag; misses are healthy and fall through to SQLite."""
        try:
            async with self.session.get(self.cache_url + "/kv/" + quote(key, safe=""),
                                        timeout=aiohttp.ClientTimeout(total=0.3)) as response:
                if response.status == 404:
                    self.status["cache"] = "ok"
                    return None, False
                if response.status != 200:
                    raise RuntimeError(f"cache HTTP {response.status}")
                body = await response.json()
                self.status["cache"] = "ok"
                return body.get("value"), False
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError):
            self.status["cache"] = "down"
            self.errors["cache"] += 1
            return None, True

    async def cache_put(self, key: str, value: Any) -> bool:
        try:
            async with self.session.put(self.cache_url + "/kv/" + quote(key, safe=""), json={"value": value, "ttl_sec": 2},
                                        timeout=aiohttp.ClientTimeout(total=0.3)) as response:
                if response.status != 200:
                    raise RuntimeError(f"cache HTTP {response.status}")
            self.status["cache"] = "ok"
            return False
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
            self.status["cache"] = "down"
            self.errors["cache"] += 1
            return True

    async def broker_publish(self, topic: str, payload: dict, idem_key: str) -> None:
        url = self.broker_url + "/topics/" + quote(topic, safe="") + "/publish"
        for attempt in range(6):
            try:
                async with self.session.post(url, json={"payload": payload}, headers={"Idempotency-Key": idem_key},
                                             timeout=aiohttp.ClientTimeout(total=2.0)) as response:
                    if response.status in (200, 201):
                        self.status["broker"] = "ok"
                        return
                    if response.status in (429, 500, 502, 503, 504):
                        delay = self._retry_after(response)
                        if response.status == 429:
                            self.congested_until = max(self.congested_until, time.monotonic() + delay)
                            self.retry_after = delay
                        raise DownstreamError(f"broker HTTP {response.status}", component="broker", retry_after=delay)
                    body = await response.text()
                    raise RuntimeError(f"broker permanent HTTP {response.status}: {body[:200]}")
            except DownstreamError as exc:
                self.errors["broker"] += 1
                if attempt == 5:
                    raise
                await asyncio.sleep(min(3.0, (exc.retry_after or 1) if exc.retry_after else 0.1 * 2 ** attempt) + random.random() * 0.05)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.errors["broker"] += 1
                self.status["broker"] = "down"
                if attempt == 5:
                    raise DownstreamError(f"broker unavailable: {exc}", component="broker") from exc
                await asyncio.sleep(min(2.0, 0.1 * 2 ** attempt) + random.random() * 0.05)
        raise DownstreamError("broker publish exhausted", component="broker")

    async def _object_equal(self, key: str, content: bytes) -> bool:
        url = self.objectstore_url + "/buckets/" + quote(self.bucket, safe="") + "/objects/" + quote(key, safe="/")
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=1.0)) as response:
                if response.status != 200:
                    return False
                existing = await response.read()
                return existing == content
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def put_object(self, key: str, content: bytes) -> None:
        """Retry idempotently; after an unknown acknowledgement verify actual content."""
        url = self.objectstore_url + "/buckets/" + quote(self.bucket, safe="") + "/objects/" + quote(key, safe="/")
        digest = hashlib.sha256(content).hexdigest()
        idem_key = f"streamforge:{key}:{digest}"
        for attempt in range(7):
            try:
                async with self.session.put(url, data=content, headers={"Idempotency-Key": idem_key},
                                            timeout=aiohttp.ClientTimeout(total=5.0)) as response:
                    if response.status == 200:
                        self.status["objectstore"] = "ok"
                        return
                    if response.status not in (408, 409, 429, 500, 502, 503, 504):
                        body = await response.text()
                        raise RuntimeError(f"objectstore permanent HTTP {response.status}: {body[:200]}")
                    delay = self._retry_after(response) if response.status == 429 else min(2.0, 0.1 * 2 ** attempt)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.errors["objectstore"] += 1
                if await self._object_equal(key, content):
                    self.status["objectstore"] = "ok"
                    return
                delay = min(2.0, 0.1 * 2 ** attempt)
                if attempt == 6:
                    raise DownstreamError(f"objectstore unavailable: {exc}", component="objectstore") from exc
            else:
                self.errors["objectstore"] += 1
                if await self._object_equal(key, content):
                    return
                if attempt == 6:
                    raise DownstreamError(f"objectstore write failed for {key}", component="objectstore", retry_after=delay)
            await asyncio.sleep(delay + random.random() * 0.05)
        raise DownstreamError("objectstore retries exhausted", component="objectstore")


def _cache_version(job: dict | None, summary: dict | None) -> str:
    payload = json.dumps({"job": job, "summary": summary}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


class JobManager:
    def __init__(self, store: DurableStore, components: Components, max_concurrency: int, queue_capacity: int):
        self.store = store
        self.components = components
        self.max_concurrency = max_concurrency
        self.queue_capacity = queue_capacity
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.tasks: dict[str, asyncio.Task] = {}
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self.dispatcher: asyncio.Task | None = None
        self.scheduled: set[str] = set()
        self.sequence = itertools.count()
        self.replay_locks = defaultdict(asyncio.Lock)
        self.cache_locks = defaultdict(asyncio.Lock)
        self.cache_dirty: set[str] = set()
        self.stage_inflight = {name: 0 for name in ("ingest", "parse", "clean_dedup", "aggregate_sink")}
        self.stage_processed = {name: 0 for name in self.stage_inflight}

    def active_count(self) -> int:
        return len(self.scheduled)

    def start(self) -> None:
        if self.dispatcher is None or self.dispatcher.done():
            self.dispatcher = asyncio.create_task(self._dispatch(), name="streamforge-priority-dispatcher")

    def schedule(self, job_id: str) -> None:
        task = self.tasks.get(job_id)
        if job_id in self.scheduled or (task is not None and not task.done()):
            return
        job = self.store.find_job(job_id)
        if not job or job["status"] in ("completed", "failed"):
            return
        rank = {"high": 0, "normal": 1, "low": 2}.get(job.get("priority", "normal"), 1)
        self.scheduled.add(job_id)
        self.queue.put_nowait((rank, next(self.sequence), job_id))

    def recover(self) -> None:
        for job in self.store.recoverable_jobs():
            self.schedule(job["job_id"])

    async def _dispatch(self) -> None:
        while True:
            _rank, _sequence, job_id = await self.queue.get()
            await self.semaphore.acquire()
            job = self.store.find_job(job_id)
            if not job or job["status"] in ("completed", "failed"):
                self.scheduled.discard(job_id)
                self.semaphore.release()
                continue
            task = asyncio.create_task(self._run(job_id), name=f"streamforge-{job_id}")
            self.tasks[job_id] = task
            task.add_done_callback(lambda _task, jid=job_id: (
                self.scheduled.discard(jid), self.semaphore.release()
            ))

    async def shutdown(self) -> None:
        if self.dispatcher is not None:
            self.dispatcher.cancel()
            with suppress(asyncio.CancelledError):
                await self.dispatcher
        tasks = [task for task in self.tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self.scheduled.clear()

    async def _run(self, job_id: str) -> None:
        # Sink rebuilds and DLQ replay share one per-job critical section.
        async with self.replay_locks[job_id]:
            job = self.store.find_job(job_id)
            if not job or job["status"] in ("completed", "failed"):
                return
            for attempt in range(8):
                try:
                    self.store.set_status(job_id, "running")
                    if not self.store.is_ingest_complete(job_id):
                        self.stage_inflight["ingest"] += 1
                        self.stage_inflight["parse"] += 1
                        try:
                            await asyncio.to_thread(ingest_job, self.store, job_id, job["sources"])
                        finally:
                            self.stage_inflight["ingest"] -= 1
                            self.stage_inflight["parse"] -= 1
                        self.stage_processed["ingest"] += 1
                        self.stage_processed["parse"] += 1
                    self.stage_inflight["clean_dedup"] += 1
                    try:
                        await asyncio.to_thread(clean_pending, self.store, job_id)
                    finally:
                        self.stage_inflight["clean_dedup"] -= 1
                    self.stage_processed["clean_dedup"] += 1
                    await self._sink(job_id)
                    await self._publish_dlq(job_id)
                    self.store.set_status(job_id, "completed")
                    await self._refresh_cache(job_id)
                    return
                except asyncio.CancelledError:
                    # SQLite batches already committed remain recoverable on restart.
                    raise
                except Exception as exc:
                    self.store.set_status(job_id, "running", str(exc)[:500])
                    if attempt == 7:
                        self.store.set_status(job_id, "failed", str(exc)[:500])
                        return
                    await asyncio.sleep(min(3.0, 0.15 * 2 ** attempt) + random.random() * 0.05)

    async def _sink(self, job_id: str) -> None:
        self.stage_inflight["aggregate_sink"] += 1
        try:
            after = -1
            part_number = 0
            lines: list[str] = []
            aggregates: dict[str, Aggregate] = {}
            while True:
                rows = await asyncio.to_thread(self.store.valid_rows, job_id, after, 1000)
                if not rows:
                    break
                for row in rows:
                    after = row["ordinal"]
                    record = row["clean"]
                    lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
                    key = record["device_id"] + "::" + record["metric"]
                    if key not in aggregates:
                        aggregates[key] = Aggregate(record)
                    aggregates[key].add(record["value"])
                    if len(lines) >= 1000:
                        part_number += 1
                        await self._put_part(job_id, part_number, lines)
                        lines.clear()
                # Rows are capped at 1000, but leave a flush here for future batch changes.
            if lines:
                part_number += 1
                await self._put_part(job_id, part_number, lines)
            aggregate_dict = {key: value.as_dict() for key, value in sorted(aggregates.items())}
            self.store.save_summary(job_id, aggregates=aggregate_dict)
            summary = self.store.summary(job_id)
            summary["status"] = "completed"
            summary["degraded_cache"] = False
            content = json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            await self.components.put_object(f"jobs/{job_id}/summary.json", content)
            self.stage_processed["aggregate_sink"] += 1
        finally:
            self.stage_inflight["aggregate_sink"] -= 1

    async def _put_part(self, job_id: str, part_number: int, lines: list[str]) -> None:
        content = ("\n".join(lines) + "\n").encode("utf-8")
        await self.components.put_object(f"jobs/{job_id}/clean/part-{part_number:05d}.ndjson", content)

    async def _publish_dlq(self, job_id: str) -> None:
        after = -1
        while True:
            rows = await asyncio.to_thread(self.store.dlq_by_ordinal, job_id, after, 500)
            if not rows:
                return
            for item in rows:
                after = item["ordinal"]
                item = dict(item)
                item.pop("ordinal", None)
                await self.components.broker_publish(f"dlq:{job_id}", item, f"dlq:{job_id}:{item['dlq_id']}")

    async def _refresh_cache(self, job_id: str) -> None:
        async with self.cache_locks[job_id]:
            job = self.store.find_job(job_id)
            summary = self.store.summary(job_id)
            tenant = job["tenant_id"] if job else "default"
            version = _cache_version(job, summary)
            for kind, value in (("job", job), ("summary", summary)):
                if value is None:
                    continue
                value["degraded_cache"] = False
                prefix = f"tenant:{tenant}:{kind}:{job_id}"
                degraded = await self.components.cache_put(f"{prefix}:v:{version}", value)
                pointer_degraded = False
                if not degraded:
                    # Pointer is updated after immutable versioned data; an old reader
                    # can only repopulate an old version, never overwrite newer data.
                    pointer_degraded = await self.components.cache_put(f"{prefix}:ptr", {"version": version})
                if degraded or pointer_degraded:
                    self.cache_dirty.add(prefix)
                else:
                    self.cache_dirty.discard(prefix)

    async def replay(self, job_id: str, body: dict) -> dict:
        async with self.replay_locks[job_id]:
            result = await asyncio.to_thread(
                self.store.replay, job_id, body.get("error_code"), body.get("stage"),
                body.get("dlq_ids"), body.get("override_fixes") or {}, bool(body.get("dry_run", False)),
            )
            if not body.get("dry_run") and result["resolved"]:
                # Rebuild deterministic parts and aggregates while holding the same lock.
                await self._sink(job_id)
                await self._refresh_cache(job_id)
            return result


def _error(code: str, message: str, status: int = 400, headers: dict | None = None) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status, headers=headers)


async def _json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, aiohttp.ContentTypeError, ValueError) as exc:
        raise web.HTTPBadRequest(text=json.dumps({"error": {"code": "ERR_INVALID_JSON", "message": "request body must be a JSON object"}}),
                                 content_type="application/json") from exc
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": {"code": "ERR_INVALID_JSON", "message": "request body must be a JSON object"}}),
                                 content_type="application/json")
    return body


def _request_tenant(request: web.Request, body: dict | None = None) -> str:
    header_tenant = request.headers.get("X-Tenant-ID")
    body_tenant = body.get("tenant_id") if body else None
    if header_tenant is not None and body_tenant is not None and header_tenant != body_tenant:
        raise web.HTTPUnprocessableEntity(text=json.dumps({"error": {"code": "ERR_TENANT_MISMATCH", "message": "header and body tenant_id differ"}}), content_type="application/json")
    tenant = header_tenant if header_tenant is not None else (body_tenant if body_tenant is not None else "default")
    if not isinstance(tenant, str) or not _TENANT_ID.fullmatch(tenant):
        raise web.HTTPUnprocessableEntity(text=json.dumps({"error": {"code": "ERR_INVALID_TENANT", "message": "tenant_id must match [A-Za-z0-9._-]{1,64}"}}), content_type="application/json")
    return tenant


def _same_tenant(job: dict | None, tenant: str) -> bool:
    return bool(job and job.get("tenant_id", "default") == tenant)


def _pagination(request: web.Request) -> tuple[int, int]:
    try:
        limit = int(request.query.get("limit", "100"))
        offset = int(request.query.get("offset", "0"))
        if not 1 <= limit <= 1000 or offset < 0:
            raise ValueError
        return limit, offset
    except ValueError as exc:
        raise web.HTTPBadRequest(text=json.dumps({"error": {"code": "ERR_INVALID_PAGINATION", "message": "limit must be 1..1000 and offset >= 0"}}),
                                 content_type="application/json") from exc


def create_app(args: argparse.Namespace) -> web.Application:
    store = DurableStore(args.state_dir)
    components = Components(args.broker_url, args.cache_url, args.objectstore_url, args.bucket)
    manager = JobManager(store, components, args.max_concurrency, args.queue_capacity)
    app = web.Application()
    app["store"] = store
    app["components"] = components
    app["manager"] = manager
    app["started"] = time.monotonic()

    @web.middleware
    async def structured_errors(request: web.Request, handler):
        try:
            return await handler(request)
        except web.HTTPException as exc:
            if exc.content_type == "application/json":
                return exc
            return _error(f"ERR_HTTP_{exc.status}", exc.reason, exc.status, dict(exc.headers or {}))
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            return _error("ERR_INTERNAL", str(exc)[:300], 500)

    app.middlewares.append(structured_errors)

    async def health(request: web.Request) -> web.Response:
        statuses = await components.health()
        degraded = any(statuses[name] != "ok" for name in statuses)
        return web.json_response({"status": "degraded" if degraded else "ok", "components": statuses,
                                  "uptime_sec": round(time.monotonic() - app["started"], 3)})

    async def submit(request: web.Request) -> web.Response:
        body = await _json_body(request)
        tenant = _request_tenant(request, body)
        requested_job_id = body.get("job_id")
        job_id = f"job-{uuid.uuid4().hex[:16]}" if requested_job_id is None else requested_job_id
        sources = body.get("sources")
        max_concurrency = body.get("max_concurrency", 4)
        priority = body.get("priority", "normal")
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            return _error("ERR_INVALID_JOB_ID", "job_id must match [A-Za-z0-9_.-]{1,128}", 422)
        if not isinstance(sources, list) or not sources or any(not isinstance(p, str) or not p.strip() for p in sources):
            return _error("ERR_INVALID_SOURCES", "sources must be a non-empty array of paths", 422)
        if any(not Path(p).exists() for p in sources):
            return _error("ERR_SOURCE_NOT_FOUND", "every source path must exist", 422)
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or not 1 <= max_concurrency <= 64:
            return _error("ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in 1..64", 422)
        if not isinstance(priority, str) or priority not in ("low", "normal", "high"):
            return _error("ERR_INVALID_PRIORITY", "priority must be low, normal or high", 422)
        idem_key = request.headers.get("Idempotency-Key")
        fingerprint = store.fingerprint(sources)
        existing = store.find_job(job_id)
        if existing and not _same_tenant(existing, tenant):
            return _error("ERR_JOB_ID_CONFLICT", "job_id is already in use", 409)
        by_key = store.find_idempotent(idem_key, tenant) if idem_key else None
        candidate = existing or by_key
        if candidate:
            candidate_fingerprint = store.fingerprint(candidate["sources"])
            if candidate_fingerprint != fingerprint or (existing and by_key and existing["job_id"] != by_key["job_id"]):
                return _error("ERR_IDEMPOTENCY_CONFLICT", "job_id or Idempotency-Key was already used with different sources", 409)
            return web.json_response(candidate, status=200)
        if manager.active_count() >= manager.queue_capacity or time.monotonic() < components.congested_until:
            delay = max(1, components.retry_after)
            return _error("ERR_BACKPRESSURE", "job queue or downstream broker is congested", 429, {"Retry-After": str(delay)})
        try:
            store.create_job(job_id, tenant, sources, max_concurrency, priority, idem_key)
        except Exception:
            # A concurrent duplicate is resolved by reading the durable winner.
            winner = store.find_job(job_id) or (store.find_idempotent(idem_key, tenant) if idem_key else None)
            if winner and _same_tenant(winner, tenant) and store.fingerprint(winner["sources"]) == fingerprint:
                return web.json_response(winner, status=200)
            return _error("ERR_IDEMPOTENCY_CONFLICT", "concurrent job submission conflict", 409)
        manager.schedule(job_id)
        return web.json_response(store.find_job(job_id), status=202)

    async def list_jobs(request: web.Request) -> web.Response:
        limit, offset = _pagination(request)
        status = request.query.get("status")
        if status and status not in _STATUSES:
            return _error("ERR_INVALID_STATUS", "unknown job status", 422)
        tenant = _request_tenant(request)
        total, items = store.list_jobs(status, limit, offset, tenant)
        return web.json_response({"tenant_id": tenant, "total": total, "offset": offset, "limit": limit, "items": items})

    async def cached_job_payload(job_id: str, tenant: str, want_summary: bool) -> tuple[dict | None, bool]:
        async with manager.cache_locks[job_id]:
            kind = "summary" if want_summary else "job"
            prefix = f"tenant:{tenant}:{kind}:{job_id}"
            pointer, degraded = await components.cache_get(f"{prefix}:ptr")
            if prefix in manager.cache_dirty:
                pointer = None  # Never resurrect a pre-outage pointer after recovery.
            if not degraded and isinstance(pointer, dict) and isinstance(pointer.get("version"), str):
                cached, degraded = await components.cache_get(f"{prefix}:v:{pointer['version']}")
                if isinstance(cached, dict) and cached.get("tenant_id", "default") == tenant:
                    cached = dict(cached)
                    cached["degraded_cache"] = False
                    return cached, False
            value = store.summary(job_id) if want_summary else store.find_job(job_id)
            if value is None:
                return None, degraded
            value["degraded_cache"] = degraded
            if degraded:
                return value, True
            job = store.find_job(job_id) if want_summary else value
            related_summary = value if want_summary else store.summary(job_id)
            version = _cache_version(job, related_summary)
            data_degraded = await components.cache_put(f"{prefix}:v:{version}", {**value, "degraded_cache": False})
            pointer_degraded = False if data_degraded else await components.cache_put(f"{prefix}:ptr", {"version": version})
            value["degraded_cache"] = data_degraded or pointer_degraded
            if value["degraded_cache"]:
                manager.cache_dirty.add(prefix)
            else:
                manager.cache_dirty.discard(prefix)
            return value, value["degraded_cache"]

    async def get_job(request: web.Request) -> web.Response:
        tenant = _request_tenant(request)
        job_id = request.match_info["job_id"]
        if not _same_tenant(store.find_job(job_id), tenant):
            return _error("ERR_JOB_NOT_FOUND", "job not found", 404)
        job, _ = await cached_job_payload(job_id, tenant, False)
        return web.json_response(job) if job else _error("ERR_JOB_NOT_FOUND", "job not found", 404)

    async def get_summary(request: web.Request) -> web.Response:
        tenant = _request_tenant(request)
        job_id = request.match_info["job_id"]
        if not _same_tenant(store.find_job(job_id), tenant):
            return _error("ERR_JOB_NOT_FOUND", "job not found", 404)
        summary, _ = await cached_job_payload(job_id, tenant, True)
        return web.json_response(summary) if summary else _error("ERR_JOB_NOT_FOUND", "job not found", 404)

    async def get_dlq(request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        if not _same_tenant(store.find_job(job_id), _request_tenant(request)):
            return _error("ERR_JOB_NOT_FOUND", "job not found", 404)
        limit, offset = _pagination(request)
        stage = request.query.get("stage")
        if stage is not None and stage not in ("parse", "clean"):
            return _error("ERR_INVALID_STAGE", "stage must be parse or clean", 422)
        total, rows = store.dlq_rows(job_id, request.query.get("error_code"), stage, limit, offset)
        for row in rows:
            row.pop("ordinal", None)
        return web.json_response({"job_id": job_id, "total": total, "offset": offset, "limit": limit, "items": rows})

    async def replay(request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        if not _same_tenant(store.find_job(job_id), _request_tenant(request)):
            return _error("ERR_JOB_NOT_FOUND", "job not found", 404)
        body = await _json_body(request)
        if body.get("error_code") is not None and not isinstance(body["error_code"], str):
            return _error("ERR_INVALID_ERROR_CODE", "error_code must be a string", 422)
        if body.get("stage") is not None and body["stage"] not in ("parse", "clean"):
            return _error("ERR_INVALID_STAGE", "stage must be parse or clean", 422)
        if body.get("dlq_ids") is not None and (not isinstance(body["dlq_ids"], list) or any(not isinstance(x, str) for x in body["dlq_ids"])):
            return _error("ERR_INVALID_DLQ_IDS", "dlq_ids must be an array of strings", 422)
        if not isinstance(body.get("dry_run", False), bool):
            return _error("ERR_INVALID_DRY_RUN", "dry_run must be boolean", 422)
        fixes = body.get("override_fixes", {})
        if not isinstance(fixes, dict):
            return _error("ERR_INVALID_FIXES", "override_fixes must be an object", 422)
        result = await manager.replay(job_id, body)
        return web.json_response(result)

    async def resume(request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        job = store.find_job(job_id)
        if not _same_tenant(job, _request_tenant(request)):
            return _error("ERR_JOB_NOT_FOUND", "job not found", 404)
        if job["status"] == "completed":
            return web.json_response(job, status=200)
        store.set_status(job_id, "queued")
        manager.schedule(job_id)
        return web.json_response(store.find_job(job_id), status=202)

    async def metrics(request: web.Request) -> web.Response:
        _total, jobs = store.list_jobs(None, 1000, 0, None)
        statuses = defaultdict(int)
        for job in jobs:
            statuses[job["status"]] += 1
        return web.json_response({
            "queue_depth": manager.active_count(), "queue_capacity": manager.queue_capacity,
            "active_jobs": sum(1 for job in jobs if job["status"] == "running"),
            "completed_jobs": statuses["completed"], "failed_jobs": statuses["failed"],
            "stages": {name: {"processed": manager.stage_processed[name], "inflight": manager.stage_inflight[name]} for name in manager.stage_inflight},
            "components": {name: {"status": components.status[name], "errors": components.errors[name]} for name in ("broker", "cache", "objectstore")},
            "degraded_mode": components.status["cache"] == "down" or time.monotonic() < components.congested_until,
        })

    app.router.add_get("/health", health)
    app.router.add_post("/api/v1/jobs", submit)
    app.router.add_get("/api/v1/jobs", list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", resume)
    app.router.add_get("/api/v1/metrics", metrics)

    async def on_startup(app: web.Application) -> None:
        manager.start()
        manager.recover()

    async def on_cleanup(app: web.Application) -> None:
        await manager.shutdown()
        await components.close()
        store.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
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
    if not 1 <= args.max_concurrency <= 64 or args.queue_capacity < 1:
        ap.error("max-concurrency must be 1..64 and queue-capacity must be positive")
    web.run_app(create_app(args), host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
