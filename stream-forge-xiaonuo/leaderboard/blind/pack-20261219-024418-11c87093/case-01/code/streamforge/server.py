#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub HTTP 服务（Stage 2 多租户隔离与优先级调度）。"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time
from typing import Any
import uuid

import aiohttp
from aiohttp import web

from .clients import BrokerClient, CacheClient, ObjectStoreClient
from .parser import is_valid_tenant_id
from .pipeline import PipelineEngine, clean_record
from .storage import HubStore, compute_sources_hash, public_job_view

VALID_PRIORITIES = frozenset({"low", "normal", "high"})


def _error_response(status: int, code: str, message: str, *, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _validate_job_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or len(s) > 128:
        return None
    if any(ch in s for ch in ("/", "\\", "\x00")) or ".." in s:
        return None
    return s


def _extract_header_tenant(request: web.Request) -> tuple[str | None, bool, str | None]:
    """解析 X-Tenant-ID 请求头。

    返回 (tenant_id_or_None_if_invalid, was_provided, error_message)。
    """
    if "X-Tenant-ID" not in request.headers:
        return "default", False, None
    raw = request.headers.get("X-Tenant-ID", "").strip()
    if not is_valid_tenant_id(raw):
        return None, True, "X-Tenant-ID must match ^[A-Za-z0-9._-]{1,64}$"
    return raw, True, None


def _parse_pagination(request: web.Request) -> tuple[int, int, str | None]:
    raw_limit = request.query.get("limit", "100")
    raw_offset = request.query.get("offset", "0")
    try:
        limit = int(raw_limit)
        offset = int(raw_offset)
    except ValueError:
        return 0, 0, "limit and offset must be integers"
    if limit < 1:
        return 0, 0, "limit must be >= 1"
    if offset < 0:
        return 0, 0, "offset must be >= 0"
    return min(limit, 1000), offset, None


class HubApp:
    """StreamForge Hub 应用容器（Stage 2 多租户与优先级调度）。"""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.start_monotonic = time.monotonic()
        self.hub_store = HubStore(Path(args.state_dir))
        self.session: aiohttp.ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None
        self.engine: PipelineEngine | None = None
        self._submit_locks: dict[str, asyncio.Lock] = {}

    def _submit_lock(self, key: str) -> asyncio.Lock:
        lock = self._submit_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._submit_locks[key] = lock
        return lock

    def _check_job_access(self, job_id: str, caller_tenant: str) -> tuple[str, int]:
        """在读取缓存或 DB 之前校验租户归属，彻底杜绝跨租户缓存泄露。

        返回 ("ok" | "not_found" | "forbidden", state_version)。
        """
        meta = self.hub_store.get_job_owner_and_version(job_id)
        if meta is None:
            return "not_found", 0
        owner_tenant, state_ver = meta
        if owner_tenant != caller_tenant:
            return "forbidden", 0
        return "ok", state_ver

    async def on_startup(self, _app: web.Application) -> None:
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=32)
        self.session = aiohttp.ClientSession(connector=connector)
        self.broker = BrokerClient(self.args.broker_url, self.session)
        self.cache = CacheClient(self.args.cache_url, self.session)
        self.objectstore = ObjectStoreClient(self.args.objectstore_url, self.session)
        self.engine = PipelineEngine(
            hub_store=self.hub_store,
            broker=self.broker,
            cache=self.cache,
            objectstore=self.objectstore,
            bucket=self.args.bucket,
            max_concurrency=max(1, int(self.args.max_concurrency)),
            queue_capacity=max(1, int(self.args.queue_capacity)),
        )
        await self.engine.start()

    async def on_cleanup(self, _app: web.Application) -> None:
        if self.engine is not None:
            await self.engine.stop()
        if self.session is not None:
            await self.session.close()
        self.hub_store.close()

    async def handle_health(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore
        b_ok, c_ok, o_ok = await asyncio.gather(
            self.broker.health(),
            self.cache.health(),
            self.objectstore.health(),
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
                "uptime_sec": round(time.monotonic() - self.start_monotonic, 3),
            },
            status=200,
        )

    async def handle_create_job(self, request: web.Request) -> web.Response:
        assert self.broker and self.engine
        hdr_tenant, hdr_provided, hdr_err = _extract_header_tenant(request)
        if hdr_err is not None or hdr_tenant is None:
            return _error_response(400, "ERR_INVALID_TENANT", hdr_err or "invalid tenant_id")

        try:
            body = await request.json()
        except Exception:
            return _error_response(400, "ERR_INVALID_JSON", "request body must be valid JSON")
        if not isinstance(body, dict):
            return _error_response(400, "ERR_INVALID_BODY", "request body must be a JSON object")

        body_tenant_raw = body.get("tenant_id")
        if body_tenant_raw is not None:
            if not isinstance(body_tenant_raw, str):
                return _error_response(400, "ERR_INVALID_TENANT", "tenant_id must be a string")
            body_tenant = body_tenant_raw.strip()
            if not is_valid_tenant_id(body_tenant):
                return _error_response(400, "ERR_INVALID_TENANT", "tenant_id must match ^[A-Za-z0-9._-]{1,64}$")
            if hdr_provided and body_tenant != hdr_tenant:
                return _error_response(400, "ERR_TENANT_MISMATCH", "X-Tenant-ID header and body tenant_id do not match")
            tenant_id = body_tenant
        else:
            tenant_id = hdr_tenant

        raw_job_id = body.get("job_id")
        explicit_job_id: str | None = None
        if raw_job_id is not None:
            explicit_job_id = _validate_job_id(raw_job_id)
            if explicit_job_id is None:
                return _error_response(400, "ERR_INVALID_JOB_ID", "job_id must be a valid non-empty identifier")

        sources = body.get("sources")
        if not isinstance(sources, list) or len(sources) == 0:
            return _error_response(400, "ERR_INVALID_SOURCES", "sources must be a non-empty list of paths")
        norm_sources: list[str] = []
        for item in sources:
            if not isinstance(item, str) or not item.strip():
                return _error_response(400, "ERR_INVALID_SOURCES", "each source must be a non-empty path string")
            p = Path(item)
            if not p.exists():
                return _error_response(400, "ERR_SOURCE_NOT_FOUND", f"source path does not exist: {item}")
            norm_sources.append(str(p.resolve()))

        raw_mc = body.get("max_concurrency")
        if raw_mc is None:
            max_conc = max(1, min(64, int(self.args.max_concurrency)))
        elif isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or not (1 <= raw_mc <= 64):
            return _error_response(400, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")
        else:
            max_conc = raw_mc

        raw_prio = body.get("priority", "normal")
        if not isinstance(raw_prio, str) or raw_prio not in VALID_PRIORITIES:
            return _error_response(400, "ERR_INVALID_PRIORITY", "priority must be one of: low, normal, high")
        priority = raw_prio

        idem_header = request.headers.get("Idempotency-Key")
        idem_key = idem_header.strip() if idem_header and idem_header.strip() else None
        sources_hash = compute_sources_hash(norm_sources)

        lock_key = (
            f"t:{tenant_id}:i:{idem_key}"
            if idem_key
            else (f"j:{explicit_job_id}" if explicit_job_id else f"__anon__{uuid.uuid4().hex}")
        )
        loop = asyncio.get_running_loop()

        async with self._submit_lock(lock_key):
            def _lookup() -> tuple[str, dict[str, Any] | None]:
                return self.hub_store.lookup_existing_job(
                    tenant_id=tenant_id,
                    job_id=explicit_job_id,
                    idem_key=idem_key,
                    sources_hash=sources_hash,
                )

            state, existing = await loop.run_in_executor(self.engine.executor, _lookup)
            if state == "forbidden":
                return _error_response(403, "ERR_FORBIDDEN", "job_id is owned by another tenant")
            if state == "conflict":
                return _error_response(409, "ERR_IDEMPOTENCY_CONFLICT", "job_id or Idempotency-Key conflicts with different sources")
            if state == "hit" and existing is not None:
                return web.json_response(public_job_view(existing, degraded_cache=False), status=200)

            if self.engine.is_queue_full():
                return _error_response(
                    429,
                    "ERR_QUEUE_FULL",
                    "local job queue is at capacity",
                    headers={"Retry-After": "1"},
                )

            final_job_id = explicit_job_id or f"job-{uuid.uuid4().hex[:12]}"
            b_status, b_info = await self.broker.publish(
                "jobs",
                {
                    "job_id": final_job_id,
                    "tenant_id": tenant_id,
                    "sources_count": len(norm_sources),
                    "priority": priority,
                },
                idempotency_key=f"sf:t:{tenant_id}:job-submit:{idem_key or final_job_id}",
                max_attempts=3,
                fail_fast_on_429=True,
            )
            if b_status == "backpressure":
                ra = str(max(1, int(b_info)))
                return _error_response(
                    429,
                    "ERR_BROKER_BACKPRESSURE",
                    "downstream broker is rate-limiting new submissions",
                    headers={"Retry-After": ra},
                )
            if b_status != "ok":
                return _error_response(
                    503,
                    "ERR_BROKER_UNAVAILABLE",
                    f"downstream broker unavailable: {b_info}",
                    headers={"Retry-After": "1"},
                )

            def _create() -> tuple[str, dict[str, Any] | None]:
                return self.hub_store.create_job(
                    tenant_id=tenant_id,
                    job_id=final_job_id,
                    sources=norm_sources,
                    sources_hash=sources_hash,
                    max_concurrency=max_conc,
                    priority=priority,
                    idem_key=idem_key,
                )

            c_state, job = await loop.run_in_executor(self.engine.executor, _create)
            if c_state == "forbidden":
                return _error_response(403, "ERR_FORBIDDEN", "job_id is owned by another tenant")
            if c_state == "conflict":
                return _error_response(409, "ERR_IDEMPOTENCY_CONFLICT", "job_id or Idempotency-Key conflicts with different sources")
            if c_state == "hit" and job is not None:
                return web.json_response(public_job_view(job, degraded_cache=False), status=200)
            assert job is not None
            self.engine.enqueue(final_job_id, priority=priority)
            return web.json_response(public_job_view(job, degraded_cache=False), status=202)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        assert self.engine
        tenant_id, _prov, t_err = _extract_header_tenant(request)
        if t_err is not None or tenant_id is None:
            return _error_response(400, "ERR_INVALID_TENANT", t_err or "invalid tenant_id")

        limit, offset, err = _parse_pagination(request)
        if err:
            return _error_response(400, "ERR_INVALID_QUERY", err)
        status_filter = request.query.get("status")
        if status_filter is not None and status_filter not in ("queued", "running", "completed", "failed"):
            return _error_response(400, "ERR_INVALID_QUERY", f"invalid status filter: {status_filter}")
        loop = asyncio.get_running_loop()
        total, items = await loop.run_in_executor(
            self.engine.executor,
            lambda: self.hub_store.list_jobs(tenant_id=tenant_id, status=status_filter, limit=limit, offset=offset),
        )
        return web.json_response(
            {
                "tenant_id": tenant_id,
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": [public_job_view(j, degraded_cache=False) for j in items],
            },
            status=200,
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        assert self.cache and self.engine
        tenant_id, _prov, t_err = _extract_header_tenant(request)
        if t_err is not None or tenant_id is None:
            return _error_response(400, "ERR_INVALID_TENANT", t_err or "invalid tenant_id")

        job_id = request.match_info["job_id"]
        access, min_ver = self._check_job_access(job_id, tenant_id)
        if access == "not_found":
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if access == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")

        cache_key = f"sf:t:{tenant_id}:job:{job_id}"
        cached, hit, degraded = await self.cache.get_versioned(cache_key, min_version=min_ver)
        if hit and isinstance(cached, dict) and cached.get("tenant_id", "default") == tenant_id:
            resp = dict(cached)
            resp["degraded_cache"] = False
            return web.json_response(resp, status=200)

        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(self.engine.executor, self.hub_store.get_job, job_id)
        if job is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if job["tenant_id"] != tenant_id:
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")

        view = public_job_view(job, degraded_cache=degraded)
        if not degraded:
            ok_put = await self.cache.put_versioned(
                cache_key,
                int(job["_state_version"]),
                public_job_view(job, degraded_cache=False),
                ttl_sec=60,
            )
            if not ok_put:
                view["degraded_cache"] = True
        return web.json_response(view, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        assert self.cache and self.engine
        tenant_id, _prov, t_err = _extract_header_tenant(request)
        if t_err is not None or tenant_id is None:
            return _error_response(400, "ERR_INVALID_TENANT", t_err or "invalid tenant_id")

        job_id = request.match_info["job_id"]
        access, min_ver = self._check_job_access(job_id, tenant_id)
        if access == "not_found":
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if access == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")

        cache_key = f"sf:t:{tenant_id}:summary:{job_id}"
        cached, hit, degraded = await self.cache.get_versioned(cache_key, min_version=min_ver)
        if hit and isinstance(cached, dict):
            resp = dict(cached)
            resp["degraded_cache"] = False
            return web.json_response(resp, status=200)

        loop = asyncio.get_running_loop()

        def _load() -> tuple[str, dict[str, Any] | None, int]:
            job = self.hub_store.get_job(job_id)
            if job is None:
                return "not_found", None, 0
            if job["tenant_id"] != tenant_id:
                return "forbidden", None, 0
            js = self.engine.get_job_store(job_id)
            summary = js.build_summary(job["status"], degraded_cache=False)
            return "ok", summary, int(job["_state_version"])

        st_code, summary, ver = await loop.run_in_executor(self.engine.executor, _load)
        if st_code == "not_found" or summary is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if st_code == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")

        out = dict(summary)
        out["degraded_cache"] = degraded
        if not degraded:
            ok_put = await self.cache.put_versioned(cache_key, ver, summary, ttl_sec=60)
            if not ok_put:
                out["degraded_cache"] = True
        return web.json_response(out, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        assert self.engine
        tenant_id, _prov, t_err = _extract_header_tenant(request)
        if t_err is not None or tenant_id is None:
            return _error_response(400, "ERR_INVALID_TENANT", t_err or "invalid tenant_id")

        job_id = request.match_info["job_id"]
        access, _ver = self._check_job_access(job_id, tenant_id)
        if access == "not_found":
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if access == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")

        limit, offset, err = _parse_pagination(request)
        if err:
            return _error_response(400, "ERR_INVALID_QUERY", err)
        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None

        loop = asyncio.get_running_loop()

        def _query() -> tuple[str, int, list[dict[str, Any]]]:
            job = self.hub_store.get_job(job_id)
            if job is None:
                return "not_found", 0, []
            if job["tenant_id"] != tenant_id:
                return "forbidden", 0, []
            js = self.engine.get_job_store(job_id)
            total, items = js.query_dlq(error_code=error_code, stage=stage, limit=limit, offset=offset)
            return "ok", total, items

        st_code, total, items = await loop.run_in_executor(self.engine.executor, _query)
        if st_code == "not_found":
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if st_code == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")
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

    async def handle_dlq_replay(self, request: web.Request) -> web.Response:
        assert self.engine
        tenant_id, _prov, t_err = _extract_header_tenant(request)
        if t_err is not None or tenant_id is None:
            return _error_response(400, "ERR_INVALID_TENANT", t_err or "invalid tenant_id")

        job_id = request.match_info["job_id"]
        access, _ver = self._check_job_access(job_id, tenant_id)
        if access == "not_found":
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if access == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")

        raw_text = await request.text()
        if not raw_text.strip():
            body: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw_text)
            except Exception:
                return _error_response(400, "ERR_INVALID_JSON", "request body must be valid JSON")
            if not isinstance(parsed, dict):
                return _error_response(400, "ERR_INVALID_BODY", "request body must be a JSON object")
            body = parsed

        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = body.get("dry_run", False)
        override_fixes = body.get("override_fixes")

        if error_code is not None and not isinstance(error_code, str):
            return _error_response(400, "ERR_INVALID_BODY", "error_code must be a string")
        if stage is not None and not isinstance(stage, str):
            return _error_response(400, "ERR_INVALID_BODY", "stage must be a string")
        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return _error_response(400, "ERR_INVALID_BODY", "dlq_ids must be a list of strings")
        if not isinstance(dry_run, bool):
            return _error_response(400, "ERR_INVALID_BODY", "dry_run must be a boolean")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return _error_response(400, "ERR_INVALID_BODY", "override_fixes must be a JSON object")

        loop = asyncio.get_running_loop()
        async with self.engine.job_lock(job_id):
            js = self.engine.get_job_store(job_id)

            def _do_replay() -> tuple[dict[str, Any], dict[str, int] | None, int | None, int, str]:
                res, counters, shard_seq = js.replay_dlq(
                    clean_fn=clean_record,
                    job_tenant_id=tenant_id,
                    tenant_validator=is_valid_tenant_id,
                    error_code=error_code,
                    stage=stage,
                    dlq_ids=dlq_ids,
                    dry_run=dry_run,
                    override_fixes=override_fixes,
                )
                cur_job = self.hub_store.get_job(job_id)
                cur_status = cur_job["status"] if cur_job is not None else "completed"
                new_ver = 0
                if not dry_run and counters is not None:
                    need_dirty = bool(shard_seq is not None or res.get("resolved", 0) > 0)
                    new_ver = self.hub_store.sync_job_counters(
                        job_id,
                        counters,
                        summary_dirty=need_dirty if need_dirty else None,
                    )
                return res, counters, shard_seq, new_ver, cur_status

            result, _counters, shard_seq, new_ver, cur_status = await loop.run_in_executor(self.engine.executor, _do_replay)

            if not dry_run and new_ver > 0:
                await self.engine._invalidate_job_caches(job_id, new_ver, tenant_id=tenant_id)

            if not dry_run and (shard_seq is not None or result.get("resolved", 0) > 0):
                ok_s, err_s = await self.engine.flush_pending_shards(job_id, max_attempts_per_shard=8)
                if not ok_s:
                    return _error_response(503, "ERR_OBJECTSTORE_UNAVAILABLE", err_s, headers={"Retry-After": "1"})
                ok_sum, err_sum, _sum = await self.engine.upload_summary(job_id, cur_status)
                if not ok_sum:
                    return _error_response(503, "ERR_OBJECTSTORE_UNAVAILABLE", err_sum, headers={"Retry-After": "1"})

        return web.json_response(result, status=200)

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        assert self.engine
        tenant_id, _prov, t_err = _extract_header_tenant(request)
        if t_err is not None or tenant_id is None:
            return _error_response(400, "ERR_INVALID_TENANT", t_err or "invalid tenant_id")

        job_id = request.match_info["job_id"]
        access, _ver = self._check_job_access(job_id, tenant_id)
        if access == "not_found":
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if access == "forbidden":
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")

        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(self.engine.executor, self.hub_store.get_job, job_id)
        if job is None:
            return _error_response(404, "ERR_JOB_NOT_FOUND", f"job not found: {job_id}")
        if job["tenant_id"] != tenant_id:
            return _error_response(403, "ERR_FORBIDDEN", "access denied for job owned by another tenant")
        if job["status"] == "completed":
            if job.get("_summary_dirty"):
                await self.engine._flush_dirty_job_artifacts(job_id)
            return web.json_response(public_job_view(job, degraded_cache=False), status=200)
        if job["status"] == "failed":
            ver = await loop.run_in_executor(self.engine.executor, lambda: self.hub_store.update_job_status(job_id, "queued"))
            await self.engine._invalidate_job_caches(job_id, ver, tenant_id=tenant_id)
            job = await loop.run_in_executor(self.engine.executor, self.hub_store.get_job, job_id)
        assert job is not None
        self.engine.enqueue(job_id, priority=job.get("priority", "normal"))
        return web.json_response(public_job_view(job, degraded_cache=False), status=202)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        assert self.broker and self.cache and self.objectstore and self.engine
        loop = asyncio.get_running_loop()
        counts = await loop.run_in_executor(self.engine.executor, self.hub_store.count_jobs_by_status)
        cache_status = "down" if self.cache.is_circuit_open() else self.cache.status
        components = {
            "broker": {"status": self.broker.status, "errors": self.broker.errors},
            "cache": {"status": cache_status, "errors": self.cache.errors},
            "objectstore": {"status": self.objectstore.status, "errors": self.objectstore.errors},
        }
        degraded_mode = any(v["status"] != "ok" for v in components.values())
        return web.json_response(
            {
                "queue_depth": self.engine.queue_depth(),
                "queue_capacity": self.engine.queue_capacity,
                "active_jobs": self.engine.active_jobs_count(),
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.engine.stage_metrics.snapshot(),
                "components": components,
                "degraded_mode": degraded_mode,
            },
            status=200,
        )


def build_app(args: argparse.Namespace) -> web.Application:
    hub = HubApp(args)
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app["hub"] = hub
    app.on_startup.append(hub.on_startup)
    app.on_cleanup.append(hub.on_cleanup)
    app.router.add_get("/health", hub.handle_health)
    app.router.add_post("/api/v1/jobs", hub.handle_create_job)
    app.router.add_get("/api/v1/jobs", hub.handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", hub.handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", hub.handle_get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", hub.handle_get_dlq)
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

    app = build_app(args)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
