#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub HTTP 服务实现（Stage 2：多租户严格隔离与优先级调度）。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any
import uuid

from aiohttp import web

from streamforge.clients import BrokerCongestedError, DownstreamClients, DownstreamError
from streamforge.parser import is_valid_tenant_id
from streamforge.pipeline import PipelineEngine
from streamforge.storage import (
    PRIORITY_RANK,
    HubStore,
    SubmitConflictError,
    TenantForbiddenError,
)


def json_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def extract_tenant_id(
    request: web.Request,
    *,
    allow_body_tenant: bool = False,
    body: dict[str, Any] | None = None,
) -> tuple[str | None, web.Response | None]:
    """提取并严格校验请求头 X-Tenant-ID（及可选请求体 tenant_id）。"""
    hdr_present = "X-Tenant-ID" in request.headers
    hdr_val: str | None = None
    if hdr_present:
        raw_hdr = request.headers.get("X-Tenant-ID", "")
        if not isinstance(raw_hdr, str) or not is_valid_tenant_id(raw_hdr):
            return None, json_error(422, "ERR_INVALID_TENANT", "Invalid X-Tenant-ID header format")
        hdr_val = raw_hdr

    body_val: str | None = None
    if allow_body_tenant and isinstance(body, dict) and "tenant_id" in body and body["tenant_id"] is not None:
        raw_b = body["tenant_id"]
        if not isinstance(raw_b, str) or not is_valid_tenant_id(raw_b):
            return None, json_error(422, "ERR_INVALID_TENANT", "Invalid tenant_id format in request body")
        body_val = raw_b

    if hdr_val is not None and body_val is not None and hdr_val != body_val:
        return None, json_error(
            400,
            "ERR_TENANT_MISMATCH",
            f"X-Tenant-ID header ({hdr_val}) conflicts with body tenant_id ({body_val})",
        )

    return (hdr_val or body_val or "default"), None


@web.middleware
async def error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPException as http_exc:
        if http_exc.content_type == "application/json" and http_exc.text:
            try:
                parsed = json.loads(http_exc.text)
                if isinstance(parsed, dict) and "error" in parsed:
                    return http_exc
            except Exception:
                pass
        return json_error(
            http_exc.status,
            f"ERR_HTTP_{http_exc.status}",
            http_exc.reason or "HTTP error",
            headers=dict(http_exc.headers) if http_exc.headers else None,
        )
    except Exception as exc:
        logging.exception("Unhandled error on %s %s", request.method, request.path)
        return json_error(500, "ERR_INTERNAL", str(exc))


class HubApplication:
    """封装 StreamForge Hub 多租户接入、优先级抢占调度器、存储与下游客户端。"""

    def __init__(
        self,
        *,
        state_dir: str | Path,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str = "streamforge",
        max_concurrency: int = 4,
        queue_capacity: int = 16,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.bucket = bucket
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))
        self.started_mono = time.monotonic()

        self.hub_store = HubStore(self.state_dir)
        self.clients = DownstreamClients(
            broker_url=broker_url,
            cache_url=cache_url,
            objectstore_url=objectstore_url,
        )
        self.engine = PipelineEngine(
            hub_store=self.hub_store,
            clients=self.clients,
            bucket=self.bucket,
            worker_threads=max(8, self.max_concurrency * 2),
        )

        self._submit_lock = asyncio.Lock()
        self._enqueue_seq = 0
        # 按 (priority_rank, enqueue_seq, job_id) 严格保证 high(0) > normal(1) > low(2)，同级 FCFS
        self._ready_queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._queued_jobs: set[str] = set()
        self._active_jobs: set[str] = set()
        self._workers: list[asyncio.Task[None]] = []
        self._stopping = False

    def _enqueue_job_nowait(self, job_id: str, priority: str = "normal") -> bool:
        if job_id in self._queued_jobs or job_id in self._active_jobs:
            return False
        self._enqueue_seq += 1
        prank = PRIORITY_RANK.get(priority, 1)
        self._queued_jobs.add(job_id)
        self._ready_queue.put_nowait((prank, self._enqueue_seq, job_id))
        return True

    async def _worker_loop(self, worker_idx: int) -> None:
        while not self._stopping:
            try:
                _prank, _seq, job_id = await self._ready_queue.get()
            except asyncio.CancelledError:
                break
            if job_id == "__STOP__":
                self._ready_queue.task_done()
                break

            self._queued_jobs.discard(job_id)
            self._active_jobs.add(job_id)
            try:
                asyncio.create_task(self.clients.broker_consume_and_ack("jobs", limit=1))
                await self.engine.execute_job(job_id)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logging.warning("Worker %d job %s failed: %s", worker_idx, job_id, exc)
            finally:
                self._active_jobs.discard(job_id)
                self._ready_queue.task_done()

    async def on_startup(self, _app: web.Application) -> None:
        await self.clients.start()
        for i in range(self.max_concurrency):
            self._workers.append(asyncio.create_task(self._worker_loop(i)))

        # 无缝接管 Stage 1 / 上一进程遗留的在途未完成作业（自动按优先级恢复）
        recoverable = await asyncio.to_thread(self.hub_store.list_recoverable_jobs)
        for job in recoverable:
            self._enqueue_job_nowait(job["job_id"], job.get("priority", "normal"))

    async def on_cleanup(self, _app: web.Application) -> None:
        self._stopping = True
        for _ in self._workers:
            self._ready_queue.put_nowait((-1, 0, "__STOP__"))
        for t in self._workers:
            t.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        await self.clients.close()
        self.engine.close()
        self.hub_store.close()

    async def _get_authorized_job(
        self, request: web.Request
    ) -> tuple[dict[str, Any] | None, int, str, web.Response | None]:
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return None, 0, "", err_resp

        job_id = request.match_info["job_id"]
        job_dict, version = await asyncio.to_thread(self.hub_store.get_job_with_version, job_id)
        if job_dict is None:
            return None, 0, tenant_id, json_error(404, "ERR_JOB_NOT_FOUND", f"Job not found: {job_id}")

        if (job_dict.get("tenant_id") or "default") != tenant_id:
            return (
                None,
                0,
                tenant_id,
                json_error(403, "ERR_TENANT_FORBIDDEN", "Cross-tenant access to job is forbidden"),
            )

        return job_dict, version, tenant_id, None

    # -------------------- HTTP Handlers --------------------

    async def handle_health(self, _request: web.Request) -> web.Response:
        components = await self.clients.check_all_health(max_age_sec=0.0)
        overall = "ok" if all(v == "ok" for v in components.values()) else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": components,
                "uptime_sec": round(time.monotonic() - self.started_mono, 3),
            },
            status=200,
        )

    async def handle_submit_job(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return json_error(400, "ERR_INVALID_JSON", "Request body must be valid JSON")

        if not isinstance(body, dict):
            return json_error(400, "ERR_INVALID_BODY", "Request body must be a JSON object")

        tenant_id, err_resp = extract_tenant_id(request, allow_body_tenant=True, body=body)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        raw_job_id = body.get("job_id")
        if raw_job_id is not None:
            if not isinstance(raw_job_id, str) or not raw_job_id.strip() or "/" in raw_job_id or "\\" in raw_job_id:
                return json_error(400, "ERR_INVALID_JOB_ID", "job_id must be a valid non-empty string")
            requested_job_id: str | None = raw_job_id.strip()
        else:
            requested_job_id = None

        raw_sources = body.get("sources")
        if not isinstance(raw_sources, list) or len(raw_sources) == 0:
            return json_error(400, "ERR_INVALID_SOURCES", "sources must be a non-empty list of paths")

        clean_sources: list[str] = []
        resolved_norms: list[str] = []
        for s in raw_sources:
            if not isinstance(s, str) or not s.strip():
                return json_error(400, "ERR_INVALID_SOURCES", "Each source path must be a non-empty string")
            p = Path(s)
            if not p.exists():
                return json_error(422, "ERR_SOURCE_NOT_FOUND", f"Source path does not exist: {s}")
            clean_sources.append(s)
            resolved_norms.append(os.path.normcase(str(p.resolve())))

        raw_mc = body.get("max_concurrency", self.max_concurrency)
        if isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or not (1 <= raw_mc <= 64):
            return json_error(422, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")
        job_mc = int(raw_mc)

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in PRIORITY_RANK:
            return json_error(422, "ERR_INVALID_PRIORITY", "priority must be one of low, normal, high")

        raw_idem = request.headers.get("Idempotency-Key")
        idem_key = raw_idem.strip() if isinstance(raw_idem, str) and raw_idem.strip() else None
        sources_fp = json.dumps(resolved_norms, ensure_ascii=False)

        async with self._submit_lock:
            try:
                existing = await asyncio.to_thread(
                    lambda: self.hub_store.check_existing_submission(
                        tenant_id=tenant_id,
                        requested_job_id=requested_job_id,
                        idem_key=idem_key,
                        sources_fingerprint=sources_fp,
                    )
                )
            except TenantForbiddenError as t_err:
                return json_error(403, "ERR_TENANT_CONFLICT", str(t_err))
            except SubmitConflictError as c_err:
                return json_error(409, "ERR_CONFLICT", str(c_err))

            if existing is not None:
                return web.json_response(existing, status=200)

            if len(self._queued_jobs) >= self.queue_capacity:
                return json_error(
                    429,
                    "ERR_QUEUE_FULL",
                    f"Local job queue reached capacity ({self.queue_capacity})",
                    headers={"Retry-After": "1"},
                )

            congested_ra = self.clients.current_broker_congestion_retry_after()
            if congested_ra is not None:
                return json_error(
                    429,
                    "ERR_BROKER_CONGESTED",
                    "Downstream broker is currently congested",
                    headers={"Retry-After": str(congested_ra)},
                )

            candidate_id = requested_job_id or f"job-{uuid.uuid4().hex[:12]}"
            try:
                await self.clients.broker_publish(
                    topic="jobs",
                    payload={"job_id": candidate_id, "tenant_id": tenant_id, "priority": priority},
                    idempotency_key=f"job-dispatch:{tenant_id}:{idem_key or candidate_id}",
                    fail_fast_on_429=True,
                    max_retries=6,
                )
            except BrokerCongestedError as b_err:
                return json_error(
                    429,
                    "ERR_BROKER_CONGESTED",
                    str(b_err),
                    headers={"Retry-After": str(b_err.retry_after)},
                )
            except DownstreamError as d_err:
                return json_error(
                    503,
                    "ERR_BROKER_UNAVAILABLE",
                    str(d_err),
                    headers={"Retry-After": "1"},
                )

            try:
                job_dict, created_new = await asyncio.to_thread(
                    lambda: self.hub_store.create_job(
                        tenant_id=tenant_id,
                        requested_job_id=candidate_id,
                        idem_key=idem_key,
                        sources=clean_sources,
                        sources_fingerprint=sources_fp,
                        max_concurrency=job_mc,
                        priority=priority,
                    )
                )
            except TenantForbiddenError as t_err:
                return json_error(403, "ERR_TENANT_CONFLICT", str(t_err))
            except SubmitConflictError as c_err:
                return json_error(409, "ERR_CONFLICT", str(c_err))

            if created_new:
                self._enqueue_job_nowait(job_dict["job_id"], priority)
                return web.json_response(job_dict, status=202)
            return web.json_response(job_dict, status=200)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        status_filter = request.query.get("status")
        if status_filter is not None and status_filter != "":
            if status_filter not in ("queued", "running", "completed", "failed"):
                return json_error(400, "ERR_INVALID_STATUS", f"Unknown status filter: {status_filter}")
        else:
            status_filter = None

        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return json_error(400, "ERR_INVALID_PAGINATION", "limit and offset must be integers")

        if limit < 1 or offset < 0:
            return json_error(400, "ERR_INVALID_PAGINATION", "limit must be >= 1 and offset >= 0")
        limit = min(limit, 1000)

        total, items = await asyncio.to_thread(
            self.hub_store.list_jobs, tenant_id, status_filter, limit, offset
        )
        return web.json_response(
            {
                "tenant_id": tenant_id,
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": items,
            },
            status=200,
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        job_dict, version, tenant_id, err_resp = await self._get_authorized_job(request)
        if err_resp is not None or job_dict is None:
            return err_resp  # type: ignore[return-value]

        job_id = job_dict["job_id"]
        cache_key = f"job:{tenant_id}:{job_id}:v{version}"
        cached_val, hit, degraded = await self.clients.cache_get(cache_key)
        if hit and isinstance(cached_val, dict):
            res = dict(cached_val)
            res["degraded_cache"] = False
            return web.json_response(res, status=200)

        if degraded:
            job_dict["degraded_cache"] = True
            return web.json_response(job_dict, status=200)

        put_degraded = await self.clients.cache_put(cache_key, job_dict, ttl_sec=60)
        job_dict["degraded_cache"] = put_degraded
        return web.json_response(job_dict, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        job_dict, version, tenant_id, err_resp = await self._get_authorized_job(request)
        if err_resp is not None or job_dict is None:
            return err_resp  # type: ignore[return-value]

        job_id = job_dict["job_id"]
        cache_key = f"summary:{tenant_id}:{job_id}:v{version}"
        cached_val, hit, degraded = await self.clients.cache_get(cache_key)
        if hit and isinstance(cached_val, dict):
            res = dict(cached_val)
            res["degraded_cache"] = False
            return web.json_response(res, status=200)

        job_store = self.engine.open_job_store(job_id)
        counters = await asyncio.to_thread(job_store.get_counters)
        aggregates = await asyncio.to_thread(job_store.get_aggregates_dict)
        summary = self.engine.build_summary_dict(
            job_id=job_id,
            tenant_id=tenant_id,
            status=job_dict["status"],
            counters=counters,
            aggregates=aggregates,
            degraded_cache=degraded,
        )

        if not degraded:
            put_degraded = await self.clients.cache_put(cache_key, summary, ttl_sec=60)
            summary["degraded_cache"] = put_degraded

        return web.json_response(summary, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        job_dict, _version, _tenant_id, err_resp = await self._get_authorized_job(request)
        if err_resp is not None or job_dict is None:
            return err_resp  # type: ignore[return-value]

        job_id = job_dict["job_id"]
        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return json_error(400, "ERR_INVALID_PAGINATION", "limit and offset must be integers")
        if limit < 1 or offset < 0:
            return json_error(400, "ERR_INVALID_PAGINATION", "limit must be >= 1 and offset >= 0")
        limit = min(limit, 1000)

        job_store = self.engine.open_job_store(job_id)
        total, items = await asyncio.to_thread(
            lambda: job_store.query_dlq(
                error_code=error_code,
                stage=stage,
                limit=limit,
                offset=offset,
            )
        )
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

    async def handle_replay_dlq(self, request: web.Request) -> web.Response:
        job_dict, _version, tenant_id, err_resp = await self._get_authorized_job(request)
        if err_resp is not None or job_dict is None:
            return err_resp  # type: ignore[return-value]

        job_id = job_dict["job_id"]
        raw_text = await request.text()
        if raw_text.strip():
            try:
                body = json.loads(raw_text)
            except Exception:
                return json_error(400, "ERR_INVALID_JSON", "Request body must be valid JSON")
            if not isinstance(body, dict):
                return json_error(400, "ERR_INVALID_BODY", "Request body must be a JSON object")
        else:
            body = {}

        error_code = body.get("error_code")
        if error_code is not None and not isinstance(error_code, str):
            return json_error(400, "ERR_INVALID_PARAM", "error_code must be a string")

        stage = body.get("stage")
        if stage is not None and not isinstance(stage, str):
            return json_error(400, "ERR_INVALID_PARAM", "stage must be a string")

        dlq_ids = body.get("dlq_ids")
        if dlq_ids is not None:
            if not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids):
                return json_error(400, "ERR_INVALID_PARAM", "dlq_ids must be a list of strings")

        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            return json_error(400, "ERR_INVALID_PARAM", "dry_run must be a boolean")

        override_fixes = body.get("override_fixes")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return json_error(400, "ERR_INVALID_PARAM", "override_fixes must be a JSON object")

        result = await self.engine.replay_dlq(
            job_id,
            job_tenant_id=tenant_id,
            error_code=error_code,
            stage=stage,
            dlq_ids=dlq_ids,
            dry_run=dry_run,
            override_fixes=override_fixes,
        )
        return web.json_response(result, status=200)

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        job_dict, _version, _tenant_id, err_resp = await self._get_authorized_job(request)
        if err_resp is not None or job_dict is None:
            return err_resp  # type: ignore[return-value]

        job_id = job_dict["job_id"]
        if job_dict["status"] == "completed":
            return web.json_response(job_dict, status=200)

        if job_id in self._active_jobs or job_id in self._queued_jobs:
            return web.json_response(job_dict, status=200)

        await asyncio.to_thread(self.hub_store.set_job_status, job_id, "queued", None)
        self._enqueue_job_nowait(job_id, job_dict.get("priority", "normal"))
        updated, _ = await asyncio.to_thread(self.hub_store.get_job_with_version, job_id)
        return web.json_response(updated or job_dict, status=202)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        comp_health = await self.clients.check_all_health(max_age_sec=0.4)
        counts = await asyncio.to_thread(self.hub_store.status_counts)
        components_payload = {
            name: {
                "status": comp_health.get(name, "down"),
                "errors": int(self.clients.component_errors.get(name, 0)),
            }
            for name in ("broker", "cache", "objectstore")
        }
        degraded_mode = any(v["status"] != "ok" for v in components_payload.values())
        return web.json_response(
            {
                "queue_depth": len(self._queued_jobs),
                "queue_capacity": self.queue_capacity,
                "active_jobs": len(self._active_jobs),
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.engine.stage_metrics.snapshot(),
                "components": components_payload,
                "degraded_mode": degraded_mode,
            },
            status=200,
        )


def create_web_app(hub: HubApplication) -> web.Application:
    app = web.Application(middlewares=[error_middleware])
    app.on_startup.append(hub.on_startup)
    app.on_cleanup.append(hub.on_cleanup)

    app.router.add_get("/health", hub.handle_health)
    app.router.add_post("/api/v1/jobs", hub.handle_submit_job)
    app.router.add_get("/api/v1/jobs", hub.handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", hub.handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", hub.handle_get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", hub.handle_get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", hub.handle_replay_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", hub.handle_resume_job)
    app.router.add_get("/api/v1/metrics", hub.handle_metrics)
    return app


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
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
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args(argv)
    hub = HubApplication(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = create_web_app(hub)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
