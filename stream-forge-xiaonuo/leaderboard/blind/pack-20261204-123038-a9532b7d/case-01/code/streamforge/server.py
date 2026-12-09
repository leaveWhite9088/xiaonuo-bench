#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口（Stage 2 多租户与优先级演进）。"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time
from typing import Any
import uuid

from aiohttp import web

from streamforge.clients import BrokerCongestedError, DownstreamClients
from streamforge.parser import is_valid_tenant_id
from streamforge.pipeline import PipelineEngine
from streamforge.storage import StateStore


def json_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _extract_header_tenant(request: web.Request) -> tuple[str | None, bool, web.Response | None]:
    """提取并校验 X-Tenant-ID 请求头。返回 (tenant_id, was_explicitly_provided, error_response)。"""
    if "X-Tenant-ID" not in request.headers:
        return "default", False, None
    raw = request.headers.get("X-Tenant-ID", "")
    tid = raw.strip()
    if not is_valid_tenant_id(tid):
        return None, True, json_error(
            400,
            "ERR_INVALID_TENANT",
            "X-Tenant-ID must match ^[A-Za-z0-9._-]{1,64}$",
        )
    return tid, True, None


def _parse_pagination(request: web.Request) -> tuple[int, int] | web.Response:
    raw_limit = request.query.get("limit", "100")
    raw_offset = request.query.get("offset", "0")
    try:
        limit = int(raw_limit)
        offset = int(raw_offset)
    except ValueError:
        return json_error(400, "ERR_INVALID_PARAM", "limit and offset must be integers")
    if limit < 1 or limit > 1000 or offset < 0:
        return json_error(400, "ERR_INVALID_PARAM", "limit must be in [1, 1000] and offset >= 0")
    return limit, offset


class HubApplication:
    """封装 StreamForge Hub HTTP 路由、多租户越权拦截、并发提交锁与生命周期管理。"""

    def __init__(
        self,
        state_dir: str,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str = "streamforge",
        max_concurrency: int = 4,
        queue_capacity: int = 16,
    ) -> None:
        self.start_mono = time.monotonic()
        self.bucket = bucket
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))

        self.store = StateStore(state_dir)
        self.clients = DownstreamClients(
            broker_url=broker_url,
            cache_url=cache_url,
            objectstore_url=objectstore_url,
        )
        self.pipeline = PipelineEngine(
            store=self.store,
            clients=self.clients,
            max_concurrency=self.max_concurrency,
            queue_capacity=self.queue_capacity,
            default_bucket=self.bucket,
        )
        self._submit_lock = asyncio.Lock()

    async def on_startup(self, _app: web.Application) -> None:
        await self.clients.start()
        await self.clients.check_all_health()
        await self.pipeline.start()

    async def on_cleanup(self, _app: web.Application) -> None:
        await self.pipeline.stop()
        await self.clients.close()
        self.store.close()

    async def _authorize_job_access(
        self, request: web.Request, job_id: str
    ) -> tuple[str, int, str, str] | web.Response:
        """校验调用方租户并核验目标作业归属。成功返回 (caller_tenant, state_version, bucket, priority)。"""
        caller_tid, _, err_resp = _extract_header_tenant(request)
        if err_resp is not None or caller_tid is None:
            return err_resp or json_error(400, "ERR_INVALID_TENANT", "Invalid tenant")

        meta = await asyncio.to_thread(self.store.get_job_meta, job_id)
        if meta is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"Job not found: {job_id}")
        ver, bucket, owner_tid, priority = meta
        if owner_tid != caller_tid:
            return json_error(
                403,
                "ERR_FORBIDDEN_TENANT",
                f"Access denied: job '{job_id}' does not belong to tenant '{caller_tid}'",
            )
        return caller_tid, ver, bucket, priority

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    async def handle_health(self, _request: web.Request) -> web.Response:
        components = await self.clients.check_all_health()
        overall = "ok" if all(v == "ok" for v in components.values()) else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": components,
                "uptime_sec": round(time.monotonic() - self.start_mono, 3),
            },
            status=200,
        )

    async def handle_submit_job(self, request: web.Request) -> web.Response:
        hdr_tid, hdr_present, err_resp = _extract_header_tenant(request)
        if err_resp is not None or hdr_tid is None:
            return err_resp or json_error(400, "ERR_INVALID_TENANT", "Invalid tenant")

        try:
            body = await request.json()
        except Exception:
            return json_error(400, "ERR_INVALID_JSON", "Request body must be valid JSON")

        if not isinstance(body, dict):
            return json_error(400, "ERR_INVALID_BODY", "Request body must be a JSON object")

        if "tenant_id" in body and body["tenant_id"] is not None:
            raw_btid = body["tenant_id"]
            if not isinstance(raw_btid, str) or not is_valid_tenant_id(raw_btid.strip()):
                return json_error(
                    422,
                    "ERR_INVALID_TENANT",
                    "Body tenant_id must match ^[A-Za-z0-9._-]{1,64}$",
                )
            body_tid = raw_btid.strip()
            if hdr_present and body_tid != hdr_tid:
                return json_error(
                    400,
                    "ERR_TENANT_MISMATCH",
                    "X-Tenant-ID header and body tenant_id do not match",
                )
            tenant_id = body_tid
        else:
            tenant_id = hdr_tid

        raw_job_id = body.get("job_id")
        if raw_job_id is not None:
            if not isinstance(raw_job_id, str) or not raw_job_id.strip():
                return json_error(400, "ERR_INVALID_JOB_ID", "job_id must be a non-empty string")
            req_job_id: str | None = raw_job_id.strip()
        else:
            req_job_id = None

        raw_sources = body.get("sources")
        if not isinstance(raw_sources, list) or len(raw_sources) == 0:
            return json_error(400, "ERR_INVALID_SOURCES", "sources must be a non-empty list")

        clean_sources: list[str] = []
        resolved_norm: list[str] = []
        for s in raw_sources:
            if not isinstance(s, str) or not s.strip():
                return json_error(400, "ERR_INVALID_SOURCES", "Each source path must be a non-empty string")
            p = Path(s)
            exists = await asyncio.to_thread(p.exists)
            if not exists:
                return json_error(400, "ERR_SOURCE_NOT_FOUND", f"Source path does not exist: {s}")
            clean_sources.append(s)
            resolved_norm.append(p.resolve().as_posix())

        raw_mc = body.get("max_concurrency", self.max_concurrency)
        if isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or not (1 <= raw_mc <= 64):
            return json_error(422, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")

        raw_prio = body.get("priority", "normal")
        if not isinstance(raw_prio, str) or raw_prio not in ("low", "normal", "high"):
            return json_error(422, "ERR_INVALID_PRIORITY", "priority must be low, normal, or high")

        raw_idem = request.headers.get("Idempotency-Key")
        idem_key = raw_idem.strip() if isinstance(raw_idem, str) and raw_idem.strip() else None

        sources_fingerprint = json.dumps(resolved_norm, ensure_ascii=False)

        async with self._submit_lock:
            existing_kind, existing_job = await asyncio.to_thread(
                self.store.check_existing_submission,
                tenant_id,
                req_job_id,
                idem_key,
                sources_fingerprint,
            )
            if existing_kind == "forbidden_tenant":
                return json_error(
                    403,
                    "ERR_JOB_TENANT_CONFLICT",
                    "Requested job_id is already owned by another tenant",
                )
            if existing_kind == "conflict":
                return json_error(
                    409,
                    "ERR_CONFLICT",
                    "Conflicting sources or job_id for existing job_id / Idempotency-Key",
                )
            if existing_kind == "idempotent" and existing_job is not None:
                return web.json_response(existing_job, status=200)

            if self.pipeline.is_queue_full():
                return json_error(
                    429,
                    "ERR_QUEUE_FULL",
                    "Local job queue has reached capacity",
                    headers={"Retry-After": "1"},
                )

            effective_job_id = req_job_id or f"job-{uuid.uuid4().hex[:12]}"
            try:
                await self.clients.probe_broker_admission(f"{tenant_id}:{idem_key or effective_job_id}")
            except BrokerCongestedError as bce:
                return json_error(
                    429,
                    "ERR_DOWNSTREAM_BACKPRESSURE",
                    str(bce),
                    headers={"Retry-After": str(bce.retry_after)},
                )

            res_kind, created_job = await asyncio.to_thread(
                self.store.create_job_atomic,
                tenant_id,
                effective_job_id,
                clean_sources,
                sources_fingerprint,
                raw_mc,
                raw_prio,
                self.bucket,
                idem_key,
            )
            if res_kind == "forbidden_tenant":
                return json_error(403, "ERR_JOB_TENANT_CONFLICT", "job_id owned by another tenant")
            if res_kind == "conflict":
                return json_error(409, "ERR_CONFLICT", "Submission conflict detected")
            if res_kind == "idempotent" and created_job is not None:
                return web.json_response(created_job, status=200)

            assert created_job is not None
            enqueued = await self.pipeline.enqueue_job(
                effective_job_id, priority=raw_prio, allow_overflow=False
            )
            if not enqueued:
                return json_error(
                    429,
                    "ERR_QUEUE_FULL",
                    "Queue capacity reached",
                    headers={"Retry-After": "1"},
                )
            return web.json_response(created_job, status=202)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, _, err_resp = _extract_header_tenant(request)
        if err_resp is not None or tenant_id is None:
            return err_resp or json_error(400, "ERR_INVALID_TENANT", "Invalid tenant")

        pag = _parse_pagination(request)
        if isinstance(pag, web.Response):
            return pag
        limit, offset = pag
        status_filter = request.query.get("status")
        data = await asyncio.to_thread(
            self.store.list_jobs, tenant_id, status_filter, limit, offset
        )
        return web.json_response(data, status=200)

    async def handle_get_job(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        auth = await self._authorize_job_access(request, job_id)
        if isinstance(auth, web.Response):
            return auth
        tenant_id, ver, _, _ = auth

        cached, degraded = await self.clients.cache_get_versioned(tenant_id, "job", job_id, ver)
        if cached is not None and not degraded:
            return web.json_response(cached, status=200)

        fresh = await asyncio.to_thread(self.store.get_job_with_version, job_id)
        if fresh is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"Job not found: {job_id}")
        job_dict, ver2 = fresh

        if degraded:
            job_dict["degraded_cache"] = True
            return web.json_response(job_dict, status=200)

        put_ok = await self.clients.cache_put_versioned(
            tenant_id, "job", job_id, ver2, job_dict, ttl_sec=30
        )
        job_dict["degraded_cache"] = not put_ok
        return web.json_response(job_dict, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        auth = await self._authorize_job_access(request, job_id)
        if isinstance(auth, web.Response):
            return auth
        tenant_id, ver, _, _ = auth

        cached, degraded = await self.clients.cache_get_versioned(
            tenant_id, "summary", job_id, ver
        )
        if cached is not None and not degraded:
            return web.json_response(cached, status=200)

        fresh = await asyncio.to_thread(self.store.get_summary_with_version, job_id)
        if fresh is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"Job not found: {job_id}")
        summary_dict, ver2 = fresh

        if degraded:
            summary_dict["degraded_cache"] = True
            return web.json_response(summary_dict, status=200)

        put_ok = await self.clients.cache_put_versioned(
            tenant_id, "summary", job_id, ver2, summary_dict, ttl_sec=30
        )
        summary_dict["degraded_cache"] = not put_ok
        return web.json_response(summary_dict, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        auth = await self._authorize_job_access(request, job_id)
        if isinstance(auth, web.Response):
            return auth

        pag = _parse_pagination(request)
        if isinstance(pag, web.Response):
            return pag
        limit, offset = pag
        error_code = request.query.get("error_code")
        stage = request.query.get("stage")

        res = await asyncio.to_thread(
            self.store.query_dlq, job_id, error_code, stage, limit, offset
        )
        if res is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"Job not found: {job_id}")
        return web.json_response(res, status=200)

    async def handle_replay_dlq(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        auth = await self._authorize_job_access(request, job_id)
        if isinstance(auth, web.Response):
            return auth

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

        result = await self.pipeline.replay_dlq(
            job_id=job_id,
            error_code=error_code,
            stage=stage,
            dlq_ids=dlq_ids,
            dry_run=dry_run,
            override_fixes=override_fixes,
        )
        if result is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"Job not found: {job_id}")
        return web.json_response(result, status=200)

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        auth = await self._authorize_job_access(request, job_id)
        if isinstance(auth, web.Response):
            return auth
        _, _, _, priority = auth

        info = await asyncio.to_thread(self.store.get_job_with_version, job_id)
        if info is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"Job not found: {job_id}")
        job_dict, _ = info

        if job_dict["status"] == "completed":
            return web.json_response(job_dict, status=200)

        if job_dict["status"] == "failed":
            await asyncio.to_thread(self.store.set_job_status, job_id, "queued", None)
            await self.pipeline.enqueue_job(job_id, priority=priority, allow_overflow=True)
            refreshed = await asyncio.to_thread(self.store.get_job_with_version, job_id)
            return web.json_response(refreshed[0] if refreshed else job_dict, status=202)

        await self.pipeline.enqueue_job(job_id, priority=priority, allow_overflow=True)
        return web.json_response(job_dict, status=200)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        comp_health = await self.clients.check_all_health()
        counts = await asyncio.to_thread(self.store.get_job_counts_by_status)
        degraded = any(v != "ok" for v in comp_health.values())

        return web.json_response(
            {
                "queue_depth": self.pipeline.queue_depth,
                "queue_capacity": self.queue_capacity,
                "active_jobs": self.pipeline.active_jobs_count,
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.pipeline.stage_metrics.snapshot(),
                "components": {
                    name: {
                        "status": comp_health[name],
                        "errors": self.clients.component_errors[name],
                    }
                    for name in ("broker", "cache", "objectstore")
                },
                "degraded_mode": degraded,
            },
            status=200,
        )


@web.middleware
async def error_formatting_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPException as http_exc:
        if http_exc.content_type == "application/json" and http_exc.text:
            return http_exc
        return json_error(
            http_exc.status,
            f"ERR_HTTP_{http_exc.status}",
            http_exc.reason or "HTTP error",
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return json_error(500, "ERR_INTERNAL", str(exc))


def build_web_app(hub: HubApplication) -> web.Application:
    app = web.Application(
        middlewares=[error_formatting_middleware],
        client_max_size=16 * 1024 * 1024,
    )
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

    hub = HubApplication(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = build_web_app(hub)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
