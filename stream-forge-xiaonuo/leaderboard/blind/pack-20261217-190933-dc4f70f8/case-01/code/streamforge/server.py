#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务化入口（支持多租户严格隔离、优先级抢占调度与 Stage 1→Stage 2 原地升级接管）。"""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import heapq
import json
from pathlib import Path
import sys
import time
from typing import Any
import uuid

import aiohttp
from aiohttp import web

from .clients import (
    BrokerBackpressureError,
    BrokerClient,
    BrokerUnavailableError,
    CacheClient,
    ObjectStoreClient,
)
from .parser import DEFAULT_TENANT, is_valid_tenant_id
from .pipeline import PipelineEngine, StageMetrics
from .storage import HubStore, canonical_sources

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


def _extract_header_tenant(request: web.Request) -> tuple[str | None, bool, web.Response | None]:
    """解析并严格校验 X-Tenant-ID 请求头，未提供时缺省 default。"""
    if "X-Tenant-ID" not in request.headers:
        return DEFAULT_TENANT, False, None
    raw = request.headers.get("X-Tenant-ID", "")
    if not is_valid_tenant_id(raw):
        return (
            None,
            True,
            json_error(
                422,
                "ERR_INVALID_TENANT",
                "X-Tenant-ID must match ^[A-Za-z0-9._-]{1,64}$",
            ),
        )
    return raw, True, None


def _parse_int_query(
    request: web.Request,
    name: str,
    *,
    default: int,
    min_val: int,
    max_val: int | None = None,
) -> tuple[int | None, str | None]:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default, None
    try:
        val = int(raw)
    except ValueError:
        return None, f"query parameter '{name}' must be an integer"
    if val < min_val:
        return None, f"query parameter '{name}' must be >= {min_val}"
    if max_val is not None and val > max_val:
        return None, f"query parameter '{name}' must be <= {max_val}"
    return val, None


class JobScheduler:
    """支持优先级抢占（high > normal > low，同级 FIFO）、背压容量控制与并发工作池的异步作业调度器。"""

    def __init__(self, queue_capacity: int) -> None:
        self.queue_capacity = max(1, queue_capacity)
        self._heap: list[tuple[int, int, str]] = []
        self._queued_ids: set[str] = set()
        self._active_ids: set[str] = set()
        self._seq: int = 0
        self._cond = asyncio.Condition()
        self._closed = False

    @property
    def queue_depth(self) -> int:
        return len(self._heap)

    @property
    def active_jobs(self) -> int:
        return len(self._active_ids)

    def is_full(self) -> bool:
        return len(self._heap) >= self.queue_capacity

    def is_scheduled_or_active(self, job_id: str) -> bool:
        return job_id in self._queued_ids or job_id in self._active_ids

    async def enqueue(self, job_id: str, priority: str = "normal", *, bypass_capacity: bool = False) -> bool:
        async with self._cond:
            if job_id in self._queued_ids or job_id in self._active_ids:
                return True
            if not bypass_capacity and len(self._heap) >= self.queue_capacity:
                return False
            self._seq += 1
            rank = PRIORITY_RANK.get(priority, 1)
            heapq.heappush(self._heap, (rank, self._seq, job_id))
            self._queued_ids.add(job_id)
            self._cond.notify(1)
            return True

    async def pop_next(self) -> str | None:
        async with self._cond:
            while not self._heap and not self._closed:
                await self._cond.wait()
            if self._closed and not self._heap:
                return None
            _rank, _seq, job_id = heapq.heappop(self._heap)
            self._queued_ids.discard(job_id)
            self._active_ids.add(job_id)
            return job_id

    async def mark_done(self, job_id: str) -> None:
        async with self._cond:
            self._active_ids.discard(job_id)

    async def close(self) -> None:
        async with self._cond:
            self._closed = True
            self._cond.notify_all()


class StreamForgeApp:
    """StreamForge Hub 应用容器，统一管理多租户路由、优先级调度、版本化缓存降级与后台自愈任务。"""

    def __init__(
        self,
        *,
        state_dir: Path,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str,
        max_concurrency: int,
        queue_capacity: int,
    ) -> None:
        self.state_dir = state_dir
        self.broker_url = broker_url
        self.cache_url = cache_url
        self.objectstore_url = objectstore_url
        self.bucket = bucket
        self.max_concurrency = max(1, max_concurrency)
        self.queue_capacity = max(1, queue_capacity)
        self.started_at = time.monotonic()

        self.hub_store = HubStore(self.state_dir, max_open_job_stores=16)
        self.executor = ThreadPoolExecutor(
            max_workers=max(8, self.max_concurrency * 2 + 4),
            thread_name_prefix="sf-worker",
        )
        self.metrics = StageMetrics()
        self.scheduler = JobScheduler(queue_capacity=self.queue_capacity)

        self.session: aiohttp.ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None
        self.pipeline: PipelineEngine | None = None

        self._worker_tasks: list[asyncio.Task[Any]] = []
        self._healer_task: asyncio.Task[Any] | None = None
        self._inflight_submits: dict[str, asyncio.Event] = {}
        self._reserved_slots: int = 0

    async def _run_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        if kwargs:
            return await loop.run_in_executor(self.executor, lambda: fn(*args, **kwargs))
        return await loop.run_in_executor(self.executor, fn, *args)

    async def _authorize_job(self, job_id: str, req_tenant: str) -> tuple[int | None, web.Response | None]:
        """在访问缓存或作业数据前严格校验作业存在性与租户归属（404 / 403）。"""
        owner, ver = await self._run_sync(self.hub_store.get_job_owner_and_version, job_id)
        if owner is None:
            return None, json_error(404, "ERR_JOB_NOT_FOUND", f"job '{job_id}' not found")
        if owner != req_tenant:
            return (
                None,
                json_error(
                    403,
                    "ERR_TENANT_FORBIDDEN",
                    f"job '{job_id}' is not accessible by tenant '{req_tenant}'",
                ),
            )
        return ver, None

    async def on_startup(self, _app: web.Application) -> None:
        connector = aiohttp.TCPConnector(limit=64, ttl_dns_cache=60, enable_cleanup_closed=True)
        self.session = aiohttp.ClientSession(connector=connector)
        self.broker = BrokerClient(self.broker_url, self.session)
        self.cache = CacheClient(self.cache_url, self.session, cooldown_sec=0.4)
        self.objectstore = ObjectStoreClient(self.objectstore_url, self.session)
        self.pipeline = PipelineEngine(
            hub_store=self.hub_store,
            broker_client=self.broker,
            objectstore_client=self.objectstore,
            bucket=self.bucket,
            server_max_concurrency=self.max_concurrency,
            executor=self.executor,
            metrics=self.metrics,
        )

        # 启动时自动扫描并无缝接管所有未完成作业（含 Stage 1 遗留在途作业）
        unfinished = await self._run_sync(self.hub_store.list_unfinished_jobs)
        for job in unfinished:
            await self.scheduler.enqueue(
                job["job_id"],
                priority=job.get("priority", "normal"),
                bypass_capacity=True,
            )

        # 启动作业调度工作池与缓存自愈探测协程
        worker_count = max(1, min(self.max_concurrency, 8))
        for idx in range(worker_count):
            self._worker_tasks.append(asyncio.create_task(self._job_worker_loop(idx)))
        self._healer_task = asyncio.create_task(self._cache_healer_loop())

    async def on_cleanup(self, _app: web.Application) -> None:
        await self.scheduler.close()
        if self._healer_task is not None:
            self._healer_task.cancel()
            await asyncio.gather(self._healer_task, return_exceptions=True)
        for t in self._worker_tasks:
            t.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
        if self.session is not None:
            await self.session.close()
        self.hub_store.close()
        self.executor.shutdown(wait=False, cancel_futures=True)

    async def _cache_healer_loop(self) -> None:
        """当缓存处于降级状态时后台低频探测 /health，恢复后立即自动解除降级。"""
        assert self.cache is not None
        try:
            while True:
                await asyncio.sleep(0.35)
                if self.cache.is_degraded:
                    await self.cache.health_check(timeout_sec=0.3)
        except asyncio.CancelledError:
            return

    async def _job_worker_loop(self, _worker_id: int) -> None:
        assert self.pipeline is not None
        assert self.broker is not None
        assert self.cache is not None
        try:
            while True:
                job_id = await self.scheduler.pop_next()
                if job_id is None:
                    break
                try:
                    await self.broker.consume_and_ack("jobs:dispatch", limit=16)
                    job_row = await self._run_sync(self.hub_store.get_job_record_full, job_id)
                    if job_row is None or job_row["status"] == "completed":
                        continue
                    sources = json.loads(job_row["sources_json"])
                    job_conc = int(job_row.get("max_concurrency", self.max_concurrency))
                    job_tenant = str(job_row.get("tenant_id") or DEFAULT_TENANT)
                    await self.pipeline.run_job(
                        job_id,
                        sources,
                        job_conc,
                        job_tenant_id=job_tenant,
                    )

                    # 作业完成后按租户命名空间 + 状态版本号预热缓存（短超时，失败不影响终态）
                    if not self.cache.is_degraded:
                        job_dict, ver = await self._run_sync(self.hub_store.get_job_with_version, job_id)
                        if job_dict is not None:
                            await self.cache.put_json(
                                f"sf:t:{job_tenant}:job:{job_id}:v{ver}", job_dict, ttl_sec=60
                            )
                        summary, sver, cacheable = await self._run_sync(self.hub_store.build_summary, job_id)
                        if summary is not None and cacheable:
                            await self.cache.put_json(
                                f"sf:t:{job_tenant}:summary:{job_id}:v{sver}", summary, ttl_sec=60
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[streamforge] job {job_id} failed: {exc}", file=sys.stderr)
                finally:
                    await self.scheduler.mark_done(job_id)
        except asyncio.CancelledError:
            return

    # ------------------- HTTP Route Handlers -------------------

    async def handle_health(self, _request: web.Request) -> web.Response:
        assert self.broker is not None and self.cache is not None and self.objectstore is not None
        b_ok, c_ok, o_ok = await asyncio.gather(
            self.broker.health_check(timeout_sec=0.4),
            self.cache.health_check(timeout_sec=0.35),
            self.objectstore.health_check(timeout_sec=0.4),
        )
        all_ok = b_ok and c_ok and o_ok
        return web.json_response(
            {
                "status": "ok" if all_ok else "degraded",
                "components": {
                    "broker": "ok" if b_ok else "down",
                    "cache": "ok" if c_ok else "down",
                    "objectstore": "ok" if o_ok else "down",
                },
                "uptime_sec": round(time.monotonic() - self.started_at, 3),
            },
            status=200,
        )

    async def handle_create_job(self, request: web.Request) -> web.Response:
        assert self.broker is not None
        hdr_tenant, has_hdr_tenant, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or hdr_tenant is None:
            return hdr_err or json_error(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")

        try:
            body = await request.json()
        except Exception:
            return json_error(400, "ERR_INVALID_JSON", "request body must be valid JSON")

        if not isinstance(body, dict):
            return json_error(400, "ERR_INVALID_PAYLOAD", "request body must be a JSON object")

        # 校验请求体 tenant_id 并与请求头一致性比对
        raw_body_tenant = body.get("tenant_id")
        if raw_body_tenant is not None:
            if not isinstance(raw_body_tenant, str) or not is_valid_tenant_id(raw_body_tenant):
                return json_error(
                    422,
                    "ERR_INVALID_TENANT",
                    "'tenant_id' must match ^[A-Za-z0-9._-]{1,64}$",
                )
            if has_hdr_tenant and raw_body_tenant != hdr_tenant:
                return json_error(
                    422,
                    "ERR_TENANT_MISMATCH",
                    f"X-Tenant-ID '{hdr_tenant}' does not match body tenant_id '{raw_body_tenant}'",
                )
            tenant_id = raw_body_tenant
        else:
            tenant_id = hdr_tenant

        # 校验 sources
        sources = body.get("sources")
        if not isinstance(sources, list) or len(sources) == 0:
            return json_error(422, "ERR_INVALID_SOURCES", "'sources' must be a non-empty list of paths")
        norm_sources: list[str] = []
        for item in sources:
            if not isinstance(item, str) or not item.strip():
                return json_error(422, "ERR_INVALID_SOURCES", "every entry in 'sources' must be a non-empty string")
            norm_sources.append(item.strip())

        def _check_paths(paths: list[str]) -> tuple[str | None, str | None]:
            for p_str in paths:
                if not Path(p_str).exists():
                    return p_str, None
            return None, canonical_sources(paths)

        missing_path, sources_canon = await self._run_sync(_check_paths, norm_sources)
        if missing_path is not None or sources_canon is None:
            return json_error(422, "ERR_SOURCE_NOT_FOUND", f"source path does not exist: {missing_path}")

        # 校验 job_id
        raw_job_id = body.get("job_id")
        explicit_job_id = False
        req_job_id: str | None = None
        if raw_job_id is not None:
            if not isinstance(raw_job_id, str) or not raw_job_id.strip():
                return json_error(422, "ERR_INVALID_JOB_ID", "'job_id' must be a non-empty string")
            if any(ch in raw_job_id for ch in ("\x00", "/", "\\")):
                return json_error(422, "ERR_INVALID_JOB_ID", "'job_id' contains forbidden characters")
            req_job_id = raw_job_id.strip()
            explicit_job_id = True

        # 校验 max_concurrency
        raw_mc = body.get("max_concurrency", self.max_concurrency)
        if isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or not (1 <= raw_mc <= 64):
            return json_error(422, "ERR_INVALID_CONCURRENCY", "'max_concurrency' must be an integer in [1, 64]")

        # 校验 priority
        raw_prio = body.get("priority", "normal")
        if not isinstance(raw_prio, str) or raw_prio not in PRIORITY_RANK:
            return json_error(422, "ERR_INVALID_PRIORITY", "'priority' must be one of low, normal, high")

        raw_idem = request.headers.get("Idempotency-Key")
        idem_key = raw_idem.strip() if (raw_idem and raw_idem.strip()) else None

        # 构造在途并发协调键：Idempotency-Key 按 (tenant_id, idem_key) 隔离，job_id 全局互斥防越权
        dedup_keys: list[str] = []
        if idem_key:
            dedup_keys.append(f"idem:{tenant_id}:{idem_key}")
        if explicit_job_id and req_job_id:
            dedup_keys.append(f"job:{req_job_id}")

        while True:
            wait_events = [self._inflight_submits[k] for k in dedup_keys if k in self._inflight_submits]
            if wait_events:
                await asyncio.gather(*(ev.wait() for ev in wait_events))
                continue

            # 1) 幂等、冲突与跨租户占用预检
            state, existing_job, reason = await self._run_sync(
                self.hub_store.check_existing_submission,
                tenant_id=tenant_id,
                job_id=req_job_id,
                idem_key=idem_key,
                sources_canon=sources_canon,
            )
            if state == "existing" and existing_job is not None:
                return web.json_response(existing_job, status=200)
            if state == "forbidden":
                return json_error(403, "ERR_TENANT_FORBIDDEN", reason or "job_id occupied by another tenant")
            if state == "conflict":
                return json_error(409, "ERR_JOB_CONFLICT", reason or "job_id or Idempotency-Key conflict")

            my_ev = asyncio.Event()
            for k in dedup_keys:
                self._inflight_submits[k] = my_ev

            try:
                # 2) 本地排队背压检查（含在途预留槽位，防并发突发超发）
                if self.scheduler.queue_depth + self._reserved_slots >= self.queue_capacity:
                    return json_error(
                        429,
                        "ERR_QUEUE_FULL",
                        f"local job queue reached capacity ({self.queue_capacity})",
                        headers={"Retry-After": "1"},
                    )
                self._reserved_slots += 1
                try:
                    final_job_id = req_job_id if (explicit_job_id and req_job_id) else f"job-{uuid.uuid4().hex[:12]}"

                    # 3) 探测并传导下游 Broker 背压
                    try:
                        await self.broker.publish(
                            "jobs:dispatch",
                            {"job_id": final_job_id, "tenant_id": tenant_id, "priority": raw_prio},
                            idempotency_key=f"sf:dispatch:{final_job_id}",
                            propagate_429=True,
                        )
                    except BrokerBackpressureError as exc:
                        return json_error(
                            429,
                            "ERR_BROKER_BACKPRESSURE",
                            str(exc),
                            headers={"Retry-After": str(exc.retry_after)},
                        )
                    except BrokerUnavailableError as exc:
                        return json_error(
                            503,
                            "ERR_BROKER_UNAVAILABLE",
                            str(exc),
                            headers={"Retry-After": str(exc.retry_after)},
                        )

                    # 4) 原子落库创建作业
                    outcome, job_dict, err_msg = await self._run_sync(
                        self.hub_store.create_job_atomic,
                        tenant_id=tenant_id,
                        job_id=final_job_id,
                        explicit_job_id=explicit_job_id,
                        sources=norm_sources,
                        sources_canon=sources_canon,
                        max_concurrency=raw_mc,
                        priority=raw_prio,
                        idem_key=idem_key,
                    )
                    if outcome == "existing" and job_dict is not None:
                        return web.json_response(job_dict, status=200)
                    if outcome == "forbidden":
                        return json_error(403, "ERR_TENANT_FORBIDDEN", err_msg or "job_id occupied by another tenant")
                    if outcome == "conflict":
                        return json_error(409, "ERR_JOB_CONFLICT", err_msg or "job conflict")

                    # 5) 写入优先级调度器队列
                    enqueued = await self.scheduler.enqueue(final_job_id, priority=raw_prio)
                    if not enqueued:
                        await self.scheduler.enqueue(final_job_id, priority=raw_prio, bypass_capacity=True)
                    return web.json_response(job_dict, status=202)
                finally:
                    self._reserved_slots -= 1
            finally:
                for k in dedup_keys:
                    if self._inflight_submits.get(k) is my_ev:
                        self._inflight_submits.pop(k, None)
                my_ev.set()

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, _has_hdr, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or tenant_id is None:
            return hdr_err or json_error(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")

        status_filter = request.query.get("status")
        if status_filter is not None and status_filter not in ("queued", "running", "completed", "failed"):
            return json_error(400, "ERR_INVALID_STATUS", f"unsupported status filter: {status_filter}")

        limit, err = _parse_int_query(request, "limit", default=100, min_val=1, max_val=1000)
        if err is not None or limit is None:
            return json_error(400, "ERR_INVALID_QUERY", err or "invalid limit")

        offset, err = _parse_int_query(request, "offset", default=0, min_val=0)
        if err is not None or offset is None:
            return json_error(400, "ERR_INVALID_QUERY", err or "invalid offset")

        total, items = await self._run_sync(
            self.hub_store.list_jobs,
            tenant_id=tenant_id,
            status=status_filter,
            limit=limit,
            offset=offset,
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
        assert self.cache is not None
        tenant_id, _has_hdr, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or tenant_id is None:
            return hdr_err or json_error(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")

        job_id = request.match_info["job_id"]
        ver, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None or ver is None:
            return auth_err or json_error(404, "ERR_JOB_NOT_FOUND", f"job '{job_id}' not found")

        cache_key = f"sf:t:{tenant_id}:job:{job_id}:v{ver}"
        hit, cached, degraded = await self.cache.get_json(cache_key)
        if hit and isinstance(cached, dict) and cached.get("tenant_id") == tenant_id:
            cached["degraded_cache"] = False
            return web.json_response(cached, status=200)

        job_dict, loaded_ver = await self._run_sync(self.hub_store.get_job_with_version, job_id)
        if job_dict is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job '{job_id}' not found")
        if job_dict.get("tenant_id") != tenant_id:
            return json_error(403, "ERR_TENANT_FORBIDDEN", f"job '{job_id}' is not accessible by tenant '{tenant_id}'")

        if not degraded:
            degraded = await self.cache.put_json(
                f"sf:t:{tenant_id}:job:{job_id}:v{loaded_ver}", job_dict, ttl_sec=60
            )

        job_dict["degraded_cache"] = bool(degraded)
        return web.json_response(job_dict, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        assert self.cache is not None
        tenant_id, _has_hdr, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or tenant_id is None:
            return hdr_err or json_error(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")

        job_id = request.match_info["job_id"]
        ver, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None or ver is None:
            return auth_err or json_error(404, "ERR_JOB_NOT_FOUND", f"job '{job_id}' not found")

        cache_key = f"sf:t:{tenant_id}:summary:{job_id}:v{ver}"
        hit, cached, degraded = await self.cache.get_json(cache_key)
        if hit and isinstance(cached, dict):
            cached["degraded_cache"] = False
            return web.json_response(cached, status=200)

        summary, loaded_ver, cacheable = await self._run_sync(self.hub_store.build_summary, job_id)
        if summary is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job '{job_id}' not found")

        if not degraded and cacheable:
            degraded = await self.cache.put_json(
                f"sf:t:{tenant_id}:summary:{job_id}:v{loaded_ver}", summary, ttl_sec=60
            )

        summary["degraded_cache"] = bool(degraded)
        return web.json_response(summary, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        tenant_id, _has_hdr, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or tenant_id is None:
            return hdr_err or json_error(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")

        job_id = request.match_info["job_id"]
        _ver, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None:
            return auth_err

        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        if stage is not None and stage not in ("parse", "clean"):
            return json_error(400, "ERR_INVALID_STAGE", "stage must be 'parse' or 'clean'")

        limit, err = _parse_int_query(request, "limit", default=100, min_val=1, max_val=1000)
        if err is not None or limit is None:
            return json_error(400, "ERR_INVALID_QUERY", err or "invalid limit")

        offset, err = _parse_int_query(request, "offset", default=0, min_val=0)
        if err is not None or offset is None:
            return json_error(400, "ERR_INVALID_QUERY", err or "invalid offset")

        def _query() -> tuple[int, list[dict[str, Any]]]:
            js = self.hub_store.acquire_job_store(job_id)
            try:
                return js.query_dlq(error_code=error_code, stage=stage, limit=limit, offset=offset)
            finally:
                self.hub_store.release_job_store(job_id)

        total, items = await self._run_sync(_query)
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
        assert self.pipeline is not None
        tenant_id, _has_hdr, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or tenant_id is None:
            return hdr_err or json_error(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")

        job_id = request.match_info["job_id"]
        _ver, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None:
            return auth_err

        raw_bytes = await request.read()
        if not raw_bytes.strip():
            body: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except Exception:
                return json_error(400, "ERR_INVALID_JSON", "request body must be valid JSON")
            if not isinstance(parsed, dict):
                return json_error(400, "ERR_INVALID_PAYLOAD", "request body must be a JSON object")
            body = parsed

        error_code = body.get("error_code")
        if error_code is not None and not isinstance(error_code, str):
            return json_error(400, "ERR_INVALID_PARAM", "'error_code' must be a string")

        stage = body.get("stage")
        if stage is not None and stage not in ("parse", "clean"):
            return json_error(400, "ERR_INVALID_PARAM", "'stage' must be 'parse' or 'clean'")

        dlq_ids = body.get("dlq_ids")
        if dlq_ids is not None:
            if not isinstance(dlq_ids, list) or any(not isinstance(x, str) for x in dlq_ids):
                return json_error(400, "ERR_INVALID_PARAM", "'dlq_ids' must be a list of strings")

        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            return json_error(400, "ERR_INVALID_PARAM", "'dry_run' must be a boolean")

        override_fixes = body.get("override_fixes")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return json_error(400, "ERR_INVALID_PARAM", "'override_fixes' must be a JSON object")

        result = await self.pipeline.replay_dlq(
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
        tenant_id, _has_hdr, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or tenant_id is None:
            return hdr_err or json_error(422, "ERR_INVALID_TENANT", "invalid X-Tenant-ID")

        job_id = request.match_info["job_id"]
        _ver, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None:
            return auth_err

        job_row = await self._run_sync(self.hub_store.get_job_record_full, job_id)
        if job_row is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job '{job_id}' not found")

        job_dict, _ver = await self._run_sync(self.hub_store.get_job_with_version, job_id)
        assert job_dict is not None

        if job_row["status"] == "completed":
            return web.json_response({**job_dict, "resumed": False}, status=200)

        if self.scheduler.is_scheduled_or_active(job_id):
            return web.json_response({**job_dict, "resumed": True}, status=200)

        await self._run_sync(self.hub_store.update_job_status, job_id, "queued")
        await self.scheduler.enqueue(
            job_id,
            priority=job_row.get("priority", "normal"),
            bypass_capacity=True,
        )
        updated, _ver = await self._run_sync(self.hub_store.get_job_with_version, job_id)
        return web.json_response({**(updated or job_dict), "resumed": True}, status=202)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        assert self.broker is not None and self.cache is not None and self.objectstore is not None
        counts = await self._run_sync(self.hub_store.count_jobs_by_status)
        degraded_mode = (
            self.broker.status != "ok"
            or self.cache.status != "ok"
            or self.objectstore.status != "ok"
        )
        return web.json_response(
            {
                "queue_depth": self.scheduler.queue_depth,
                "queue_capacity": self.queue_capacity,
                "active_jobs": self.scheduler.active_jobs,
                "completed_jobs": int(counts.get("completed", 0)),
                "failed_jobs": int(counts.get("failed", 0)),
                "stages": self.metrics.snapshot(),
                "components": {
                    "broker": {"status": self.broker.status, "errors": self.broker.errors},
                    "cache": {"status": self.cache.status, "errors": self.cache.errors},
                    "objectstore": {"status": self.objectstore.status, "errors": self.objectstore.errors},
                },
                "degraded_mode": degraded_mode,
            },
            status=200,
        )

    def create_web_app(self) -> web.Application:
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.on_startup.append(self.on_startup)
        app.on_cleanup.append(self.on_cleanup)
        app.add_routes(
            [
                web.get("/health", self.handle_health),
                web.post("/api/v1/jobs", self.handle_create_job),
                web.get("/api/v1/jobs", self.handle_list_jobs),
                web.get("/api/v1/jobs/{job_id}", self.handle_get_job),
                web.get("/api/v1/jobs/{job_id}/summary", self.handle_get_summary),
                web.get("/api/v1/jobs/{job_id}/dlq", self.handle_get_dlq),
                web.post("/api/v1/jobs/{job_id}/dlq/replay", self.handle_replay_dlq),
                web.post("/api/v1/jobs/{job_id}/resume", self.handle_resume_job),
                web.get("/api/v1/metrics", self.handle_metrics),
            ]
        )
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

    sf_app = StreamForgeApp(
        state_dir=Path(args.state_dir),
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    web_app = sf_app.create_web_app()
    web.run_app(web_app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
