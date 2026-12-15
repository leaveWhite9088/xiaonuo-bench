# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务。

- 完整 HTTP API：作业提交（校验/幂等/冲突拒绝/背压传导）、作业与死信
  查询、死信幂等重放、恢复与指标暴露；
- 对接官方只读 Broker / Cache / ObjectStore：DLQ 发布带退避重试与
  Idempotency-Key 幂等保护、对象落盘幂等上传、Cache 读穿 + 短超时
  快速降级 + 恢复自愈；
- 状态目录持久化：进程重启后自动扫描未完成作业并增量续跑。
"""
from __future__ import annotations

import argparse
import asyncio
import heapq
import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web

from streamforge.pipeline import (
    JobStorage,
    PipelineEngine,
    PipelineHooks,
    ZERO_COUNTERS,
    build_summary,
    clean_record,
)

JSON_CT = "application/json"
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEFAULT_TENANT = "default"
_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}


class PendingPriorityQueue:
    """有界优先级队列：high > normal > low，同优先级先来先服务。"""

    def __init__(self, capacity: int):
        self.capacity = max(1, int(capacity))
        self._heap: list[tuple[int, int, str]] = []
        self._seq = 0
        self._event = asyncio.Event()

    def push(self, job_id: str, priority: str = "normal") -> bool:
        """入队。队列已满返回 False。"""
        if len(self._heap) >= self.capacity:
            return False
        heapq.heappush(self._heap, (_PRIORITY_RANK.get(priority, 1), self._seq, job_id))
        self._seq += 1
        self._event.set()
        return True

    async def pop(self) -> str:
        while not self._heap:
            self._event.clear()
            await self._event.wait()
        return heapq.heappop(self._heap)[2]

    def qsize(self) -> int:
        return len(self._heap)


def _norm_source(s: str) -> str:
    """源路径归一化，用于幂等/冲突比较。"""
    import os as _os

    try:
        return _os.path.normcase(_os.path.normpath(_os.path.abspath(s)))
    except Exception:
        return s


def err_response(status: int, code: str, message: str) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}}, status=status, content_type=JSON_CT
    )


# --------------------------------------------------------------------------- #
# 官方组件客户端（只读对接）
# --------------------------------------------------------------------------- #
class BrokerClient:
    def __init__(self, base_url: str, session: aiohttp_ClientSession):
        self.base = base_url.rstrip("/")
        self.session = session
        self.healthy = True

    async def health(self, timeout: float = 1.0) -> bool:
        try:
            async with self.session.get(f"{self.base}/health", timeout=aiohttp_timeout(total=timeout)) as resp:
                ok = resp.status == 200
        except Exception:
            ok = False
        self.healthy = ok
        return ok

    async def publish(self, topic: str, payload: Any, idem_key: str, timeout: float = 3.0) -> bool:
        """发布消息（幂等）。拥塞/瞬断/超时返回 False，不抛异常。"""
        url = f"{self.base}/topics/{quote(topic, safe='')}/publish"
        body = json.dumps({"payload": payload}, ensure_ascii=False).encode("utf-8")
        headers = {"Idempotency-Key": idem_key, "Content-Type": JSON_CT}
        try:
            async with self.session.post(url, data=body, headers=headers, timeout=aiohttp_timeout(total=timeout)) as resp:
                if resp.status in (200, 201):
                    return True
                if resp.status == 429:
                    ra = resp.headers.get("Retry-After", "3")
                    try:
                        backpressure_seconds = max(1, int(float(ra)))
                    except ValueError:
                        backpressure_seconds = 3
                    self._set_backpressure(backpressure_seconds)
                return False
        except Exception:
            return False

    _bp_until = 0.0

    def _set_backpressure(self, seconds: float) -> None:
        BrokerClient._bp_until = max(BrokerClient._bp_until, time.monotonic() + seconds)

    def backpressure_until(self) -> float:
        return BrokerClient._bp_until


class CacheClient:
    def __init__(self, base_url: str, session: aiohttp_ClientSession):
        self.base = base_url.rstrip("/")
        self.session = session
        self.healthy = True

    async def health(self, timeout: float = 1.0) -> bool:
        try:
            async with self.session.get(f"{self.base}/health", timeout=aiohttp_timeout(total=timeout)) as resp:
                ok = resp.status == 200
        except Exception:
            ok = False
        self.healthy = ok
        return ok

    async def get_json(self, key: str, timeout: float = 0.6) -> Any:
        try:
            async with self.session.get(
                f"{self.base}/kv/{quote(key, safe='')}", timeout=aiohttp_timeout(total=timeout)
            ) as resp:
                if resp.status != 200:
                    self.healthy = resp.status == 404
                    return None
                data = await resp.json(content_type=None)
                self.healthy = True
                return data.get("value")
        except Exception:
            self.healthy = False
            return None

    async def put_json(self, key: str, value: Any, ttl_sec: int = 60, timeout: float = 0.6) -> bool:
        try:
            async with self.session.put(
                f"{self.base}/kv/{quote(key, safe='')}",
                data=json.dumps({"value": value, "ttl_sec": ttl_sec}, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": JSON_CT},
                timeout=aiohttp_timeout(total=timeout),
            ) as resp:
                ok = resp.status == 200
        except Exception:
            ok = False
        self.healthy = ok
        return ok

    async def delete(self, key: str, timeout: float = 0.6) -> bool:
        try:
            async with self.session.delete(
                f"{self.base}/kv/{quote(key, safe='')}", timeout=aiohttp_timeout(total=timeout)
            ) as resp:
                ok = resp.status == 200
        except Exception:
            ok = False
        self.healthy = ok
        return ok


class ObjectStoreClient:
    def __init__(self, base_url: str, session: aiohttp_ClientSession):
        self.base = base_url.rstrip("/")
        self.session = session
        self.healthy = True

    async def health(self, timeout: float = 1.0) -> bool:
        try:
            async with self.session.get(f"{self.base}/health", timeout=aiohttp_timeout(total=timeout)) as resp:
                ok = resp.status == 200
        except Exception:
            ok = False
        self.healthy = ok
        return ok

    async def put_object(self, bucket: str, key: str, data: bytes, idem_key: str, timeout: float = 15.0) -> bool:
        url = f"{self.base}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        headers = {"Idempotency-Key": idem_key}
        try:
            async with self.session.put(url, data=data, headers=headers, timeout=aiohttp_timeout(total=timeout)) as resp:
                return resp.status == 200
        except Exception:
            return False


# aiohttp 运行时符号（保持类型注解简洁）
from aiohttp import ClientSession as aiohttp_ClientSession  # noqa: E402
from aiohttp import ClientTimeout as aiohttp_timeout  # noqa: E402


# --------------------------------------------------------------------------- #
# Hub 核心
# --------------------------------------------------------------------------- #
class HubHooks(PipelineHooks):
    def __init__(self, hub: "Hub"):
        self.hub = hub
        self._last_invalidate = 0.0

    def on_commit(self, job_id: str) -> None:
        now = time.monotonic()
        if now - self._last_invalidate >= 1.0:
            self._last_invalidate = now
            meta = self.hub.registry.get(job_id) or {}
            tenant = meta.get("tenant_id") or DEFAULT_TENANT
            asyncio.get_running_loop().create_task(self.hub.invalidate_job_cache(job_id, tenant))

    def on_parse(self, job_id: str) -> None:
        self.hub.stage_counters["parse"]["processed"] += 1

    def on_clean(self, job_id: str) -> None:
        self.hub.stage_counters["clean_dedup"]["processed"] += 1

    def broker_error(self) -> None:
        self.hub.component_errors["broker"] += 1


class Hub:
    def __init__(
        self,
        state_dir: str,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str = "streamforge",
        max_concurrency: int = 4,
        queue_capacity: int = 16,
    ):
        self.state_dir = Path(state_dir)
        self.jobs_root = self.state_dir / "jobs"
        self.bucket = bucket
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))

        self.session: aiohttp_ClientSession | None = None
        self.broker: BrokerClient | None = None
        self.cache: CacheClient | None = None
        self.objectstore: ObjectStoreClient | None = None

        self.registry: dict[str, dict] = {}
        self.idem: dict[tuple[str, str], str] = {}  # (tenant_id, key) -> job_id
        self.job_locks: dict[str, asyncio.Lock] = {}
        self.pending = PendingPriorityQueue(self.queue_capacity)
        self.queued: set[str] = set()
        self.running: set[str] = set()
        self.job_sem = asyncio.Semaphore(self.max_concurrency)

        self.completed_jobs = 0
        self.failed_jobs = 0
        self.stage_counters: dict[str, dict] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }
        self.component_errors = {"broker": 0, "cache": 0, "objectstore": 0}
        self.components = {"broker": "ok", "cache": "ok", "objectstore": "ok"}
        self.started_at = time.monotonic()

    # ---- 生命周期 ----
    async def start(self, app: web.Application) -> None:
        self.session = aiohttp_ClientSession(timeout=aiohttp_timeout(total=30))
        self.broker = BrokerClient(broker_url, self.session)
        self.cache = CacheClient(cache_url, self.session)
        self.objectstore = ObjectStoreClient(objectstore_url, self.session)
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._recover()
        app["dispatch"] = asyncio.create_task(self._dispatch_loop())

    async def stop(self, app: web.Application) -> None:
        task = app.get("dispatch")
        if task is not None:
            task.cancel()
        if self.session is not None:
            await self.session.close()

    def _recover(self) -> None:
        """扫描状态目录；老库在线无损升级：补齐 tenant_id，恢复未完成作业与幂等映射。"""
        if not self.jobs_root.is_dir():
            return
        for job_dir in sorted(self.jobs_root.iterdir()):
            if not job_dir.is_dir():
                continue
            storage = JobStorage(self.jobs_root, job_dir.name)
            try:
                meta = storage.read_job_json()
                if not meta:
                    continue
                job_id = meta.get("job_id") or job_dir.name
                meta.setdefault("job_id", job_id)
                migrated = False
                if not meta.get("tenant_id"):
                    meta["tenant_id"] = DEFAULT_TENANT  # Stage 1 老作业自动归属 default
                    migrated = True
                if not migrated and not meta.get("priority"):
                    meta.setdefault("priority", "normal")
                    migrated = True
                self.registry[job_id] = meta
                idem_key = meta.get("idempotency_key")
                if idem_key:
                    self.idem.setdefault((meta["tenant_id"], idem_key), job_id)
                status = (storage.get_meta("status") or meta.get("status") or "queued")
                meta["status"] = status
                if migrated:
                    storage.write_job_json(meta)  # 原地无损补齐，不删任何历史数据
                if status in ("queued", "running"):
                    self.enqueue_job(job_id, meta.get("priority") or "normal")
            finally:
                storage.close()

    # ---- 调度 ----
    async def _dispatch_loop(self) -> None:
        """先等并发槽位再按 high>normal>low 出队：保证 queue_depth 反映真实积压。"""
        while True:
            await self.job_sem.acquire()
            job_id = await self.pending.pop()
            self.queued.discard(job_id)
            asyncio.create_task(self._run_job(job_id, acquired=True))

    def enqueue_job(self, job_id: str, priority: str = "normal") -> bool:
        """入队（幂等）。返回 False 表示队列已满。"""
        if job_id in self.queued or job_id in self.running:
            return True
        if not self.pending.push(job_id, priority):
            return False
        self.queued.add(job_id)
        return True

    async def _run_job(self, job_id: str, acquired: bool = False) -> None:
        if not acquired:
            await self.job_sem.acquire()
        try:
            await self._execute_job(job_id)
        finally:
            self.job_sem.release()

    async def _execute_job(self, job_id: str) -> None:
        self.running.add(job_id)
        storage = JobStorage(self.jobs_root, job_id)
        try:
            meta = self.registry.get(job_id) or storage.read_job_json() or {}
            sources = meta.get("sources") or []
            mc = meta.get("max_concurrency") or self.max_concurrency
            engine = PipelineEngine(
                job_id,
                sources,
                self.jobs_root,
                max_concurrency=mc,
                bucket=self.bucket,
                broker=self.broker,
                objectstore=self.objectstore,
                hooks=HubHooks(self),
                tenant_id=meta.get("tenant_id") or DEFAULT_TENANT,
            )
            final = await engine.run()
            self.completed_jobs += 1
            self.stage_counters["aggregate_sink"]["processed"] += final.get("valid_records", 0)
            await self.invalidate_job_cache(
                job_id, meta.get("tenant_id") or DEFAULT_TENANT
            )
        except Exception:
            self.failed_jobs += 1
        finally:
            self.running.discard(job_id)
            storage.close()

    async def invalidate_job_cache(self, job_id: str, tenant_id: str) -> None:
        if self.cache is None:
            return
        try:
            await asyncio.gather(
                self.cache.delete(f"jobstate:{tenant_id}:{job_id}"),
                self.cache.delete(f"jobsum:{tenant_id}:{job_id}"),
            )
        except Exception:
            pass

    def job_lock(self, job_id: str) -> asyncio.Lock:
        if job_id not in self.job_locks:
            self.job_locks[job_id] = asyncio.Lock()
        return self.job_locks[job_id]

    # ---- 作业读取 ----
    def _storage(self, job_id: str) -> JobStorage:
        return JobStorage(self.jobs_root, job_id)

    def _job_public(self, job_id: str, meta: dict) -> dict:
        storage = self._storage(job_id)
        try:
            state = storage.load_state()
        finally:
            storage.close()
        counters = dict(ZERO_COUNTERS)
        counters.update(state.get("counters") or {})
        return {
            "job_id": job_id,
            "tenant_id": meta.get("tenant_id") or DEFAULT_TENANT,
            "status": state.get("status") or meta.get("status") or "queued",
            "sources": meta.get("sources") or [],
            "total_frames": counters.get("total_frames", 0),
            "control_frames": counters.get("control_frames", 0),
            "corrupt_frames": counters.get("corrupt_frames", 0),
            "encoding_fallbacks": counters.get("encoding_fallbacks", 0),
            "total_records": counters.get("total_records", 0),
            "valid_records": counters.get("valid_records", 0),
            "duplicate_records": counters.get("duplicate_records", 0),
            "dlq_records": counters.get("dlq_records", 0),
            "degraded_cache": False,
            "created_at": meta.get("created_at"),
            "updated_at": state.get("updated_at"),
            "completed_at": state.get("completed_at"),
        }

    # ---- 租户边界 ----
    def _request_tenant(self, request: web.Request) -> str:
        t = request.headers.get("X-Tenant-ID") or DEFAULT_TENANT
        return t if TENANT_RE.match(t) else DEFAULT_TENANT

    def _authorize(self, job_id: str, tenant: str) -> tuple[dict | None, web.Response | None]:
        """返回 (meta, None) 或 (None, 拒绝响应)。跨租户一律 403，不泄露存在性。"""
        meta = self.registry.get(job_id)
        if meta is None:
            return None, err_response(404, "JOB_NOT_FOUND", f"作业 {job_id} 不存在")
        if (meta.get("tenant_id") or DEFAULT_TENANT) != tenant:
            return None, err_response(403, "TENANT_FORBIDDEN", "无权访问其他租户的作业")
        return meta, None

    # ---- 缓存读穿 + 降级（按租户隔离键）----
    async def _read_job_state_cached(self, job_id: str, meta: dict, tenant: str) -> dict:
        cached = await self.cache.get_json(f"jobstate:{tenant}:{job_id}")
        if isinstance(cached, dict) and cached.get("job_id") == job_id and cached.get("tenant_id") == tenant:
            return cached
        fresh = self._job_public(job_id, meta)
        ok = await self.cache.put_json(f"jobstate:{tenant}:{job_id}", fresh, ttl_sec=60)
        fresh["degraded_cache"] = not ok
        return fresh

    async def _read_summary_cached(self, job_id: str, meta: dict, tenant: str) -> dict:
        cached = await self.cache.get_json(f"jobsum:{tenant}:{job_id}")
        if isinstance(cached, dict) and cached.get("job_id") == job_id and cached.get("tenant_id") == tenant:
            cached["degraded_cache"] = False
            return cached
        storage = self._storage(job_id)
        try:
            state = storage.load_state()
            counters = dict(ZERO_COUNTERS)
            counters.update(state.get("counters") or {})
            summary = build_summary(job_id, state.get("status") or meta.get("status") or "queued", counters, storage.agg_load())
        finally:
            storage.close()
        ok = await self.cache.put_json(f"jobsum:{tenant}:{job_id}", summary, ttl_sec=60)
        summary["degraded_cache"] = not ok
        return summary

    # ------------------------------------------------------------------ #
    # HTTP 处理器
    # ------------------------------------------------------------------ #
    async def h_health(self, request: web.Request) -> web.Response:
        broker_ok, cache_ok, os_ok = await asyncio.gather(
            self.broker.health(timeout=1.0),
            self.cache.health(timeout=1.0),
            self.objectstore.health(timeout=1.0),
        )
        self.components = {
            "broker": "ok" if broker_ok else "down",
            "cache": "ok" if cache_ok else "down",
            "objectstore": "ok" if os_ok else "down",
        }
        status = "ok" if all((broker_ok, cache_ok, os_ok)) else "degraded"
        return web.json_response(
            {
                "status": status,
                "components": self.components,
                "uptime_sec": round(time.monotonic() - self.started_at, 3),
            },
            content_type=JSON_CT,
        )

    async def h_metrics(self, request: web.Request) -> web.Response:
        for name, client in (
            ("broker", self.broker),
            ("cache", self.cache),
            ("objectstore", self.objectstore),
        ):
            if client.healthy:
                self.components[name] = "ok"
        degraded = any(v != "ok" for v in self.components.values())
        return web.json_response(
            {
                "queue_depth": self.pending.qsize(),
                "queue_capacity": self.queue_capacity,
                "active_jobs": len(self.running),
                "completed_jobs": self.completed_jobs,
                "failed_jobs": self.failed_jobs,
                "stages": self.stage_counters,
                "components": {
                    name: {"status": self.components[name], "errors": self.component_errors[name]}
                    for name in ("broker", "cache", "objectstore")
                },
                "degraded_mode": degraded,
            },
            content_type=JSON_CT,
        )

    async def h_submit(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return err_response(400, "INVALID_JSON", "请求体不是合法 JSON")
        if not isinstance(body, dict):
            return err_response(400, "INVALID_BODY", "请求体必须是 JSON 对象")

        # 租户解析：X-Tenant-ID 与 body.tenant_id 不一致 → 422
        header_tenant = request.headers.get("X-Tenant-ID")
        body_tenant = body.get("tenant_id")
        if header_tenant is not None and body_tenant is not None and header_tenant != body_tenant:
            return err_response(422, "TENANT_MISMATCH", "X-Tenant-ID 与 body.tenant_id 不一致")
        tenant = header_tenant if header_tenant is not None else (body_tenant or DEFAULT_TENANT)
        if not isinstance(tenant, str) or not TENANT_RE.match(tenant):
            return err_response(422, "INVALID_TENANT", "tenant_id 必须匹配 ^[A-Za-z0-9._-]{1,64}$")

        sources = body.get("sources")
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
            return err_response(400, "INVALID_SOURCES", "sources 必须是非空字符串列表且至少 1 项")
        import os as _os

        if not all(_os.path.exists(s) for s in sources):
            return err_response(400, "SOURCE_NOT_FOUND", "sources 中存在不存在的路径")

        max_concurrency = body.get("max_concurrency", self.max_concurrency)
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or not (1 <= max_concurrency <= 64):
            return err_response(422, "INVALID_MAX_CONCURRENCY", "max_concurrency 必须是 [1, 64] 内的整数")

        priority = body.get("priority", "normal")
        if priority not in ("low", "normal", "high"):
            return err_response(422, "INVALID_PRIORITY", "priority 必须是 low/normal/high")

        job_id = body.get("job_id")
        if job_id is not None and (not isinstance(job_id, str) or not job_id.strip()):
            return err_response(400, "INVALID_JOB_ID", "job_id 必须是非空字符串")
        job_id = job_id.strip() if isinstance(job_id, str) else None

        idem_key = request.headers.get("Idempotency-Key")

        # 幂等 / 冲突（(tenant, key) 维度；路径归一化后比较）
        src_key = sorted(_norm_source(s) for s in sources)
        if job_id and job_id in self.registry:
            meta = self.registry[job_id]
            prev_tenant = meta.get("tenant_id") or DEFAULT_TENANT
            if prev_tenant != tenant:
                return err_response(403, "TENANT_FORBIDDEN", "job_id 已被其他租户占用")
            if sorted(_norm_source(s) for s in (meta.get("sources") or [])) == src_key:
                return web.json_response(self._job_public(job_id, meta), status=200, content_type=JSON_CT)
            return err_response(409, "JOB_CONFLICT", "相同 job_id 已存在但 sources 不同")
        if idem_key and (tenant, idem_key) in self.idem:
            prev_id = self.idem[(tenant, idem_key)]
            meta = self.registry.get(prev_id)
            if meta and sorted(_norm_source(s) for s in (meta.get("sources") or [])) == src_key:
                return web.json_response(self._job_public(prev_id, meta), status=200, content_type=JSON_CT)
            return err_response(409, "IDEMPOTENCY_CONFLICT", "相同 Idempotency-Key 已绑定不同 sources")

        # 背压传导：本地队列满或下游 Broker 限流拥塞
        retry_after = "1"
        if self.pending.qsize() >= self.queue_capacity:
            return web.json_response(
                {"error": {"code": "QUEUE_FULL", "message": "本地排队已达容量上限，请稍后重试"}},
                status=429,
                headers={"Retry-After": retry_after},
                content_type=JSON_CT,
            )
        if self.broker is not None and time.monotonic() < self.broker.backpressure_until():
            return web.json_response(
                {"error": {"code": "DOWNSTREAM_BUSY", "message": "下游 Broker 限流拥塞，请稍后重试"}},
                status=429,
                headers={"Retry-After": retry_after},
                content_type=JSON_CT,
            )

        if not job_id:
            job_id = f"job-{uuid.uuid4().hex[:12]}"
        now = time.time()
        created_at = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = {
            "job_id": job_id,
            "tenant_id": tenant,
            "sources": sources,
            "max_concurrency": max_concurrency,
            "priority": priority,
            "status": "queued",
            "created_at": created_at,
            "updated_at": created_at,
            "idempotency_key": idem_key,
        }
        storage = self._storage(job_id)
        try:
            storage.write_job_json(meta)
            storage.set_meta("status", "queued")
        finally:
            storage.close()
        self.registry[job_id] = meta
        if idem_key:
            self.idem[(tenant, idem_key)] = job_id
        if not self.enqueue_job(job_id, priority):
            self.registry.pop(job_id, None)
            if idem_key:
                self.idem.pop((tenant, idem_key), None)
            return web.json_response(
                {"error": {"code": "QUEUE_FULL", "message": "本地排队已达容量上限，请稍后重试"}},
                status=429,
                headers={"Retry-After": retry_after},
                content_type=JSON_CT,
            )
        return web.json_response(
            {
                "job_id": job_id,
                "tenant_id": tenant,
                "status": "queued",
                "sources": sources,
                "priority": priority,
                "created_at": created_at,
            },
            status=202,
            content_type=JSON_CT,
        )

    async def h_list_jobs(self, request: web.Request) -> web.Response:
        try:
            limit = min(1000, max(1, int(request.query.get("limit", "100"))))
        except ValueError:
            limit = 100
        try:
            offset = max(0, int(request.query.get("offset", "0")))
        except ValueError:
            offset = 0
        status_filter = request.query.get("status")
        tenant = self._request_tenant(request)
        items = []
        for job_id, meta in sorted(self.registry.items(), key=lambda kv: (kv[1].get("created_at") or "", kv[0])):
            if (meta.get("tenant_id") or DEFAULT_TENANT) != tenant:
                continue  # 严禁返回其他租户的作业
            storage = self._storage(job_id)
            try:
                state = storage.load_state()
            finally:
                storage.close()
            status = state.get("status") or meta.get("status") or "queued"
            if status_filter and status != status_filter:
                continue
            items.append(self._job_public(job_id, meta))
        total = len(items)
        return web.json_response(
            {
                "tenant_id": tenant,
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": items[offset : offset + limit],
            },
            content_type=JSON_CT,
        )

    async def h_get_job(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        tenant = self._request_tenant(request)
        meta, denied = self._authorize(job_id, tenant)
        if denied is not None:
            return denied
        payload = await self._read_job_state_cached(job_id, meta, tenant)
        return web.json_response(payload, content_type=JSON_CT)

    async def h_summary(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        tenant = self._request_tenant(request)
        meta, denied = self._authorize(job_id, tenant)
        if denied is not None:
            return denied
        payload = await self._read_summary_cached(job_id, meta, tenant)
        return web.json_response(payload, content_type=JSON_CT)

    async def h_dlq(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        tenant = self._request_tenant(request)
        meta, denied = self._authorize(job_id, tenant)
        if denied is not None:
            return denied
        error_code = request.query.get("error_code") or None
        stage = request.query.get("stage") or None
        try:
            limit = min(1000, max(1, int(request.query.get("limit", "100"))))
        except ValueError:
            limit = 100
        try:
            offset = max(0, int(request.query.get("offset", "0")))
        except ValueError:
            offset = 0
        storage = self._storage(job_id)
        try:
            total, items = storage.dlq_query(error_code=error_code, stage=stage, limit=limit, offset=offset)
        finally:
            storage.close()
        return web.json_response(
            {"job_id": job_id, "total": total, "offset": offset, "limit": limit, "items": items},
            content_type=JSON_CT,
        )

    async def h_replay(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        tenant = self._request_tenant(request)
        meta, denied = self._authorize(job_id, tenant)
        if denied is not None:
            return denied
        try:
            body = await request.json()
        except Exception:
            return err_response(400, "INVALID_JSON", "请求体不是合法 JSON")
        if not isinstance(body, dict):
            return err_response(400, "INVALID_BODY", "请求体必须是 JSON 对象")
        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = bool(body.get("dry_run", False))
        override_fixes = body.get("override_fixes") or {}
        if override_fixes and not isinstance(override_fixes, dict):
            return err_response(400, "INVALID_OVERRIDE_FIXES", "override_fixes 必须是 JSON 对象")
        if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
            return err_response(400, "INVALID_DLQ_IDS", "dlq_ids 必须是字符串列表")

        storage = self._storage(job_id)
        async with self.job_lock(job_id):
            try:
                storage.ensure()
                state = storage.load_state()
                status = state.get("status") or meta.get("status") or "queued"
                if status in ("queued", "running"):
                    return err_response(409, "JOB_NOT_READY", "作业尚未完成，暂不接受死信重放")

                # 拉取全部匹配死信
                matched: list[dict] = []
                page, page_size, off = 0, 500, 0
                while True:
                    total, items = storage.dlq_query(error_code=error_code, stage=stage, limit=page_size, offset=off)
                    matched.extend(items)
                    if off + page_size >= total or not items:
                        break
                    off += page_size
                if dlq_ids is not None:
                    id_set = set(dlq_ids)
                    matched = [r for r in matched if r["dlq_id"] in id_set]

                if dry_run:
                    return web.json_response(
                        {
                            "job_id": job_id,
                            "matched": len(matched),
                            "replayed": 0,
                            "resolved": 0,
                            "still_failed": 0,
                            "skipped_already_replayed": sum(1 for r in matched if r.get("replayed")),
                            "dry_run": True,
                        },
                        content_type=JSON_CT,
                    )

                counters = dict(ZERO_COUNTERS)
                counters.update(state.get("counters") or {})
                aggregates = storage.agg_load()
                replayed = resolved = still_failed = skipped = 0
                new_records: list[dict] = []
                dirty: dict[str, dict] = {}
                from streamforge.pipeline import JobStorage as _JS

                for row in matched:
                    if row.get("replayed"):
                        skipped += 1
                        continue
                    raw = dict(row["raw_record"]) if isinstance(row.get("raw_record"), dict) else {}
                    if override_fixes:
                        raw.update(override_fixes)
                    storage.dlq_mark_replayed(row["dlq_id"])
                    replayed += 1
                    norm, err, _msg = clean_record(raw)
                    if err is not None:
                        still_failed += 1
                        continue
                    gk = _JS.agg_key(norm["device_id"], norm["metric"])
                    if storage.seen_exists(norm["event_id"]):
                        counters["duplicate_records"] += 1
                    else:
                        norm = dict(norm)
                        norm["tenant_id"] = meta.get("tenant_id") or DEFAULT_TENANT
                        storage.seen_try_insert(norm["event_id"])
                        new_records.append(norm)
                        counters["valid_records"] += 1
                        storage.agg_apply(aggregates, norm)
                        dirty[gk] = aggregates[gk]
                    counters["dlq_records"] = max(0, counters.get("dlq_records", 0) - 1)
                    resolved += 1

                # 追加重放产出到新的洁净分片
                if new_records:
                    existing = {idx for idx, _ in storage.staging_parts()}
                    next_part = (max(existing) + 1) if existing else 1
                    storage.staging_open(next_part)
                    for rec in new_records:
                        storage.staging_append(rec)
                    replay_part = next_part
                    storage.staging_close()
                    if self.objectstore is not None:
                        idx, path = [(i, p) for i, p in storage.staging_parts() if i == replay_part][0]
                        data = path.read_bytes()
                        import hashlib as _h

                        idem = f"{job_id}:clean:{idx}:{_h.sha1(data).hexdigest()[:16]}"
                        delay = 0.2
                        for _attempt in range(6):
                            if await self.objectstore.put_object(
                                self.bucket, f"jobs/{job_id}/clean/part-{idx:05d}.ndjson", data, idem_key=idem
                            ):
                                break
                            await asyncio.sleep(delay)
                            delay = min(delay * 2, 2.0)

                storage.commit_batch(counters, state.get("pstats") or {}, state.get("checkpoint") or {}, dirty)
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                storage.set_meta("updated_at", now_iso)
                meta = dict(meta)
                meta["updated_at"] = now_iso
                storage.write_job_json(meta)

                # 重传汇总对象并失效缓存
                if self.objectstore is not None:
                    summary = build_summary(job_id, "completed", counters, aggregates)
                    body_bytes = json.dumps(summary, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    import hashlib as _h2

                    idem = f"{job_id}:summary:{_h2.sha1(body_bytes).hexdigest()[:16]}"
                    delay = 0.2
                    for _attempt in range(6):
                        if await self.objectstore.put_object(
                            self.bucket, f"jobs/{job_id}/summary.json", body_bytes, idem_key=idem
                        ):
                            break
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, 2.0)
            finally:
                storage.close()
        await self.invalidate_job_cache(job_id, tenant)
        return web.json_response(
            {
                "job_id": job_id,
                "matched": len(matched),
                "replayed": replayed,
                "resolved": resolved,
                "still_failed": still_failed,
                "skipped_already_replayed": skipped,
                "dry_run": False,
            },
            content_type=JSON_CT,
        )

    async def h_resume(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        tenant = self._request_tenant(request)
        meta, denied = self._authorize(job_id, tenant)
        if denied is not None:
            return denied
        storage = self._storage(job_id)
        try:
            state = storage.load_state()
            status = state.get("status") or meta.get("status") or "queued"
        finally:
            storage.close()
        if status == "completed":
            return web.json_response({"job_id": job_id, "status": "completed"}, status=200, content_type=JSON_CT)
        # queued / running / failed：确认排队恢复（引擎自带检查点增量续跑）
        if job_id not in self.running:
            self.enqueue_job(job_id, meta.get("priority") or "normal")
        return web.json_response(
            {"job_id": job_id, "status": status, "resumed": True},
            status=202,
            content_type=JSON_CT,
        )


broker_url = cache_url = objectstore_url = ""  # 由 main() 注入


# --------------------------------------------------------------------------- #
# 应用入口
# --------------------------------------------------------------------------- #
def build_app(hub: Hub) -> web.Application:
    app = web.Application(client_max_size=8 * 1024 * 1024)
    app.on_startup.append(hub.start)
    app.on_cleanup.append(hub.stop)

    app.router.add_get("/health", hub.h_health)
    app.router.add_get("/api/v1/metrics", hub.h_metrics)
    app.router.add_post("/api/v1/jobs", hub.h_submit)
    app.router.add_get("/api/v1/jobs", hub.h_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", hub.h_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", hub.h_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", hub.h_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", hub.h_replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", hub.h_resume)
    return app


def main() -> int:
    global broker_url, cache_url, objectstore_url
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
    broker_url = args.broker_url
    cache_url = args.cache_url
    objectstore_url = args.objectstore_url

    hub = Hub(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    app = build_app(hub)
    web.run_app(app, host=args.host, port=args.port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
