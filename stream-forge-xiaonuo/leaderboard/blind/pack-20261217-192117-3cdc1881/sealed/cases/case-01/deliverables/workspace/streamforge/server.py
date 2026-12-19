#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口。"""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from aiohttp import web

from streamforge.clients import BrokerCongestionError, ComponentClients
from streamforge.parser import TENANT_ID_RE, expand_sources
from streamforge.pipeline import PipelineExecutor, StageMetrics, clean_record
from streamforge.storage import PRIORITY_ORDER, HubStorage

SUBMIT_TOPIC = "jobs:submit"
_VALID_PRIORITIES = {"low", "normal", "high"}
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _parse_header_tenant(request: web.Request) -> tuple[str | None, str | None]:
    """解析请求头 X-Tenant-ID，返回 (tenant_id_or_none, error_message)。"""
    if "X-Tenant-ID" not in request.headers:
        return None, None
    raw = request.headers.get("X-Tenant-ID", "").strip()
    if not TENANT_ID_RE.match(raw):
        return None, f"invalid X-Tenant-ID header: {raw!r}"
    return raw, None


def _resolve_request_tenant(request: web.Request, body: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
    """统一校验请求头与请求体 tenant_id，缺省为 'default'。"""
    hdr_tid, err = _parse_header_tenant(request)
    if err is not None:
        return None, err

    body_tid: str | None = None
    if body is not None and "tenant_id" in body and body["tenant_id"] is not None:
        raw_bt = body["tenant_id"]
        if not isinstance(raw_bt, str) or not TENANT_ID_RE.match(raw_bt.strip()):
            return None, f"invalid tenant_id in body: {raw_bt!r}"
        body_tid = raw_bt.strip()

    if hdr_tid is not None and body_tid is not None and hdr_tid != body_tid:
        return None, f"X-Tenant-ID ({hdr_tid}) conflicts with body tenant_id ({body_tid})"

    return hdr_tid or body_tid or "default", None


def _json_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _compute_sources_hash(sources: list[str]) -> str:
    norm = sorted(str(Path(s).resolve()) for s in sources)
    return hashlib.sha256(json.dumps(norm, ensure_ascii=False).encode("utf-8")).hexdigest()


def _parse_int_param(raw: str | None, *, default: int, min_val: int, max_val: int, name: str) -> int:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError:
        raise ValueError(f"invalid integer parameter '{name}': {raw!r}")
    if val < min_val or val > max_val:
        raise ValueError(f"parameter '{name}' must be in [{min_val}, {max_val}]")
    return val


@web.middleware
async def _error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException as exc:
        code_map = {
            400: "BAD_REQUEST",
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            409: "CONFLICT",
            422: "UNPROCESSABLE_ENTITY",
            429: "TOO_MANY_REQUESTS",
            503: "SERVICE_UNAVAILABLE",
        }
        code = code_map.get(exc.status, f"HTTP_{exc.status}")
        return _json_error(exc.status, code, exc.reason or str(exc))
    except Exception as exc:
        return _json_error(500, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")


class StreamForgeHub:
    """StreamForge Hub 运行时管理器。"""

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
        self.start_mono = time.monotonic()
        self.default_max_concurrency = max(1, min(64, int(max_concurrency)))
        self.queue_capacity = max(1, int(queue_capacity))
        self.worker_count = max(1, min(self.default_max_concurrency, 4))

        self.storage = HubStorage(state_dir)
        self.clients = ComponentClients(
            broker_url=broker_url,
            cache_url=cache_url,
            objectstore_url=objectstore_url,
            bucket=bucket,
        )
        self.metrics = StageMetrics()
        self.parse_pool = ThreadPoolExecutor(max_workers=max(2, min(16, self.default_max_concurrency * 2)), thread_name_prefix="sf-parse")
        self.db_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sf-db")

        # 内存调度状态（权威状态始终以 SQLite 为准）
        self._heap: list[tuple[int, int, str, int]] = []  # (priority_order, seq, job_id, max_concurrency)
        self._seq = 0
        self._queued_ids: set[str] = set()
        self._running_ids: set[str] = set()
        self._reserved_slots = 0
        self._queue_cond = asyncio.Condition()
        self._workers: list[asyncio.Task] = []
        self._closing = False

        # 版本化且租户隔离的缓存与并发锁
        self._job_rev: dict[str, int] = {}
        self._cached_job_keys: dict[str, tuple[str, int]] = {}
        self._cached_summary_keys: dict[str, tuple[str, int]] = {}
        self._replay_locks: dict[str, asyncio.Lock] = {}
        self._summary_locks: dict[str, asyncio.Lock] = {}

        self.executor = PipelineExecutor(
            storage=self.storage,
            clients=self.clients,
            parse_pool=self.parse_pool,
            db_pool=self.db_pool,
            metrics=self.metrics,
            on_job_rev_updated=self._on_job_rev_updated,
            get_summary_lock=self._get_summary_lock,
        )

    def _get_replay_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._replay_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._replay_locks[job_id] = lock
        return lock

    def _get_summary_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._summary_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._summary_locks[job_id] = lock
        return lock

    async def _on_job_rev_updated(self, job_id: str, old_rev: int, new_rev: int) -> None:
        if new_rev > 0:
            prev = self._job_rev.get(job_id, 0)
            if new_rev >= prev:
                self._job_rev[job_id] = new_rev
            if old_rev > 0 and old_rev != new_rev:
                # 仅清理确实写入过缓存的旧版本键；新版本使用 tenant_id + :v{new_rev}，杜绝旧值回填与跨租户污染
                jc = self._cached_job_keys.get(job_id)
                if jc is not None and jc[1] == old_rev:
                    self._cached_job_keys.pop(job_id, None)
                    asyncio.create_task(self.clients.cache_delete(jc[0]))
                sc = self._cached_summary_keys.get(job_id)
                if sc is not None and sc[1] == old_rev:
                    self._cached_summary_keys.pop(job_id, None)
                    asyncio.create_task(self.clients.cache_delete(sc[0]))

    async def _authorize_job(self, request: web.Request, job_id: str) -> tuple[str | None, int | None, web.Response | None]:
        """校验调用方租户与作业归属（在接触缓存前执行，杜绝跨租户缓存泄露）。"""
        caller_tid, err = _resolve_request_tenant(request)
        if err is not None or caller_tid is None:
            return None, None, _json_error(400, "INVALID_TENANT", err or "invalid tenant_id")

        loop = asyncio.get_running_loop()
        auth = await loop.run_in_executor(self.db_pool, self.storage.get_job_auth_and_rev, job_id)
        if auth is None:
            return None, None, _json_error(404, "JOB_NOT_FOUND", f"job not found: {job_id}")
        owner_tid, rev = auth
        if owner_tid != caller_tid:
            return None, None, _json_error(403, "TENANT_FORBIDDEN", f"job {job_id} belongs to another tenant")
        self._job_rev[job_id] = rev
        return owner_tid, rev, None

    async def _enqueue_job(self, job_id: str, priority: str, max_concurrency: int, *, bypass_capacity: bool = False) -> bool:
        async with self._queue_cond:
            if job_id in self._queued_ids or job_id in self._running_ids:
                return True
            if not bypass_capacity and len(self._queued_ids) >= self.queue_capacity:
                return False
            self._seq += 1
            prio = PRIORITY_ORDER.get(priority, 1)
            heapq.heappush(self._heap, (prio, self._seq, job_id, max_concurrency))
            self._queued_ids.add(job_id)
            self._queue_cond.notify()
            return True

    async def _worker_loop(self) -> None:
        while True:
            async with self._queue_cond:
                while not self._heap and not self._closing:
                    await self._queue_cond.wait()
                if self._closing and not self._heap:
                    return
                _prio, _seq, job_id, max_conc = heapq.heappop(self._heap)
                self._queued_ids.discard(job_id)
                self._running_ids.add(job_id)

            try:
                # 消费并确认提交控制消息，防止 Broker 正常流量积压
                await self.clients.broker_drain_submit_topic(SUBMIT_TOPIC, limit=16)
                await self.executor.execute_job(job_id, max_conc)
            except Exception:
                # execute_job 已在 DB 记录 failed 状态与错误详情
                pass
            finally:
                async with self._queue_cond:
                    self._running_ids.discard(job_id)

    async def start(self) -> None:
        await self.clients.start()
        for _ in range(self.worker_count):
            self._workers.append(asyncio.create_task(self._worker_loop()))

        # 启动自动恢复未完成作业、待上传分片、未发布 DLQ 或脏 summary
        loop = asyncio.get_running_loop()
        pending = await loop.run_in_executor(self.db_pool, self.storage.get_jobs_needing_recovery)
        for item in pending:
            await self._enqueue_job(
                item["job_id"],
                item["priority"],
                item["max_concurrency"],
                bypass_capacity=True,
            )

    async def stop(self) -> None:
        async with self._queue_cond:
            self._closing = True
            self._queue_cond.notify_all()
        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        await self.clients.close()
        self.parse_pool.shutdown(wait=False, cancel_futures=True)
        self.db_pool.shutdown(wait=True)
        self.storage.close()

    # ---------------- Route Handlers ----------------

    async def handle_health(self, request: web.Request) -> web.Response:
        components = await self.clients.check_all_health()
        overall = "ok" if all(v == "ok" for v in components.values()) else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": components,
                "uptime_sec": round(time.monotonic() - self.start_mono, 3),
            }
        )

    async def handle_submit_job(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _json_error(400, "INVALID_JSON", "request body must be valid JSON")
        if not isinstance(body, dict):
            return _json_error(400, "INVALID_BODY", "request body must be a JSON object")

        tenant_id, terr = _resolve_request_tenant(request, body)
        if terr is not None or tenant_id is None:
            return _json_error(400, "INVALID_TENANT", terr or "invalid tenant_id")

        idem_header = request.headers.get("Idempotency-Key")
        idem_key = idem_header.strip() if idem_header and idem_header.strip() else None

        raw_job_id = body.get("job_id")
        client_job_id: str | None = None
        if raw_job_id is not None:
            if not isinstance(raw_job_id, str) or not _JOB_ID_RE.match(raw_job_id.strip()):
                return _json_error(400, "INVALID_JOB_ID", "job_id must be 1..128 safe chars [A-Za-z0-9._:-]")
            client_job_id = raw_job_id.strip()

        sources = body.get("sources")
        if not isinstance(sources, list) or not sources:
            return _json_error(400, "INVALID_SOURCES", "sources must be a non-empty list of existing paths")
        norm_sources: list[str] = []
        for s in sources:
            if not isinstance(s, str) or not s.strip():
                return _json_error(400, "INVALID_SOURCES", "every source path must be a non-empty string")
            if not os.path.exists(s):
                return _json_error(400, "SOURCE_NOT_FOUND", f"source path does not exist: {s}")
            norm_sources.append(s)

        raw_conc = body.get("max_concurrency", self.default_max_concurrency)
        if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or not (1 <= raw_conc <= 64):
            return _json_error(400, "INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")
        max_conc = raw_conc

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in _VALID_PRIORITIES:
            return _json_error(400, "INVALID_PRIORITY", "priority must be one of low, normal, high")

        sources_hash = _compute_sources_hash(norm_sources)
        loop = asyncio.get_running_loop()

        # 1) 优先按 (tenant_id, idempotency_key) 与 job_id 归属执行幂等/冲突/越权预检
        outcome, existing_job, existing_rev = await loop.run_in_executor(
            self.db_pool,
            lambda: self.storage.check_idempotency(
                tenant_id=tenant_id,
                job_id=client_job_id,
                idempotency_key=idem_key,
                sources_hash=sources_hash,
            ),
        )
        if outcome == "forbidden":
            return _json_error(403, "TENANT_FORBIDDEN", "job_id is owned by another tenant")
        if outcome == "conflict":
            return _json_error(409, "CONFLICT", "job_id or Idempotency-Key already exists with different sources")
        if outcome == "hit" and existing_job is not None:
            if existing_rev is not None:
                self._job_rev[existing_job["job_id"]] = existing_rev
            return web.json_response(existing_job, status=200)

        # 2) 本地队列容量背压预留槽位（防并发超收导致 DB 已写入却返回 429）
        async with self._queue_cond:
            if len(self._queued_ids) + self._reserved_slots >= self.queue_capacity:
                return _json_error(
                    429,
                    "QUEUE_FULL",
                    f"local job queue reached capacity ({self.queue_capacity})",
                    headers={"Retry-After": "1"},
                )
            self._reserved_slots += 1

        try:
            job_id = client_job_id or f"job-{uuid.uuid4().hex[:12]}"

            # 3) 向 Broker 提交轻量事件以感知并传导下游 429/503 拥塞背压（不持有全局锁，避免阻塞其他请求）
            try:
                await self.clients.broker_publish_once_for_submit(
                    SUBMIT_TOPIC,
                    {"tenant_id": tenant_id, "job_id": job_id, "priority": priority, "sources_hash": sources_hash},
                    idem_key=f"submit:{tenant_id}:{idem_key or job_id}",
                )
            except BrokerCongestionError as exc:
                return _json_error(
                    exc.status,
                    "BROKER_BACKPRESSURE",
                    str(exc),
                    headers={"Retry-After": str(exc.retry_after)},
                )

            # 4) 展开源路径并在 BEGIN IMMEDIATE 事务中原子持久化作业与租户幂等键
            expanded = await loop.run_in_executor(self.parse_pool, expand_sources, norm_sources)
            source_entries = [(str(p), rel, kind) for p, rel, kind in expanded]

            outcome2, job_dict, rev = await loop.run_in_executor(
                self.db_pool,
                lambda: self.storage.create_job_atomic(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    sources=norm_sources,
                    sources_hash=sources_hash,
                    source_entries=source_entries,
                    max_concurrency=max_conc,
                    priority=priority,
                    idempotency_key=idem_key,
                ),
            )
            if outcome2 == "forbidden":
                return _json_error(403, "TENANT_FORBIDDEN", "job_id is owned by another tenant")
            if outcome2 == "conflict":
                return _json_error(409, "CONFLICT", "job_id or Idempotency-Key already exists with different sources")
            if outcome2 == "hit" and job_dict is not None:
                if rev is not None:
                    self._job_rev[job_dict["job_id"]] = rev
                return web.json_response(job_dict, status=200)

            assert job_dict is not None
            if rev is not None:
                self._job_rev[job_id] = rev

            await self._enqueue_job(job_id, priority, max_conc, bypass_capacity=True)
            return web.json_response(job_dict, status=202)
        finally:
            async with self._queue_cond:
                self._reserved_slots = max(0, self._reserved_slots - 1)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, terr = _resolve_request_tenant(request)
        if terr is not None or tenant_id is None:
            return _json_error(400, "INVALID_TENANT", terr or "invalid tenant_id")

        status_filter = request.query.get("status") or None
        try:
            limit = _parse_int_param(request.query.get("limit"), default=100, min_val=1, max_val=1000, name="limit")
            offset = _parse_int_param(request.query.get("offset"), default=0, min_val=0, max_val=10_000_000, name="offset")
        except ValueError as exc:
            return _json_error(400, "INVALID_PARAM", str(exc))

        loop = asyncio.get_running_loop()
        total, items = await loop.run_in_executor(
            self.db_pool,
            lambda: self.storage.list_jobs(tenant_id=tenant_id, status=status_filter, limit=limit, offset=offset),
        )
        return web.json_response({"tenant_id": tenant_id, "total": total, "offset": offset, "limit": limit, "items": items})

    async def handle_get_job(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        owner_tid, rev, err_resp = await self._authorize_job(request, job_id)
        if err_resp is not None or owner_tid is None or rev is None:
            return err_resp  # type: ignore[return-value]

        cache_key = f"sf:job:{owner_tid}:{job_id}:v{rev}"
        hit, cached_val, degraded = await self.clients.cache_get(cache_key)
        if hit and isinstance(cached_val, dict) and cached_val.get("_rev") == rev and isinstance(cached_val.get("data"), dict):
            payload = dict(cached_val["data"])
            payload["degraded_cache"] = False
            return web.json_response(payload)

        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(self.db_pool, self.storage.get_job_with_rev, job_id)
        if res is None:
            return _json_error(404, "JOB_NOT_FOUND", f"job not found: {job_id}")
        job_dict, actual_rev = res
        self._job_rev[job_id] = actual_rev

        if not degraded:
            write_key = f"sf:job:{owner_tid}:{job_id}:v{actual_rev}"
            write_ok = await self.clients.cache_put(
                write_key,
                {"_rev": actual_rev, "data": job_dict},
                ttl_sec=60,
            )
            if write_ok:
                self._cached_job_keys[job_id] = (write_key, actual_rev)
            else:
                degraded = True

        job_dict["degraded_cache"] = degraded
        return web.json_response(job_dict)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        owner_tid, rev, err_resp = await self._authorize_job(request, job_id)
        if err_resp is not None or owner_tid is None or rev is None:
            return err_resp  # type: ignore[return-value]

        cache_key = f"sf:summary:{owner_tid}:{job_id}:v{rev}"
        hit, cached_val, degraded = await self.clients.cache_get(cache_key)
        if hit and isinstance(cached_val, dict) and cached_val.get("_rev") == rev and isinstance(cached_val.get("data"), dict):
            payload = dict(cached_val["data"])
            payload["degraded_cache"] = False
            return web.json_response(payload)

        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(
            self.db_pool,
            lambda: self.storage.build_summary_with_rev(job_id, degraded_cache=False),
        )
        if res is None:
            return _json_error(404, "JOB_NOT_FOUND", f"job not found: {job_id}")
        summary, actual_rev = res
        self._job_rev[job_id] = actual_rev

        if not degraded:
            write_key = f"sf:summary:{owner_tid}:{job_id}:v{actual_rev}"
            write_ok = await self.clients.cache_put(
                write_key,
                {"_rev": actual_rev, "data": summary},
                ttl_sec=60,
            )
            if write_ok:
                self._cached_summary_keys[job_id] = (write_key, actual_rev)
            else:
                degraded = True

        summary["degraded_cache"] = degraded
        return web.json_response(summary)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        owner_tid, _rev, err_resp = await self._authorize_job(request, job_id)
        if err_resp is not None or owner_tid is None:
            return err_resp  # type: ignore[return-value]

        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        try:
            limit = _parse_int_param(request.query.get("limit"), default=100, min_val=1, max_val=1000, name="limit")
            offset = _parse_int_param(request.query.get("offset"), default=0, min_val=0, max_val=10_000_000, name="offset")
        except ValueError as exc:
            return _json_error(400, "INVALID_PARAM", str(exc))

        loop = asyncio.get_running_loop()
        total, items = await loop.run_in_executor(
            self.db_pool,
            lambda: self.storage.query_dlq(job_id, error_code=error_code, stage=stage, limit=limit, offset=offset),
        )
        return web.json_response(
            {"job_id": job_id, "total": total, "offset": offset, "limit": limit, "items": items}
        )

    async def handle_replay_dlq(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        owner_tid, _rev, err_resp = await self._authorize_job(request, job_id)
        if err_resp is not None or owner_tid is None:
            return err_resp  # type: ignore[return-value]

        raw_text = await request.text()
        if not raw_text.strip():
            body: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw_text)
            except Exception:
                return _json_error(400, "INVALID_JSON", "request body must be valid JSON")
            if not isinstance(parsed, dict):
                return _json_error(400, "INVALID_BODY", "request body must be a JSON object")
            body = parsed

        error_code = body.get("error_code")
        if error_code is not None and not isinstance(error_code, str):
            return _json_error(400, "INVALID_PARAM", "error_code must be a string")
        stage = body.get("stage")
        if stage is not None and not isinstance(stage, str):
            return _json_error(400, "INVALID_PARAM", "stage must be a string")
        dlq_ids = body.get("dlq_ids")
        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return _json_error(400, "INVALID_PARAM", "dlq_ids must be a list of strings")
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            return _json_error(400, "INVALID_PARAM", "dry_run must be a boolean")
        override_fixes = body.get("override_fixes")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return _json_error(400, "INVALID_PARAM", "override_fixes must be a JSON object")

        loop = asyncio.get_running_loop()
        # 每作业串行锁 + SQLite BEGIN IMMEDIATE 双重防护并发重放竞态
        async with self._get_replay_lock(job_id):
            try:
                replay_out = await loop.run_in_executor(
                    self.db_pool,
                    lambda: self.storage.replay_dlq_atomic(
                        job_id=job_id,
                        tenant_id=owner_tid,
                        error_code=error_code,
                        stage=stage,
                        dlq_ids=dlq_ids,
                        override_fixes=override_fixes,
                        dry_run=dry_run,
                        clean_fn=clean_record,
                        tenant_re=TENANT_ID_RE,
                    ),
                )
            except KeyError:
                return _json_error(404, "JOB_NOT_FOUND", f"job not found: {job_id}")
            except PermissionError:
                return _json_error(403, "TENANT_FORBIDDEN", f"job {job_id} belongs to another tenant")

            if replay_out["changed"]:
                await self._on_job_rev_updated(job_id, replay_out["old_rev"], replay_out["new_rev"])
                await self.executor.flush_pending_parts(job_id)
                if replay_out["job_status"] in ("completed", "failed"):
                    await self.executor.flush_summary_object(job_id)

        return web.json_response(replay_out["result"], status=200)

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        owner_tid, _rev, err_resp = await self._authorize_job(request, job_id)
        if err_resp is not None or owner_tid is None:
            return err_resp  # type: ignore[return-value]

        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(self.db_pool, self.storage.get_job_with_rev, job_id)
        if res is None:
            return _json_error(404, "JOB_NOT_FOUND", f"job not found: {job_id}")
        job_dict, _ = res

        if job_dict["status"] == "completed":
            await self.executor.flush_pending_parts(job_id)
            await self.executor.flush_unpublished_dlq(job_id)
            await self.executor.flush_summary_object(job_id)
            return web.json_response(job_dict, status=200)

        async with self._queue_cond:
            already_active = job_id in self._queued_ids or job_id in self._running_ids
        if not already_active:
            recovery_items = await loop.run_in_executor(self.db_pool, self.storage.get_jobs_needing_recovery)
            meta = next((x for x in recovery_items if x["job_id"] == job_id), None)
            prio = meta["priority"] if meta else "normal"
            mc = meta["max_concurrency"] if meta else self.default_max_concurrency
            await self._enqueue_job(job_id, prio, mc, bypass_capacity=True)
        return web.json_response(job_dict, status=202)

    async def handle_metrics(self, request: web.Request) -> web.Response:
        loop = asyncio.get_running_loop()
        counts = await loop.run_in_executor(self.db_pool, self.storage.get_job_counts_by_status)
        async with self._queue_cond:
            queue_depth = len(self._queued_ids)
            active_jobs = len(self._running_ids)
        comps = self.clients.get_components_metrics()
        degraded_mode = any(info["status"] != "ok" for info in comps.values())
        return web.json_response(
            {
                "queue_depth": queue_depth,
                "queue_capacity": self.queue_capacity,
                "active_jobs": active_jobs,
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.metrics.snapshot(),
                "components": comps,
                "degraded_mode": degraded_mode,
            }
        )


def create_app(hub: StreamForgeHub) -> web.Application:
    app = web.Application(middlewares=[_error_middleware], client_max_size=16 * 1024 * 1024)
    app.router.add_get("/health", hub.handle_health)
    app.router.add_post("/api/v1/jobs", hub.handle_submit_job)
    app.router.add_get("/api/v1/jobs", hub.handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", hub.handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", hub.handle_get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", hub.handle_get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", hub.handle_replay_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", hub.handle_resume_job)
    app.router.add_get("/api/v1/metrics", hub.handle_metrics)

    async def _on_startup(_app: web.Application) -> None:
        await hub.start()

    async def _on_cleanup(_app: web.Application) -> None:
        await hub.stop()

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

    hub = StreamForgeHub(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = create_app(hub)
    web.run_app(app, host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
