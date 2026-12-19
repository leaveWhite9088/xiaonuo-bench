#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from aiohttp import web

from .clients import BrokerThrottledError, ComponentClients
from .parser import TENANT_ID_RE, expand_sources
from .pipeline import JobPipelineEngine
from .storage import StateStore

VALID_PRIORITIES = {"low", "normal", "high"}


def _extract_tenant_id(request: web.Request) -> tuple[str | None, web.Response | None]:
    raw = request.headers.get("X-Tenant-ID")
    if raw is None or raw == "":
        return "default", None
    tid = raw.strip()
    if not TENANT_ID_RE.match(tid):
        return None, _error_response(400, "ERR_INVALID_TENANT", f"invalid X-Tenant-ID: {raw!r}")
    return tid, None


def _error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _strip_internal_job(job: dict[str, Any], *, degraded_cache: bool) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "tenant_id": job.get("tenant_id", "default"),
        "status": job["status"],
        "sources": job["sources"],
        "total_frames": job["total_frames"],
        "control_frames": job["control_frames"],
        "corrupt_frames": job["corrupt_frames"],
        "encoding_fallbacks": job["encoding_fallbacks"],
        "total_records": job["total_records"],
        "valid_records": job["valid_records"],
        "duplicate_records": job["duplicate_records"],
        "dlq_records": job["dlq_records"],
        "degraded_cache": degraded_cache,
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "completed_at": job["completed_at"],
    }


def _strip_internal_summary(summary: dict[str, Any], *, degraded_cache: bool) -> dict[str, Any]:
    return {
        "job_id": summary["job_id"],
        "status": summary["status"],
        "conservation": summary["conservation"],
        "aggregates": summary["aggregates"],
        "degraded_cache": degraded_cache,
    }


def _parse_int_query(request: web.Request, name: str, default: int, min_val: int, max_val: int) -> int | None:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        return None
    if v < min_val or v > max_val:
        return None
    return v


def create_app(
    *,
    state_dir: str,
    broker_url: str,
    cache_url: str,
    objectstore_url: str,
    bucket: str = "streamforge",
    max_concurrency: int = 4,
    queue_capacity: int = 16,
) -> web.Application:
    store = StateStore(state_dir)
    clients = ComponentClients(
        broker_url=broker_url,
        cache_url=cache_url,
        objectstore_url=objectstore_url,
        bucket=bucket,
    )
    engine = JobPipelineEngine(
        store=store,
        clients=clients,
        max_concurrency=max_concurrency,
        queue_capacity=queue_capacity,
    )
    started_at = time.monotonic()

    async def on_startup(app: web.Application) -> None:
        await clients.start()
        await engine.start()

    async def on_cleanup(app: web.Application) -> None:
        await engine.stop()
        await clients.close()
        store.close()

    # ---------------- Handlers ----------------

    async def handle_health(request: web.Request) -> web.Response:
        comps = await clients.check_health()
        overall = "ok" if all(v == "ok" for v in comps.values()) else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": comps,
                "uptime_sec": round(time.monotonic() - started_at, 3),
            }
        )

    async def handle_create_job(request: web.Request) -> web.Response:
        header_tid_raw = request.headers.get("X-Tenant-ID")
        header_tid: str | None = None
        if header_tid_raw is not None and header_tid_raw != "":
            header_tid = header_tid_raw.strip()
            if not TENANT_ID_RE.match(header_tid):
                return _error_response(400, "ERR_INVALID_TENANT", f"invalid X-Tenant-ID: {header_tid_raw!r}")

        try:
            body = await request.json()
        except Exception:
            return _error_response(400, "ERR_INVALID_JSON", "request body must be valid JSON")

        if not isinstance(body, dict):
            return _error_response(400, "ERR_INVALID_BODY", "request body must be a JSON object")

        body_tid_raw = body.get("tenant_id")
        body_tid: str | None = None
        if body_tid_raw is not None:
            if not isinstance(body_tid_raw, str) or not TENANT_ID_RE.match(body_tid_raw.strip()):
                return _error_response(422, "ERR_INVALID_TENANT", f"invalid tenant_id: {body_tid_raw!r}")
            body_tid = body_tid_raw.strip()

        if header_tid is not None and body_tid is not None and header_tid != body_tid:
            return _error_response(400, "ERR_TENANT_MISMATCH", "X-Tenant-ID header and body tenant_id do not match")
        tenant_id = header_tid or body_tid or "default"

        job_id_raw = body.get("job_id")
        if job_id_raw is not None:
            if not isinstance(job_id_raw, str) or not job_id_raw.strip():
                return _error_response(422, "ERR_INVALID_JOB_ID", "job_id must be a non-empty string")
            job_id: str | None = job_id_raw.strip()
        else:
            job_id = None

        sources = body.get("sources")
        if not isinstance(sources, list) or len(sources) == 0:
            return _error_response(422, "ERR_INVALID_SOURCES", "sources must be a non-empty list of paths")
        norm_sources: list[str] = []
        for s in sources:
            if not isinstance(s, str) or not s.strip():
                return _error_response(422, "ERR_INVALID_SOURCES", "each source must be a non-empty path string")
            p = Path(s)
            if not p.exists():
                return _error_response(422, "ERR_SOURCE_NOT_FOUND", f"source path does not exist: {s}")
            norm_sources.append(s)

        mc_raw = body.get("max_concurrency", max_concurrency)
        if isinstance(mc_raw, bool) or not isinstance(mc_raw, int) or not (1 <= mc_raw <= 64):
            return _error_response(422, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in VALID_PRIORITIES:
            return _error_response(422, "ERR_INVALID_PRIORITY", "priority must be one of low, normal, high")

        idem_key = request.headers.get("Idempotency-Key")
        if idem_key is not None:
            idem_key = idem_key.strip() or None

        # 先检查是否为已有作业、跨租户占用或冲突（避免幂等重放误触发 429）
        if job_id is not None:
            existing = store.get_job(job_id)
            if existing is not None:
                if existing["tenant_id"] != tenant_id:
                    return _error_response(403, "ERR_FORBIDDEN", f"job_id {job_id} belongs to another tenant")
                if existing["sources"] == norm_sources:
                    return web.json_response(_strip_internal_job(existing, degraded_cache=False), status=200)
                return _error_response(409, "ERR_JOB_CONFLICT", f"job_id {job_id} already exists with different sources")

        # 本地背压与 Broker 拥塞检查
        if engine.queue_depth >= engine.queue_capacity:
            return _error_response(
                429,
                "ERR_QUEUE_FULL",
                "local job queue capacity reached",
                headers={"Retry-After": "1"},
            )
        throttled, retry_after = clients.is_broker_throttled()
        if throttled:
            return _error_response(
                429,
                "ERR_BROKER_THROTTLED",
                "downstream broker is currently throttled",
                headers={"Retry-After": str(retry_after)},
            )

        # 向 Broker 发送轻量提交探针事件以感知 429 背压
        probe_key = idem_key or job_id or hashlib.sha256(json.dumps(norm_sources).encode("utf-8")).hexdigest()[:24]
        try:
            await clients.broker_publish(
                "jobs:submit",
                {"tenant_id": tenant_id, "job_id": job_id, "sources": norm_sources, "priority": priority},
                idempotency_key=f"submit:{tenant_id}:{probe_key}",
                max_attempts=2,
                fail_fast_on_429=True,
            )
        except BrokerThrottledError as exc:
            return _error_response(
                429,
                "ERR_BROKER_THROTTLED",
                "downstream broker queue full",
                headers={"Retry-After": str(exc.retry_after)},
            )
        except Exception:
            pass

        expanded = [(str(p), label) for p, label in expand_sources(norm_sources)]
        outcome, job = store.create_or_get_job(
            tenant_id=tenant_id,
            job_id=job_id,
            idempotency_key=idem_key,
            sources=norm_sources,
            max_concurrency=mc_raw,
            priority=priority,
            expanded_files=expanded,
        )
        if outcome == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "job_id belongs to another tenant")
        if outcome == "conflict":
            return _error_response(409, "ERR_JOB_CONFLICT", "conflicting job_id or Idempotency-Key with different sources")
        if outcome == "existing":
            return web.json_response(_strip_internal_job(job, degraded_cache=False), status=200)

        if not engine.try_enqueue(job["job_id"], priority=priority):
            return _error_response(
                429,
                "ERR_QUEUE_FULL",
                "local job queue capacity reached",
                headers={"Retry-After": "1"},
            )
        return web.json_response(_strip_internal_job(job, degraded_cache=False), status=202)

    async def handle_list_jobs(request: web.Request) -> web.Response:
        tenant_id, err = _extract_tenant_id(request)
        if err is not None or tenant_id is None:
            return err  # type: ignore[return-value]
        status_filter = request.query.get("status") or None
        limit = _parse_int_query(request, "limit", 100, 1, 1000)
        offset = _parse_int_query(request, "offset", 0, 0, 10_000_000)
        if limit is None or offset is None:
            return _error_response(400, "ERR_INVALID_QUERY", "invalid limit or offset")
        total, items = store.list_jobs(tenant_id=tenant_id, status=status_filter, limit=limit, offset=offset)
        return web.json_response(
            {
                "tenant_id": tenant_id,
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": [_strip_internal_job(j, degraded_cache=False) for j in items],
            }
        )

    async def handle_get_job(request: web.Request) -> web.Response:
        tenant_id, err = _extract_tenant_id(request)
        if err is not None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = request.match_info["job_id"]
        owner_ver = store.get_job_owner_and_version(job_id)
        if owner_ver is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        owner_tid, cur_ver = owner_ver
        if owner_tid != tenant_id:
            return _error_response(403, "ERR_FORBIDDEN", f"access denied for job: {job_id}")

        cache_key = f"job:{tenant_id}:{job_id}"
        cached, degraded = await clients.cache_get(cache_key)
        if not degraded and isinstance(cached, dict) and cached.get("state_version") == cur_ver:
            return web.json_response(_strip_internal_job(cached, degraded_cache=False))

        job = store.get_job(job_id)
        if job is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")

        if not degraded and store.get_job_version(job_id) == job["state_version"]:
            await clients.cache_put(cache_key, job, ttl_sec=30)

        return web.json_response(_strip_internal_job(job, degraded_cache=degraded))

    async def handle_get_summary(request: web.Request) -> web.Response:
        tenant_id, err = _extract_tenant_id(request)
        if err is not None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = request.match_info["job_id"]
        owner_ver = store.get_job_owner_and_version(job_id)
        if owner_ver is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        owner_tid, cur_ver = owner_ver
        if owner_tid != tenant_id:
            return _error_response(403, "ERR_FORBIDDEN", f"access denied for job: {job_id}")

        cache_key = f"summary:{tenant_id}:{job_id}"
        cached, degraded = await clients.cache_get(cache_key)
        if not degraded and isinstance(cached, dict) and cached.get("state_version") == cur_ver:
            return web.json_response(_strip_internal_summary(cached, degraded_cache=False))

        summary = store.get_summary(job_id)
        if summary is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")

        if not degraded and store.get_job_version(job_id) == summary["state_version"]:
            await clients.cache_put(cache_key, summary, ttl_sec=30)

        return web.json_response(_strip_internal_summary(summary, degraded_cache=degraded))

    async def handle_get_dlq(request: web.Request) -> web.Response:
        tenant_id, err = _extract_tenant_id(request)
        if err is not None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = request.match_info["job_id"]
        owner_ver = store.get_job_owner_and_version(job_id)
        if owner_ver is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if owner_ver[0] != tenant_id:
            return _error_response(403, "ERR_FORBIDDEN", f"access denied for job: {job_id}")

        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        limit = _parse_int_query(request, "limit", 100, 1, 1000)
        offset = _parse_int_query(request, "offset", 0, 0, 10_000_000)
        if limit is None or offset is None:
            return _error_response(400, "ERR_INVALID_QUERY", "invalid limit or offset")

        total, items = store.query_dlq(
            job_id,
            error_code=error_code,
            stage=stage,
            limit=limit,
            offset=offset,
        )
        return web.json_response(
            {
                "job_id": job_id,
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": items,
            }
        )

    async def handle_replay_dlq(request: web.Request) -> web.Response:
        tenant_id, err = _extract_tenant_id(request)
        if err is not None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = request.match_info["job_id"]
        owner_ver = store.get_job_owner_and_version(job_id)
        if owner_ver is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if owner_ver[0] != tenant_id:
            return _error_response(403, "ERR_FORBIDDEN", f"access denied for job: {job_id}")

        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            return _error_response(400, "ERR_INVALID_JSON", "request body must be valid JSON")
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return _error_response(400, "ERR_INVALID_BODY", "request body must be a JSON object")

        override_fixes = body.get("override_fixes")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return _error_response(422, "ERR_INVALID_FIXES", "override_fixes must be a JSON object")

        dlq_ids = body.get("dlq_ids")
        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return _error_response(422, "ERR_INVALID_DLQ_IDS", "dlq_ids must be a list of strings")

        result = await engine.replay_dlq(
            job_id,
            error_code=body.get("error_code") or None,
            stage=body.get("stage") or None,
            dlq_ids=dlq_ids,
            dry_run=bool(body.get("dry_run", False)),
            override_fixes=override_fixes,
        )
        return web.json_response(result)

    async def handle_resume_job(request: web.Request) -> web.Response:
        tenant_id, err = _extract_tenant_id(request)
        if err is not None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = request.match_info["job_id"]
        job = store.get_job(job_id)
        if job is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if job["tenant_id"] != tenant_id:
            return _error_response(403, "ERR_FORBIDDEN", f"access denied for job: {job_id}")
        if job["status"] in ("queued", "running"):
            engine.try_enqueue(job_id, priority=job.get("priority", "normal"))
            return web.json_response({"job_id": job_id, "status": job["status"], "resumed": True}, status=202)
        return web.json_response({"job_id": job_id, "status": job["status"], "resumed": False}, status=200)

    async def handle_metrics(request: web.Request) -> web.Response:
        counts = store.count_jobs_by_status()
        degraded = any(v != "ok" for v in clients.status.values())
        return web.json_response(
            {
                "queue_depth": engine.queue_depth,
                "queue_capacity": engine.queue_capacity,
                "active_jobs": engine.active_job_count,
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": engine.stages,
                "components": {
                    name: {"status": clients.status[name], "errors": clients.errors[name]}
                    for name in ("broker", "cache", "objectstore")
                },
                "degraded_mode": degraded,
            }
        )

    app = web.Application()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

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

    app = create_app(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    web.run_app(app, host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
