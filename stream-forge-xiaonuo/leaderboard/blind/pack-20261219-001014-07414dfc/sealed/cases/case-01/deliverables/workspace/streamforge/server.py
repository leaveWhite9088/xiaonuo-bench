#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口（streamforge/server.py）。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import uuid

from aiohttp import web

from streamforge.clients import BrokerBackpressureError, ComponentClients, ComponentError
from streamforge.parser import (
    _is_binary_source,
    _is_text_source,
    expand_sources,
    iter_binary_frames,
    iter_text_records,
)
from streamforge.pipeline import clean_record, make_dlq_id, utc_now_iso
from streamforge.storage import JobConflictError, StateStore, TenantForbiddenError

BATCH_SIZE = 500
VALID_PRIORITIES = {"low", "normal", "high"}
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
VALID_STATUSES = {"queued", "running", "completed", "failed"}
TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _extract_tenant_header(request: web.Request) -> tuple[str | None, bool, str | None]:
    """返回 (tenant_id, explicitly_provided, error_message)。"""
    raw = request.headers.get("X-Tenant-ID")
    if raw is None:
        return "default", False, None
    tid = raw.strip()
    if not TENANT_ID_RE.match(tid):
        return None, True, f"非法 X-Tenant-ID: {raw!r}"
    return tid, True, None


def _error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _normalize_sources(raw_sources: list[str]) -> tuple[list[str], str]:
    resolved = [str(Path(s).resolve()) for s in raw_sources]
    norm = json.dumps(sorted(set(resolved)), ensure_ascii=False)
    return resolved, norm


def _public_job_view(job: dict[str, Any], *, degraded_cache: bool) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "tenant_id": job.get("tenant_id", "default"),
        "status": job["status"],
        "priority": job.get("priority", "normal"),
        "sources": job["sources"],
        "total_frames": job["total_frames"],
        "control_frames": job["control_frames"],
        "corrupt_frames": job["corrupt_frames"],
        "encoding_fallbacks": job["encoding_fallbacks"],
        "total_records": job["total_records"],
        "valid_records": job["valid_records"],
        "duplicate_records": job["duplicate_records"],
        "dlq_records": job["dlq_records"],
        "degraded_cache": degraded_cache,
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "completed_at": job["completed_at"],
    }


class StreamForgeHub:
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
        self.clients = ComponentClients(broker_url, cache_url, objectstore_url)
        self.bucket = bucket
        self.max_concurrency = max(1, min(64, int(max_concurrency)))
        self.queue_capacity = max(1, int(queue_capacity))
        self.start_time = time.monotonic()

        self._job_queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue(
            maxsize=self.queue_capacity
        )
        self._queue_seq = itertools.count()
        self._enqueued_or_running: set[str] = set()
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._stopping = False

        # 流水线阶段指标
        self.stage_metrics: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }
        self.last_degraded_mode: bool = False

    def _get_job_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._job_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._job_locks[job_id] = lock
        return lock

    async def start(self) -> None:
        await self.clients.start()
        for i in range(self.max_concurrency):
            task = asyncio.create_task(self._worker_loop(i), name=f"sf-worker-{i}")
            self._workers.append(task)
        # 自动扫描并恢复 state_dir 中未完成的作业（含 Stage 1 老库在途作业）
        unfinished = self.store.list_unfinished_jobs()
        for job in unfinished:
            jid = job["job_id"]
            if jid not in self._enqueued_or_running:
                self._enqueued_or_running.add(jid)
                rank = PRIORITY_RANK.get(job.get("priority", "normal"), 1)
                await self._job_queue.put((rank, next(self._queue_seq), jid))

    async def stop(self) -> None:
        self._stopping = True
        for t in self._workers:
            t.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        await self.clients.close()
        self.store.close()

    async def _worker_loop(self, worker_idx: int) -> None:
        while not self._stopping:
            try:
                _rank, _seq, job_id = await self._job_queue.get()
            except asyncio.CancelledError:
                break
            try:
                await self._run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.store.set_job_status(job_id, "failed", error_message=str(exc))
            finally:
                self._enqueued_or_running.discard(job_id)
                self._job_queue.task_done()

    async def _publish_pending_dlq(self, job_id: str) -> None:
        topic = f"dlq:{job_id}"
        while True:
            pending = self.store.get_unpublished_dlq(job_id, limit=200)
            if not pending:
                break
            published_ids: list[str] = []
            for item in pending:
                try:
                    await self.clients.broker_publish(
                        topic,
                        item,
                        idempotency_key=f"dlq-{item['dlq_id']}",
                        max_retries=3,
                        propagate_backpressure=False,
                    )
                    published_ids.append(item["dlq_id"])
                except (BrokerBackpressureError, ComponentError):
                    # 保留未发布标记，后续重试或 resume 补发，不阻塞主任务完成
                    if published_ids:
                        self.store.mark_dlq_broker_published(published_ids)
                    return
            if published_ids:
                self.store.mark_dlq_broker_published(published_ids)

    async def _upload_summary(self, job_id: str) -> None:
        summary = self.store.get_summary(job_id)
        if summary is None:
            return
        payload = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()[:16]
        await self.clients.objectstore_put(
            self.bucket,
            f"jobs/{job_id}/summary.json",
            payload,
            idempotency_key=f"summary-{job_id}-{digest}",
            content_type="application/json",
            max_retries=5,
        )

    async def _process_single_file(
        self,
        job_id: str,
        job_tenant_id: str,
        abs_path: Path,
        source_file: str,
    ) -> None:
        fp = self.store.get_file_progress(job_id, source_file)
        if fp["done"]:
            return

        committed_batches = fp["committed_batches"]
        stats: dict[str, int] = {}
        is_bin = _is_binary_source(abs_path)
        is_txt = _is_text_source(abs_path)
        if not is_bin and not is_txt:
            self.store.mark_file_done(job_id=job_id, source_file=source_file)
            return

        self.stage_metrics["ingest"]["inflight"] += 1
        try:
            def _open_iter():
                if is_bin:
                    return iter_binary_frames(abs_path, stats=stats)
                return iter_text_records(abs_path, stats=stats)

            gen = _open_iter()
            batch_index = 0
            try:
                while True:
                    # 在线程中读取一个批次，避免阻塞 aiohttp 事件循环
                    def _read_batch() -> list[dict[str, Any]]:
                        items: list[dict[str, Any]] = []
                        for _ in range(BATCH_SIZE):
                            try:
                                items.append(next(gen))
                            except StopIteration:
                                break
                        return items

                    raw_batch = await asyncio.to_thread(_read_batch)
                    if not raw_batch:
                        break

                    if batch_index < committed_batches:
                        batch_index += 1
                        continue

                    self.stage_metrics["parse"]["processed"] += len(raw_batch)
                    self.stage_metrics["clean_dedup"]["inflight"] += 1
                    try:
                        now_iso = utc_now_iso()
                        candidate_clean: list[dict[str, Any]] = []
                        dlq_items: list[dict[str, Any]] = []
                        batch_seen: set[str] = set()
                        dup_in_batch = 0

                        for rec in raw_batch:
                            parse_err = rec.get("parse_error")
                            offset = int(rec.get("source_offset", 0))
                            raw_payload = str(rec.get("raw_payload", ""))[:1024]
                            raw_record = rec.get("raw_record")
                            if parse_err:
                                dlq_items.append(
                                    {
                                        "dlq_id": make_dlq_id(job_id, source_file, offset, parse_err),
                                        "job_id": job_id,
                                        "stage": "parse",
                                        "error_code": parse_err,
                                        "error_message": f"解析失败: {parse_err}",
                                        "source_file": source_file,
                                        "source_offset": offset,
                                        "raw_payload": raw_payload,
                                        "raw_record": raw_record,
                                        "created_at": now_iso,
                                        "replayed": False,
                                        "replay_attempts": 0,
                                    }
                                )
                                continue

                            norm, err_code, err_msg = clean_record(raw_record or {})
                            if err_code is not None or norm is None:
                                ec = err_code or "ERR_INVALID_JSON"
                                dlq_items.append(
                                    {
                                        "dlq_id": make_dlq_id(job_id, source_file, offset, ec),
                                        "job_id": job_id,
                                        "stage": "clean",
                                        "error_code": ec,
                                        "error_message": err_msg or ec,
                                        "source_file": source_file,
                                        "source_offset": offset,
                                        "raw_payload": raw_payload,
                                        "raw_record": raw_record,
                                        "created_at": now_iso,
                                        "replayed": False,
                                        "replay_attempts": 0,
                                    }
                                )
                                continue

                            eid = norm["event_id"]
                            if eid in batch_seen:
                                dup_in_batch += 1
                                continue
                            batch_seen.add(eid)
                            # 落盘携带 tenant_id：SFB2 帧头优先，其次原始记录合法 tenant_id，否则取作业 tenant_id
                            rec_tenant = job_tenant_id
                            proto_ver = rec.get("protocol_version")
                            frame_tenant = rec.get("tenant_id")
                            if proto_ver == 2 and isinstance(frame_tenant, str) and TENANT_ID_RE.match(frame_tenant):
                                rec_tenant = frame_tenant
                            elif isinstance(raw_record, dict):
                                raw_t = raw_record.get("tenant_id")
                                if isinstance(raw_t, str) and TENANT_ID_RE.match(raw_t.strip()):
                                    rec_tenant = raw_t.strip()
                            norm["tenant_id"] = rec_tenant
                            candidate_clean.append(norm)

                        owned_ids = self.store.claim_event_ids(
                            job_id,
                            source_file,
                            batch_index,
                            [r["event_id"] for r in candidate_clean],
                        )
                        to_write: list[dict[str, Any]] = []
                        dup_existing = 0
                        for r in candidate_clean:
                            if r["event_id"] in owned_ids:
                                to_write.append(r)
                            else:
                                dup_existing += 1

                        self.stage_metrics["clean_dedup"]["processed"] += len(raw_batch)
                    finally:
                        self.stage_metrics["clean_dedup"]["inflight"] = max(
                            0, self.stage_metrics["clean_dedup"]["inflight"] - 1
                        )

                    # 先落盘对象存储（幂等 + SHA-256 校验），再原子提交 SQLite 检查点
                    has_part = bool(to_write)
                    if has_part:
                        self.stage_metrics["aggregate_sink"]["inflight"] += 1
                        try:
                            part_key = self.store.reserve_batch_part_key(job_id, source_file, batch_index)
                            ndjson_bytes = ("\n".join(json.dumps(r, ensure_ascii=False) for r in to_write) + "\n").encode("utf-8")
                            digest = hashlib.sha256(ndjson_bytes).hexdigest()[:16]
                            await self.clients.objectstore_put(
                                self.bucket,
                                part_key,
                                ndjson_bytes,
                                idempotency_key=f"{job_id}:{part_key}:{digest}",
                                content_type="application/x-ndjson",
                                max_retries=5,
                            )
                            self.stage_metrics["aggregate_sink"]["processed"] += len(to_write)
                        finally:
                            self.stage_metrics["aggregate_sink"]["inflight"] = max(
                                0, self.stage_metrics["aggregate_sink"]["inflight"] - 1
                            )

                    self.store.commit_batch(
                        job_id=job_id,
                        source_file=source_file,
                        batch_index=batch_index,
                        batch_record_count=len(raw_batch),
                        clean_records=to_write,
                        dup_count=dup_in_batch + dup_existing,
                        dlq_items=dlq_items,
                        has_part=has_part,
                    )
                    batch_index += 1
                    await asyncio.sleep(0)
            finally:
                try:
                    gen.close()
                except Exception:
                    pass

            self.store.mark_file_done(
                job_id=job_id,
                source_file=source_file,
                total_frames_delta=int(stats.get("total_frames", 0)),
                control_frames_delta=int(stats.get("control_frames", 0)),
                corrupt_frames_delta=int(stats.get("corrupt_frames", 0)),
                encoding_fallbacks_delta=int(stats.get("encoding_fallbacks", 0)),
            )
            self.stage_metrics["ingest"]["processed"] += 1
        finally:
            self.stage_metrics["ingest"]["inflight"] = max(
                0, self.stage_metrics["ingest"]["inflight"] - 1
            )

    async def _run_job(self, job_id: str) -> None:
        lock = self._get_job_lock(job_id)
        async with lock:
            job = self.store.get_job(job_id)
            if job is None:
                return
            if job["status"] == "completed":
                return

            job_tenant_id = job.get("tenant_id", "default")
            self.store.set_job_status(job_id, "running")
            files = expand_sources(job["sources"])
            self.store.ensure_file_progress(job_id, [(str(p), label) for p, label in files])

            # 根据作业并发度处理多个分片文件，同时受全局工作池约束
            file_conc = max(1, min(int(job.get("max_concurrency", self.max_concurrency)), self.max_concurrency))
            sem = asyncio.Semaphore(file_conc)

            async def _run_one(p: Path, label: str) -> None:
                async with sem:
                    await self._process_single_file(job_id, job_tenant_id, p, label)

            await asyncio.gather(*(_run_one(p, label) for p, label in files))
            await self._publish_pending_dlq(job_id)
            self.store.set_job_status(job_id, "completed")
            await self._upload_summary(job_id)
            # 尽力失效旧缓存键
            await self.clients.cache_delete(f"job:{job_id}")
            await self.clients.cache_delete(f"summary:{job_id}")

    # -------------------- HTTP Handlers --------------------

    async def handle_health(self, request: web.Request) -> web.Response:
        comp = await self.clients.check_all_health()
        degraded = comp["cache"] != "ok" or comp["broker"] != "ok" or comp["objectstore"] != "ok"
        self.last_degraded_mode = degraded
        return web.json_response(
            {
                "status": "degraded" if degraded else "ok",
                "components": comp,
                "uptime_sec": round(time.monotonic() - self.start_time, 3),
            },
            status=200,
        )

    async def handle_submit_job(self, request: web.Request) -> web.Response:
        hdr_tenant, hdr_explicit, hdr_err = _extract_tenant_header(request)
        if hdr_err or hdr_tenant is None:
            return _error_response(400, "INVALID_TENANT", hdr_err or "非法 X-Tenant-ID")

        try:
            body = await request.json()
        except Exception:
            return _error_response(400, "INVALID_JSON", "请求体必须是合法 JSON")
        if not isinstance(body, dict):
            return _error_response(400, "INVALID_BODY", "请求体必须是 JSON 对象")

        body_tenant_raw = body.get("tenant_id")
        if body_tenant_raw is not None:
            if not isinstance(body_tenant_raw, str) or not TENANT_ID_RE.match(body_tenant_raw.strip()):
                return _error_response(422, "INVALID_TENANT", f"非法 tenant_id: {body_tenant_raw!r}")
            body_tenant = body_tenant_raw.strip()
            if hdr_explicit and hdr_tenant != body_tenant:
                return _error_response(422, "TENANT_MISMATCH", "X-Tenant-ID 与请求体 tenant_id 不一致")
            tenant_id = body_tenant
        else:
            tenant_id = hdr_tenant

        raw_sources = body.get("sources")
        if not isinstance(raw_sources, list) or len(raw_sources) == 0:
            return _error_response(422, "INVALID_SOURCES", "sources 必须是非空路径数组")
        if not all(isinstance(s, str) and s.strip() for s in raw_sources):
            return _error_response(422, "INVALID_SOURCES", "sources 中每项必须是非空字符串")
        missing = [s for s in raw_sources if not Path(s).exists()]
        if missing:
            return _error_response(422, "SOURCE_NOT_FOUND", f"输入路径不存在: {missing}")

        max_conc = body.get("max_concurrency", self.max_concurrency)
        if isinstance(max_conc, bool) or not isinstance(max_conc, int) or not (1 <= max_conc <= 64):
            return _error_response(422, "INVALID_CONCURRENCY", "max_concurrency 必须是 [1, 64] 整数")

        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in VALID_PRIORITIES:
            return _error_response(422, "INVALID_PRIORITY", "priority 必须是 low/normal/high")

        raw_job_id = body.get("job_id")
        if raw_job_id is not None:
            if not isinstance(raw_job_id, str) or not raw_job_id.strip():
                return _error_response(422, "INVALID_JOB_ID", "job_id 必须是非空字符串")
            job_id = raw_job_id.strip()
        else:
            job_id = f"job-{uuid.uuid4().hex[:12]}"

        idem_header = request.headers.get("Idempotency-Key")
        idem_key = idem_header.strip() if idem_header and idem_header.strip() else None

        norm_sources, sources_norm = _normalize_sources(raw_sources)

        # 按 (tenant_id, idempotency_key) 检查幂等
        if idem_key:
            existing_by_idem = self.store.get_job_by_tenant_and_idem(tenant_id, idem_key)
            if existing_by_idem is not None:
                _, ex_norm = _normalize_sources(existing_by_idem["sources"])
                if ex_norm != sources_norm:
                    return _error_response(409, "IDEMPOTENCY_CONFLICT", "相同 Idempotency-Key 绑定了不同 sources")
                return web.json_response(
                    _public_job_view(existing_by_idem, degraded_cache=False),
                    status=200,
                )

        existing_by_id = self.store.get_job(job_id)
        if existing_by_id is not None:
            if existing_by_id.get("tenant_id", "default") != tenant_id:
                return _error_response(403, "FORBIDDEN", f"job_id '{job_id}' 已被其他租户占用")
            _, existing_norm = _normalize_sources(existing_by_id["sources"])
            if existing_norm != sources_norm:
                return _error_response(409, "JOB_ID_CONFLICT", "相同 job_id 绑定了不同 sources")
            return web.json_response(_public_job_view(existing_by_id, degraded_cache=False), status=200)

        # 本地排队背压检查
        if self._job_queue.full() or self._job_queue.qsize() >= self.queue_capacity:
            return _error_response(
                429,
                "QUEUE_FULL",
                "本地作业队列已满，请稍后重试",
                headers={"Retry-After": "2"},
            )

        # 原子创建作业
        try:
            job, created = self.store.create_or_get_job(
                job_id=job_id,
                tenant_id=tenant_id,
                idempotency_key=idem_key,
                sources=norm_sources,
                sources_norm=sources_norm,
                max_concurrency=max_conc,
                priority=priority,
            )
        except TenantForbiddenError as exc:
            return _error_response(403, "FORBIDDEN", str(exc))
        except JobConflictError as exc:
            return _error_response(409, "CONFLICT", str(exc))

        if not created:
            return web.json_response(_public_job_view(job, degraded_cache=False), status=200)

        # 按优先级入队 (high=0 < normal=1 < low=2, FIFO within same priority)
        rank = PRIORITY_RANK.get(priority, 1)
        try:
            self._enqueued_or_running.add(job["job_id"])
            self._job_queue.put_nowait((rank, next(self._queue_seq), job["job_id"]))
        except asyncio.QueueFull:
            self._enqueued_or_running.discard(job["job_id"])
            return _error_response(
                429,
                "QUEUE_FULL",
                "本地作业队列已满，请稍后重试",
                headers={"Retry-After": "2"},
            )

        return web.json_response(_public_job_view(job, degraded_cache=False), status=202)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, _explicit, err = _extract_tenant_header(request)
        if err or tenant_id is None:
            return _error_response(400, "INVALID_TENANT", err or "非法 X-Tenant-ID")
        status = request.query.get("status")
        if status and status not in VALID_STATUSES:
            return _error_response(400, "INVALID_STATUS", f"不支持的状态筛选: {status}")
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return _error_response(400, "INVALID_PAGINATION", "limit/offset 必须为整数")
        limit = max(1, min(1000, limit))
        offset = max(0, offset)
        total, items = self.store.list_jobs(tenant_id=tenant_id, status=status, limit=limit, offset=offset)
        return web.json_response(
            {
                "tenant_id": tenant_id,
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": [_public_job_view(j, degraded_cache=False) for j in items],
            }
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        tenant_id, _explicit, err = _extract_tenant_header(request)
        if err or tenant_id is None:
            return _error_response(400, "INVALID_TENANT", err or "非法 X-Tenant-ID")
        job_id = request.match_info["job_id"]
        job = self.store.get_job(job_id)
        if job is None:
            return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
        if job.get("tenant_id", "default") != tenant_id:
            return _error_response(403, "FORBIDDEN", "无权访问其他租户的作业")

        cache_key = f"job:{tenant_id}:{job_id}:v:{job['version']}"
        hit, cached, degraded = await self.clients.cache_get(cache_key)
        if hit and isinstance(cached, dict) and cached.get("_ver") == job["version"] and cached.get("_tenant") == tenant_id:
            data = cached.get("data")
            if isinstance(data, dict):
                out = dict(data)
                out["degraded_cache"] = False
                return web.json_response(out, status=200)

        view = _public_job_view(job, degraded_cache=degraded)
        if not degraded:
            put_degraded = await self.clients.cache_put(
                cache_key, {"_ver": job["version"], "_tenant": tenant_id, "data": view}, ttl_sec=60
            )
            if put_degraded:
                view["degraded_cache"] = True
                degraded = True
        self.last_degraded_mode = degraded or (self.clients.component_status["cache"] != "ok")
        return web.json_response(view, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        tenant_id, _explicit, err = _extract_tenant_header(request)
        if err or tenant_id is None:
            return _error_response(400, "INVALID_TENANT", err or "非法 X-Tenant-ID")
        job_id = request.match_info["job_id"]
        job = self.store.get_job(job_id)
        if job is None:
            return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
        if job.get("tenant_id", "default") != tenant_id:
            return _error_response(403, "FORBIDDEN", "无权访问其他租户的作业汇总")

        cache_key = f"summary:{tenant_id}:{job_id}:v:{job['version']}"
        hit, cached, degraded = await self.clients.cache_get(cache_key)
        if hit and isinstance(cached, dict) and cached.get("_ver") == job["version"] and cached.get("_tenant") == tenant_id:
            data = cached.get("data")
            if isinstance(data, dict):
                out = dict(data)
                out["degraded_cache"] = False
                return web.json_response(out, status=200)

        summary = self.store.get_summary(job_id)
        if summary is None:
            return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
        summary["degraded_cache"] = degraded
        if not degraded:
            put_degraded = await self.clients.cache_put(
                cache_key, {"_ver": job["version"], "_tenant": tenant_id, "data": summary}, ttl_sec=60
            )
            if put_degraded:
                summary["degraded_cache"] = True
                degraded = True
        self.last_degraded_mode = degraded or (self.clients.component_status["cache"] != "ok")
        return web.json_response(summary, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        tenant_id, _explicit, err = _extract_tenant_header(request)
        if err or tenant_id is None:
            return _error_response(400, "INVALID_TENANT", err or "非法 X-Tenant-ID")
        job_id = request.match_info["job_id"]
        job = self.store.get_job(job_id)
        if job is None:
            return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
        if job.get("tenant_id", "default") != tenant_id:
            return _error_response(403, "FORBIDDEN", "无权访问其他租户的死信")
        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return _error_response(400, "INVALID_PAGINATION", "limit/offset 必须为整数")
        limit = max(1, min(1000, limit))
        offset = max(0, offset)
        total, items = self.store.list_dlq(job_id, error_code=error_code, stage=stage, limit=limit, offset=offset)
        return web.json_response(
            {"job_id": job_id, "total": total, "offset": offset, "limit": limit, "items": items}
        )

    async def handle_dlq_replay(self, request: web.Request) -> web.Response:
        tenant_id, _explicit, err = _extract_tenant_header(request)
        if err or tenant_id is None:
            return _error_response(400, "INVALID_TENANT", err or "非法 X-Tenant-ID")
        job_id = request.match_info["job_id"]
        job = self.store.get_job(job_id)
        if job is None:
            return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
        if job.get("tenant_id", "default") != tenant_id:
            return _error_response(403, "FORBIDDEN", "无权重放其他租户的死信")
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            return _error_response(400, "INVALID_JSON", "请求体必须是合法 JSON")
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return _error_response(400, "INVALID_BODY", "请求体必须是 JSON 对象")

        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = bool(body.get("dry_run", False))
        override_fixes = body.get("override_fixes")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return _error_response(422, "INVALID_FIXES", "override_fixes 必须是 JSON 对象")
        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return _error_response(422, "INVALID_DLQ_IDS", "dlq_ids 必须是字符串数组")

        lock = self._get_job_lock(job_id)
        async with lock:
            matched_total, items = self.store.list_dlq(
                job_id,
                error_code=error_code,
                stage=stage,
                dlq_ids=dlq_ids,
                limit=100000,
                offset=0,
            )

            skipped = 0
            candidates: list[dict[str, Any]] = []
            for item in items:
                if item["replayed"]:
                    skipped += 1
                else:
                    candidates.append(item)

            resolved_records: list[tuple[str, dict[str, Any]]] = []
            duplicate_dlq_ids: list[str] = []
            failed_dlq_ids: list[str] = []
            seen_batch: set[str] = set()

            for item in candidates:
                raw_rec = item.get("raw_record")
                if not isinstance(raw_rec, dict):
                    failed_dlq_ids.append(item["dlq_id"])
                    continue
                merged = dict(raw_rec)
                if override_fixes:
                    merged.update(override_fixes)
                norm, err_code, _err_msg = clean_record(merged)
                if err_code is not None or norm is None:
                    failed_dlq_ids.append(item["dlq_id"])
                    continue
                eid = norm["event_id"]
                if eid in seen_batch:
                    duplicate_dlq_ids.append(item["dlq_id"])
                    continue
                seen_batch.add(eid)
                raw_t = raw_rec.get("tenant_id")
                norm["tenant_id"] = (
                    raw_t.strip()
                    if isinstance(raw_t, str) and TENANT_ID_RE.match(raw_t.strip())
                    else tenant_id
                )
                resolved_records.append((item["dlq_id"], norm))

            new_ids = self.store.filter_new_event_ids(
                job_id, [rec["event_id"] for _, rec in resolved_records]
            )
            to_write: list[tuple[str, dict[str, Any]]] = []
            for dlq_id, rec in resolved_records:
                if rec["event_id"] in new_ids:
                    to_write.append((dlq_id, rec))
                else:
                    duplicate_dlq_ids.append(dlq_id)

            if dry_run:
                return web.json_response(
                    {
                        "job_id": job_id,
                        "matched": matched_total,
                        "replayed": len(candidates),
                        "resolved": len(to_write),
                        "still_failed": len(failed_dlq_ids),
                        "skipped_already_replayed": skipped,
                        "dry_run": True,
                    }
                )

            replay_key = None
            if to_write:
                ids_sig = hashlib.sha256(
                    ",".join(sorted(did for did, _ in to_write)).encode("utf-8")
                ).hexdigest()[:20]
                replay_key = f"{job_id}:replay:{ids_sig}"
                part_key = self.store.reserve_replay_part_key(job_id, replay_key)
                ndjson_bytes = (
                    "\n".join(json.dumps(r, ensure_ascii=False) for _, r in to_write) + "\n"
                ).encode("utf-8")
                digest = hashlib.sha256(ndjson_bytes).hexdigest()[:16]
                await self.clients.objectstore_put(
                    self.bucket,
                    part_key,
                    ndjson_bytes,
                    idempotency_key=f"{job_id}:{part_key}:{digest}",
                    content_type="application/x-ndjson",
                    max_retries=5,
                )

            actual_resolved, _actual_dup, still_failed = self.store.apply_dlq_replay_results(
                job_id=job_id,
                replay_key=replay_key,
                resolved_records=to_write,
                duplicate_dlq_ids=duplicate_dlq_ids,
                failed_dlq_ids=failed_dlq_ids,
            )

            await self._upload_summary(job_id)

            return web.json_response(
                {
                    "job_id": job_id,
                    "matched": matched_total,
                    "replayed": len(candidates),
                    "resolved": actual_resolved,
                    "still_failed": still_failed,
                    "skipped_already_replayed": skipped,
                    "dry_run": False,
                }
            )

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        tenant_id, _explicit, err = _extract_tenant_header(request)
        if err or tenant_id is None:
            return _error_response(400, "INVALID_TENANT", err or "非法 X-Tenant-ID")
        job_id = request.match_info["job_id"]
        job = self.store.get_job(job_id)
        if job is None:
            return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
        if job.get("tenant_id", "default") != tenant_id:
            return _error_response(403, "FORBIDDEN", "无权恢复其他租户的作业")
        if job["status"] == "completed":
            return web.json_response(_public_job_view(job, degraded_cache=False), status=200)
        if job_id not in self._enqueued_or_running:
            if self._job_queue.full():
                return _error_response(
                    429, "QUEUE_FULL", "本地作业队列已满，请稍后重试", headers={"Retry-After": "2"}
                )
            self._enqueued_or_running.add(job_id)
            rank = PRIORITY_RANK.get(job.get("priority", "normal"), 1)
            self._job_queue.put_nowait((rank, next(self._queue_seq), job_id))
        return web.json_response(_public_job_view(job, degraded_cache=False), status=202)

    async def handle_metrics(self, request: web.Request) -> web.Response:
        counts = self.store.get_job_counts_by_status()
        degraded = self.last_degraded_mode or any(
            v != "ok" for v in self.clients.component_status.values()
        )
        return web.json_response(
            {
                "queue_depth": self._job_queue.qsize(),
                "queue_capacity": self.queue_capacity,
                "active_jobs": counts.get("running", 0) + counts.get("queued", 0),
                "completed_jobs": counts.get("completed", 0),
                "failed_jobs": counts.get("failed", 0),
                "stages": self.stage_metrics,
                "components": {
                    k: {
                        "status": self.clients.component_status[k],
                        "errors": self.clients.component_errors[k],
                    }
                    for k in ("broker", "cache", "objectstore")
                },
                "degraded_mode": degraded,
            }
        )


def create_app(hub: StreamForgeHub) -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app["hub"] = hub

    async def _on_startup(_app: web.Application) -> None:
        await hub.start()

    async def _on_cleanup(_app: web.Application) -> None:
        await hub.stop()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    app.router.add_get("/health", hub.handle_health)
    app.router.add_post("/api/v1/jobs", hub.handle_submit_job)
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
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = create_app(hub)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
