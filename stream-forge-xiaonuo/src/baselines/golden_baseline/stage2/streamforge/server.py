#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三（Stage 2 黄金基线 · xiaonuo-v5.0）：多租户隔离 + 优先级调度 + JSON 深度预检 + 原子幂等建单 + 版本化防脏读缓存。"""
from __future__ import annotations

import argparse
import asyncio
import gc
import json
from pathlib import Path
import re
import sys
import time
import uuid

from aiohttp import web

from .clients import ComponentBackpressureError, DownstreamClients
from .parser import _exceeds_json_depth, discover_source_files
from .pipeline import PipelineEngine
from .storage import StateStore

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
try:
    sys.setswitchinterval(0.001)
    gc.set_threshold(20000, 20, 20)
except Exception:
    pass

VALID_PRIORITIES = {"low", "normal", "high"}
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _err(code: str, message: str, status: int, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status, headers=headers)


async def _parse_json_body(req: web.Request, *, allow_empty: bool = False) -> tuple[dict | None, web.Response | None]:
    if allow_empty and not req.can_read_body:
        return {}, None
    try:
        raw = await req.text()
    except Exception:
        return None, _err("ERR_INVALID_JSON", "failed to read request body", 400)
    if allow_empty and not raw.strip():
        return {}, None
    if _exceeds_json_depth(raw, max_depth=64):
        return None, _err("ERR_INVALID_JSON", "JSON nesting depth exceeds security limit", 400)
    try:
        body = json.loads(raw)
    except Exception:
        return None, _err("ERR_INVALID_JSON", "request body must be valid JSON", 400)
    if not isinstance(body, dict):
        return None, _err("ERR_INVALID_PAYLOAD", "request body must be a JSON object", 400)
    return body, None


def _resolve_tenant(req: web.Request, body_tenant: object = None) -> tuple[str | None, web.Response | None]:
    hdr_raw = req.headers.get("X-Tenant-ID")
    hdr_val = hdr_raw.strip() if isinstance(hdr_raw, str) and hdr_raw.strip() else None
    if hdr_raw is not None and hdr_val is None:
        return None, _err("ERR_INVALID_TENANT", "X-Tenant-ID cannot be empty", 422)

    body_val: str | None = None
    if body_tenant is not None:
        if not isinstance(body_tenant, str) or not body_tenant.strip():
            return None, _err("ERR_INVALID_TENANT", "tenant_id must be a non-empty string", 422)
        body_val = body_tenant.strip()

    if hdr_val and body_val and hdr_val != body_val:
        return None, _err("ERR_TENANT_MISMATCH", "X-Tenant-ID header and body tenant_id do not match", 422)

    tenant = hdr_val or body_val or "default"
    if not TENANT_RE.match(tenant):
        return None, _err("ERR_INVALID_TENANT", f"invalid tenant_id: {tenant!r}", 422)
    return tenant, None


def build_app(
    store: StateStore,
    clients: DownstreamClients,
    engine: PipelineEngine,
) -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)
    started_at = time.monotonic()
    submit_locks: dict[str, asyncio.Lock] = {}

    async def on_startup(_app: web.Application) -> None:
        await clients.start()
        await engine.start()

    async def on_cleanup(_app: web.Application) -> None:
        await engine.stop()
        await clients.close()
        store.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def health(_req: web.Request) -> web.Response:
        comp = await clients.check_health()
        core_ok = comp.get("broker") == "ok" and comp.get("objectstore") == "ok"
        all_ok = core_ok and comp.get("cache") == "ok"
        status_str = "ok" if all_ok else "degraded"
        return web.json_response(
            {
                "status": status_str,
                "components": comp,
                "uptime_sec": round(time.monotonic() - started_at, 2),
            },
            status=200,
        )

    async def list_jobs(req: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(req)
        if err_resp is not None or tenant_id is None:
            return err_resp or _err("ERR_INVALID_TENANT", "invalid tenant", 422)
        try:
            limit = max(1, min(1000, int(req.query.get("limit", "100"))))
            offset = max(0, int(req.query.get("offset", "0")))
        except ValueError:
            return _err("ERR_INVALID_PAGINATION", "limit/offset must be integers", 400)
        st_filter = req.query.get("status") or None
        total, items = await asyncio.to_thread(
            store.list_jobs, tenant_id=tenant_id, status=st_filter, limit=limit, offset=offset
        )
        return web.json_response({"tenant_id": tenant_id, "total": total, "offset": offset, "limit": limit, "items": items})

    async def submit_job(req: web.Request) -> web.Response:
        body, err_resp = await _parse_json_body(req)
        if err_resp is not None or body is None:
            return err_resp or _err("ERR_INVALID_JSON", "invalid json", 400)

        tenant_id, t_err = _resolve_tenant(req, body.get("tenant_id"))
        if t_err is not None or tenant_id is None:
            return t_err or _err("ERR_INVALID_TENANT", "invalid tenant", 422)

        idem_key = (req.headers.get("Idempotency-Key") or "").strip() or None
        raw_sources = body.get("sources")
        if not isinstance(raw_sources, list) or not raw_sources or not all(isinstance(s, str) and s.strip() for s in raw_sources):
            return _err("ERR_INVALID_SOURCES", "sources must be a non-empty list of paths", 422)
        norm_sources = [str(Path(s).resolve()) for s in raw_sources]
        for p_str in norm_sources:
            if not Path(p_str).exists():
                return _err("ERR_SOURCE_NOT_FOUND", f"source path does not exist: {p_str}", 422)

        raw_conc = body.get("max_concurrency", engine.max_concurrency)
        if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or not (1 <= raw_conc <= 64):
            return _err("ERR_INVALID_CONCURRENCY", "max_concurrency must be integer in [1, 64]", 422)

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in VALID_PRIORITIES:
            return _err("ERR_INVALID_PRIORITY", f"priority must be one of {sorted(VALID_PRIORITIES)}", 422)

        raw_jid = body.get("job_id")
        if raw_jid is not None and (not isinstance(raw_jid, str) or not raw_jid.strip() or len(raw_jid.strip()) > 128):
            return _err("ERR_INVALID_JOB_ID", "job_id must be a non-empty string (<=128 chars)", 422)
        job_id = raw_jid.strip() if isinstance(raw_jid, str) else f"job-{uuid.uuid4().hex[:10]}"

        lock_key = f"idem:{tenant_id}:{idem_key}" if idem_key else f"jid:{job_id}"
        if len(submit_locks) > 512:
            submit_locks.clear()
        slock = submit_locks.setdefault(lock_key, asyncio.Lock())
        async with slock:
            if idem_key:
                existing_idem = await asyncio.to_thread(store.get_job_by_idem_key, tenant_id, idem_key)
                if existing_idem is not None:
                    if existing_idem["sources"] != norm_sources:
                        return _err("ERR_IDEMPOTENCY_CONFLICT", "Idempotency-Key reused with different sources", 409)
                    return web.json_response(existing_idem, status=200)

            existing = await asyncio.to_thread(store.get_job, job_id)
            if existing is not None:
                if existing["tenant_id"] != tenant_id:
                    return _err("ERR_TENANT_FORBIDDEN", f"job_id {job_id} belongs to another tenant", 403)
                if existing["sources"] != norm_sources:
                    return _err("ERR_JOB_CONFLICT", f"job_id {job_id} already exists with different sources", 409)
                return web.json_response(existing, status=200)

            if engine.job_queue.full() or (len(engine.active_jobs) + engine.job_queue.qsize() >= engine.queue_capacity):
                return _err("ERR_BACKPRESSURE", "hub job queue is full; retry later", 429, headers={"Retry-After": "1"})

            try:
                shards = [(str(fp), kind) for fp, kind in await asyncio.to_thread(discover_source_files, norm_sources)]
            except FileNotFoundError as e:
                return _err("ERR_SOURCE_NOT_FOUND", str(e), 422)
            if not shards:
                return _err("ERR_NO_SUPPORTED_FILES", "no supported .sfb/.log/.txt/.ndjson files found", 422)

            try:
                await clients.publish_broker(
                    "jobs.submitted",
                    {"job_id": job_id, "tenant_id": tenant_id, "shards": len(shards), "priority": priority},
                    idempotency_key=f"submit:{tenant_id}:{job_id}",
                    propagate_429=True,
                )
            except ComponentBackpressureError as e:
                return _err("ERR_BROKER_BACKPRESSURE", str(e), 429, headers={"Retry-After": str(e.retry_after)})
            except Exception:
                pass

            job, created, c_status, c_msg = await asyncio.to_thread(
                store.create_job_idempotent,
                job_id=job_id,
                tenant_id=tenant_id,
                sources=norm_sources,
                max_concurrency=raw_conc,
                priority=priority,
                idempotency_key=idem_key,
                shards=shards,
            )
            if c_status is not None or job is None:
                return _err("ERR_CONFLICT", c_msg or "conflict", c_status or 409)
            if not created:
                return web.json_response(job, status=200)

            if not engine.try_enqueue(job["job_id"], priority=priority):
                return _err("ERR_BACKPRESSURE", "hub queue reached capacity", 429, headers={"Retry-After": "1"})

            return web.json_response(job, status=202)

    async def get_job(req: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(req)
        if err_resp is not None or tenant_id is None:
            return err_resp or _err("ERR_INVALID_TENANT", "invalid tenant", 422)
        job_id = req.match_info["job_id"]
        meta = store.get_job_meta_fast(job_id)
        if meta is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        owner_tenant, ver = meta
        if owner_tenant != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant job access denied", 403)

        cache_key = f"job:{tenant_id}:{job_id}:v{ver}"
        cached, degraded = await clients.cache_get(cache_key)
        if (
            isinstance(cached, dict)
            and cached.get("job_id") == job_id
            and cached.get("tenant_id") == tenant_id
            and int(cached.get("state_version", -1)) == ver
        ):
            cached["degraded_cache"] = False
            return web.json_response(cached, status=200)

        job = await asyncio.to_thread(store.get_job, job_id)
        if job is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if job["tenant_id"] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant job access denied", 403)

        if not degraded and job["status"] in ("completed", "failed"):
            put_key = f"job:{tenant_id}:{job_id}:v{job['state_version']}"
            ok_put = await clients.cache_put(put_key, job, ttl_sec=30)
            degraded = not ok_put
        job["degraded_cache"] = bool(degraded)
        return web.json_response(job, status=200)

    async def get_summary(req: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(req)
        if err_resp is not None or tenant_id is None:
            return err_resp or _err("ERR_INVALID_TENANT", "invalid tenant", 422)
        job_id = req.match_info["job_id"]
        meta = store.get_job_meta_fast(job_id)
        if meta is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        owner_tenant, ver = meta
        if owner_tenant != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant summary access denied", 403)

        cache_key = f"summary:{tenant_id}:{job_id}:v{ver}"
        cached, degraded = await clients.cache_get(cache_key)
        if (
            isinstance(cached, dict)
            and cached.get("job_id") == job_id
            and cached.get("tenant_id") == tenant_id
            and int(cached.get("state_version", -1)) == ver
        ):
            cached["degraded_cache"] = False
            return web.json_response(cached, status=200)

        summary = await asyncio.to_thread(store.get_summary, job_id)
        if summary is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if summary["tenant_id"] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant summary access denied", 403)

        if not degraded and summary["status"] in ("completed", "failed"):
            put_key = f"summary:{tenant_id}:{job_id}:v{summary['state_version']}"
            ok_put = await clients.cache_put(put_key, summary, ttl_sec=30)
            degraded = not ok_put
        summary["degraded_cache"] = bool(degraded)
        return web.json_response(summary, status=200)

    async def get_dlq(req: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(req)
        if err_resp is not None or tenant_id is None:
            return err_resp or _err("ERR_INVALID_TENANT", "invalid tenant", 422)
        job_id = req.match_info["job_id"]
        meta = store.get_job_meta_fast(job_id)
        if meta is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if meta[0] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant dlq access denied", 403)
        job = await asyncio.to_thread(store.get_job, job_id)
        if job is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if job["tenant_id"] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant dlq access denied", 403)
        try:
            limit = max(1, min(1000, int(req.query.get("limit", "100"))))
            offset = max(0, int(req.query.get("offset", "0")))
        except ValueError:
            return _err("ERR_INVALID_PAGINATION", "limit/offset must be integers", 400)
        err_code = req.query.get("error_code") or None
        stage = req.query.get("stage") or None
        total, items = await asyncio.to_thread(store.query_dlq, job_id, error_code=err_code, stage=stage, limit=limit, offset=offset)
        return web.json_response({"job_id": job_id, "tenant_id": tenant_id, "total": total, "offset": offset, "limit": limit, "items": items})

    async def post_dlq_replay(req: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(req)
        if err_resp is not None or tenant_id is None:
            return err_resp or _err("ERR_INVALID_TENANT", "invalid tenant", 422)
        job_id = req.match_info["job_id"]
        meta = store.get_job_meta_fast(job_id)
        if meta is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if meta[0] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant replay denied", 403)
        job = await asyncio.to_thread(store.get_job, job_id)
        if job is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if job["tenant_id"] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant replay denied", 403)
        body, j_err = await _parse_json_body(req, allow_empty=True)
        if j_err is not None or body is None:
            return j_err or _err("ERR_INVALID_JSON", "replay body must be valid JSON", 400)
        fixes = body.get("override_fixes")
        if fixes is not None and not isinstance(fixes, dict):
            return _err("ERR_INVALID_FIXES", "override_fixes must be a JSON object", 422)
        dlq_ids = body.get("dlq_ids")
        if dlq_ids is not None and not isinstance(dlq_ids, list):
            return _err("ERR_INVALID_DLQ_IDS", "dlq_ids must be a list", 422)

        res = await engine.replay_dlq(
            job_id,
            tenant_id=tenant_id,
            error_code=body.get("error_code"),
            stage=body.get("stage"),
            dlq_ids=dlq_ids,
            dry_run=bool(body.get("dry_run", False)),
            override_fixes=fixes,
        )
        return web.json_response(res, status=200)

    async def post_resume(req: web.Request) -> web.Response:
        tenant_id, err_resp = _resolve_tenant(req)
        if err_resp is not None or tenant_id is None:
            return err_resp or _err("ERR_INVALID_TENANT", "invalid tenant", 422)
        job_id = req.match_info["job_id"]
        meta = store.get_job_meta_fast(job_id)
        if meta is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if meta[0] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant resume denied", 403)
        job = await asyncio.to_thread(store.get_job, job_id)
        if job is None:
            return _err("ERR_NOT_FOUND", f"job {job_id} not found", 404)
        if job["tenant_id"] != tenant_id:
            return _err("ERR_FORBIDDEN", "cross-tenant resume denied", 403)
        if job["status"] == "completed":
            return web.json_response({"job_id": job_id, "status": "completed", "resumed": False}, status=200)
        enq = await engine.enqueue_existing(job_id, priority=str(job.get("priority", "normal")))
        if not enq:
            return _err("ERR_BACKPRESSURE", "queue full during resume", 429, headers={"Retry-After": "1"})
        return web.json_response({"job_id": job_id, "status": job["status"], "resumed": True}, status=202)

    async def get_metrics(_req: web.Request) -> web.Response:
        comp_health = await clients.check_health()
        counts = await asyncio.to_thread(store.job_counts)
        return web.json_response(
            {
                "queue_depth": engine.job_queue.qsize(),
                "queue_capacity": engine.queue_capacity,
                "active_jobs": len(engine.active_jobs),
                "completed_jobs": counts["completed"],
                "failed_jobs": counts["failed"],
                "stages": {k: dict(v) for k, v in engine.stage_stats.items()},
                "components": {
                    k: {"status": comp_health.get(k, "down"), "errors": clients.component_errors.get(k, 0)}
                    for k in ("broker", "cache", "objectstore")
                },
                "degraded_mode": any(v != "ok" for v in comp_health.values()),
            }
        )

    app.router.add_get("/health", health)
    app.router.add_get("/api/v1/jobs", list_jobs)
    app.router.add_post("/api/v1/jobs", submit_job)
    app.router.add_get("/api/v1/jobs/{job_id}", get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", post_dlq_replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", post_resume)
    app.router.add_get("/api/v1/metrics", get_metrics)
    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="StreamForge Hub Server (Golden Stage 2)")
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

    store = StateStore(Path(args.state_dir))
    clients = DownstreamClients(
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
    )
    engine = PipelineEngine(
        store,
        clients,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = build_app(store, clients, engine)
    web.run_app(app, host=args.host, port=args.port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
