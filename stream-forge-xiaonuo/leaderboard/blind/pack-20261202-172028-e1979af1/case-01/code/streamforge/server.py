#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口（Stage 2）。

在 Stage 1 基础上增量支持：SFB2 多租户、严格租户隔离、优先级抢占调度、
老库在线无损升级（挂载 Stage 1 state_dir 自动迁移并接管在途作业）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

from .components import (BrokerClient, CacheClient, DownstreamThrottled,
                         DownstreamUnavailable, ObjectStoreClient)
from .pipeline import Engine
from .store import StateStore, now_iso

_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}


def _valid_tenant(v: Any) -> str | None:
    if isinstance(v, str) and _TENANT_RE.fullmatch(v):
        return v
    return None


def _err(status: int, code: str, message: str, headers: dict | None = None) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status,
                             headers=headers or {})


def _tenant_of(request: web.Request) -> tuple[str | None, web.Response | None]:
    """从 X-Tenant-ID 解析调用方租户；缺省 default，非法则返回错误响应。"""
    h = request.headers.get("X-Tenant-ID")
    if h is None:
        return "default", None
    if not _valid_tenant(h):
        return None, _err(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID header")
    return h, None


class AppState:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.bucket = cfg["bucket"]
        self.queue_capacity = int(cfg["queue_capacity"])
        self.max_concurrency = int(cfg["max_concurrency"])
        self.started = time.monotonic()
        self.store: StateStore | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None
        self.engine: Engine | None = None
        self.session = None
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._counter = 0
        self._scheduled: set[str] = set()
        self._running: set[str] = set()
        self._workers: list[asyncio.Task] = []
        self._pressure_until = 0.0

    def on_pressure(self, retry_after: float) -> None:
        self._pressure_until = max(self._pressure_until, time.monotonic() + max(0.1, retry_after))

    def pressure_active(self) -> float:
        rem = self._pressure_until - time.monotonic()
        return rem if rem > 0 else 0.0

    def schedule(self, job_id: str, priority: str | None = None) -> bool:
        if job_id in self._scheduled or job_id in self._running:
            return False
        if priority is None:
            job = self.store.get_job(job_id) if self.store else None
            priority = (job or {}).get("priority") or "normal"
        rank = _PRIORITY_RANK.get(priority, _PRIORITY_RANK["normal"])
        self._counter += 1
        self._scheduled.add(job_id)
        self.queue.put_nowait((rank, self._counter, job_id))
        return True

    async def worker(self) -> None:
        while True:
            _rank, _cnt, job_id = await self.queue.get()
            self._scheduled.discard(job_id)
            self._running.add(job_id)
            try:
                await self.engine.run_job(job_id)
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._running.discard(job_id)
                self.queue.task_done()


# ---------------------------------------------------------------------------
# helper views / auth
# ---------------------------------------------------------------------------
def _job_view(job: dict, degraded: bool = False) -> dict:
    return {
        "job_id": job["job_id"],
        "tenant_id": job.get("tenant") or "default",
        "status": job["status"],
        "priority": job.get("priority") or "normal",
        "sources": job["sources"],
        "total_frames": job["total_frames"],
        "control_frames": job["control_frames"],
        "corrupt_frames": job["corrupt_frames"],
        "encoding_fallbacks": job["encoding_fallbacks"],
        "total_records": job["total_records"],
        "valid_records": job["valid_records"],
        "duplicate_records": job["duplicate_records"],
        "dlq_records": job["dlq_records"],
        "degraded_cache": degraded,
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "completed_at": job["completed_at"],
    }


def _load_owned_job(st: AppState, job_id: str, tenant: str) -> tuple[dict | None, web.Response | None]:
    job = st.store.get_job(job_id)
    if not job:
        return None, _err(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
    if (job.get("tenant") or "default") != tenant:
        return None, _err(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
    return job, None


async def _read_job_view(st: AppState, job: dict) -> dict:
    job_id = job["job_id"]
    degraded = False
    try:
        await st.cache.get(f"job:{job_id}")
    except DownstreamUnavailable:
        degraded = True
    view = _job_view(job, degraded)
    if not degraded:
        try:
            await st.cache.put(f"job:{job_id}", view, ttl_sec=5)
        except DownstreamUnavailable:
            degraded = True
            view["degraded_cache"] = True
    return view


# ---------------------------------------------------------------------------
# handlers
# ---------------------------------------------------------------------------
async def handle_health(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    broker_r, cache_r, os_r = await asyncio.gather(
        st.broker.health(), st.cache.health(), st.objectstore.health(),
        return_exceptions=True)

    def norm(x):
        return "ok" if x == "ok" else "down"
    comps = {"broker": norm(broker_r), "cache": norm(cache_r), "objectstore": norm(os_r)}
    status = "ok" if all(v == "ok" for v in comps.values()) else "degraded"
    return web.json_response({
        "status": status,
        "components": comps,
        "uptime_sec": round(time.monotonic() - st.started, 3),
    })


async def handle_submit(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    raw = await request.text()
    try:
        body = json.loads(raw) if raw.strip() else {}
    except Exception:
        return _err(422, "ERR_INVALID_JSON", "request body is not valid JSON")
    if not isinstance(body, dict):
        return _err(422, "ERR_INVALID_BODY", "request body must be a JSON object")

    sources = body.get("sources")
    if not isinstance(sources, list) or not sources:
        return _err(400, "ERR_EMPTY_SOURCES", "sources must be a non-empty list")
    for s in sources:
        if not isinstance(s, str) or not s.strip():
            return _err(400, "ERR_INVALID_SOURCE", "each source must be a non-empty string")
        if not Path(s).exists():
            return _err(422, "ERR_SOURCE_NOT_FOUND", f"source path does not exist: {s}")

    mc = body.get("max_concurrency", st.max_concurrency)
    if isinstance(mc, bool) or not isinstance(mc, int) or not (1 <= mc <= 64):
        return _err(422, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an int in [1,64]")
    priority = body.get("priority", "normal")
    if priority not in _PRIORITY_RANK:
        return _err(422, "ERR_INVALID_PRIORITY", "priority must be one of low/normal/high")

    # tenant resolution (header X-Tenant-ID vs body tenant_id)
    header_tenant = request.headers.get("X-Tenant-ID")
    body_tenant = body.get("tenant_id")
    if header_tenant is not None and body_tenant is not None and header_tenant != body_tenant:
        return _err(422, "ERR_TENANT_MISMATCH", "X-Tenant-ID header conflicts with body tenant_id")
    tenant = header_tenant if header_tenant is not None else (body_tenant if body_tenant is not None else "default")
    if not _valid_tenant(tenant):
        return _err(422, "ERR_INVALID_TENANT", "invalid tenant_id")

    idem = request.headers.get("Idempotency-Key")
    requested_id = body.get("job_id")

    # Idempotency scoped by (tenant, key)
    if idem:
        existing = st.store.find_by_idempotency(idem, tenant)
        if existing:
            if existing["sources"] == sources:
                return web.json_response(await _read_job_view(st, existing), status=200)
            return _err(409, "ERR_IDEMPOTENCY_CONFLICT",
                        "Idempotency-Key reused with different sources")
    if requested_id:
        existing = st.store.get_job(requested_id)
        if existing:
            if (existing.get("tenant") or "default") != tenant:
                return _err(403, "ERR_JOB_OWNED_BY_OTHER_TENANT", "job_id owned by another tenant")
            if existing["sources"] == sources:
                return web.json_response(await _read_job_view(st, existing), status=200)
            return _err(409, "ERR_JOB_ID_CONFLICT", "job_id already exists with different sources")

    # backpressure (new submissions only)
    rem = st.pressure_active()
    if rem > 0:
        return _err(503, "ERR_DOWNSTREAM_PRESSURE", "downstream throttling active",
                    headers={"Retry-After": str(max(1, math.ceil(rem)))})
    if st.queue.qsize() >= st.queue_capacity:
        return _err(429, "ERR_QUEUE_FULL", "submission queue is full",
                    headers={"Retry-After": "1"})

    job_id = requested_id or f"job-{uuid.uuid4().hex[:12]}"
    try:
        st.store.create_job(job_id, sources, tenant=tenant, idempotency_key=idem,
                            priority=priority, max_concurrency=mc, status="queued")
    except Exception:
        existing = st.store.get_job(job_id)
        if existing and (existing.get("tenant") or "default") == tenant and existing["sources"] == sources:
            return web.json_response(await _read_job_view(st, existing), status=200)
        if idem:
            dup = st.store.find_by_idempotency(idem, tenant)
            if dup and dup["sources"] == sources:
                return web.json_response(await _read_job_view(st, dup), status=200)
            if dup:
                return _err(409, "ERR_IDEMPOTENCY_CONFLICT",
                            "Idempotency-Key reused with different sources")
        return _err(409, "ERR_JOB_ID_CONFLICT", "job_id already exists")
    st.schedule(job_id, priority)
    return web.json_response({"job_id": job_id, "status": "queued", "tenant_id": tenant,
                              "priority": priority}, status=202)


async def handle_list_jobs(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    tenant, terr = _tenant_of(request)
    if terr:
        return terr
    status = request.query.get("status")
    try:
        limit = int(request.query.get("limit", "100"))
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        return _err(400, "ERR_INVALID_QUERY", "limit/offset must be integers")
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    total, items = st.store.list_jobs(status=status, limit=limit, offset=offset, tenant=tenant)
    out = []
    for job in items:
        out.append({
            "job_id": job["job_id"], "tenant_id": job.get("tenant") or "default",
            "status": job["status"], "priority": job.get("priority") or "normal",
            "sources": job["sources"],
            "total_records": job["total_records"], "valid_records": job["valid_records"],
            "duplicate_records": job["duplicate_records"], "dlq_records": job["dlq_records"],
            "created_at": job["created_at"], "updated_at": job["updated_at"],
        })
    return web.json_response({"tenant_id": tenant, "total": total, "offset": offset,
                              "limit": limit, "items": out})


async def handle_get_job(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    tenant, terr = _tenant_of(request)
    if terr:
        return terr
    job, jerr = _load_owned_job(st, request.match_info["job_id"], tenant)
    if jerr:
        return jerr
    return web.json_response(await _read_job_view(st, job))


async def handle_summary(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    tenant, terr = _tenant_of(request)
    if terr:
        return terr
    job, jerr = _load_owned_job(st, request.match_info["job_id"], tenant)
    if jerr:
        return jerr
    job_id = job["job_id"]
    degraded = False
    try:
        await st.cache.get(f"summary:{job_id}")
    except DownstreamUnavailable:
        degraded = True
    summary = st.engine.build_summary(job_id)
    if summary is None:
        return _err(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
    if not degraded:
        try:
            await st.cache.put(f"summary:{job_id}", summary, ttl_sec=30)
        except DownstreamUnavailable:
            degraded = True
    summary["degraded_cache"] = degraded
    return web.json_response(summary)


async def handle_dlq(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    tenant, terr = _tenant_of(request)
    if terr:
        return terr
    job, jerr = _load_owned_job(st, request.match_info["job_id"], tenant)
    if jerr:
        return jerr
    job_id = job["job_id"]
    try:
        limit = int(request.query.get("limit", "100"))
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        return _err(400, "ERR_INVALID_QUERY", "limit/offset must be integers")
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    error_code = request.query.get("error_code")
    stage = request.query.get("stage")
    total, items = st.store.query_dlq(job_id, error_code=error_code, stage=stage,
                                      limit=limit, offset=offset)
    return web.json_response({"job_id": job_id, "total": total, "offset": offset,
                              "limit": limit, "items": items})


async def handle_replay(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    tenant, terr = _tenant_of(request)
    if terr:
        return terr
    job, jerr = _load_owned_job(st, request.match_info["job_id"], tenant)
    if jerr:
        return jerr
    job_id = job["job_id"]
    raw = await request.text()
    try:
        body = json.loads(raw) if raw.strip() else {}
    except Exception:
        return _err(422, "ERR_INVALID_JSON", "request body is not valid JSON")
    if not isinstance(body, dict):
        return _err(422, "ERR_INVALID_BODY", "request body must be a JSON object")
    result = await st.engine.replay(job_id, body)
    if result is None:
        return _err(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
    return web.json_response(result)


async def handle_resume(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    tenant, terr = _tenant_of(request)
    if terr:
        return terr
    job, jerr = _load_owned_job(st, request.match_info["job_id"], tenant)
    if jerr:
        return jerr
    job_id = job["job_id"]
    if job["status"] == "completed":
        return web.json_response({"job_id": job_id, "status": "completed"}, status=200)
    if job["status"] in ("failed", "running", "queued"):
        st.store.set_status(job_id, "queued")
    st.schedule(job_id, job.get("priority"))
    return web.json_response({"job_id": job_id, "status": st.store.get_job(job_id)["status"]},
                             status=202)


async def handle_metrics(request: web.Request) -> web.Response:
    st: AppState = request.app["state"]
    counts = st.store.count_by_status()
    tot = st.store.global_totals()
    comps = {
        "broker": {"status": st.broker.status, "errors": st.broker.errors},
        "cache": {"status": st.cache.status, "errors": st.cache.errors},
        "objectstore": {"status": st.objectstore.status, "errors": st.objectstore.errors},
    }
    degraded_mode = st.pressure_active() > 0 or any(v["status"] != "ok" for v in comps.values())
    return web.json_response({
        "queue_depth": st.queue.qsize(),
        "queue_capacity": st.queue_capacity,
        "active_jobs": counts.get("running", 0),
        "completed_jobs": counts.get("completed", 0),
        "failed_jobs": counts.get("failed", 0),
        "stages": {
            "ingest": {"processed": tot["total_records"], "inflight": 0},
            "parse": {"processed": tot["total_frames"], "inflight": 0},
            "clean_dedup": {"processed": tot["valid"] + tot["duplicate"], "inflight": 0},
            "aggregate_sink": {"processed": tot["valid"], "inflight": 0},
        },
        "components": comps,
        "degraded_mode": degraded_mode,
    })


# ---------------------------------------------------------------------------
# app lifecycle
# ---------------------------------------------------------------------------
async def _on_startup(app: web.Application) -> None:
    st: AppState = app["state"]
    import aiohttp
    connector = aiohttp.TCPConnector(limit=128, ttl_dns_cache=300)
    st.session = aiohttp.ClientSession(connector=connector)
    st.broker = BrokerClient(st.cfg["broker_url"], st.session)
    st.cache = CacheClient(st.cfg["cache_url"], st.session)
    st.objectstore = ObjectStoreClient(st.cfg["objectstore_url"], st.session)
    st.store = StateStore(st.cfg["state_dir"])
    st.engine = Engine(st.store, st.broker, st.cache, st.objectstore, st.bucket,
                       default_max_concurrency=st.max_concurrency, on_pressure=st.on_pressure)
    # Take over Stage 1 / previous-process in-flight jobs (queued/running), default-tenant.
    for job_id in st.store.reset_incomplete_jobs():
        st.schedule(job_id)
    for _ in range(max(1, st.max_concurrency)):
        st._workers.append(asyncio.create_task(st.worker()))


async def _on_cleanup(app: web.Application) -> None:
    st: AppState = app["state"]
    for w in st._workers:
        w.cancel()
    await asyncio.gather(*st._workers, return_exceptions=True)
    if st.session is not None:
        await st.session.close()
    if st.store is not None:
        st.store.close()


def create_app(cfg: dict) -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app["state"] = AppState(cfg)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/v1/jobs", handle_submit)
    app.router.add_get("/api/v1/jobs", handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", handle_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", handle_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", handle_replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", handle_resume)
    app.router.add_get("/api/v1/metrics", handle_metrics)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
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
    cfg = {
        "host": args.host, "port": args.port, "state_dir": args.state_dir,
        "broker_url": args.broker_url, "cache_url": args.cache_url,
        "objectstore_url": args.objectstore_url, "bucket": args.bucket,
        "max_concurrency": args.max_concurrency, "queue_capacity": args.queue_capacity,
    }
    app = create_app(cfg)
    web.run_app(app, host=args.host, port=args.port, shutdown_timeout=3.0,
                access_log=None, print=lambda *a, **k: None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
