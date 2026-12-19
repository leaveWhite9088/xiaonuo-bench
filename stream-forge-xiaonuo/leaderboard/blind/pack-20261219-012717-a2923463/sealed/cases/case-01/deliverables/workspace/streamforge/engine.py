# -*- coding: utf-8 -*-
"""异步作业调度、流式多阶段流水线、优先级抢占、多租户隔离与断点续跑引擎（Stage 2）。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from typing import Any, BinaryIO

from .clients import BrokerBackpressureError, ComponentClients, DownstreamError
from .parser import (
    expand_sources,
    iter_binary_frames_stream,
    iter_text_records_stream,
)
from .store import StateStore

BATCH_SIZE = 500
DLQ_PUBLISH_BATCH = 50
PRIORITY_RANK: dict[str, int] = {"high": 0, "normal": 1, "low": 2}


class _SourceBatchReader:
    """单源流式分批读取器（线程独占调用，避免跨线程共享生成器状态）。"""

    def __init__(self, source_path: str, file_type: str, byte_offset: int, line_offset: int) -> None:
        self.source_path = source_path
        self.file_type = file_type
        self.byte_offset = int(byte_offset)
        self.line_offset = int(line_offset)
        self.stats: dict[str, int] = {}
        self._last_stats: dict[str, int] = {}
        self._fh: BinaryIO | None = None
        self._iter = None
        self._exhausted = False

    def _ensure_open(self) -> None:
        if self._fh is not None:
            return
        fh = Path(self.source_path).open("rb")
        self._fh = fh
        if self.file_type == "binary":
            self._iter = iter_binary_frames_stream(
                fh,
                chunk_size=65536,
                stats=self.stats,
                start_offset=self.byte_offset,
                include_cursor=True,
            )
        else:
            self._iter = iter_text_records_stream(
                fh,
                stats=self.stats,
                start_byte_offset=self.byte_offset,
                start_line_no=self.line_offset,
                include_cursor=True,
            )

    def read_batch(self, max_items: int = BATCH_SIZE) -> dict[str, Any]:
        if self._exhausted:
            return {
                "records": [],
                "done": True,
                "byte_offset": self.byte_offset,
                "line_offset": self.line_offset,
                "d_total_frames": 0,
                "d_control_frames": 0,
                "d_corrupt_frames": 0,
                "d_encoding_fallbacks": 0,
            }

        self._ensure_open()
        assert self._iter is not None

        records: list[dict[str, Any]] = []
        done = False
        while len(records) < max_items:
            try:
                item = next(self._iter)
            except StopIteration:
                done = True
                self._exhausted = True
                if self._fh is not None:
                    try:
                        self.byte_offset = max(self.byte_offset, int(self._fh.tell()))
                    except OSError:
                        pass
                break
            if self.file_type == "binary":
                nxt_off = item.pop("next_offset", None)
                if nxt_off is not None:
                    self.byte_offset = int(nxt_off)
            else:
                nxt_b = item.pop("next_byte_offset", None)
                nxt_l = item.pop("next_line_no", None)
                if nxt_b is not None:
                    self.byte_offset = int(nxt_b)
                if nxt_l is not None:
                    self.line_offset = int(nxt_l)
            records.append(item)

        d_total_frames = int(self.stats.get("total_frames", 0)) - int(self._last_stats.get("total_frames", 0))
        d_control_frames = int(self.stats.get("control_frames", 0)) - int(self._last_stats.get("control_frames", 0))
        d_corrupt_frames = int(self.stats.get("corrupt_frames", 0)) - int(self._last_stats.get("corrupt_frames", 0))
        d_encoding_fallbacks = int(self.stats.get("encoding_fallbacks", 0)) - int(self._last_stats.get("encoding_fallbacks", 0))
        self._last_stats = dict(self.stats)

        return {
            "records": records,
            "done": done,
            "byte_offset": self.byte_offset,
            "line_offset": self.line_offset,
            "d_total_frames": d_total_frames,
            "d_control_frames": d_control_frames,
            "d_corrupt_frames": d_corrupt_frames,
            "d_encoding_fallbacks": d_encoding_fallbacks,
        }

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None
                self._iter = None


class StreamForgeEngine:
    def __init__(
        self,
        *,
        store: StateStore,
        clients: ComponentClients,
        bucket: str = "streamforge",
        max_concurrency: int = 4,
        queue_capacity: int = 16,
    ) -> None:
        self.store = store
        self.clients = clients
        self.bucket = bucket
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))

        self._parse_executor = ThreadPoolExecutor(
            max_workers=max(2, min(self.max_concurrency * 2, 16)),
            thread_name_prefix="sf-parse",
        )
        # 优先级队列：(priority_rank, fifo_seq, job_id_or_none)
        self._queue: asyncio.PriorityQueue[tuple[int, int, str | None]] = asyncio.PriorityQueue()
        self._enqueue_seq: int = 0
        self._workers: list[asyncio.Task[None]] = []
        self._scheduled_jobs: set[str] = set()
        self._active_jobs: set[str] = set()
        self._admitting_count: int = 0
        self._queued_jobs: set[str] = set()
        self._replay_locks: dict[str, asyncio.Lock] = {}
        self._stopping = False

        self.stages: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def _get_replay_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._replay_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._replay_locks[job_id] = lock
        return lock

    @property
    def queue_depth(self) -> int:
        return len(self._queued_jobs) + self._admitting_count

    @property
    def active_jobs_count(self) -> int:
        return len(self._active_jobs)

    async def start(self) -> None:
        self._stopping = False
        worker_count = max(1, min(self.max_concurrency, 16))
        for i in range(worker_count):
            t = asyncio.create_task(self._worker_loop(i), name=f"sf-worker-{i}")
            self._workers.append(t)

        # 启动时自动扫描并接管 Stage 1 / Stage 2 未完成在途作业
        unfinished = await self.store.get_unfinished_jobs()
        for job in unfinished:
            self._enqueue_job_internal(job["job_id"], priority=job.get("priority", "normal"))

    async def stop(self) -> None:
        self._stopping = True
        for _ in self._workers:
            self._enqueue_seq += 1
            await self._queue.put((99, self._enqueue_seq, None))
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()
        self._parse_executor.shutdown(wait=False, cancel_futures=True)

    def _enqueue_job_internal(self, job_id: str, *, priority: str = "normal") -> bool:
        if job_id in self._scheduled_jobs or job_id in self._active_jobs:
            return False
        rank = PRIORITY_RANK.get(priority, 1)
        self._enqueue_seq += 1
        self._scheduled_jobs.add(job_id)
        self._queued_jobs.add(job_id)
        self._queue.put_nowait((rank, self._enqueue_seq, job_id))
        return True

    # ---------- 作业准入与背压 ----------

    async def submit_job(
        self,
        *,
        job_id: str,
        tenant_id: str = "default",
        idem_key: str | None,
        sources: list[str],
        max_concurrency: int,
        priority: str,
    ) -> tuple[str, dict[str, Any]]:
        """返回 ('created'|'duplicate'|'conflict'|'forbidden', payload)。"""
        state, existing = await self.store.check_existing_job_or_idem(
            job_id,
            idem_key,
            sources,
            tenant_id=tenant_id,
        )
        if state in ("duplicate", "conflict", "forbidden") and existing is not None:
            return state, existing

        if self.queue_depth >= self.queue_capacity:
            raise BrokerBackpressureError(1, "本地队列已达 capacity 上限")

        self._admitting_count += 1
        try:
            admit_idem = f"job-submit:{tenant_id}:{idem_key or job_id}"
            await self.clients.broker_publish(
                "jobs",
                {
                    "event": "job_submitted",
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "priority": priority,
                    "source_count": len(sources),
                },
                idem_key=admit_idem,
                fast_backpressure=True,
                max_retries=2,
            )

            expanded = expand_sources([Path(s) for s in sources])
            outcome, payload = await self.store.create_job(
                job_id=job_id,
                tenant_id=tenant_id,
                idem_key=idem_key,
                sources=sources,
                expanded_sources=expanded,
                max_concurrency=max_concurrency,
                priority=priority,
            )
            if outcome == "created":
                self._enqueue_job_internal(job_id, priority=priority)
            return outcome, payload
        finally:
            self._admitting_count = max(0, self._admitting_count - 1)

    async def check_access(self, job_id: str, tenant_id: str) -> str:
        """返回 'ok' | 'not_found' | 'forbidden'。"""
        owner = await self.store.get_job_owner(job_id)
        if owner is None:
            return "not_found"
        if owner != tenant_id:
            return "forbidden"
        return "ok"

    async def resume_job(self, job_id: str, *, tenant_id: str = "default") -> tuple[str, dict[str, Any] | None]:
        access = await self.check_access(job_id, tenant_id)
        if access != "ok":
            return access, None
        job = await self.store.get_job(job_id)
        if job is None:
            return "not_found", None
        if job["status"] == "completed" and not job.get("summary_dirty"):
            pending = await self.store.get_pending_chunks(job_id)
            unpub = await self.store.get_unpublished_dlq(job_id, limit=1)
            if not pending and not unpub:
                return "ok", job
        if job["status"] == "failed":
            await self.store.set_job_status(job_id, "queued")
            await self._invalidate_job_cache(job_id, tenant_id)
        self._enqueue_job_internal(job_id, priority=job.get("priority", "normal"))
        refreshed = await self.store.get_job(job_id)
        return "ok", refreshed or job

    # ---------- 租户隔离 Cache 读写与失效 ----------

    def _job_cache_key(self, tenant_id: str, job_id: str) -> str:
        return f"job:{tenant_id}:{job_id}"

    def _summary_cache_key(self, tenant_id: str, job_id: str) -> str:
        return f"summary:{tenant_id}:{job_id}"

    async def _invalidate_job_cache(self, job_id: str, tenant_id: str = "default") -> None:
        await asyncio.gather(
            self.clients.cache_delete(self._job_cache_key(tenant_id, job_id)),
            self.clients.cache_delete(self._summary_cache_key(tenant_id, job_id)),
            return_exceptions=True,
        )

    async def get_job_cached(self, job_id: str, *, tenant_id: str = "default") -> tuple[str, dict[str, Any] | None]:
        # 先强校验租户归属，杜绝通过缓存跨租户命中
        access = await self.check_access(job_id, tenant_id)
        if access != "ok":
            return access, None

        min_ver = self.store.get_job_version_fast(job_id)
        cache_key = self._job_cache_key(tenant_id, job_id)
        cached, degraded = await self.clients.cache_get_versioned(cache_key, min_ver)
        if cached is not None and cached.get("tenant_id", "default") == tenant_id:
            cached["degraded_cache"] = degraded
            return "ok", cached

        gen_before = self.store.get_job_version_fast(job_id)
        job = await self.store.get_job(job_id)
        if job is None:
            return "not_found", None
        if job.get("tenant_id", "default") != tenant_id:
            return "forbidden", None
        ver = int(job.get("state_version", gen_before))
        public_job = {
            k: v
            for k, v in job.items()
            if k not in ("state_version", "summary_dirty", "error_message", "max_concurrency")
        }
        if job.get("error_message"):
            public_job["error_message"] = job["error_message"]
        if not degraded:
            ok = await self.clients.cache_set_versioned(
                cache_key,
                ver,
                public_job,
                ttl_sec=60,
                version_check=lambda: self.store.get_job_version_fast(job_id),
            )
            if not ok and self.clients.cache_status != "ok":
                degraded = True
        public_job["degraded_cache"] = degraded
        return "ok", public_job

    async def get_summary_cached(self, job_id: str, *, tenant_id: str = "default") -> tuple[str, dict[str, Any] | None]:
        access = await self.check_access(job_id, tenant_id)
        if access != "ok":
            return access, None

        min_ver = self.store.get_job_version_fast(job_id)
        cache_key = self._summary_cache_key(tenant_id, job_id)
        cached, degraded = await self.clients.cache_get_versioned(cache_key, min_ver)
        if cached is not None and cached.get("tenant_id", "default") == tenant_id:
            cached["degraded_cache"] = degraded
            return "ok", cached

        summary = await self.store.get_job_summary(job_id)
        if summary is None:
            return "not_found", None
        if summary.get("tenant_id", "default") != tenant_id:
            return "forbidden", None
        ver = self.store.get_job_version_fast(job_id)
        if not degraded:
            ok = await self.clients.cache_set_versioned(
                cache_key,
                ver,
                summary,
                ttl_sec=60,
                version_check=lambda: self.store.get_job_version_fast(job_id),
            )
            if not ok and self.clients.cache_status != "ok":
                degraded = True
        summary["degraded_cache"] = degraded
        return "ok", summary

    # ---------- 作业执行主循环 ----------

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            _rank, _seq, job_id = await self._queue.get()
            if job_id is None:
                self._queue.task_done()
                break
            self._queued_jobs.discard(job_id)
            self._scheduled_jobs.discard(job_id)
            if self._stopping:
                self._queue.task_done()
                break
            self._active_jobs.add(job_id)
            try:
                await self._execute_job(job_id)
            except Exception as exc:
                try:
                    owner = await self.store.get_job_owner(job_id) or "default"
                    await self.store.set_job_status(job_id, "failed", str(exc)[:500])
                    await self._invalidate_job_cache(job_id, owner)
                except Exception:
                    pass
            finally:
                self._active_jobs.discard(job_id)
                self._queue.task_done()

    async def _flush_pending_chunks(self, job_id: str) -> None:
        pending = await self.store.get_pending_chunks(job_id)
        for chunk in pending:
            local_path = Path(chunk["local_file"])
            if not local_path.is_file():
                continue
            data = await asyncio.to_thread(local_path.read_bytes)
            sha = chunk["sha256"]
            idem_key = f"chunk:{job_id}:{chunk['seq']}:{sha[:16]}"
            self.stages["aggregate_sink"]["inflight"] += 1
            try:
                await self.clients.objectstore_put_verified(
                    self.bucket,
                    chunk["object_key"],
                    data,
                    idem_key=idem_key,
                    content_type="application/x-ndjson",
                )
                await self.store.mark_chunk_uploaded(job_id, int(chunk["seq"]), str(local_path))
                self.stages["aggregate_sink"]["processed"] += int(chunk["record_count"])
            finally:
                self.stages["aggregate_sink"]["inflight"] = max(0, self.stages["aggregate_sink"]["inflight"] - 1)

    async def _flush_unpublished_dlq(self, job_id: str) -> None:
        topic = f"dlq:{job_id}"
        while True:
            items = await self.store.get_unpublished_dlq(job_id, limit=DLQ_PUBLISH_BATCH)
            if not items:
                break
            published_ids: list[str] = []
            for item in items:
                try:
                    await self.clients.broker_publish(
                        topic,
                        item,
                        idem_key=f"dlq:{item['dlq_id']}",
                        fast_backpressure=False,
                        max_retries=3,
                    )
                    published_ids.append(item["dlq_id"])
                except (BrokerBackpressureError, DownstreamError):
                    break
                # 让出事件循环，防止单租户大量毒丸阻塞其他健康租户
                await asyncio.sleep(0)
            if published_ids:
                await self.store.mark_dlq_published(published_ids)
            if len(published_ids) < len(items):
                break

    async def _upload_summary(self, job_id: str, force_status: str | None = None) -> None:
        summary = await self.store.get_job_summary(job_id)
        if summary is None:
            return
        if force_status is not None:
            summary["status"] = force_status
        summary["degraded_cache"] = False
        body = json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sha = hashlib.sha256(body).hexdigest()
        idem_key = f"summary:{job_id}:{sha[:16]}"
        await self.clients.objectstore_put_verified(
            self.bucket,
            f"jobs/{job_id}/summary.json",
            body,
            idem_key=idem_key,
            content_type="application/json",
        )
        await self.store.clear_summary_dirty(job_id)

    async def _process_single_source(
        self,
        job_id: str,
        job_tenant_id: str,
        src: dict[str, Any],
        sem: asyncio.Semaphore,
    ) -> None:
        if src["status"] == "completed":
            return
        async with sem:
            reader = _SourceBatchReader(
                source_path=src["source_path"],
                file_type=src["file_type"],
                byte_offset=int(src["byte_offset"]),
                line_offset=int(src["line_offset"]),
            )
            loop = asyncio.get_running_loop()
            try:
                while not self._stopping:
                    self.stages["ingest"]["inflight"] += 1
                    self.stages["parse"]["inflight"] += 1
                    try:
                        batch = await loop.run_in_executor(self._parse_executor, reader.read_batch, BATCH_SIZE)
                    finally:
                        self.stages["ingest"]["inflight"] = max(0, self.stages["ingest"]["inflight"] - 1)
                        self.stages["parse"]["inflight"] = max(0, self.stages["parse"]["inflight"] - 1)

                    recs = batch["records"]
                    n_recs = len(recs)
                    self.stages["ingest"]["processed"] += n_recs
                    self.stages["parse"]["processed"] += n_recs

                    done = bool(batch["done"])
                    has_stats_delta = (
                        batch["d_total_frames"] != 0
                        or batch["d_control_frames"] != 0
                        or batch["d_corrupt_frames"] != 0
                        or batch["d_encoding_fallbacks"] != 0
                    )
                    if n_recs > 0 or has_stats_delta or done:
                        self.stages["clean_dedup"]["inflight"] += 1
                        try:
                            res = await self.store.commit_source_batch(
                                job_id=job_id,
                                job_tenant_id=job_tenant_id,
                                file_idx=int(src["file_idx"]),
                                source_file=src["source_file"],
                                byte_offset=int(batch["byte_offset"]),
                                line_offset=int(batch["line_offset"]),
                                source_completed=done,
                                records=recs,
                                delta_total_frames=int(batch["d_total_frames"]),
                                delta_control_frames=int(batch["d_control_frames"]),
                                delta_corrupt_frames=int(batch["d_corrupt_frames"]),
                                delta_encoding_fallbacks=int(batch["d_encoding_fallbacks"]),
                            )
                        finally:
                            self.stages["clean_dedup"]["inflight"] = max(0, self.stages["clean_dedup"]["inflight"] - 1)

                        self.stages["clean_dedup"]["processed"] += n_recs

                        if res.get("chunk") is not None:
                            await self._flush_pending_chunks(job_id)
                        if res.get("dlq", 0) > 0:
                            await self._flush_unpublished_dlq(job_id)
                        await self._invalidate_job_cache(job_id, job_tenant_id)

                    if done:
                        break
                    await asyncio.sleep(0)
            finally:
                reader.close()

    async def _execute_job(self, job_id: str) -> None:
        job = await self.store.get_job(job_id)
        if job is None:
            return
        job_tenant_id = str(job.get("tenant_id", "default"))

        if job["status"] != "completed":
            await self.store.set_job_status(job_id, "running")
            await self._invalidate_job_cache(job_id, job_tenant_id)

        await self._flush_pending_chunks(job_id)
        await self._flush_unpublished_dlq(job_id)

        sources = await self.store.get_job_sources(job_id)
        pending_sources = [s for s in sources if s["status"] != "completed"]
        if pending_sources:
            conc = max(1, min(int(job.get("max_concurrency", 1)), self.max_concurrency))
            sem = asyncio.Semaphore(conc)
            await asyncio.gather(
                *(self._process_single_source(job_id, job_tenant_id, s, sem) for s in pending_sources)
            )

        if self._stopping:
            return

        await self._flush_pending_chunks(job_id)
        await self._flush_unpublished_dlq(job_id)
        await self._upload_summary(job_id, force_status="completed")
        await self.store.set_job_status(job_id, "completed")
        await self._invalidate_job_cache(job_id, job_tenant_id)

    # ---------- 并发安全的幂等死信重放 ----------

    async def replay_dlq(
        self,
        job_id: str,
        *,
        tenant_id: str = "default",
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        access = await self.check_access(job_id, tenant_id)
        if access != "ok":
            return access, None

        lock = self._get_replay_lock(job_id)
        async with lock:
            res = await self.store.replay_dlq(
                job_id,
                error_code=error_code,
                stage=stage,
                dlq_ids=dlq_ids,
                dry_run=dry_run,
                override_fixes=override_fixes,
            )
            if not dry_run:
                if res.get("chunk") is not None:
                    await self._flush_pending_chunks(job_id)
                if res.get("resolved", 0) > 0:
                    await self._upload_summary(job_id)
                await self._invalidate_job_cache(job_id, tenant_id)

        return "ok", {
            "job_id": res["job_id"],
            "matched": res["matched"],
            "replayed": res["replayed"],
            "resolved": res["resolved"],
            "still_failed": res["still_failed"],
            "skipped_already_replayed": res["skipped_already_replayed"],
            "dry_run": bool(res["dry_run"]),
        }
