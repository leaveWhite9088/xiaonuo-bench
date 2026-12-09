#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口。"""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import heapq
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from aiohttp import ClientSession, TCPConnector, web

from streamforge.clients import BrokerClient, CacheClient, ObjectStoreClient
from streamforge.parser import TENANT_ID_RE, expand_sources
from streamforge.pipeline import clean_record, iter_file_batches, resolve_record_tenant
from streamforge.storage import HubStorage

_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _json_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _strip_internal(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if not k.startswith("_")}


def _resolve_header_tenant(request: web.Request) -> tuple[str, bool, web.Response | None]:
    """解析请求头 X-Tenant-ID，返回 (tenant_id, explicitly_provided, error_response)。"""
    raw = request.headers.get("X-Tenant-ID")
    if raw is None:
        return "default", False, None
    val = raw.strip()
    if not TENANT_ID_RE.match(val):
        return "", True, _json_error(400, "ERR_INVALID_TENANT", "Invalid X-Tenant-ID header format")
    return val, True, None


class StreamForgeHub:
    """StreamForge Hub 异步调度、流式处理与多组件协同中枢。"""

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
        self.boot_epoch = uuid.uuid4().hex[:12]

        self.storage = HubStorage(state_dir)
        self.executor = ThreadPoolExecutor(max_workers=max(4, min(32, self.max_concurrency * 4)))
        self.session: ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None

        self._submit_lock = asyncio.Lock()
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._min_valid_seq: dict[str, int] = {}

        # 优先级调度队列状态
        self._queue_heap: list[tuple[int, int, str]] = []
        self._queue_seq = 0
        self._queued_jobs: set[str] = set()
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._queue_wakeup = asyncio.Event()

        self._scheduler_task: asyncio.Task[None] | None = None
        self._heal_task: asyncio.Task[None] | None = None

        # 四阶段流水线指标
        self.stages: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def _get_job_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._job_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._job_locks[job_id] = lock
        return lock

    async def _run_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, lambda: fn(*args, **kwargs))

    async def start(self, _app: web.Application) -> None:
        connector = TCPConnector(limit=128, limit_per_host=64)
        self.session = ClientSession(connector=connector)
        self.broker = BrokerClient(self.broker_url, self.session)
        self.cache = CacheClient(self.cache_url, self.session, cooldown_sec=1.0)
        self.objectstore = ObjectStoreClient(self.objectstore_url, self.session)

        # 启动时自动扫描并恢复未完成作业
        unfinished = await self._run_sync(self.storage.list_unfinished_jobs)
        for meta in unfinished:
            jid = meta["job_id"]
            if meta["status"] == "running":
                await self._run_sync(self.storage.update_job_status, jid, "queued")
            self._enqueue_job(jid, meta.get("priority", "normal"))

        self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        self._heal_task = asyncio.create_task(self._cache_heal_loop())

    async def stop(self, _app: web.Application) -> None:
        for task in (self._scheduler_task, self._heal_task):
            if task is not None:
                task.cancel()
        for task in list(self._active_tasks.values()):
            task.cancel()
        await asyncio.gather(
            *[t for t in (self._scheduler_task, self._heal_task, *self._active_tasks.values()) if t is not None],
            return_exceptions=True,
        )
        if self.session is not None:
            await self.session.close()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.storage.close()

    def _enqueue_job(self, job_id: str, priority: str) -> None:
        if job_id in self._queued_jobs or job_id in self._active_tasks:
            return
        rank = _PRIORITY_RANK.get(priority, 1)
        self._queue_seq += 1
        self._queued_jobs.add(job_id)
        heapq.heappush(self._queue_heap, (rank, self._queue_seq, job_id))
        self._queue_wakeup.set()

    async def _scheduler_loop(self) -> None:
        try:
            while True:
                while self._queue_heap and len(self._active_tasks) < self.max_concurrency:
                    _rank, _seq, job_id = heapq.heappop(self._queue_heap)
                    if job_id not in self._queued_jobs:
                        continue
                    self._queued_jobs.discard(job_id)
                    task = asyncio.create_task(self._run_job_wrapper(job_id))
                    self._active_tasks[job_id] = task
                self._queue_wakeup.clear()
                if not self._queue_heap or len(self._active_tasks) >= self.max_concurrency:
                    await self._queue_wakeup.wait()
        except asyncio.CancelledError:
            return

    async def _cache_heal_loop(self) -> None:
        try:
            while True:
                interval = 1.0 if (self.cache and not self.cache.healthy) else 3.0
                await asyncio.sleep(interval)
                if self.cache is not None and not self.cache.healthy:
                    await self.cache.probe_health()
        except asyncio.CancelledError:
            return

    async def _invalidate_cache(self, tenant_id: str, job_id: str, new_seq: int) -> None:
        prev = self._min_valid_seq.get(job_id, 0)
        if new_seq > prev:
            self._min_valid_seq[job_id] = new_seq
        if self.cache is not None:
            await asyncio.gather(
                self.cache.delete_key(f"sf:job:{tenant_id}:{job_id}"),
                self.cache.delete_key(f"sf:summary:{tenant_id}:{job_id}"),
                self.cache.delete_key(f"sf:job:{job_id}"),
                self.cache.delete_key(f"sf:summary:{job_id}"),
                return_exceptions=True,
            )

    async def _run_job_wrapper(self, job_id: str) -> None:
        try:
            await self._execute_job(job_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            meta = await self._run_sync(self.storage.get_job_meta, job_id)
            tenant_id = meta.get("tenant_id", "default") if meta else "default"
            await self._run_sync(
                self.storage.update_job_status,
                job_id,
                "failed",
                error_message=str(exc),
                completed=True,
            )
            await self._invalidate_cache(tenant_id, job_id, self._min_valid_seq.get(job_id, 0) + 1)
        finally:
            self._active_tasks.pop(job_id, None)
            self._queue_wakeup.set()

    async def _execute_job(self, job_id: str) -> None:
        assert self.broker is not None and self.objectstore is not None
        meta = await self._run_sync(self.storage.get_job_meta, job_id)
        if meta is None:
            return
        tenant_id = str(meta.get("tenant_id", "default"))
        sources = json.loads(meta["sources_json"])
        job_max_conc = max(1, int(meta.get("max_concurrency", self.max_concurrency)))

        await self._run_sync(self.storage.update_job_status, job_id, "running")
        job_store = await self._run_sync(self.storage.get_job_store, job_id)
        prog_init = await self._run_sync(job_store.get_progress)
        await self._invalidate_cache(tenant_id, job_id, int(prog_init.get("state_seq", 1)) + 1)

        expanded = await self._run_sync(expand_sources, sources)
        file_rows = await self._run_sync(job_store.ensure_files, expanded)
        pending_files = [r for r in file_rows if not r["completed"]]

        if pending_files:
            file_conc = max(1, min(job_max_conc, len(pending_files), 8))
            batch_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=file_conc * 2)
            loop = asyncio.get_running_loop()
            file_sem = asyncio.Semaphore(file_conc)
            stop_flag = {"abort": False}

            async def _produce_file(frow: dict[str, Any]) -> None:
                async with file_sem:
                    if stop_flag["abort"]:
                        return

                    def _worker() -> None:
                        for batch in iter_file_batches(
                            job_id=job_id,
                            job_tenant_id=tenant_id,
                            file_idx=int(frow["file_idx"]),
                            file_path=Path(frow["file_path"]),
                            source_label=str(frow["source_label"]),
                            start_byte_offset=int(frow["committed_byte_offset"]),
                            start_line_no=int(frow["committed_line_no"]),
                            batch_size=1000,
                        ):
                            if stop_flag["abort"]:
                                break
                            self.stages["ingest"]["processed"] += batch.raw_parsed_count
                            self.stages["parse"]["processed"] += batch.raw_parsed_count
                            fut = asyncio.run_coroutine_threadsafe(batch_queue.put(batch), loop)
                            fut.result()

                    await self._run_sync(_worker)

            async def _run_all_producers() -> Exception | None:
                self.stages["ingest"]["inflight"] += len(pending_files)
                self.stages["parse"]["inflight"] += len(pending_files)
                try:
                    results = await asyncio.gather(
                        *(_produce_file(fr) for fr in pending_files),
                        return_exceptions=True,
                    )
                    for res in results:
                        if isinstance(res, Exception):
                            stop_flag["abort"] = True
                            return res
                    return None
                finally:
                    self.stages["ingest"]["inflight"] = max(0, self.stages["ingest"]["inflight"] - len(pending_files))
                    self.stages["parse"]["inflight"] = max(0, self.stages["parse"]["inflight"] - len(pending_files))
                    await batch_queue.put(None)

            producer_task = asyncio.create_task(_run_all_producers())
            job_lock = self._get_job_lock(job_id)

            try:
                while True:
                    batch = await batch_queue.get()
                    if batch is None:
                        break

                    self.stages["clean_dedup"]["inflight"] += 1
                    self.stages["aggregate_sink"]["inflight"] += 1
                    try:
                        async with job_lock:
                            unique_recs, dup_cnt, next_part_seq = await self._run_sync(
                                job_store.filter_unique_events,
                                batch.cleaned_records,
                            )
                            used_part_seq = next_part_seq if unique_recs else None

                            if unique_recs:
                                ndjson_bytes = (
                                    "\n".join(json.dumps(r, ensure_ascii=False) for r in unique_recs) + "\n"
                                ).encode("utf-8")
                                key = f"jobs/{job_id}/clean/part-{next_part_seq:05d}.ndjson"
                                await self.objectstore.put_object(
                                    self.bucket,
                                    key,
                                    ndjson_bytes,
                                    idempotency_key=f"sf-sink-{job_id}-part-{next_part_seq:05d}",
                                )

                            if batch.dlq_records:
                                pub_sem = asyncio.Semaphore(16)

                                async def _pub_one(dlq_rec: dict[str, Any]) -> None:
                                    assert self.broker is not None
                                    async with pub_sem:
                                        await self.broker.publish(
                                            f"dlq:{job_id}",
                                            dlq_rec,
                                            idempotency_key=f"sf-dlq-{dlq_rec['dlq_id']}",
                                        )

                                await asyncio.gather(*(_pub_one(d) for d in batch.dlq_records))

                            new_seq = await self._run_sync(
                                job_store.commit_batch,
                                file_idx=batch.file_idx,
                                end_byte_offset=batch.end_byte_offset,
                                end_line_no=batch.end_line_no,
                                file_completed=batch.file_completed,
                                stats_delta=batch.stats_delta,
                                unique_records=unique_recs,
                                dup_count=dup_cnt,
                                dlq_records=batch.dlq_records,
                                raw_parsed_count=batch.raw_parsed_count,
                                used_part_seq=used_part_seq,
                            )
                            await self._invalidate_cache(tenant_id, job_id, new_seq)
                    finally:
                        self.stages["clean_dedup"]["inflight"] = max(0, self.stages["clean_dedup"]["inflight"] - 1)
                        self.stages["aggregate_sink"]["inflight"] = max(
                            0, self.stages["aggregate_sink"]["inflight"] - 1
                        )
                        self.stages["clean_dedup"]["processed"] += batch.raw_parsed_count
                        self.stages["aggregate_sink"]["processed"] += len(batch.cleaned_records)
            except Exception:
                stop_flag["abort"] = True
                raise
            finally:
                prod_err = await producer_task
                if prod_err is not None:
                    raise prod_err

        # 作业全部批次落盘后，更新状态为 completed 并上传 summary.json
        await self._run_sync(self.storage.update_job_status, job_id, "completed", completed=True)
        summary_full = await self._run_sync(self.storage.build_summary_dict, job_id, False)
        if summary_full is not None:
            state_seq = int(summary_full.get("_state_seq", 1))
            summary_public = _strip_internal(summary_full)
            summary_bytes = json.dumps(summary_public, ensure_ascii=False, indent=2).encode("utf-8")
            await self.objectstore.put_object(
                self.bucket,
                f"jobs/{job_id}/summary.json",
                summary_bytes,
                idempotency_key=f"sf-summary-{job_id}-s{state_seq}",
                content_type="application/json",
            )
            await self._invalidate_cache(tenant_id, job_id, state_seq + 1)

    # ---------------- HTTP Handlers ----------------

    async def handle_health(self, _request: web.Request) -> web.Response:
        assert self.broker is not None and self.cache is not None and self.objectstore is not None
        b_ok, c_ok, o_ok = await asyncio.gather(
            self.broker.probe_health(),
            self.cache.probe_health(),
            self.objectstore.probe_health(),
        )
        overall = "ok" if (b_ok and c_ok and o_ok) else "degraded"
        return web.json_response(
            {
                "status": overall,
                "components": {
                    "broker": "ok" if b_ok else "down",
                    "cache": "ok" if c_ok else "down",
                    "objectstore": "ok" if o_ok else "down",
                },
                "uptime_sec": round(time.monotonic() - self.started_at, 3),
            }
        )

    async def _authorize_job(self, request: web.Request) -> tuple[str | None, dict[str, Any] | None, web.Response | None]:
        """校验调用方租户与目标作业归属边界，返回 (caller_tenant, job_meta, error_response)。"""
        caller_tenant, _explicit, err = _resolve_header_tenant(request)
        if err is not None:
            return None, None, err
        job_id = request.match_info["job_id"]
        meta = await self._run_sync(self.storage.get_job_meta, job_id)
        if meta is None:
            return None, None, _json_error(404, "ERR_JOB_NOT_FOUND", f"Job {job_id} not found")
        if str(meta.get("tenant_id", "default")) != caller_tenant:
            return None, None, _json_error(403, "ERR_TENANT_FORBIDDEN", f"Job {job_id} belongs to another tenant")
        return caller_tenant, meta, None

    async def _serve_cached_job_view(
        self,
        *,
        tenant_id: str,
        job_id: str,
        cache_key: str,
        builder: Any,
    ) -> web.Response:
        assert self.cache is not None
        min_seq = self._min_valid_seq.get(job_id, 0)
        cached_val, degraded = await self.cache.get_json(cache_key)
        if (
            not degraded
            and isinstance(cached_val, dict)
            and cached_val.get("_epoch") == self.boot_epoch
            and cached_val.get("_tenant") == tenant_id
            and int(cached_val.get("_seq", -1)) >= min_seq
            and isinstance(cached_val.get("payload"), dict)
        ):
            payload = dict(cached_val["payload"])
            payload["degraded_cache"] = False
            return web.json_response(payload)

        full = await self._run_sync(builder, job_id, degraded)
        if full is None:
            return _json_error(404, "ERR_JOB_NOT_FOUND", f"Job {job_id} not found")

        state_seq = int(full.get("_state_seq", 1))
        public_payload = _strip_internal(full)

        if not degraded and state_seq >= self._min_valid_seq.get(job_id, 0):
            ttl = 60 if public_payload["status"] in ("completed", "failed") else 3
            put_degraded = await self.cache.put_json(
                cache_key,
                {"_epoch": self.boot_epoch, "_tenant": tenant_id, "_seq": state_seq, "payload": public_payload},
                ttl_sec=ttl,
            )
            if put_degraded:
                public_payload["degraded_cache"] = True

        return web.json_response(public_payload)

    async def handle_create_job(self, request: web.Request) -> web.Response:
        assert self.broker is not None
        header_tenant, header_explicit, terr = _resolve_header_tenant(request)
        if terr is not None:
            return terr

        try:
            body = await request.json()
        except Exception:
            return _json_error(400, "ERR_INVALID_JSON", "Request body must be valid JSON")

        if not isinstance(body, dict):
            return _json_error(400, "ERR_INVALID_BODY", "Request body must be a JSON object")

        if "tenant_id" in body and body["tenant_id"] is not None:
            body_tenant = body["tenant_id"]
            if not isinstance(body_tenant, str) or not TENANT_ID_RE.match(body_tenant):
                return _json_error(422, "ERR_INVALID_TENANT", "Invalid tenant_id format")
            if header_explicit and header_tenant != body_tenant:
                return _json_error(400, "ERR_TENANT_MISMATCH", "X-Tenant-ID header conflicts with body tenant_id")
            tenant_id = body_tenant
        else:
            tenant_id = header_tenant

        raw_sources = body.get("sources")
        if not isinstance(raw_sources, list) or not raw_sources:
            return _json_error(422, "ERR_INVALID_SOURCES", "sources must be a non-empty list of paths")

        canonical_sources: list[str] = []
        for s in raw_sources:
            if not isinstance(s, str) or not s.strip():
                return _json_error(422, "ERR_INVALID_SOURCES", "Each source must be a non-empty path string")
            p = Path(s)
            if not p.exists():
                return _json_error(422, "ERR_SOURCE_NOT_FOUND", f"Source path does not exist: {s}")
            canonical_sources.append(str(p.resolve()))

        max_conc = body.get("max_concurrency", self.max_concurrency)
        if isinstance(max_conc, bool) or not isinstance(max_conc, int) or not (1 <= max_conc <= 64):
            return _json_error(422, "ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in _PRIORITY_RANK:
            return _json_error(422, "ERR_INVALID_PRIORITY", "priority must be one of low, normal, high")

        raw_job_id = body.get("job_id")
        if raw_job_id is not None:
            if (
                not isinstance(raw_job_id, str)
                or not _JOB_ID_RE.match(raw_job_id)
                or raw_job_id in (".", "..")
            ):
                return _json_error(422, "ERR_INVALID_JOB_ID", "Invalid job_id format")
            job_id = raw_job_id
        else:
            job_id = f"job-{uuid.uuid4().hex[:12]}"

        idem_key = request.headers.get("Idempotency-Key")
        if idem_key is not None:
            idem_key = idem_key.strip() or None

        canon_json = json.dumps(canonical_sources, ensure_ascii=False)

        async with self._submit_lock:
            # 1. 多租户作用域幂等性与冲突检查
            if idem_key:
                existing_idem = await self._run_sync(self.storage.get_by_idempotency_key, tenant_id, idem_key)
                if existing_idem is not None:
                    same_sources = existing_idem["sources_json"] == canon_json
                    same_jid = (raw_job_id is None) or (existing_idem["job_id"] == job_id)
                    if same_sources and same_jid:
                        existing_job = await self._run_sync(self.storage.build_job_dict, existing_idem["job_id"], False)
                        if existing_job is not None:
                            return web.json_response(_strip_internal(existing_job), status=200)
                    return _json_error(409, "ERR_CONFLICT", "Idempotency-Key conflict with different parameters")

            if raw_job_id is not None:
                existing_meta = await self._run_sync(self.storage.get_job_meta, job_id)
                if existing_meta is not None:
                    if str(existing_meta.get("tenant_id", "default")) != tenant_id:
                        return _json_error(403, "ERR_TENANT_FORBIDDEN", f"job_id {job_id} belongs to another tenant")
                    if existing_meta["sources_json"] == canon_json:
                        existing_job = await self._run_sync(self.storage.build_job_dict, job_id, False)
                        if existing_job is not None:
                            return web.json_response(_strip_internal(existing_job), status=200)
                    return _json_error(409, "ERR_CONFLICT", f"job_id {job_id} already exists with different sources")

            # 2. 本地排队上限与下游 Broker 拥塞背压检查
            if len(self._queued_jobs) >= self.queue_capacity:
                return _json_error(
                    429,
                    "ERR_QUEUE_FULL",
                    "Hub job queue capacity reached; please retry later",
                    headers={"Retry-After": "1"},
                )

            broker_congested, retry_after = self.broker.is_congested()
            if broker_congested:
                return _json_error(
                    429,
                    "ERR_DOWNSTREAM_CONGESTED",
                    "Downstream Broker is rate-limiting; please retry later",
                    headers={"Retry-After": str(retry_after)},
                )

            # 3. 创建持久化作业并入队调度
            created = await self._run_sync(
                self.storage.create_job,
                job_id=job_id,
                tenant_id=tenant_id,
                sources=canonical_sources,
                max_concurrency=max_conc,
                priority=priority,
                idem_key=idem_key,
            )
            self._enqueue_job(job_id, priority)
            return web.json_response(_strip_internal(created), status=202)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, _explicit, terr = _resolve_header_tenant(request)
        if terr is not None:
            return terr

        status_filter = request.query.get("status")
        if status_filter is not None and status_filter not in ("queued", "running", "completed", "failed"):
            return _json_error(400, "ERR_INVALID_PARAM", "Invalid status filter")

        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return _json_error(400, "ERR_INVALID_PARAM", "limit and offset must be integers")

        if limit < 1 or offset < 0:
            return _json_error(400, "ERR_INVALID_PARAM", "limit must be >= 1 and offset must be >= 0")
        limit = min(limit, 1000)

        total, items = await self._run_sync(
            self.storage.list_jobs,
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
                "items": [_strip_internal(item) for item in items],
            }
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        tenant_id, meta, err = await self._authorize_job(request)
        if err is not None or meta is None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = str(meta["job_id"])
        return await self._serve_cached_job_view(
            tenant_id=tenant_id,
            job_id=job_id,
            cache_key=f"sf:job:{tenant_id}:{job_id}",
            builder=self.storage.build_job_dict,
        )

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        tenant_id, meta, err = await self._authorize_job(request)
        if err is not None or meta is None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = str(meta["job_id"])
        return await self._serve_cached_job_view(
            tenant_id=tenant_id,
            job_id=job_id,
            cache_key=f"sf:summary:{tenant_id}:{job_id}",
            builder=self.storage.build_summary_dict,
        )

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        _tenant_id, meta, err = await self._authorize_job(request)
        if err is not None or meta is None:
            return err  # type: ignore[return-value]
        job_id = str(meta["job_id"])

        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return _json_error(400, "ERR_INVALID_PARAM", "limit and offset must be integers")

        if limit < 1 or offset < 0:
            return _json_error(400, "ERR_INVALID_PARAM", "limit must be >= 1 and offset must be >= 0")
        limit = min(limit, 1000)

        job_store = await self._run_sync(self.storage.get_job_store, job_id)
        total, items = await self._run_sync(
            job_store.query_dlq,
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

    async def handle_dlq_replay(self, request: web.Request) -> web.Response:
        assert self.objectstore is not None
        tenant_id, meta, err = await self._authorize_job(request)
        if err is not None or meta is None or tenant_id is None:
            return err  # type: ignore[return-value]
        job_id = str(meta["job_id"])

        raw_body = await request.read()
        if raw_body.strip():
            try:
                body = json.loads(raw_body)
            except Exception:
                return _json_error(400, "ERR_INVALID_JSON", "Request body must be valid JSON")
            if not isinstance(body, dict):
                return _json_error(400, "ERR_INVALID_BODY", "Request body must be a JSON object")
        else:
            body = {}

        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = bool(body.get("dry_run", False))
        override_fixes = body.get("override_fixes")

        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return _json_error(422, "ERR_INVALID_PARAM", "dlq_ids must be a list of strings")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return _json_error(422, "ERR_INVALID_PARAM", "override_fixes must be a JSON object")

        job_lock = self._get_job_lock(job_id)
        async with job_lock:
            job_store = await self._run_sync(self.storage.get_job_store, job_id)
            candidates = await self._run_sync(
                job_store.select_dlq_for_replay,
                error_code=error_code,
                stage=stage,
                dlq_ids=dlq_ids,
            )

            matched = len(candidates)
            replayed_cnt = 0
            resolved_cnt = 0
            still_failed_cnt = 0
            skipped_cnt = 0

            cleaned_candidates: list[dict[str, Any]] = []
            resolved_ids: list[str] = []
            failed_updates: list[tuple[str, str, str]] = []

            for item in candidates:
                if item["replayed"]:
                    skipped_cnt += 1
                    continue

                replayed_cnt += 1
                base_rec = item.get("raw_record")
                if isinstance(base_rec, dict):
                    merged = dict(base_rec)
                    if override_fixes:
                        merged.update(override_fixes)
                elif override_fixes:
                    merged = dict(override_fixes)
                else:
                    merged = None

                if merged is None:
                    still_failed_cnt += 1
                    failed_updates.append(
                        (item["dlq_id"], item["error_code"], item["error_message"])
                    )
                    continue

                norm, err_code, err_msg = clean_record(merged)
                if norm is not None:
                    norm["tenant_id"] = resolve_record_tenant(
                        raw_record=merged,
                        job_tenant_id=tenant_id,
                    )
                    resolved_cnt += 1
                    cleaned_candidates.append(norm)
                    resolved_ids.append(item["dlq_id"])
                else:
                    still_failed_cnt += 1
                    failed_updates.append(
                        (
                            item["dlq_id"],
                            err_code or "ERR_INVALID_RECORD",
                            err_msg or "Validation failed on replay",
                        )
                    )

            if not dry_run and (resolved_ids or failed_updates):
                unique_recs, dup_cnt, next_part_seq = await self._run_sync(
                    job_store.filter_unique_events,
                    cleaned_candidates,
                )
                used_part_seq = next_part_seq if unique_recs else None

                if unique_recs:
                    ndjson_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False) for r in unique_recs) + "\n"
                    ).encode("utf-8")
                    key = f"jobs/{job_id}/clean/part-{next_part_seq:05d}.ndjson"
                    await self.objectstore.put_object(
                        self.bucket,
                        key,
                        ndjson_bytes,
                        idempotency_key=f"sf-replay-{job_id}-part-{next_part_seq:05d}",
                    )

                new_seq = await self._run_sync(
                    job_store.commit_replay,
                    unique_records=unique_recs,
                    dup_resolved_count=dup_cnt,
                    resolved_dlq_ids=resolved_ids,
                    failed_updates=failed_updates,
                    used_part_seq=used_part_seq,
                )

                # 若存在新增落盘或状态变更，刷新 ObjectStore summary.json 并清理缓存
                if resolved_ids:
                    summary_full = await self._run_sync(self.storage.build_summary_dict, job_id, False)
                    if summary_full is not None:
                        summary_public = _strip_internal(summary_full)
                        summary_bytes = json.dumps(summary_public, ensure_ascii=False, indent=2).encode("utf-8")
                        await self.objectstore.put_object(
                            self.bucket,
                            f"jobs/{job_id}/summary.json",
                            summary_bytes,
                            idempotency_key=f"sf-summary-{job_id}-s{new_seq}",
                            content_type="application/json",
                        )
                await self._invalidate_cache(tenant_id, job_id, new_seq)

        return web.json_response(
            {
                "job_id": job_id,
                "matched": matched,
                "replayed": replayed_cnt,
                "resolved": resolved_cnt,
                "still_failed": still_failed_cnt,
                "skipped_already_replayed": skipped_cnt,
                "dry_run": dry_run,
            }
        )

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        _tenant_id, meta, err = await self._authorize_job(request)
        if err is not None or meta is None:
            return err  # type: ignore[return-value]
        job_id = str(meta["job_id"])

        status = meta["status"]
        if status == "completed":
            job_full = await self._run_sync(self.storage.build_job_dict, job_id, False)
            return web.json_response(_strip_internal(job_full or {}), status=200)

        if status == "failed":
            await self._run_sync(self.storage.update_job_status, job_id, "queued")
            self._enqueue_job(job_id, meta.get("priority", "normal"))
            job_full = await self._run_sync(self.storage.build_job_dict, job_id, False)
            return web.json_response(_strip_internal(job_full or {}), status=202)

        # queued 或 running：确保已进入调度
        self._enqueue_job(job_id, meta.get("priority", "normal"))
        job_full = await self._run_sync(self.storage.build_job_dict, job_id, False)
        return web.json_response(_strip_internal(job_full or {}), status=200)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        assert self.broker is not None and self.cache is not None and self.objectstore is not None
        counts = await self._run_sync(self.storage.count_jobs_by_status)
        degraded = not (self.broker.healthy and self.cache.healthy and self.objectstore.healthy)
        return web.json_response(
            {
                "queue_depth": len(self._queued_jobs),
                "queue_capacity": self.queue_capacity,
                "active_jobs": len(self._active_tasks),
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": {k: dict(v) for k, v in self.stages.items()},
                "components": {
                    "broker": {"status": "ok" if self.broker.healthy else "down", "errors": self.broker.errors},
                    "cache": {"status": "ok" if self.cache.healthy else "down", "errors": self.cache.errors},
                    "objectstore": {
                        "status": "ok" if self.objectstore.healthy else "down",
                        "errors": self.objectstore.errors,
                    },
                },
                "degraded_mode": degraded,
            }
        )


def build_app(hub: StreamForgeHub) -> web.Application:
    app = web.Application()
    app.on_startup.append(hub.start)
    app.on_cleanup.append(hub.stop)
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

    hub = StreamForgeHub(
        state_dir=Path(args.state_dir),
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = build_app(hub)
    web.run_app(app, host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
