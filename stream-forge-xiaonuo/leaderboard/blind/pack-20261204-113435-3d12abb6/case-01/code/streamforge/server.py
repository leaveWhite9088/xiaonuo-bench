#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务化与多组件协同。"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time
from typing import Any
import uuid

import aiohttp
from aiohttp import web

from streamforge.clients import BrokerClient, CacheClient, ObjectStoreClient
from streamforge.parser import TENANT_RE
from streamforge.pipeline import JobExecutor, PipelineMetrics, clean_record
from streamforge.storage import StateStore

_PRIORITY_WEIGHT = {"high": 0, "normal": 1, "low": 2}


def _err_resp(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _extract_tenant_from_header(request: web.Request) -> tuple[str | None, web.Response | None]:
    raw = request.headers.get("X-Tenant-ID")
    if raw is None or not raw.strip():
        return "default", None
    t = raw.strip()
    if not TENANT_RE.match(t):
        return None, _err_resp(400, "ERR_INVALID_TENANT", "invalid X-Tenant-ID format")
    return t, None


class HubService:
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
        self.store = StateStore(state_dir)
        self.bucket = bucket
        self.default_max_concurrency = max(1, max_concurrency)
        self.queue_capacity = max(1, queue_capacity)
        self.start_time = time.monotonic()
        self.metrics = PipelineMetrics()

        self.session: aiohttp.ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None
        self.executor: JobExecutor | None = None

        self._job_queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._enqueue_seq = 0
        self._queued_ids: set[str] = set()
        self._active_ids: set[str] = set()
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._replay_locks: dict[str, asyncio.Lock] = {}

    def _get_replay_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._replay_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._replay_locks[job_id] = lock
        return lock

    async def startup(self, _app: web.Application) -> None:
        connector = aiohttp.TCPConnector(limit=128)
        self.session = aiohttp.ClientSession(connector=connector)
        self.broker = BrokerClient(self._broker_url, self.session)
        self.cache = CacheClient(self._cache_url, self.session)
        self.objectstore = ObjectStoreClient(self._objectstore_url, self.session)
        self.executor = JobExecutor(
            store=self.store,
            bucket=self.bucket,
            objectstore=self.objectstore,
            broker=self.broker,
            cache=self.cache,
            metrics=self.metrics,
        )

        # 启动后台作业调度协程（槽位数受 max_concurrency 控制，支持优先级抢占）
        worker_count = max(1, self.default_max_concurrency)
        for _ in range(worker_count):
            self._worker_tasks.append(asyncio.create_task(self._job_worker()))

        # 自动扫描并恢复未完成作业（含 Stage 1 老库在途作业无缝接管）
        unfinished = await asyncio.to_thread(self.store.list_unfinished_jobs)
        for job in unfinished:
            await self.enqueue_job(job["job_id"], job.get("priority", "normal"))

    async def cleanup(self, _app: web.Application) -> None:
        for t in self._worker_tasks:
            t.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
        if self.session is not None:
            await self.session.close()
        self.store.close()

    async def _job_worker(self) -> None:
        assert self.executor is not None
        while True:
            _prio, _seq, job_id = await self._job_queue.get()
            self._queued_ids.discard(job_id)
            self._active_ids.add(job_id)
            try:
                await self.executor.run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self._active_ids.discard(job_id)
                self._job_queue.task_done()

    async def enqueue_job(self, job_id: str, priority: str = "normal") -> None:
        if job_id not in self._queued_ids and job_id not in self._active_ids:
            self._queued_ids.add(job_id)
            self._enqueue_seq += 1
            weight = _PRIORITY_WEIGHT.get(priority, 1)
            await self._job_queue.put((weight, self._enqueue_seq, job_id))

    # ---- HTTP Handlers ----

    async def handle_health(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore
        b_st, c_st, o_st = await asyncio.gather(
            self.broker.health_check(),
            self.cache.health_check(),
            self.objectstore.health_check(),
        )
        overall = "ok" if (b_st == "ok" and c_st == "ok" and o_st == "ok") else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": {
                    "broker": b_st,
                    "cache": c_st,
                    "objectstore": o_st,
                },
                "uptime_sec": round(time.monotonic() - self.start_time, 3),
            }
        )

    async def handle_create_job(self, request: web.Request) -> web.Response:
        assert self.broker is not None
        hdr_tenant, err_resp = _extract_tenant_from_header(request)
        if err_resp is not None or hdr_tenant is None:
            return err_resp  # type: ignore[return-value]
        has_hdr_tenant = bool(request.headers.get("X-Tenant-ID") and request.headers.get("X-Tenant-ID", "").strip())

        try:
            body = await request.json()
        except Exception:
            return _err_resp(400, "ERR_INVALID_JSON", "request body must be valid JSON")

        if not isinstance(body, dict):
            return _err_resp(400, "ERR_INVALID_BODY", "request body must be a JSON object")

        body_tenant = body.get("tenant_id")
        if body_tenant is not None:
            if not isinstance(body_tenant, str) or not TENANT_RE.match(body_tenant.strip()):
                return _err_resp(400, "ERR_INVALID_TENANT", "invalid tenant_id in request body")
            bt = body_tenant.strip()
            if has_hdr_tenant and bt != hdr_tenant:
                return _err_resp(400, "ERR_TENANT_MISMATCH", "X-Tenant-ID header and body tenant_id mismatch")
            tenant_id = bt
        else:
            tenant_id = hdr_tenant

        sources = body.get("sources")
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
            return _err_resp(400, "ERR_INVALID_SOURCES", "sources must be a non-empty list of path strings")

        norm_sources = [s.strip() for s in sources]
        for s in norm_sources:
            if not Path(s).exists():
                return _err_resp(422, "ERR_SOURCE_NOT_FOUND", f"source path does not exist: {s}")

        raw_conc = body.get("max_concurrency", self.default_max_concurrency)
        if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or not (1 <= raw_conc <= 64):
            return _err_resp(400, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in ("low", "normal", "high"):
            return _err_resp(400, "ERR_INVALID_PRIORITY", "priority must be one of low, normal, high")

        raw_job_id = body.get("job_id")
        if raw_job_id is None:
            job_id = f"job-{uuid.uuid4().hex[:12]}"
        elif isinstance(raw_job_id, str) and raw_job_id.strip():
            job_id = raw_job_id.strip()
        else:
            return _err_resp(400, "ERR_INVALID_JOB_ID", "job_id must be a non-empty string")

        idem_key = request.headers.get("Idempotency-Key")
        if idem_key is not None:
            idem_key = idem_key.strip() or None

        existing = await asyncio.to_thread(self.store.get_job, job_id)
        if existing is None and idem_key is None:
            bp_sec = self.broker.backpressure_remaining_sec()
            if len(self._queued_ids) >= self.queue_capacity or bp_sec > 0:
                ra = str(max(1, bp_sec))
                return _err_resp(
                    429,
                    "ERR_BACKPRESSURE",
                    "hub queue or downstream broker is congested",
                    headers={"Retry-After": ra},
                )

        outcome, job = await asyncio.to_thread(
            self.store.create_or_get_job,
            job_id=job_id,
            tenant_id=tenant_id,
            sources=norm_sources,
            max_concurrency=raw_conc,
            priority=priority,
            idempotency_key=idem_key,
        )
        if outcome == "forbidden":
            return _err_resp(403, "ERR_FORBIDDEN", "job_id belongs to another tenant")
        if outcome == "conflict":
            return _err_resp(409, "ERR_IDEMPOTENCY_CONFLICT", "job_id or Idempotency-Key conflicts with different sources")
        if outcome == "existing":
            return web.json_response(job, status=200)

        await self.enqueue_job(job["job_id"], priority)
        return web.json_response(job, status=202)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = _extract_tenant_from_header(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        status_filter = request.query.get("status")
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return _err_resp(400, "ERR_INVALID_QUERY", "limit and offset must be integers")
        limit = max(1, min(1000, limit))
        offset = max(0, offset)

        total, items = await asyncio.to_thread(
            self.store.list_jobs, tenant_id=tenant_id, status=status_filter, limit=limit, offset=offset
        )
        return web.json_response(
            {"tenant_id": tenant_id, "total": total, "offset": offset, "limit": limit, "items": items}
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        assert self.cache is not None
        tenant_id, err_resp = _extract_tenant_from_header(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        cache_key = f"t:{tenant_id}:job:{job_id}:status"

        cached, cache_ok = await self.cache.get_json(cache_key)
        if cached is not None and cache_ok and cached.get("tenant_id") == tenant_id:
            cached["degraded_cache"] = False
            return web.json_response(cached)

        job = await asyncio.to_thread(self.store.get_job, job_id)
        if job is None:
            return _err_resp(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id") != tenant_id:
            return _err_resp(403, "ERR_FORBIDDEN", f"job {job_id} belongs to another tenant")

        if cache_ok:
            ttl = 60 if job["status"] in ("completed", "failed") else 2
            ok = await self.cache.put_json(cache_key, job, ttl_sec=ttl)
            job["degraded_cache"] = not ok
        else:
            job["degraded_cache"] = True

        return web.json_response(job)

    async def handle_get_job_summary(self, request: web.Request) -> web.Response:
        assert self.cache is not None
        tenant_id, err_resp = _extract_tenant_from_header(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        cache_key = f"t:{tenant_id}:job:{job_id}:summary"

        cached, cache_ok = await self.cache.get_json(cache_key)
        if cached is not None and cache_ok:
            # 二次校验作业归属（防止任何缓存污染）
            job_check = await asyncio.to_thread(self.store.get_job, job_id)
            if job_check is None:
                return _err_resp(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
            if job_check.get("tenant_id") != tenant_id:
                return _err_resp(403, "ERR_FORBIDDEN", f"job {job_id} belongs to another tenant")
            cached["degraded_cache"] = False
            return web.json_response(cached)

        job = await asyncio.to_thread(self.store.get_job, job_id)
        if job is None:
            return _err_resp(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id") != tenant_id:
            return _err_resp(403, "ERR_FORBIDDEN", f"job {job_id} belongs to another tenant")

        summary = await asyncio.to_thread(self.store.get_job_summary, job_id)
        if summary is None:
            return _err_resp(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")

        if cache_ok:
            ttl = 60 if summary["status"] in ("completed", "failed") else 2
            ok = await self.cache.put_json(cache_key, summary, ttl_sec=ttl)
            summary["degraded_cache"] = not ok
        else:
            summary["degraded_cache"] = True

        return web.json_response(summary)

    async def handle_list_dlq(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = _extract_tenant_from_header(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        job = await asyncio.to_thread(self.store.get_job, job_id)
        if job is None:
            return _err_resp(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id") != tenant_id:
            return _err_resp(403, "ERR_FORBIDDEN", f"job {job_id} belongs to another tenant")

        error_code = request.query.get("error_code")
        stage = request.query.get("stage")
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return _err_resp(400, "ERR_INVALID_QUERY", "limit and offset must be integers")
        limit = max(1, min(1000, limit))
        offset = max(0, offset)

        total, items = await asyncio.to_thread(
            self.store.list_dlq, job_id, error_code, stage, limit, offset
        )
        return web.json_response(
            {"job_id": job_id, "total": total, "offset": offset, "limit": limit, "items": items}
        )

    async def handle_dlq_replay(self, request: web.Request) -> web.Response:
        assert self.objectstore is not None and self.cache is not None
        tenant_id, err_resp = _extract_tenant_from_header(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        job = await asyncio.to_thread(self.store.get_job, job_id)
        if job is None:
            return _err_resp(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id") != tenant_id:
            return _err_resp(403, "ERR_FORBIDDEN", f"job {job_id} belongs to another tenant")

        try:
            raw_text = await request.text()
            body = json.loads(raw_text) if raw_text.strip() else {}
        except Exception:
            return _err_resp(400, "ERR_INVALID_JSON", "request body must be valid JSON")

        if not isinstance(body, dict):
            return _err_resp(400, "ERR_INVALID_BODY", "request body must be a JSON object")

        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = bool(body.get("dry_run", False))
        override_fixes = body.get("override_fixes")

        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return _err_resp(400, "ERR_INVALID_DLQ_IDS", "dlq_ids must be a list of strings")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return _err_resp(400, "ERR_INVALID_FIXES", "override_fixes must be a JSON object")

        lock = self._get_replay_lock(job_id)
        async with lock:
            rows = await asyncio.to_thread(
                self.store.query_dlq_for_replay, job_id, error_code, stage, dlq_ids
            )
            matched = len(rows)
            replayed = 0
            resolved = 0
            still_failed = 0
            skipped_already = 0

            resolved_records: list[tuple[str, dict[str, Any]]] = []
            failed_ids: list[str] = []

            for r in rows:
                if r["replayed"]:
                    skipped_already += 1
                    continue
                replayed += 1
                base_rec = dict(r["raw_record"]) if isinstance(r["raw_record"], dict) else {}
                if override_fixes:
                    base_rec.update(override_fixes)
                norm, err_c, _err_m = clean_record(base_rec)
                if err_c is None and norm is not None:
                    raw_t = base_rec.get("tenant_id")
                    norm["tenant_id"] = (
                        raw_t.strip()
                        if isinstance(raw_t, str) and TENANT_RE.match(raw_t.strip())
                        else tenant_id
                    )
                    resolved += 1
                    resolved_records.append((r["dlq_id"], norm))
                else:
                    still_failed += 1
                    failed_ids.append(r["dlq_id"])

            if not dry_run and (resolved_records or failed_ids):
                pending_part, _valid_cnt, _dup_cnt = await asyncio.to_thread(
                    self.store.apply_dlq_replay_results,
                    job_id=job_id,
                    resolved_records=resolved_records,
                    failed_dlq_ids=failed_ids,
                )
                if pending_part is not None:
                    part_seq, object_key, payload_bytes = pending_part
                    await self.objectstore.put_object(
                        self.bucket,
                        object_key,
                        payload_bytes,
                        idempotency_key=f"sf-put-{job_id}-p{part_seq}",
                    )
                    await asyncio.to_thread(self.store.mark_part_uploaded, job_id, part_seq)

                if resolved_records:
                    summary = await asyncio.to_thread(self.store.get_job_summary, job_id)
                    if summary is not None:
                        sum_bytes = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
                        await self.objectstore.put_object(
                            self.bucket,
                            f"jobs/{job_id}/summary.json",
                            sum_bytes,
                            idempotency_key=f"sf-sum-{job_id}-v{summary['conservation']['valid_records']}-d{summary['conservation']['dlq_records']}",
                        )
                    await self.cache.delete(f"t:{tenant_id}:job:{job_id}:status")
                    await self.cache.delete(f"t:{tenant_id}:job:{job_id}:summary")

            return web.json_response(
                {
                    "job_id": job_id,
                    "matched": matched,
                    "replayed": replayed,
                    "resolved": resolved,
                    "still_failed": still_failed,
                    "skipped_already_replayed": skipped_already,
                    "dry_run": dry_run,
                }
            )

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = _extract_tenant_from_header(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        job = await asyncio.to_thread(self.store.get_job, job_id)
        if job is None:
            return _err_resp(404, "ERR_JOB_NOT_FOUND", f"job {job_id} not found")
        if job.get("tenant_id") != tenant_id:
            return _err_resp(403, "ERR_FORBIDDEN", f"job {job_id} belongs to another tenant")

        if job["status"] == "completed":
            return web.json_response(job, status=200)
        if job_id in self._active_ids or job_id in self._queued_ids:
            return web.json_response(job, status=200)

        await asyncio.to_thread(self.store.set_job_status, job_id, "queued")
        await self.enqueue_job(job_id, job.get("priority", "normal"))
        updated = await asyncio.to_thread(self.store.get_job, job_id)
        return web.json_response(updated, status=202)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore
        counts = await asyncio.to_thread(self.store.get_job_counts_summary)
        degraded = (
            self.broker.status != "ok"
            or self.cache.status != "ok"
            or self.objectstore.status != "ok"
        )
        return web.json_response(
            {
                "queue_depth": len(self._queued_ids),
                "queue_capacity": self.queue_capacity,
                "active_jobs": len(self._active_ids),
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.metrics.snapshot(),
                "components": {
                    "broker": {"status": self.broker.status, "errors": self.broker.errors},
                    "cache": {"status": self.cache.status, "errors": self.cache.errors},
                    "objectstore": {"status": self.objectstore.status, "errors": self.objectstore.errors},
                },
                "degraded_mode": degraded,
            }
        )


def build_app(
    *,
    state_dir: str,
    broker_url: str,
    cache_url: str,
    objectstore_url: str,
    bucket: str,
    max_concurrency: int,
    queue_capacity: int,
) -> web.Application:
    hub = HubService(
        state_dir=state_dir,
        broker_url=broker_url,
        cache_url=cache_url,
        objectstore_url=objectstore_url,
        bucket=bucket,
        max_concurrency=max_concurrency,
        queue_capacity=queue_capacity,
    )
    hub._broker_url = broker_url
    hub._cache_url = cache_url
    hub._objectstore_url = objectstore_url

    app = web.Application()
    app["hub"] = hub
    app.on_startup.append(hub.startup)
    app.on_cleanup.append(hub.cleanup)

    app.router.add_get("/health", hub.handle_health)
    app.router.add_post("/api/v1/jobs", hub.handle_create_job)
    app.router.add_get("/api/v1/jobs", hub.handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", hub.handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", hub.handle_get_job_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", hub.handle_list_dlq)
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

    app = build_app(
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
