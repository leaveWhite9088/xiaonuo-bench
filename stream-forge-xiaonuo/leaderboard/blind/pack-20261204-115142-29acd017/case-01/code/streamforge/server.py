#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub HTTP 服务（streamforge.server · Stage 2）。

Stage 2 在线演进：
- 多租户严格隔离（X-Tenant-ID 请求头 + 请求体 tenant_id 一致性校验、跨租户访问统一 403 拒绝）
- 租户命名空间 + 版本化缓存键（t:{tenant_id}:job:{job_id}:v{ver}），杜绝跨租户缓存泄露与旧值回填
- 租户维度 (tenant_id, Idempotency-Key) 幂等保护与全局 job_id 跨租户防抢占
- 优先级调度队列（high > normal > low，同优先级 FIFO）与 Stage 1 老库在途作业自动接管
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time
from typing import Any
import uuid

from aiohttp import ClientSession, TCPConnector, web

from streamforge.clients import BackpressureError, BrokerClient, CacheClient, DownstreamError, ObjectStoreClient
from streamforge.parser import expand_sources, is_valid_tenant_id
from streamforge.pipeline import JobPipelineExecutor, StageMetrics
from streamforge.storage import StateStore

PRIORITY_RANK: dict[str, int] = {"high": 0, "normal": 1, "low": 2}
VALID_PRIORITIES = set(PRIORITY_RANK.keys())
VALID_JOB_STATUSES = {"queued", "running", "completed", "failed"}


def json_error(status: int, code: str, message: str, *, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def resolve_tenant_id(
    request: web.Request,
    *,
    body_tenant: Any = None,
    has_body_tenant: bool = False,
) -> tuple[str | None, web.Response | None]:
    """解析并严格校验 X-Tenant-ID 与请求体 tenant_id，缺省归属 'default'。"""
    has_hdr = "X-Tenant-ID" in request.headers
    hdr_val: str | None = None
    if has_hdr:
        raw_hdr = request.headers.get("X-Tenant-ID", "")
        if not is_valid_tenant_id(raw_hdr):
            return None, json_error(400, "ERR_INVALID_TENANT_ID", f"invalid X-Tenant-ID header: {raw_hdr!r}")
        hdr_val = raw_hdr

    parsed_body: str | None = None
    if has_body_tenant and body_tenant is not None:
        if not is_valid_tenant_id(body_tenant):
            return None, json_error(422, "ERR_INVALID_TENANT_ID", f"invalid tenant_id in body: {body_tenant!r}")
        parsed_body = str(body_tenant)

    if hdr_val is not None and parsed_body is not None and hdr_val != parsed_body:
        return None, json_error(
            400,
            "ERR_TENANT_MISMATCH",
            f"X-Tenant-ID header ({hdr_val}) conflicts with body tenant_id ({parsed_body})",
        )

    return parsed_body or hdr_val or "default", None


class KeyedLockPool:
    """按字符串键分配的轻量级异步互斥锁池，保证同幂等键/同 job_id 并发提交无竞态窗口。"""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._refs: dict[str, int] = {}

    def acquire_many(self, keys: list[str]) -> _MultiKeyLock:
        ordered = sorted(set(keys))
        return _MultiKeyLock(self, ordered)


class _MultiKeyLock:
    def __init__(self, pool: KeyedLockPool, keys: list[str]) -> None:
        self._pool = pool
        self._keys = keys
        self._acquired: list[tuple[str, asyncio.Lock]] = []

    async def __aenter__(self) -> _MultiKeyLock:
        for key in self._keys:
            lock = self._pool._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._pool._locks[key] = lock
                self._pool._refs[key] = 0
            self._pool._refs[key] += 1
            await lock.acquire()
            self._acquired.append((key, lock))
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        for key, lock in reversed(self._acquired):
            lock.release()
            self._pool._refs[key] -= 1
            if self._pool._refs[key] <= 0:
                self._pool._refs.pop(key, None)
                self._pool._locks.pop(key, None)
        self._acquired.clear()


class JobScheduler:
    """支持优先级抢占排序（high > normal > low）、背压容量控制与自动启动恢复的异步作业调度器。"""

    def __init__(
        self,
        *,
        executor: JobPipelineExecutor,
        broker: BrokerClient,
        max_workers: int,
        queue_capacity: int,
    ) -> None:
        self.executor = executor
        self.broker = broker
        self.max_workers = max(1, int(max_workers))
        self.queue_capacity = max(1, int(queue_capacity))

        self._queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._seq: int = 0
        self._queued_ids: set[str] = set()
        self._running_ids: set[str] = set()
        self._workers: list[asyncio.Task[Any]] = []

    @property
    def queue_depth(self) -> int:
        return len(self._queued_ids)

    @property
    def active_jobs(self) -> int:
        return len(self._running_ids)

    def is_scheduled_or_running(self, job_id: str) -> bool:
        return job_id in self._queued_ids or job_id in self._running_ids

    def enqueue(self, job_id: str, priority: str = "normal", *, bypass_capacity: bool = False) -> bool:
        if self.is_scheduled_or_running(job_id):
            return True
        if not bypass_capacity and self.queue_depth >= self.queue_capacity:
            return False
        self._seq += 1
        rank = PRIORITY_RANK.get(priority, 1)
        self._queued_ids.add(job_id)
        self._queue.put_nowait((rank, self._seq, job_id))
        return True

    def start(self) -> None:
        for idx in range(self.max_workers):
            task = asyncio.create_task(self._worker_loop(idx), name=f"sf-job-worker-{idx}")
            self._workers.append(task)

    async def stop(self) -> None:
        for t in self._workers:
            t.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    async def _drain_one_broker_job_msg(self) -> None:
        try:
            consumed = await self.broker.consume("jobs", limit=1)
            msgs = consumed.get("messages") or []
            msg_ids = [str(m["msg_id"]) for m in msgs if isinstance(m, dict) and "msg_id" in m]
            if msg_ids:
                await self.broker.ack("jobs", msg_ids)
        except Exception:
            pass

    async def _worker_loop(self, _worker_idx: int) -> None:
        while True:
            _rank, _seq, job_id = await self._queue.get()
            self._queued_ids.discard(job_id)
            self._running_ids.add(job_id)
            try:
                await self._drain_one_broker_job_msg()
                await self.executor.run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                # 异常作业已隔离标记为 failed，不影响同槽位或他租户后续作业
                pass
            finally:
                self._running_ids.discard(job_id)
                self._queue.task_done()


class StreamForgeHub:
    """StreamForge Hub 应用上下文与全部 HTTP 处理器。"""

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
        self.state_dir = state_dir
        self.broker_url = broker_url
        self.cache_url = cache_url
        self.objectstore_url = objectstore_url
        self.bucket = bucket
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))
        self.start_time = time.monotonic()

        self.store = StateStore(state_dir)
        self.stage_metrics = StageMetrics()
        self.submit_locks = KeyedLockPool()

        self.http_session: ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None
        self.executor: JobPipelineExecutor | None = None
        self.scheduler: JobScheduler | None = None

    async def startup(self, _app: web.Application) -> None:
        await self.store.init()
        connector = TCPConnector(limit=128, limit_per_host=64, enable_cleanup_closed=True)
        self.http_session = ClientSession(connector=connector)
        self.broker = BrokerClient(self.broker_url, self.http_session)
        self.cache = CacheClient(self.cache_url, self.http_session, timeout_sec=0.35, cooldown_sec=0.5)
        self.objectstore = ObjectStoreClient(self.objectstore_url, self.http_session)

        self.executor = JobPipelineExecutor(
            store=self.store,
            broker=self.broker,
            objectstore=self.objectstore,
            bucket=self.bucket,
            server_max_concurrency=self.max_concurrency,
            stage_metrics=self.stage_metrics,
        )
        self.scheduler = JobScheduler(
            executor=self.executor,
            broker=self.broker,
            max_workers=self.max_concurrency,
            queue_capacity=self.queue_capacity,
        )
        self.scheduler.start()

        # 启动时自动扫描并接管 state_dir 中未完成的作业（含 Stage 1 老库在途作业）
        incomplete = await self.store.list_incomplete_jobs()
        for job in incomplete:
            self.scheduler.enqueue(str(job["job_id"]), str(job["priority"]), bypass_capacity=True)

    async def shutdown(self, _app: web.Application) -> None:
        if self.scheduler is not None:
            await self.scheduler.stop()
        if self.http_session is not None:
            await self.http_session.close()
        await self.store.close()

    # --- HTTP Handlers ---

    async def handle_health(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore
        b_ok, c_ok, o_ok = await asyncio.gather(
            self.broker.health(timeout_sec=1.0),
            self.cache.health(),
            self.objectstore.health(timeout_sec=1.0),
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
                "uptime_sec": round(time.monotonic() - self.start_time, 3),
            },
            status=200,
        )

    async def handle_create_job(self, request: web.Request) -> web.Response:
        assert self.broker and self.scheduler

        try:
            body = await request.json()
        except Exception:
            return json_error(400, "ERR_INVALID_JSON", "Request body must be valid JSON")

        if not isinstance(body, dict):
            return json_error(400, "ERR_INVALID_BODY", "Request body must be a JSON object")

        tenant_id, err_resp = resolve_tenant_id(
            request,
            body_tenant=body.get("tenant_id"),
            has_body_tenant=("tenant_id" in body),
        )
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        explicit_job_id = body.get("job_id")
        if explicit_job_id is not None:
            if not isinstance(explicit_job_id, str) or not explicit_job_id.strip():
                return json_error(400, "ERR_INVALID_JOB_ID", "job_id must be a non-empty string")
            explicit_job_id = explicit_job_id.strip()
            if any(bad in explicit_job_id for bad in ("/", "\\", "..")) or len(explicit_job_id) > 128:
                return json_error(400, "ERR_INVALID_JOB_ID", "job_id contains illegal characters or exceeds 128 chars")

        sources = body.get("sources")
        if not isinstance(sources, list) or len(sources) == 0:
            return json_error(422, "ERR_INVALID_SOURCES", "sources must be a non-empty list of existing paths")
        clean_sources: list[str] = []
        canonical_sources: list[str] = []
        for s in sources:
            if not isinstance(s, str) or not s.strip():
                return json_error(422, "ERR_INVALID_SOURCES", "every source path must be a non-empty string")
            p = Path(s)
            if not p.exists():
                return json_error(422, "ERR_SOURCE_NOT_FOUND", f"source path does not exist: {s}")
            clean_sources.append(s)
            canonical_sources.append(str(p.resolve()))
        canonical_sources_json = json.dumps(canonical_sources, ensure_ascii=False)

        raw_conc = body.get("max_concurrency", self.max_concurrency)
        if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or not (1 <= raw_conc <= 64):
            return json_error(422, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in VALID_PRIORITIES:
            return json_error(422, "ERR_INVALID_PRIORITY", "priority must be one of: low, normal, high")

        idem_header = request.headers.get("Idempotency-Key")
        idem_key = idem_header.strip() if idem_header and idem_header.strip() else None

        lock_keys: list[str] = []
        if idem_key:
            lock_keys.append(f"idem:{tenant_id}:{idem_key}")
        if explicit_job_id:
            lock_keys.append(f"job:{explicit_job_id}")

        async def _submit_inner() -> web.Response:
            assert self.broker and self.scheduler

            # 1) 租户级幂等性与跨租户 job_id 冲突检查
            idem_job, idem_canon, id_job, id_canon = await self.store.lookup_submission(
                tenant_id,
                explicit_job_id,
                idem_key,
            )
            if idem_job is not None:
                if idem_canon != canonical_sources_json or (
                    explicit_job_id is not None and idem_job["job_id"] != explicit_job_id
                ):
                    return json_error(409, "ERR_CONFLICT", "Idempotency-Key already used with different job parameters")
                return web.json_response(idem_job, status=200)

            if id_job is not None:
                if str(id_job.get("tenant_id", "default")) != tenant_id:
                    return json_error(403, "ERR_FORBIDDEN", f"job_id '{explicit_job_id}' belongs to another tenant")
                if id_canon != canonical_sources_json:
                    return json_error(409, "ERR_CONFLICT", "job_id already exists with different sources")
                return web.json_response(id_job, status=200)

            # 2) 本地排队背压检查
            if self.scheduler.queue_depth >= self.queue_capacity:
                return json_error(
                    429,
                    "ERR_QUEUE_FULL",
                    f"Local job queue reached capacity ({self.queue_capacity})",
                    headers={"Retry-After": "1"},
                )

            final_job_id = explicit_job_id or f"job-{uuid.uuid4().hex[:12]}"

            # 3) 下游 Broker 投递与背压传导
            broker_idem = (
                f"job-submit:{tenant_id}:{idem_key}" if idem_key else f"job-submit:{tenant_id}:{final_job_id}"
            )
            try:
                await self.broker.publish(
                    "jobs",
                    {
                        "job_id": final_job_id,
                        "tenant_id": tenant_id,
                        "priority": priority,
                        "sources": clean_sources,
                    },
                    idempotency_key=broker_idem,
                    propagate_429=True,
                )
            except BackpressureError as exc:
                return json_error(
                    429,
                    "ERR_BROKER_BACKPRESSURE",
                    str(exc),
                    headers={"Retry-After": str(exc.retry_after)},
                )
            except DownstreamError as exc:
                return json_error(
                    503,
                    "ERR_BROKER_UNAVAILABLE",
                    str(exc),
                    headers={"Retry-After": str(exc.retry_after)},
                )

            # 4) 在线程池展开源目录并原子写入 SQLite
            expanded_files = await asyncio.to_thread(expand_sources, clean_sources)
            outcome, job_obj = await self.store.create_job(
                tenant_id=tenant_id,
                job_id=final_job_id,
                idem_key=idem_key,
                sources=clean_sources,
                canonical_sources_json=canonical_sources_json,
                max_concurrency=raw_conc,
                priority=priority,
                expanded_files=expanded_files,
            )
            if outcome == "forbidden":
                return json_error(403, "ERR_FORBIDDEN", f"job_id '{final_job_id}' belongs to another tenant")
            if outcome == "conflict":
                return json_error(409, "ERR_CONFLICT", "Conflicting job_id or Idempotency-Key")
            if outcome == "idempotent":
                return web.json_response(job_obj, status=200)

            # 5) 推入优先级调度队列
            self.scheduler.enqueue(final_job_id, priority, bypass_capacity=True)
            return web.json_response(job_obj, status=202)

        if lock_keys:
            async with self.submit_locks.acquire_many(lock_keys):
                return await _submit_inner()
        return await _submit_inner()

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = resolve_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        status_param = request.query.get("status")
        if status_param is not None and status_param != "" and status_param not in VALID_JOB_STATUSES:
            return json_error(400, "ERR_INVALID_PARAM", f"invalid status filter: {status_param}")
        status_filter = status_param if status_param else None

        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return json_error(400, "ERR_INVALID_PARAM", "limit and offset must be integers")

        if not (1 <= limit <= 1000) or offset < 0:
            return json_error(400, "ERR_INVALID_PARAM", "limit must be in [1, 1000] and offset >= 0")

        total, items = await self.store.list_jobs(
            tenant_id=tenant_id,
            status=status_filter,
            limit=limit,
            offset=offset,
        )
        return web.json_response(
            {"tenant_id": tenant_id, "total": total, "offset": offset, "limit": limit, "items": items},
            status=200,
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        assert self.cache
        tenant_id, err_resp = resolve_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        owner_tenant = self.store.get_cached_tenant(job_id)
        ver = self.store.get_cached_version(job_id)

        if owner_tenant is not None and owner_tenant != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")

        degraded = False
        if owner_tenant is not None and ver is not None:
            cache_key = f"t:{tenant_id}:job:{job_id}:v{ver}"
            hit, cached_val, degraded = await self.cache.get_json(cache_key)
            if hit and isinstance(cached_val, dict):
                cached_val["degraded_cache"] = False
                return web.json_response(cached_val, status=200)

        job, db_ver, db_tenant = await self.store.get_job(job_id)
        if job is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if db_tenant != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")

        if owner_tenant is None:
            cache_key = f"t:{tenant_id}:job:{job_id}:v{db_ver}"
            hit, cached_val, degraded = await self.cache.get_json(cache_key)
            if hit and isinstance(cached_val, dict):
                cached_val["degraded_cache"] = False
                return web.json_response(cached_val, status=200)

        if not degraded:
            ok = await self.cache.put_json(f"t:{tenant_id}:job:{job_id}:v{db_ver}", job, ttl_sec=60)
            if not ok:
                degraded = True

        job["degraded_cache"] = degraded
        return web.json_response(job, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        assert self.cache
        tenant_id, err_resp = resolve_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        owner_tenant = self.store.get_cached_tenant(job_id)
        ver = self.store.get_cached_version(job_id)

        if owner_tenant is not None and owner_tenant != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")

        degraded = False
        if owner_tenant is not None and ver is not None:
            cache_key = f"t:{tenant_id}:summary:{job_id}:v{ver}"
            hit, cached_val, degraded = await self.cache.get_json(cache_key)
            if hit and isinstance(cached_val, dict):
                cached_val["degraded_cache"] = False
                return web.json_response(cached_val, status=200)

        summary, db_ver, db_tenant = await self.store.get_summary(job_id)
        if summary is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if db_tenant != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")

        if owner_tenant is None:
            cache_key = f"t:{tenant_id}:summary:{job_id}:v{db_ver}"
            hit, cached_val, degraded = await self.cache.get_json(cache_key)
            if hit and isinstance(cached_val, dict):
                cached_val["degraded_cache"] = False
                return web.json_response(cached_val, status=200)

        if not degraded:
            ok = await self.cache.put_json(f"t:{tenant_id}:summary:{job_id}:v{db_ver}", summary, ttl_sec=60)
            if not ok:
                degraded = True

        summary["degraded_cache"] = degraded
        return web.json_response(summary, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = resolve_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        meta = await self.store.get_job_meta(job_id)
        if meta is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if str(meta["tenant_id"]) != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")

        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        if stage is not None and stage not in ("parse", "clean"):
            return json_error(400, "ERR_INVALID_PARAM", "stage must be 'parse' or 'clean'")

        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return json_error(400, "ERR_INVALID_PARAM", "limit and offset must be integers")

        if not (1 <= limit <= 1000) or offset < 0:
            return json_error(400, "ERR_INVALID_PARAM", "limit must be in [1, 1000] and offset >= 0")

        total, items = await self.store.query_dlq(
            job_id,
            error_code=error_code,
            stage=stage,
            limit=limit,
            offset=offset,
        )
        return web.json_response(
            {"job_id": job_id, "total": total, "offset": offset, "limit": limit, "items": items},
            status=200,
        )

    async def handle_dlq_replay(self, request: web.Request) -> web.Response:
        assert self.executor
        tenant_id, err_resp = resolve_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        meta = await self.store.get_job_meta(job_id)
        if meta is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if str(meta["tenant_id"]) != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")

        raw_text = await request.text()
        if raw_text.strip():
            try:
                body = json.loads(raw_text)
            except Exception:
                return json_error(400, "ERR_INVALID_JSON", "Request body must be valid JSON")
        else:
            body = {}

        if not isinstance(body, dict):
            return json_error(400, "ERR_INVALID_BODY", "Request body must be a JSON object")

        error_code = body.get("error_code")
        if error_code is not None and not isinstance(error_code, str):
            return json_error(422, "ERR_INVALID_PARAM", "error_code must be a string")

        stage = body.get("stage")
        if stage is not None and stage not in ("parse", "clean"):
            return json_error(422, "ERR_INVALID_PARAM", "stage must be 'parse' or 'clean'")

        dlq_ids = body.get("dlq_ids")
        if dlq_ids is not None:
            if not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids):
                return json_error(422, "ERR_INVALID_PARAM", "dlq_ids must be a list of strings")

        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            return json_error(422, "ERR_INVALID_PARAM", "dry_run must be a boolean")

        override_fixes = body.get("override_fixes")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return json_error(422, "ERR_INVALID_PARAM", "override_fixes must be a JSON object")

        try:
            result = await self.executor.replay_dlq(
                job_id,
                error_code=error_code,
                stage=stage,
                dlq_ids=dlq_ids,
                dry_run=dry_run,
                override_fixes=override_fixes,
            )
        except DownstreamError as exc:
            return json_error(503, "ERR_DOWNSTREAM_FAILED", str(exc), headers={"Retry-After": str(exc.retry_after)})

        return web.json_response(result, status=200)

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        assert self.scheduler
        tenant_id, err_resp = resolve_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        meta = await self.store.get_job_meta(job_id)
        if meta is None:
            return json_error(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if str(meta["tenant_id"]) != tenant_id:
            return json_error(403, "ERR_FORBIDDEN", "cross-tenant access denied")

        status = str(meta["status"])
        if status == "completed":
            return web.json_response({"job_id": job_id, "status": "completed", "resumed": False}, status=200)

        if self.scheduler.is_scheduled_or_running(job_id):
            return web.json_response({"job_id": job_id, "status": status, "resumed": True}, status=200)

        if status == "failed":
            await self.store.set_job_status(job_id, "queued")
        self.scheduler.enqueue(job_id, str(meta["priority"]), bypass_capacity=True)
        return web.json_response({"job_id": job_id, "status": "queued", "resumed": True}, status=202)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore and self.scheduler
        counts = await self.store.count_job_statuses()
        components = {
            "broker": {"status": self.broker.status, "errors": self.broker.errors},
            "cache": {"status": self.cache.status, "errors": self.cache.errors},
            "objectstore": {"status": self.objectstore.status, "errors": self.objectstore.errors},
        }
        degraded_mode = any(c["status"] != "ok" for c in components.values())
        return web.json_response(
            {
                "queue_depth": self.scheduler.queue_depth,
                "queue_capacity": self.queue_capacity,
                "active_jobs": self.scheduler.active_jobs,
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.stage_metrics.snapshot(),
                "components": components,
                "degraded_mode": degraded_mode,
            },
            status=200,
        )

    def create_app(self) -> web.Application:
        app = web.Application(client_max_size=4 * 1024 * 1024)
        app.on_startup.append(self.startup)
        app.on_shutdown.append(self.shutdown)
        app.add_routes(
            [
                web.get("/health", self.handle_health),
                web.post("/api/v1/jobs", self.handle_create_job),
                web.get("/api/v1/jobs", self.handle_list_jobs),
                web.get("/api/v1/jobs/{job_id}", self.handle_get_job),
                web.get("/api/v1/jobs/{job_id}/summary", self.handle_get_summary),
                web.get("/api/v1/jobs/{job_id}/dlq", self.handle_get_dlq),
                web.post("/api/v1/jobs/{job_id}/dlq/replay", self.handle_dlq_replay),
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

    hub = StreamForgeHub(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = hub.create_app()
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
