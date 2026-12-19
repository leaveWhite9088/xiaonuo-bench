#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口（Stage 2 支持多租户严格隔离、优先级抢占调度与老库无缝接管）。"""
from __future__ import annotations

import argparse
import asyncio
import heapq
import json
from pathlib import Path
import time
from typing import Any
import uuid

from aiohttp import web

from streamforge.clients import DownstreamClients, DownstreamCongestedError
from streamforge.parser import is_valid_tenant_id
from streamforge.pipeline import (
    PipelineEngine,
    StageMetrics,
    clean_record,
    resolve_record_tenant_id,
    try_parse_raw_payload,
)
from streamforge.storage import StateStore

PRIORITY_RANK: dict[str, int] = {
    "high": 0,
    "normal": 1,
    "low": 2,
}


def json_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def extract_caller_tenant(request: web.Request) -> tuple[str | None, web.Response | None]:
    """提取并校验 X-Tenant-ID 请求头（大小写不敏感），缺省返回 'default'。"""
    raw = request.headers.get("X-Tenant-ID")
    if raw is None:
        return "default", None
    tid = raw.strip()
    if not tid or not is_valid_tenant_id(tid):
        return None, json_error(
            400,
            "INVALID_TENANT_ID",
            "X-Tenant-ID must match ^[A-Za-z0-9._-]{1,64}$",
        )
    return tid, None


class HubRuntime:
    """管理 Hub 全局调度器、优先级抢占排队（含多租户公平防饥饿）、背压准入与后台恢复协程。"""

    def __init__(
        self,
        *,
        state_dir: str,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str,
        max_concurrency: int,
        queue_capacity: int,
    ) -> None:
        self.started_monotonic = time.monotonic()
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))
        self.store = StateStore(state_dir)
        self.clients = DownstreamClients(
            broker_url=broker_url,
            cache_url=cache_url,
            objectstore_url=objectstore_url,
            bucket=bucket,
        )
        self.stage_metrics = StageMetrics()
        self.engine = PipelineEngine(
            store=self.store,
            clients=self.clients,
            stage_metrics=self.stage_metrics,
            global_concurrency=self.max_concurrency,
        )

        # 优先级抢占堆: (priority_rank, enqueue_seq, job_id)
        # priority_rank: high(0) < normal(1) < low(2)，同优先级按 enqueue_seq 先来先服务！
        self._pq: list[tuple[int, int, str]] = []
        self._enqueued_ids: set[str] = set()
        self._active_ids: set[str] = set()
        self._enqueue_seq: int = 0
        self._queue_cond: asyncio.Condition | None = None
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._stopping = False

    def queue_depth(self) -> int:
        return len(self._pq)

    def active_count(self) -> int:
        return len(self._active_ids)

    def can_enqueue_sync(self) -> bool:
        return len(self._pq) < self.queue_capacity

    async def enqueue_job(self, job_id: str, priority: str = "normal", *, force: bool = False) -> bool:
        if job_id in self._enqueued_ids or job_id in self._active_ids:
            return True
        if not force and len(self._pq) >= self.queue_capacity:
            return False
        rank = PRIORITY_RANK.get(priority, 1)
        self._enqueue_seq += 1
        heapq.heappush(self._pq, (rank, self._enqueue_seq, job_id))
        self._enqueued_ids.add(job_id)
        if self._queue_cond is not None:
            async with self._queue_cond:
                self._queue_cond.notify(1)
        return True

    async def _worker_loop(self, worker_idx: int) -> None:
        assert self._queue_cond is not None
        while not self._stopping:
            job_id: str | None = None
            async with self._queue_cond:
                while not self._stopping and not self._pq:
                    await self._queue_cond.wait()
                if self._stopping:
                    return
                _rank, _seq, job_id = heapq.heappop(self._pq)
                self._enqueued_ids.discard(job_id)
                self._active_ids.add(job_id)

            try:
                await self.engine.run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.store.run_async(
                    self.store.mark_job_status,
                    job_id,
                    "failed",
                    error_message=str(exc)[:500],
                )
            finally:
                self._active_ids.discard(job_id)

    async def start(self) -> None:
        self._stopping = False
        self._queue_cond = asyncio.Condition()
        await self.clients.start()

        for i in range(self.max_concurrency):
            self._worker_tasks.append(asyncio.create_task(self._worker_loop(i)))

        # 自动扫描并接管恢复 state_dir 中未完成（包含 Stage 1 遗留的在途作业）
        unfinished = await self.store.run_async(self.store.get_unfinished_jobs)
        for job in unfinished:
            await self.enqueue_job(job["job_id"], job.get("priority", "normal"), force=True)

    async def stop(self) -> None:
        self._stopping = True
        if self._queue_cond is not None:
            async with self._queue_cond:
                self._queue_cond.notify_all()
        for t in self._worker_tasks:
            t.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
        self._worker_tasks.clear()
        await self.clients.close()
        self.store.close()


# -------------------- HTTP Handlers --------------------


async def handle_health(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    comps = await rt.clients.check_health()
    status = "ok" if all(v == "ok" for v in comps.values()) else "degraded"
    uptime = round(time.monotonic() - rt.started_monotonic, 3)
    return web.json_response(
        {
            "status": status,
            "components": comps,
            "uptime_sec": uptime,
        },
        status=200,
    )


def _resolve_submit_tenant(request: web.Request, body: dict[str, Any]) -> tuple[str | None, web.Response | None]:
    """
    校验并合并 X-Tenant-ID 请求头与 JSON 体中的 tenant_id：
    - 两者同时显式提供且不一致 -> 返回 400
    - 任一提供但格式非法 -> 返回 422
    - 均未提供 -> "default"
    """
    hdr_raw = request.headers.get("X-Tenant-ID")
    hdr_tid: str | None = None
    if hdr_raw is not None:
        hdr_tid = hdr_raw.strip()
        if not hdr_tid or not is_valid_tenant_id(hdr_tid):
            return None, json_error(422, "INVALID_TENANT_ID", "Invalid X-Tenant-ID header")

    body_raw = body.get("tenant_id")
    body_tid: str | None = None
    if body_raw is not None:
        if not isinstance(body_raw, str) or not is_valid_tenant_id(body_raw.strip()):
            return None, json_error(422, "INVALID_TENANT_ID", "Invalid tenant_id in request body")
        body_tid = body_raw.strip()

    if hdr_tid is not None and body_tid is not None and hdr_tid != body_tid:
        return None, json_error(
            400,
            "TENANT_MISMATCH",
            f"Header X-Tenant-ID ('{hdr_tid}') conflicts with body tenant_id ('{body_tid}')",
        )

    return hdr_tid or body_tid or "default", None


def _validate_submit_payload(
    request: web.Request, body: Any
) -> tuple[dict[str, Any] | None, web.Response | None]:
    if not isinstance(body, dict):
        return None, json_error(400, "INVALID_JSON", "Request body must be a JSON object")

    tenant_id, t_err = _resolve_submit_tenant(request, body)
    if t_err is not None or tenant_id is None:
        return None, t_err

    raw_job_id = body.get("job_id")
    job_id: str | None = None
    if raw_job_id is not None:
        if not isinstance(raw_job_id, str) or not raw_job_id.strip():
            return None, json_error(400, "INVALID_JOB_ID", "job_id must be a non-empty string")
        job_id = raw_job_id.strip()

    sources = body.get("sources")
    if not isinstance(sources, list) or len(sources) == 0:
        return None, json_error(400, "INVALID_SOURCES", "sources must be a non-empty list of existing paths")

    validated_sources: list[str] = []
    for s in sources:
        if not isinstance(s, str) or not s.strip():
            return None, json_error(400, "INVALID_SOURCE_ITEM", "Each source must be a non-empty string path")
        p = Path(s)
        if not p.exists():
            return None, json_error(400, "SOURCE_NOT_FOUND", f"Source path does not exist: {s}")
        validated_sources.append(s)

    max_conc = body.get("max_concurrency", 4)
    if isinstance(max_conc, bool) or not isinstance(max_conc, int) or not (1 <= max_conc <= 64):
        return None, json_error(422, "INVALID_MAX_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")

    priority = body.get("priority", "normal")
    if not isinstance(priority, str) or priority not in ("low", "normal", "high"):
        return None, json_error(422, "INVALID_PRIORITY", "priority must be one of: low, normal, high")

    return {
        "job_id": job_id,
        "tenant_id": tenant_id,
        "sources": validated_sources,
        "max_concurrency": max_conc,
        "priority": priority,
    }, None


async def handle_submit_job(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    try:
        body = await request.json()
    except Exception:
        return json_error(400, "MALFORMED_JSON", "Failed to parse JSON body")

    parsed, err_resp = _validate_submit_payload(request, body)
    if err_resp is not None or parsed is None:
        return err_resp  # type: ignore[return-value]

    idem_hdr = request.headers.get("Idempotency-Key")
    idem_key = idem_hdr.strip() if idem_hdr and idem_hdr.strip() else None
    tenant_id = parsed["tenant_id"]

    broker_congested, broker_ra = rt.clients.is_broker_congested()

    def _can_accept_new() -> bool:
        if broker_congested:
            return False
        return rt.can_enqueue_sync()

    outcome, info = await rt.store.run_async(
        rt.store.create_or_get_job,
        job_id=parsed["job_id"],
        tenant_id=tenant_id,
        sources=parsed["sources"],
        max_concurrency=parsed["max_concurrency"],
        priority=parsed["priority"],
        idem_key=idem_key,
        auto_job_id_fn=lambda: f"job-{uuid.uuid4().hex[:12]}",
        can_enqueue_fn=_can_accept_new,
    )

    if outcome == "existing":
        return web.json_response(rt.engine.public_job_view(info, False), status=200)
    if outcome == "forbidden":
        return json_error(403, "CROSS_TENANT_FORBIDDEN", info["message"])
    if outcome == "conflict":
        return json_error(409, "IDEMPOTENCY_CONFLICT", info["message"])
    if outcome == "backpressure":
        ra = str(max(1, broker_ra if broker_congested else 2))
        return json_error(
            429,
            "BACKPRESSURE_QUEUE_FULL",
            info["message"],
            headers={"Retry-After": ra},
        )

    job_id = info["job_id"]
    try:
        await rt.clients.publish_broker_idempotent(
            topic="jobs:events",
            payload={
                "event": "job_submitted",
                "job_id": job_id,
                "tenant_id": tenant_id,
                "priority": parsed["priority"],
            },
            idem_key=f"submit-ev:{tenant_id}:{job_id}",
            max_attempts=2,
            raise_on_congestion=True,
        )
    except DownstreamCongestedError as cong:
        def _rollback_job() -> None:
            with rt.store._lock:
                rt.store._conn.execute("DELETE FROM idempotency_keys WHERE job_id = ?", (job_id,))
                rt.store._conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
                rt.store._conn.commit()

        await rt.store.run_async(_rollback_job)
        return json_error(
            429,
            "BROKER_CONGESTED",
            str(cong),
            headers={"Retry-After": str(cong.retry_after)},
        )
    except Exception:
        pass

    await rt.enqueue_job(job_id, parsed["priority"], force=True)
    return web.json_response(rt.engine.public_job_view(info, False), status=202)


async def handle_list_jobs(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    caller_tenant, t_err = extract_caller_tenant(request)
    if t_err is not None or caller_tenant is None:
        return t_err  # type: ignore[return-value]

    status = request.query.get("status")
    if status is not None and status not in ("queued", "running", "completed", "failed"):
        return json_error(400, "INVALID_STATUS", "Invalid status filter")
    try:
        limit = int(request.query.get("limit", "100"))
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        return json_error(400, "INVALID_PAGINATION", "limit and offset must be integers")
    if limit < 1 or limit > 1000 or offset < 0:
        return json_error(400, "INVALID_PAGINATION", "limit must be in [1, 1000] and offset >= 0")

    total, items = await rt.store.run_async(
        rt.store.list_jobs,
        status=status,
        tenant_id=caller_tenant,
        limit=limit,
        offset=offset,
    )
    views = [rt.engine.public_job_view(it, False) for it in items]
    return web.json_response(
        {
            "tenant_id": caller_tenant,
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": views,
        },
        status=200,
    )


async def _load_authorized_job(
    rt: HubRuntime, request: web.Request, job_id: str
) -> tuple[dict[str, Any] | None, str | None, web.Response | None]:
    caller_tenant, t_err = extract_caller_tenant(request)
    if t_err is not None or caller_tenant is None:
        return None, None, t_err

    job = await rt.store.run_async(rt.store.get_job, job_id)
    if job is None:
        return None, caller_tenant, json_error(404, "JOB_NOT_FOUND", f"Job '{job_id}' not found")

    job_tenant = job.get("tenant_id") or "default"
    if job_tenant != caller_tenant:
        return None, caller_tenant, json_error(
            403,
            "CROSS_TENANT_FORBIDDEN",
            f"Access to job '{job_id}' denied for tenant '{caller_tenant}'",
        )
    return job, caller_tenant, None


async def handle_get_job(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    job_id = request.match_info["job_id"]

    job, caller_tenant, err_resp = await _load_authorized_job(rt, request, job_id)
    if err_resp is not None or job is None or caller_tenant is None:
        return err_resp  # type: ignore[return-value]

    cur_ver = int(job["version"])
    cache_key = rt.engine.job_cache_key(caller_tenant, job_id)
    cached, degraded = await rt.clients.cache_get_versioned(cache_key, min_version=cur_ver)
    if cached is not None and (cached.get("tenant_id") or "default") == caller_tenant:
        cached["degraded_cache"] = False
        return web.json_response(cached, status=200)

    view = rt.engine.public_job_view(job, degraded)
    if not degraded:
        ttl = 120 if job["status"] in ("completed", "failed") else 5
        put_deg = await rt.clients.cache_put_versioned(cache_key, view, cur_ver, ttl_sec=ttl)
        if put_deg:
            view["degraded_cache"] = True
    return web.json_response(view, status=200)


async def handle_get_job_summary(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    job_id = request.match_info["job_id"]

    job, caller_tenant, err_resp = await _load_authorized_job(rt, request, job_id)
    if err_resp is not None or job is None or caller_tenant is None:
        return err_resp  # type: ignore[return-value]

    summary, cur_ver = await rt.store.run_async(rt.store.build_summary, job_id)
    if summary is None:
        return json_error(404, "JOB_NOT_FOUND", f"Job '{job_id}' not found")

    cache_key = rt.engine.summary_cache_key(caller_tenant, job_id)
    cached, degraded = await rt.clients.cache_get_versioned(cache_key, min_version=cur_ver)
    if cached is not None and (cached.get("tenant_id") or "default") == caller_tenant:
        cached["degraded_cache"] = False
        return web.json_response(cached, status=200)

    summary["degraded_cache"] = degraded
    if not degraded:
        ttl = 120 if summary["status"] in ("completed", "failed") else 5
        put_deg = await rt.clients.cache_put_versioned(cache_key, summary, cur_ver, ttl_sec=ttl)
        if put_deg:
            summary["degraded_cache"] = True
    return web.json_response(summary, status=200)


async def handle_get_job_dlq(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    job_id = request.match_info["job_id"]

    job, caller_tenant, err_resp = await _load_authorized_job(rt, request, job_id)
    if err_resp is not None or job is None or caller_tenant is None:
        return err_resp  # type: ignore[return-value]

    error_code = request.query.get("error_code") or None
    stage = request.query.get("stage") or None
    try:
        limit = int(request.query.get("limit", "100"))
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        return json_error(400, "INVALID_PAGINATION", "limit and offset must be integers")
    if limit < 1 or limit > 1000 or offset < 0:
        return json_error(400, "INVALID_PAGINATION", "limit must be in [1, 1000] and offset >= 0")

    total, items = await rt.store.run_async(
        rt.store.query_dlq,
        job_id,
        error_code=error_code,
        stage=stage,
        include_replayed=True,
        limit=limit,
        offset=offset,
    )
    return web.json_response(
        {
            "job_id": job_id,
            "tenant_id": caller_tenant,
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": items,
        },
        status=200,
    )


async def handle_replay_job_dlq(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    job_id = request.match_info["job_id"]

    job, caller_tenant, err_resp = await _load_authorized_job(rt, request, job_id)
    if err_resp is not None or job is None or caller_tenant is None:
        return err_resp  # type: ignore[return-value]

    if request.can_read_body:
        raw_bytes = await request.read()
        if raw_bytes.strip():
            try:
                body = json.loads(raw_bytes.decode("utf-8"))
            except Exception:
                return json_error(400, "MALFORMED_JSON", "Invalid JSON body")
        else:
            body = {}
    else:
        body = {}

    if not isinstance(body, dict):
        return json_error(400, "INVALID_BODY", "Replay request body must be a JSON object")

    error_code = body.get("error_code")
    if error_code is not None and not isinstance(error_code, str):
        return json_error(400, "INVALID_ERROR_CODE", "error_code must be a string")

    stage = body.get("stage")
    if stage is not None and (not isinstance(stage, str) or stage not in ("parse", "clean")):
        return json_error(400, "INVALID_STAGE", "stage must be 'parse' or 'clean'")

    dlq_ids = body.get("dlq_ids")
    if dlq_ids is not None:
        if not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids):
            return json_error(400, "INVALID_DLQ_IDS", "dlq_ids must be a list of strings")

    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return json_error(400, "INVALID_DRY_RUN", "dry_run must be a boolean")

    override_fixes = body.get("override_fixes")
    if override_fixes is not None and not isinstance(override_fixes, dict):
        return json_error(400, "INVALID_OVERRIDE_FIXES", "override_fixes must be a JSON object")

    key_tmpl = rt.engine.clean_object_key_template(job_id)

    replay_out = await rt.store.run_async(
        rt.store.execute_dlq_replay,
        job_id=job_id,
        error_code=error_code,
        stage=stage,
        dlq_ids=dlq_ids,
        dry_run=dry_run,
        override_fixes=override_fixes,
        clean_fn=clean_record,
        parse_raw_fn=try_parse_raw_payload,
        object_key_template=key_tmpl,
        resolve_record_tenant_fn=resolve_record_tenant_id,
    )

    assigned_part = replay_out["assigned_part"]
    res = replay_out["result"]

    if not dry_run:
        if assigned_part is not None:
            await rt.clients.put_object_idempotent(
                key=assigned_part["object_key"],
                data=assigned_part["payload_ndjson"].encode("utf-8"),
                idem_key=f"part:{job_id}:{assigned_part['part_seq']}",
                content_type="application/x-ndjson",
            )
            await rt.store.run_async(
                rt.store.mark_part_uploaded,
                job_id,
                int(assigned_part["part_seq"]),
            )
        if res["resolved"] > 0:
            updated_job = await rt.store.run_async(rt.store.get_job, job_id)
            summary = await rt.engine.write_summary_to_objectstore(job_id)
            if updated_job is not None:
                ver = int(updated_job["version"])
                await rt.clients.cache_put_versioned(
                    rt.engine.job_cache_key(caller_tenant, job_id),
                    rt.engine.public_job_view(updated_job, False),
                    ver,
                )
                await rt.clients.cache_put_versioned(
                    rt.engine.summary_cache_key(caller_tenant, job_id),
                    summary,
                    ver,
                )

    return web.json_response(res, status=200)


async def handle_resume_job(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    job_id = request.match_info["job_id"]

    job, caller_tenant, err_resp = await _load_authorized_job(rt, request, job_id)
    if err_resp is not None or job is None or caller_tenant is None:
        return err_resp  # type: ignore[return-value]

    if job["status"] == "completed":
        await rt.engine.flush_pending_uploads(job_id, caller_tenant)
        return web.json_response(rt.engine.public_job_view(job, False), status=200)

    if job["status"] == "failed":
        job = await rt.store.run_async(rt.store.mark_job_status, job_id, "queued")
        assert job is not None

    await rt.enqueue_job(job_id, job.get("priority", "normal"), force=True)
    return web.json_response(rt.engine.public_job_view(job, False), status=202)


async def handle_metrics(request: web.Request) -> web.Response:
    rt: HubRuntime = request.app["runtime"]
    counts = await rt.store.run_async(rt.store.count_jobs_by_status)
    comps_health = await rt.clients.check_health()
    degraded_mode = any(v != "ok" for v in comps_health.values())

    return web.json_response(
        {
            "queue_depth": rt.queue_depth(),
            "queue_capacity": rt.queue_capacity,
            "active_jobs": rt.active_count(),
            "completed_jobs": counts.get("completed", 0),
            "failed_jobs": counts.get("failed", 0),
            "stages": rt.stage_metrics.snapshot(),
            "components": {
                name: {
                    "status": comps_health.get(name, "down"),
                    "errors": rt.clients.component_errors.get(name, 0),
                }
                for name in ("broker", "cache", "objectstore")
            },
            "degraded_mode": degraded_mode,
        },
        status=200,
    )


def create_app(runtime: HubRuntime) -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app["runtime"] = runtime

    async def _on_startup(app_inst: web.Application) -> None:
        await app_inst["runtime"].start()

    async def _on_cleanup(app_inst: web.Application) -> None:
        await app_inst["runtime"].stop()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/v1/jobs", handle_submit_job)
    app.router.add_get("/api/v1/jobs", handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", handle_get_job_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", handle_get_job_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", handle_replay_job_dlq)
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

    rt = HubRuntime(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = create_app(rt)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
