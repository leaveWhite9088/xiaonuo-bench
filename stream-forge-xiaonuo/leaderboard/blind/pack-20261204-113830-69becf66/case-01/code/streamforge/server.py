#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务。

* 事件循环只做 IO 与调度；解析、清洗、SQLite 提交都在线程池里完成。
* 批次提交协议（崩溃一致）：prepare(只读) -> 写对象存储分片 + 发布死信(幂等) -> 单事务提交(去重登记/死信/聚合/计数/游标)。
* 作业提交：幂等键/作业号冲突检测在同一把锁内完成，经 Broker 凭证发布做背压探测。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from aiohttp import web

from . import pipeline
from .clients import Congested, Downstream, DownstreamError
from .pipeline import BatchReader, Store, encode_clean_lines, utc_now
from .parser import expand_sources

BATCH_SIZE = 1000
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")
SUBMIT_TOPIC = "jobs:submit"
PART_RE = re.compile(r"part-(\d+)\.ndjson$")
TENANT_RE = pipeline.TENANT_RE


def err(status: int, code: str, message: str, headers: dict | None = None) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status, headers=headers)


class Hub:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.state_dir = Path(args.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(str(self.state_dir / "hub.db"))
        self.db_pool = ThreadPoolExecutor(1, thread_name_prefix="sf-db-w", initializer=self.store.init_writer)
        self.read_pool = ThreadPoolExecutor(2, thread_name_prefix="sf-db-r", initializer=self.store.init_reader)
        self.ds = Downstream(args.broker_url, args.cache_url, args.objectstore_url, args.bucket)
        self.jobs: dict[str, dict] = {}
        self.idem: dict[tuple[str, str], str] = {}
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self.active: set[str] = set()
        self.locks: dict[str, asyncio.Lock] = {}
        self.submit_lock = asyncio.Lock()
        self.tasks: list[asyncio.Task] = []
        self.started = time.monotonic()
        self.seq = 0
        self.stage = {k: {"processed": 0, "inflight": 0} for k in ("ingest", "parse", "clean_dedup", "aggregate_sink")}
        self.running = 0

    # ------------------------------------------------------------- 基础设施
    async def db(self, fn, *a):
        return await asyncio.get_running_loop().run_in_executor(self.db_pool, fn, *a)

    async def dbr(self, fn, *a):
        return await asyncio.get_running_loop().run_in_executor(self.read_pool, fn, *a)

    def lock(self, job_id: str) -> asyncio.Lock:
        lk = self.locks.get(job_id)
        if lk is None:
            lk = self.locks[job_id] = asyncio.Lock()
        return lk

    async def startup(self) -> None:
        await self.ds.start()
        jobs, idem = await self.db(self.store.load_jobs)
        for j in jobs:
            self.jobs[j["job_id"]] = j
            self.seq = max(self.seq, j["seq"])
        self.idem = idem
        for _ in range(max(1, int(self.args.max_concurrency))):
            self.tasks.append(asyncio.create_task(self.worker()))
        self.tasks.append(asyncio.create_task(self.republisher()))
        for j in jobs:
            if j["status"] in ("queued", "running"):
                self.enqueue(j["job_id"])

    async def shutdown(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.ds.close()
        self.db_pool.shutdown(wait=False, cancel_futures=True)
        self.read_pool.shutdown(wait=False, cancel_futures=True)

    def enqueue(self, job_id: str) -> None:
        if job_id in self.active:
            return
        self.active.add(job_id)
        self.queue.put_nowait((PRIORITY_RANK.get(self.jobs[job_id]["priority"], 1), self.jobs[job_id]["seq"], job_id))

    def sync(self, row: dict) -> None:
        self.jobs[row["job_id"]] = row

    # ------------------------------------------------------------ 作业执行
    async def worker(self) -> None:
        while True:
            _p, _s, job_id = await self.queue.get()
            self.running += 1
            try:
                await self.run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                try:
                    self.sync(await self.db(self.store.set_status, job_id, "failed", f"{type(e).__name__}: {e}"[:500], True))
                except Exception:
                    pass
            finally:
                self.running -= 1
                self.active.discard(job_id)

    async def run_job(self, job_id: str) -> None:
        loop = asyncio.get_running_loop()
        async with self.lock(job_id):
            info = self.jobs[job_id]
            if info["status"] in ("completed",):
                return
            self.sync(await self.db(self.store.set_status, job_id, "running"))
            files = await loop.run_in_executor(None, expand_sources, info["sources"])
            reader = BatchReader(files, info.get("cursor"), BATCH_SIZE)
            q: asyncio.Queue = asyncio.Queue(maxsize=2)  # 阶段间背压：读取最多领先 2 批

            async def producer() -> None:
                try:
                    while True:
                        self.stage["ingest"]["inflight"] += 1
                        try:
                            b = await loop.run_in_executor(None, reader.next_batch)
                        finally:
                            self.stage["ingest"]["inflight"] -= 1
                        if b is not None:
                            n = len(b["records"])
                            self.stage["ingest"]["processed"] += n
                            self.stage["parse"]["processed"] += n
                        await q.put(b)
                        if b is None:
                            return
                except asyncio.CancelledError:
                    raise
                except BaseException as e:  # noqa: BLE001
                    await q.put(e)

            ptask = asyncio.create_task(producer())
            try:
                while True:
                    b = await q.get()
                    if b is None:
                        break
                    if isinstance(b, BaseException):
                        raise b
                    await self.process_batch(job_id, b)
                await self.finalize(job_id)
            finally:
                ptask.cancel()
                await asyncio.gather(ptask, return_exceptions=True)
                reader.close()

    async def process_batch(self, job_id: str, b: dict) -> None:
        n = len(b["records"])
        st = self.stage
        st["clean_dedup"]["inflight"] += n
        try:
            prep = await self.db(self.store.prepare_batch, job_id, b["records"], self.jobs[job_id]["tenant_id"])
        finally:
            st["clean_dedup"]["inflight"] -= n
        st["clean_dedup"]["processed"] += n
        st["aggregate_sink"]["inflight"] += n
        try:
            wrote = False
            if prep["valid"]:
                part = self.jobs[job_id]["next_part"]
                await self.ds.os_put(f"jobs/{job_id}/clean/part-{part:05d}.ndjson", encode_clean_lines(prep["valid"]))
                wrote = True
            published = await self.publish_dlq(job_id, prep["dlq"])
            row = await self.db(self.store.commit_batch, job_id, prep, b["delta"], b["cursor"], wrote, published)
            self.sync(row)
        finally:
            st["aggregate_sink"]["inflight"] -= n
        st["aggregate_sink"]["processed"] += n

    async def publish_dlq(self, job_id: str, entries: list[dict]) -> set[str]:
        done: set[str] = set()
        if not entries:
            return done
        sem = asyncio.Semaphore(8)

        async def one(d: dict) -> None:
            async with sem:
                try:
                    if await self.ds.broker_publish(f"dlq:{job_id}", d, f"dlq:{d['dlq_id']}", attempts=3):
                        done.add(d["dlq_id"])
                except Congested:
                    pass

        await asyncio.gather(*(one(d) for d in entries))
        return done

    async def republisher(self) -> None:
        """补发因 Broker 拥塞/故障而暂未送达的死信（幂等键保证不重复）。"""
        while True:
            await asyncio.sleep(2.0)
            try:
                items = await self.dbr(self.store.unpublished, 100)
                if not items:
                    continue
                ok: list[tuple[str, str]] = []
                for it in items:
                    try:
                        if await self.ds.broker_publish(f"dlq:{it['job_id']}", it["data"], f"dlq:{it['dlq_id']}", attempts=1):
                            ok.append((it["job_id"], it["dlq_id"]))
                        else:
                            break
                    except Congested:
                        break
                if ok:
                    await self.db(self.store.mark_published, ok)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def finalize(self, job_id: str) -> None:
        info = self.jobs[job_id]
        prefix = f"jobs/{job_id}/clean/"
        limit = info["next_part"]
        for o in await self.ds.os_list(prefix):  # 清理崩溃遗留的孤儿分片
            m = PART_RE.search(o["key"])
            if m and int(m.group(1)) >= limit:
                await self.ds.os_delete(o["key"])
        summary = await self.dbr(self.store.build_summary, job_id)
        summary["status"] = "completed"
        await self.ds.os_put(f"jobs/{job_id}/summary.json", json.dumps(summary, ensure_ascii=False).encode("utf-8"))
        self.sync(await self.db(self.store.set_status, job_id, "completed", None, True))
        asyncio.create_task(self.ds.broker_drain(SUBMIT_TOPIC))

    # ----------------------------------------------------------- 视图/缓存
    def public(self, j: dict) -> dict:
        return {
            "job_id": j["job_id"],
            "tenant_id": j["tenant_id"],
            "status": j["status"],
            "sources": j["sources"],
            "priority": j["priority"],
            "max_concurrency": j["max_concurrency"],
            "total_frames": j["data_frames"] + j["control_frames"],
            "control_frames": j["control_frames"],
            "corrupt_frames": j["corrupt_frames"],
            "encoding_fallbacks": j["encoding_fallbacks"],
            "total_records": j["total_records"],
            "valid_records": j["valid_records"],
            "duplicate_records": j["duplicate_records"],
            "dlq_records": j["dlq_records"],
            "degraded_cache": False,
            "error": j["error"],
            "created_at": j["created_at"],
            "updated_at": j["updated_at"],
            "completed_at": j["completed_at"],
        }

    async def cached(self, key: str, version: int, build) -> dict:
        ok, val = await self.ds.cache_get(key)
        if ok and isinstance(val, dict) and val.get("v") == version and isinstance(val.get("data"), dict):
            data = dict(val["data"])
            data["degraded_cache"] = False
            return data
        data = await build()
        if ok:
            ok = await self.ds.cache_put(key, {"v": version, "data": data})
        data = dict(data)
        data["degraded_cache"] = not ok
        return data

    # ---------------------------------------------------------------- 租户
    @staticmethod
    def tenant_header(request: web.Request) -> str | None:
        v = request.headers.get("X-Tenant-ID")
        return v.strip() if v is not None else None

    def owned(self, request: web.Request, jid: str) -> tuple[dict | None, web.Response | None]:
        """租户边界：他人作业与不存在的作业一律 404，不泄露存在性。"""
        t = self.tenant_header(request)
        if t is None or t == "":
            t = "default"
        if not TENANT_RE.match(t):
            return None, err(400, "INVALID_TENANT", "X-Tenant-ID must match ^[A-Za-z0-9._-]{1,64}$")
        j = self.jobs.get(jid)
        if j is None or j["tenant_id"] != t:
            return None, err(404, "JOB_NOT_FOUND", f"job {jid} not found")
        return j, None

    # --------------------------------------------------------------- handlers
    async def h_health(self, request: web.Request) -> web.Response:
        res = await asyncio.gather(self.ds.probe("broker"), self.ds.probe("cache"), self.ds.probe("objectstore"))
        comps = {n: ("ok" if r else "down") for n, r in zip(("broker", "cache", "objectstore"), res)}
        status = "ok" if all(r for r in res) else "degraded"
        return web.json_response({"status": status, "components": comps, "uptime_sec": round(time.monotonic() - self.started, 3)})

    async def h_metrics(self, request: web.Request) -> web.Response:
        res = await asyncio.gather(self.ds.probe("broker"), self.ds.probe("cache"), self.ds.probe("objectstore"))
        names = ("broker", "cache", "objectstore")
        comps = {n: {"status": "ok" if r else "down", "errors": self.ds.errors[n]} for n, r in zip(names, res)}
        counts = {"completed": 0, "failed": 0}
        for j in self.jobs.values():
            if j["status"] in counts:
                counts[j["status"]] += 1
        return web.json_response({
            "queue_depth": self.queue.qsize(),
            "queue_capacity": int(self.args.queue_capacity),
            "active_jobs": self.running,
            "completed_jobs": counts["completed"],
            "failed_jobs": counts["failed"],
            "stages": {k: dict(v) for k, v in self.stage.items()},
            "components": comps,
            "degraded_mode": not all(res),
        })

    async def h_submit(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return err(400, "INVALID_JSON", "request body is not valid JSON")
        if not isinstance(body, dict):
            return err(400, "INVALID_BODY", "body must be a JSON object")
        job_id = body.get("job_id")
        if job_id is not None and (not isinstance(job_id, str) or not JOB_ID_RE.match(job_id)):
            return err(422, "INVALID_JOB_ID", "job_id must match [A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
        sources = body.get("sources")
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
            return err(422, "INVALID_SOURCES", "sources must be a non-empty list of path strings")
        mc = body.get("max_concurrency", 4)
        if isinstance(mc, bool) or not isinstance(mc, int) or not (1 <= mc <= 64):
            return err(422, "INVALID_MAX_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")
        prio = body.get("priority", "normal")
        if not isinstance(prio, str) or prio not in PRIORITY_RANK:
            return err(422, "INVALID_PRIORITY", "priority must be one of low|normal|high")
        missing = [s for s in sources if not Path(s).exists()]
        if missing:
            return err(422, "SOURCE_NOT_FOUND", f"source path does not exist: {missing[0]}")
        idem_key = request.headers.get("Idempotency-Key") or None
        hdr_t = self.tenant_header(request)
        body_t = body.get("tenant_id")
        if body_t is not None and not isinstance(body_t, str):
            return err(422, "INVALID_TENANT", "tenant_id must be a string")
        if hdr_t is not None and body_t is not None and hdr_t != body_t:
            return err(422, "TENANT_MISMATCH", "X-Tenant-ID header and body tenant_id differ")
        tenant = hdr_t if hdr_t is not None else body_t
        if tenant is None or tenant == "":
            tenant = "default"
        if not TENANT_RE.match(tenant):
            return err(422, "INVALID_TENANT", "tenant_id must match ^[A-Za-z0-9._-]{1,64}$")

        async with self.submit_lock:
            # 幂等/冲突：同一把锁内判断，不存在并发竞态窗口
            existing_id = None
            if idem_key and (tenant, idem_key) in self.idem:
                existing_id = self.idem[(tenant, idem_key)]
                if job_id is not None and job_id != existing_id:
                    return err(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key is bound to a different job")
            elif job_id is not None and job_id in self.jobs:
                existing_id = job_id
            if existing_id is not None:
                ex = self.jobs.get(existing_id)
                if ex is not None and ex["tenant_id"] != tenant:
                    return err(409, "JOB_ID_CONFLICT", "job_id is already in use")
                if ex is None or ex["sources"] != sources:
                    return err(409, "CONFLICT", "job_id or Idempotency-Key already used with different sources")
                return web.json_response(self.public(ex), status=200)

            if self.queue.qsize() >= int(self.args.queue_capacity):
                return err(429, "QUEUE_FULL", "local queue is full", {"Retry-After": "1"})
            if time.monotonic() < self.ds.broker_congested_until:
                ra = max(1, int(self.ds.broker_congested_until - time.monotonic() + 0.999))
                return err(429, "BROKER_CONGESTED", "downstream broker is congested", {"Retry-After": str(ra)})
            if job_id is None:
                job_id = "job-" + uuid.uuid4().hex[:16]
            try:
                ok = await self.ds.broker_publish(SUBMIT_TOPIC, {"job_id": job_id, "sources": sources}, f"submit:{job_id}", attempts=3)
            except Congested as c:
                return err(429, "BROKER_CONGESTED", "downstream broker is congested", {"Retry-After": str(c.retry_after)})
            if not ok:
                return err(503, "BROKER_UNAVAILABLE", "downstream broker unavailable", {"Retry-After": "1"})
            row = await self.db(self.store.insert_job, job_id, tenant, sources, prio, mc, idem_key)
            self.sync(row)
            if idem_key:
                self.idem[(tenant, idem_key)] = job_id
            self.enqueue(job_id)
        return web.json_response(self.public(row), status=202)

    def _paging(self, request: web.Request) -> tuple[int, int] | None:
        try:
            limit = int(request.query.get("limit", 100))
            offset = int(request.query.get("offset", 0))
        except ValueError:
            return None
        if limit < 1 or offset < 0:
            return None
        return min(limit, 1000), offset

    async def h_list(self, request: web.Request) -> web.Response:
        pg = self._paging(request)
        if pg is None:
            return err(400, "INVALID_PAGING", "limit/offset must be positive integers")
        limit, offset = pg
        st = request.query.get("status")
        t = self.tenant_header(request) or "default"
        if not TENANT_RE.match(t):
            return err(400, "INVALID_TENANT", "X-Tenant-ID must match ^[A-Za-z0-9._-]{1,64}$")
        items = [j for j in self.jobs.values() if j["tenant_id"] == t and (not st or j["status"] == st)]
        return web.json_response({"tenant_id": t, "total": len(items), "offset": offset, "limit": limit,
                                  "items": [self.public(j) for j in items[offset:offset + limit]]})

    async def h_get(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        j, e = self.owned(request, jid)
        if e is not None:
            return e
        data = await self.cached(f"t:{j['tenant_id']}:job:{jid}:status", j["version"], lambda: _ret(self.public(j)))
        return web.json_response(data)

    async def h_summary(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        j, e = self.owned(request, jid)
        if e is not None:
            return e
        data = await self.cached(f"t:{j['tenant_id']}:job:{jid}:summary", j["version"], lambda: self.dbr(self.store.build_summary, jid))
        return web.json_response(data)

    async def h_dlq(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        _j, e = self.owned(request, jid)
        if e is not None:
            return e
        pg = self._paging(request)
        if pg is None:
            return err(400, "INVALID_PAGING", "limit/offset must be positive integers")
        limit, offset = pg
        total, items = await self.dbr(self.store.query_dlq, jid, request.query.get("error_code"),
                                      request.query.get("stage"), limit, offset)
        return web.json_response({"job_id": jid, "total": total, "offset": offset, "limit": limit, "items": items})

    async def h_replay(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        _j, e = self.owned(request, jid)
        if e is not None:
            return e
        raw = await request.read()
        body: Any = {}
        if raw.strip():
            try:
                body = json.loads(raw)
            except Exception:
                return err(400, "INVALID_JSON", "request body is not valid JSON")
        if not isinstance(body, dict):
            return err(400, "INVALID_BODY", "body must be a JSON object")
        ec, stg, ids, fixes = body.get("error_code"), body.get("stage"), body.get("dlq_ids"), body.get("override_fixes")
        dry = body.get("dry_run", False)
        if ec is not None and not isinstance(ec, str):
            return err(422, "INVALID_ERROR_CODE", "error_code must be a string")
        if stg is not None and stg not in ("parse", "clean"):
            return err(422, "INVALID_STAGE", "stage must be parse or clean")
        if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
            return err(422, "INVALID_DLQ_IDS", "dlq_ids must be a list of strings")
        if fixes is not None and not isinstance(fixes, dict):
            return err(422, "INVALID_FIXES", "override_fixes must be an object")
        if not isinstance(dry, bool):
            return err(422, "INVALID_DRY_RUN", "dry_run must be a boolean")
        if self.jobs[jid]["status"] in ("queued", "running"):
            return err(409, "JOB_NOT_FINISHED", "job is still queued or running")
        async with self.lock(jid):  # 同一作业的重放串行化：已修复的死信不会被并发重复写入
            plan = await self.dbr(self.store.prepare_replay, jid, ec, stg, ids, fixes, self.jobs[jid]["tenant_id"])
            n_res = len(plan["resolved_ids"])
            n_fail = len(plan["failed_ids"])
            result = {"job_id": jid, "matched": plan["matched"], "replayed": n_res + n_fail, "resolved": n_res,
                      "still_failed": n_fail, "skipped_already_replayed": plan["skipped"], "dry_run": dry}
            if dry or (n_res + n_fail) == 0:
                return web.json_response(result)
            wrote = False
            if plan["valid"]:
                part = self.jobs[jid]["next_part"]
                await self.ds.os_put(f"jobs/{jid}/clean/part-{part:05d}.ndjson", encode_clean_lines(plan["valid"]))
                wrote = True
            row = await self.db(self.store.commit_replay, jid, plan, wrote)
            self.sync(row)
            if row["status"] == "completed":
                summary = await self.dbr(self.store.build_summary, jid)
                await self.ds.os_put(f"jobs/{jid}/summary.json", json.dumps(summary, ensure_ascii=False).encode("utf-8"))
        return web.json_response(result)

    async def h_resume(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        j, e = self.owned(request, jid)
        if e is not None:
            return e
        if j["status"] == "completed":
            return web.json_response(self.public(j), status=200)
        if jid not in self.active:
            if j["status"] == "failed":
                self.sync(await self.db(self.store.set_status, jid, "queued"))
            self.enqueue(jid)
        return web.json_response(self.public(self.jobs[jid]), status=202)


async def _ret(v):
    return v


def build_app(args: argparse.Namespace) -> web.Application:
    hub = Hub(args)
    app = web.Application(client_max_size=8 * 1024 * 1024)
    app["hub"] = hub

    async def on_start(_app: web.Application) -> None:
        await hub.startup()

    async def on_stop(_app: web.Application) -> None:
        await hub.shutdown()

    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    r = app.router
    r.add_get("/health", hub.h_health)
    r.add_post("/api/v1/jobs", hub.h_submit)
    r.add_get("/api/v1/jobs", hub.h_list)
    r.add_get("/api/v1/jobs/{job_id}", hub.h_get)
    r.add_get("/api/v1/jobs/{job_id}/summary", hub.h_summary)
    r.add_get("/api/v1/jobs/{job_id}/dlq", hub.h_dlq)
    r.add_post("/api/v1/jobs/{job_id}/dlq/replay", hub.h_replay)
    r.add_post("/api/v1/jobs/{job_id}/resume", hub.h_resume)
    r.add_get("/api/v1/metrics", hub.h_metrics)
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
    web.run_app(build_app(args), host=args.host, port=args.port, print=None, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
