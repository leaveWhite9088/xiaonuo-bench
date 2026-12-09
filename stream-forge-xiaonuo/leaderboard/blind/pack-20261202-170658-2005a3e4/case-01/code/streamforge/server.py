#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub HTTP 服务（Stage 2：多租户隔离与优先级调度）。"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import time
from typing import Any
import uuid

from aiohttp import web
import aiohttp

from streamforge.clients import (
    BrokerClient,
    BrokerRateLimitError,
    CacheClient,
    ObjectStoreClient,
)
from streamforge.parser import is_binary_source, is_valid_tenant_id, resolve_sources
from streamforge.pipeline import JobPipelineRunner, PipelineMetrics
from streamforge.storage import StateStore

PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}


def error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    body = {"error": {"code": code, "message": message}}
    return web.json_response(body, status=status, headers=headers)


def extract_tenant_id(
    request: web.Request,
    *,
    body_tenant: Any = None,
    has_body_tenant: bool = False,
) -> tuple[str | None, web.Response | None]:
    """解析并校验租户标识（请求头 X-Tenant-ID 与可选请求体 tenant_id）。"""
    header_raw = request.headers.get("X-Tenant-ID")
    header_tid = header_raw.strip() if header_raw is not None else None
    if header_raw is not None and not header_tid:
        return None, error_response(422, "ERR_INVALID_TENANT_ID", "X-Tenant-ID header cannot be empty")

    body_tid: str | None = None
    if has_body_tenant and body_tenant is not None:
        if not isinstance(body_tenant, str) or not body_tenant.strip():
            return None, error_response(422, "ERR_INVALID_TENANT_ID", "'tenant_id' must be a non-empty string")
        body_tid = body_tenant.strip()

    if header_tid is not None and body_tid is not None and header_tid != body_tid:
        return None, error_response(
            422,
            "ERR_TENANT_MISMATCH",
            f"Header X-Tenant-ID ({header_tid}) does not match body tenant_id ({body_tid})",
        )

    tenant_id = header_tid or body_tid or "default"
    if not is_valid_tenant_id(tenant_id):
        return None, error_response(
            422,
            "ERR_INVALID_TENANT_ID",
            f"Invalid tenant_id '{tenant_id}': must match ^[A-Za-z0-9._-]{{1,64}}$",
        )
    return tenant_id, None


class StreamForgeApp:
    def __init__(
        self,
        *,
        state_dir: str,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str = "streamforge",
        max_concurrency: int = 4,
        queue_capacity: int = 16,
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
        self.metrics = PipelineMetrics()

        self.session: aiohttp.ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None
        self.runner: JobPipelineRunner | None = None

        self._submit_lock = asyncio.Lock()
        self._queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._enqueue_seq = 0
        self._queued_ids: set[str] = set()
        self._active_ids: set[str] = set()
        self._workers: list[asyncio.Task[Any]] = []

    async def on_startup(self, _app: web.Application) -> None:
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=32)
        self.session = aiohttp.ClientSession(connector=connector)
        self.broker = BrokerClient(self.broker_url, self.session)
        self.cache = CacheClient(self.cache_url, self.session, timeout_sec=0.35, cooldown_sec=1.0)
        self.objectstore = ObjectStoreClient(self.objectstore_url, self.session)
        self.runner = JobPipelineRunner(
            store=self.store,
            broker=self.broker,
            objectstore=self.objectstore,
            bucket=self.bucket,
            metrics=self.metrics,
            max_concurrency=self.max_concurrency,
        )

        # 启动后台作业执行协程池
        worker_count = max(1, min(self.max_concurrency, 4))
        for idx in range(worker_count):
            t = asyncio.create_task(self._worker_loop(idx), name=f"sf-worker-{idx}")
            self._workers.append(t)

        # 启动时自动扫描并接管 state_dir 中未完成的作业（含 Stage 1 遗留在途作业）
        incomplete_ids = await asyncio.to_thread(self.store.list_incomplete_job_ids)
        for jid in incomplete_ids:
            meta = await asyncio.to_thread(self.store.get_job_meta, jid)
            prio = meta["priority"] if meta else "normal"
            self._enqueue_job(jid, prio)

    async def on_cleanup(self, _app: web.Application) -> None:
        for t in self._workers:
            t.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        if self.session is not None:
            await self.session.close()
        self.store.close()

    def _enqueue_job(self, job_id: str, priority: str = "normal") -> bool:
        if job_id in self._queued_ids or job_id in self._active_ids:
            return False
        self._enqueue_seq += 1
        prio_num = PRIORITY_ORDER.get(priority, 1)
        self._queued_ids.add(job_id)
        self._queue.put_nowait((prio_num, self._enqueue_seq, job_id))
        return True

    async def _drain_dispatch_topic(self) -> None:
        assert self.broker is not None
        msgs = await self.broker.consume("jobs:dispatch", limit=10)
        if msgs:
            msg_ids = [str(m["msg_id"]) for m in msgs if isinstance(m, dict) and "msg_id" in m]
            if msg_ids:
                await self.broker.ack("jobs:dispatch", msg_ids)

    async def _worker_loop(self, _worker_idx: int) -> None:
        assert self.runner is not None
        while True:
            try:
                _prio, _seq, job_id = await self._queue.get()
            except asyncio.CancelledError:
                return
            self._queued_ids.discard(job_id)
            self._active_ids.add(job_id)
            try:
                await self._drain_dispatch_topic()
                await self.runner.run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单作业异常仅隔离到该作业状态，绝不拖垮工作池或其他租户
                pass
            finally:
                self._active_ids.discard(job_id)
                self._queue.task_done()

    async def _authorize_job(self, job_id: str, caller_tenant: str) -> tuple[dict[str, Any] | None, web.Response | None]:
        """校验作业存在性与租户归属：不存在返回 404，跨租户越权返回 403。"""
        meta = await asyncio.to_thread(self.store.get_job_meta, job_id)
        if meta is None:
            return None, error_response(404, "ERR_JOB_NOT_FOUND", f"Job '{job_id}' not found")
        if meta["tenant_id"] != caller_tenant:
            return None, error_response(
                403, "ERR_TENANT_FORBIDDEN", f"Job '{job_id}' does not belong to tenant '{caller_tenant}'"
            )
        return meta, None

    # ---------------------- HTTP Handlers ----------------------

    async def handle_health(self, _request: web.Request) -> web.Response:
        assert self.broker is not None and self.cache is not None and self.objectstore is not None
        b_ok, c_ok, o_ok = await asyncio.gather(
            self.broker.health(timeout_sec=1.0),
            self.cache.health(),
            self.objectstore.health(timeout_sec=1.0),
        )
        all_ok = b_ok and c_ok and o_ok
        payload = {
            "status": "ok" if all_ok else "degraded",
            "components": {
                "broker": "ok" if b_ok else "down",
                "cache": "ok" if c_ok else "down",
                "objectstore": "ok" if o_ok else "down",
            },
            "uptime_sec": round(time.monotonic() - self.start_time, 3),
        }
        return web.json_response(payload, status=200)

    async def handle_submit_job(self, request: web.Request) -> web.Response:
        assert self.broker is not None
        try:
            body = await request.json()
        except Exception:
            return error_response(400, "ERR_INVALID_JSON", "Request body must be valid JSON")

        if not isinstance(body, dict):
            return error_response(400, "ERR_INVALID_BODY", "Request body must be a JSON object")

        tenant_id, err_resp = extract_tenant_id(
            request,
            body_tenant=body.get("tenant_id"),
            has_body_tenant=("tenant_id" in body),
        )
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        # 校验 sources
        sources = body.get("sources")
        if not isinstance(sources, list) or len(sources) == 0:
            return error_response(422, "ERR_INVALID_SOURCES", "'sources' must be a non-empty list of paths")
        norm_sources: list[str] = []
        raw_sources: list[str] = []
        for s in sources:
            if not isinstance(s, str) or not s.strip():
                return error_response(422, "ERR_INVALID_SOURCES", "Each source must be a non-empty path string")
            if not os.path.exists(s):
                return error_response(422, "ERR_SOURCE_NOT_FOUND", f"Source path does not exist: {s}")
            raw_sources.append(s)
            norm_sources.append(str(Path(s).resolve()))

        # 校验 max_concurrency
        max_conc = body.get("max_concurrency", self.max_concurrency)
        if isinstance(max_conc, bool) or not isinstance(max_conc, int) or not (1 <= max_conc <= 64):
            return error_response(
                422, "ERR_INVALID_CONCURRENCY", "'max_concurrency' must be an integer between 1 and 64"
            )

        # 校验 priority
        priority = body.get("priority", "normal")
        if not isinstance(priority, str) or priority not in PRIORITY_ORDER:
            return error_response(422, "ERR_INVALID_PRIORITY", "'priority' must be one of: low, normal, high")

        # 校验可选 job_id
        requested_job_id: str | None = None
        if "job_id" in body and body["job_id"] is not None:
            if not isinstance(body["job_id"], str) or not body["job_id"].strip():
                return error_response(422, "ERR_INVALID_JOB_ID", "'job_id' must be a non-empty string")
            requested_job_id = body["job_id"].strip()

        idem_header = request.headers.get("Idempotency-Key")
        idem_key = idem_header.strip() if idem_header and idem_header.strip() else None

        resolved = await asyncio.to_thread(resolve_sources, raw_sources)
        resolved_files = [(str(fp), src_name, is_binary_source(fp)) for fp, src_name in resolved]

        async with self._submit_lock:
            existing = await asyncio.to_thread(
                self.store.check_existing_job_for_tenant,
                tenant_id=tenant_id,
                requested_job_id=requested_job_id,
                idempotency_key=idem_key,
                normalized_sources=norm_sources,
            )
            if existing is not None:
                kind, job_dict = existing
                if kind == "forbidden":
                    return error_response(
                        403, "ERR_TENANT_FORBIDDEN", "job_id is already owned by another tenant"
                    )
                if kind == "conflict":
                    return error_response(
                        409, "ERR_JOB_CONFLICT", "Conflicting sources for existing job_id or Idempotency-Key"
                    )
                return web.json_response(job_dict, status=200)

            # 本地排队背压检查
            if len(self._queued_ids) >= self.queue_capacity:
                return error_response(
                    429,
                    "ERR_QUEUE_FULL",
                    f"Hub queue capacity ({self.queue_capacity}) reached",
                    headers={"Retry-After": "1"},
                )

            # 下游 Broker 背压探测与任务派发通知
            candidate_job_id = requested_job_id if requested_job_id is not None else f"job-{uuid.uuid4().hex[:12]}"
            try:
                await self.broker.publish(
                    "jobs:dispatch",
                    {"job_id": candidate_job_id, "tenant_id": tenant_id, "priority": priority},
                    idempotency_key=f"dispatch-{tenant_id}-{idem_key or candidate_job_id}",
                    propagate_429=True,
                    max_retries=2,
                    timeout_sec=1.5,
                )
            except BrokerRateLimitError as exc:
                return error_response(
                    429,
                    "ERR_BROKER_BACKPRESSURE",
                    "Downstream broker is congested",
                    headers={"Retry-After": str(exc.retry_after)},
                )
            except Exception:
                pass

            # 原子落库创建作业
            outcome, job_dict = await asyncio.to_thread(
                self.store.create_or_get_job_atomic,
                tenant_id=tenant_id,
                requested_job_id=requested_job_id,
                generated_job_id=candidate_job_id,
                idempotency_key=idem_key,
                sources=raw_sources,
                normalized_sources=norm_sources,
                max_concurrency=max_conc,
                priority=priority,
                resolved_files=resolved_files,
            )

            if outcome == "forbidden":
                return error_response(403, "ERR_TENANT_FORBIDDEN", "job_id is already owned by another tenant")
            if outcome == "conflict":
                return error_response(
                    409, "ERR_JOB_CONFLICT", "Conflicting sources for existing job_id or Idempotency-Key"
                )
            if outcome == "idempotent":
                return web.json_response(job_dict, status=200)

            assert job_dict is not None
            self._enqueue_job(job_dict["job_id"], priority)
            return web.json_response(job_dict, status=202)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        status = request.query.get("status") or None
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return error_response(400, "ERR_INVALID_QUERY", "'limit' and 'offset' must be integers")
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)
        total, items = await asyncio.to_thread(
            self.store.list_jobs, tenant_id=tenant_id, status=status, limit=limit, offset=offset
        )
        return web.json_response(
            {"tenant_id": tenant_id, "total": total, "offset": offset, "limit": limit, "items": items},
            status=200,
        )

    async def handle_get_job(self, request: web.Request) -> web.Response:
        assert self.cache is not None
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        meta, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None or meta is None:
            return auth_err  # type: ignore[return-value]

        ver = int(meta["state_version"])
        # 租户隔离 + 版本化缓存键：彻底杜绝跨租户缓存泄露与旧值回填污染
        cache_key = f"job:{tenant_id}:{job_id}:v{ver}"
        cached, hit, degraded = await self.cache.get_value(cache_key)
        if hit and isinstance(cached, dict) and cached.get("tenant_id") == tenant_id:
            cached["degraded_cache"] = False
            return web.json_response(cached, status=200)

        res = await asyncio.to_thread(self.store.get_job_with_version, job_id)
        if res is None:
            return error_response(404, "ERR_JOB_NOT_FOUND", f"Job '{job_id}' not found")
        job_dict, cur_ver = res

        if not degraded:
            put_ok = await self.cache.put_value(f"job:{tenant_id}:{job_id}:v{cur_ver}", job_dict, ttl_sec=60)
            job_dict["degraded_cache"] = not put_ok
        else:
            job_dict["degraded_cache"] = True

        return web.json_response(job_dict, status=200)

    async def handle_get_summary(self, request: web.Request) -> web.Response:
        assert self.cache is not None
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        meta, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None or meta is None:
            return auth_err  # type: ignore[return-value]

        ver = int(meta["state_version"])
        cache_key = f"summary:{tenant_id}:{job_id}:v{ver}"
        cached, hit, degraded = await self.cache.get_value(cache_key)
        if hit and isinstance(cached, dict) and cached.get("tenant_id") == tenant_id:
            cached["degraded_cache"] = False
            return web.json_response(cached, status=200)

        res = await asyncio.to_thread(self.store.get_summary_with_version, job_id)
        if res is None:
            return error_response(404, "ERR_JOB_NOT_FOUND", f"Job '{job_id}' not found")
        summary_dict, cur_ver = res

        if not degraded:
            put_ok = await self.cache.put_value(
                f"summary:{tenant_id}:{job_id}:v{cur_ver}", summary_dict, ttl_sec=60
            )
            summary_dict["degraded_cache"] = not put_ok
        else:
            summary_dict["degraded_cache"] = True

        return web.json_response(summary_dict, status=200)

    async def handle_get_dlq(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        _meta, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None:
            return auth_err

        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        try:
            limit = int(request.query.get("limit", "100"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            return error_response(400, "ERR_INVALID_QUERY", "'limit' and 'offset' must be integers")
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)

        total, items = await asyncio.to_thread(
            self.store.query_dlq,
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

    async def handle_replay_dlq(self, request: web.Request) -> web.Response:
        assert self.runner is not None
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        _meta, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None:
            return auth_err

        raw_text = await request.text()
        if raw_text.strip():
            try:
                body = json.loads(raw_text)
            except Exception:
                return error_response(400, "ERR_INVALID_JSON", "Request body must be valid JSON")
            if not isinstance(body, dict):
                return error_response(400, "ERR_INVALID_BODY", "Request body must be a JSON object")
        else:
            body = {}

        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = bool(body.get("dry_run", False))
        override_fixes = body.get("override_fixes")

        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return error_response(422, "ERR_INVALID_DLQ_IDS", "'dlq_ids' must be a list of strings")
        if override_fixes is not None and not isinstance(override_fixes, dict):
            return error_response(422, "ERR_INVALID_FIXES", "'override_fixes' must be a JSON object")

        result = await self.runner.replay_dlq(
            job_id,
            error_code=error_code,
            stage=stage,
            dlq_ids=dlq_ids,
            dry_run=dry_run,
            override_fixes=override_fixes,
        )
        return web.json_response(result, status=200)

    async def handle_resume_job(self, request: web.Request) -> web.Response:
        tenant_id, err_resp = extract_tenant_id(request)
        if err_resp is not None or tenant_id is None:
            return err_resp  # type: ignore[return-value]

        job_id = request.match_info["job_id"]
        meta, auth_err = await self._authorize_job(job_id, tenant_id)
        if auth_err is not None or meta is None:
            return auth_err  # type: ignore[return-value]

        res = await asyncio.to_thread(self.store.get_job_with_version, job_id)
        if res is None:
            return error_response(404, "ERR_JOB_NOT_FOUND", f"Job '{job_id}' not found")
        job_dict, _ver = res
        if job_dict["status"] == "completed":
            return web.json_response(job_dict, status=200)

        prio = meta["priority"] if meta else "normal"
        self._enqueue_job(job_id, prio)
        return web.json_response(job_dict, status=202)

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        assert self.broker is not None and self.cache is not None and self.objectstore is not None
        counts = await asyncio.to_thread(self.store.count_jobs_by_status)
        degraded_mode = (
            self.cache.is_degraded
            or self.broker.stats.status != "ok"
            or self.objectstore.stats.status != "ok"
        )
        payload = {
            "queue_depth": len(self._queued_ids),
            "queue_capacity": self.queue_capacity,
            "active_jobs": len(self._active_ids),
            "completed_jobs": counts.get("completed", 0),
            "failed_jobs": counts.get("failed", 0),
            "stages": self.metrics.to_dict(),
            "components": {
                "broker": {"status": self.broker.stats.status, "errors": self.broker.stats.errors},
                "cache": {"status": self.cache.stats.status, "errors": self.cache.stats.errors},
                "objectstore": {"status": self.objectstore.stats.status, "errors": self.objectstore.stats.errors},
            },
            "degraded_mode": degraded_mode,
        }
        return web.json_response(payload, status=200)

    def build_app(self) -> web.Application:
        app = web.Application()
        app.on_startup.append(self.on_startup)
        app.on_cleanup.append(self.on_cleanup)

        app.router.add_get("/health", self.handle_health)
        app.router.add_post("/api/v1/jobs", self.handle_submit_job)
        app.router.add_get("/api/v1/jobs", self.handle_list_jobs)
        app.router.add_get("/api/v1/jobs/{job_id}", self.handle_get_job)
        app.router.add_get("/api/v1/jobs/{job_id}/summary", self.handle_get_summary)
        app.router.add_get("/api/v1/jobs/{job_id}/dlq", self.handle_get_dlq)
        app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", self.handle_replay_dlq)
        app.router.add_post("/api/v1/jobs/{job_id}/resume", self.handle_resume_job)
        app.router.add_get("/api/v1/metrics", self.handle_metrics)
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
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    web.run_app(sf_app.build_app(), host=args.host, port=args.port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
