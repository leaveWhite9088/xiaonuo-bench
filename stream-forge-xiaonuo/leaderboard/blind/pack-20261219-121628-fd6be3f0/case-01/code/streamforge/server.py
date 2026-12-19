#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务。

设计要点：
- 事件循环只做 I/O 与调度；解析/清洗/SQLite 均在线程池执行，避免阻塞 /health 与 /metrics。
- 作业按批次推进：解析(线程) -> 清洗去重(线程) -> 对象存储落盘(幂等) -> 死信发布(幂等) -> 单事务提交检查点。
- 下游：ObjectStore/Broker 带退避重试与 Idempotency-Key；Cache 短超时 + 熔断窗口，恢复后自愈。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import heapq
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import web

from .parser import SourceScanner, expand_sources
from .pipeline import classify_batch, clean_record, dumps_line, now_iso, record_tenant, _agg_add
from .store import StateStore

log = logging.getLogger("streamforge")

BATCH_SIZE = 4000
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
OS_RETRY_BUDGET = 90.0
BROKER_BUDGET = 20.0
CACHE_TIMEOUT = 0.4
CACHE_BREAK_SEC = 0.5


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


class DownstreamError(Exception):
    pass


def _retry_after(headers: Any, default: float = 1.0) -> float:
    try:
        v = float(headers.get("Retry-After", default))
        return min(max(v, 0.05), 10.0)
    except (TypeError, ValueError):
        return default


class Downstream:
    def __init__(self, name: str, base: str, timeout: float):
        self.name = name
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.status = "ok"
        self.errors = 0
        self.session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=64))

    async def close(self) -> None:
        if self.session:
            await self.session.close()

    async def request(self, method: str, path: str, *, json_body: Any = None, data: bytes | None = None,
                      headers: dict | None = None, timeout: float | None = None):
        assert self.session is not None
        try:
            kw: dict[str, Any] = {}
            if json_body is not None:
                kw["data"] = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
                headers = {**(headers or {}), "Content-Type": "application/json"}
            elif data is not None:
                kw["data"] = data
            async with self.session.request(
                method, self.base + path, headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout or self.timeout), **kw,
            ) as r:
                body = await r.read()
                status, hdrs = r.status, r.headers
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            self.errors += 1
            self.status = "down"
            raise DownstreamError(f"{self.name}: {type(e).__name__}: {e}") from e
        if status >= 500:
            self.errors += 1
            self.status = "down"
        else:
            self.status = "ok"
        return status, hdrs, body


class Hub:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.bucket = args.bucket
        self.store = StateStore(args.state_dir)
        self.broker = Downstream("broker", args.broker_url, 3.0)
        self.cache = Downstream("cache", args.cache_url, CACHE_TIMEOUT)
        self.objectstore = Downstream("objectstore", args.objectstore_url, 8.0)
        self.db_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="sf-db")
        self.parse_pool = ThreadPoolExecutor(max_workers=max(2, args.max_concurrency), thread_name_prefix="sf-parse")
        self.cpu_pool = ThreadPoolExecutor(max_workers=max(2, args.max_concurrency), thread_name_prefix="sf-cpu")
        self.started = time.monotonic()
        self.heap: list[tuple[int, int, str]] = []
        self.running_by_tenant: dict[str, int] = {}
        self.wakeup = asyncio.Event()
        self.queued: set[str] = set()
        self.running: set[str] = set()
        self.submit_lock = asyncio.Lock()
        self.replay_locks: dict[str, asyncio.Lock] = {}
        self.cache_open_until = 0.0
        self.congested_until: dict[str, float] = {}
        self.job_topics: set[str] = set()
        self.job_tenant: dict[str, str] = {}
        self.jobs_events_pending = 0
        self.tasks: list[asyncio.Task] = []
        self.completed_jobs = 0
        self.failed_jobs = 0
        self.stages = {k: {"processed": 0, "inflight": 0} for k in ("ingest", "parse", "clean_dedup", "aggregate_sink")}

    async def db(self, fn, *a):
        return await asyncio.get_running_loop().run_in_executor(self.db_pool, fn, *a)

    # ------------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        for d in (self.broker, self.cache, self.objectstore):
            await d.start()
        unfinished = await self.db(self.store.unfinished_jobs)
        for j in unfinished:
            self._enqueue(j["job_id"], j["priority"], j["seq"], j["tenant_id"])
        for i in range(max(1, self.args.max_concurrency)):
            self.tasks.append(asyncio.create_task(self._worker(i)))
        self.tasks.append(asyncio.create_task(self._background_loop()))

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for d in (self.broker, self.cache, self.objectstore):
            await d.close()
        self.db_pool.shutdown(wait=False, cancel_futures=True)

    def _enqueue(self, job_id: str, priority: str, seq: int, tenant: str = "default") -> None:
        if job_id in self.queued or job_id in self.running:
            return
        self.job_tenant[job_id] = tenant
        self.queued.add(job_id)
        heapq.heappush(self.heap, (PRIORITY_RANK.get(priority, 1), seq, job_id))
        self.wakeup.set()

    async def _worker(self, idx: int) -> None:
        while True:
            while not self.heap:
                self.wakeup.clear()
                await self.wakeup.wait()
            jid = self._pick_next()
            if jid is None:
                continue
            self.queued.discard(jid)
            self.running.add(jid)
            tn = self.job_tenant.get(jid, "default")
            self.running_by_tenant[tn] = self.running_by_tenant.get(tn, 0) + 1
            try:
                await self._run_job(jid)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                log.exception("worker error")
            finally:
                self.running.discard(jid)
                self.running_by_tenant[tn] -= 1
                self.wakeup.set()

    def _pick_next(self) -> str | None:
        """严格按优先级 high>normal>low 出队；同优先级内先来先服务，
        但优先选择“当前占用槽位未超配额”的租户，避免单租户毒丸负载霸占全部工作槽。"""
        while self.heap and self.heap[0][2] not in self.queued:
            heapq.heappop(self.heap)
        if not self.heap:
            return None
        best_rank = self.heap[0][0]
        cap = max(1, (max(1, self.args.max_concurrency) + 1) // 2)
        cands = sorted(e for e in self.heap if e[0] == best_rank and e[2] in self.queued)
        chosen = cands[0]
        for e in cands:
            if self.running_by_tenant.get(self.job_tenant.get(e[2], "default"), 0) < cap:
                chosen = e
                break
        self.heap.remove(chosen)
        heapq.heapify(self.heap)
        return chosen[2]

    async def _background_loop(self) -> None:
        """重发未成功发布的死信 + 清理 Broker 上作业事件主题。"""
        while True:
            await asyncio.sleep(2.0)
            try:
                rows = await self.db(self.store.unpublished_dlq, 200)
                if rows:
                    deadline = time.monotonic() + 5.0
                    done = []
                    for r in rows:
                        if await self._broker_publish(f"dlq:{r['job_id']}", r, r["dlq_id"], deadline,
                                                      self.job_tenant.get(r["job_id"], "default")):
                            done.append(r["dlq_id"])
                        elif time.monotonic() > deadline:
                            break
                    if done:
                        await self.db(self.store.mark_published, done)
                if self.jobs_events_pending > 0:
                    await self._drain_jobs_topic()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("background loop")

    async def _drain_jobs_topic(self) -> None:
        for topic in list(self.job_topics):
            await self._drain_topic(topic)
        self.jobs_events_pending = 0

    async def _drain_topic(self, topic: str) -> None:
        tq = quote(topic, safe="")
        for _ in range(20):
            try:
                st, _h, body = await self.broker.request("POST", f"/topics/{tq}/consume?limit=200")
                if st != 200:
                    return
                msgs = json.loads(body).get("messages", [])
                if not msgs:
                    return
                ids = [m.get("msg_id") for m in msgs if isinstance(m, dict) and "msg_id" in m]
                if ids:
                    await self.broker.request("POST", f"/topics/{tq}/ack", json_body={"msg_ids": ids})
            except (DownstreamError, ValueError):
                return

    # ------------------------------------------------------------------ 下游
    async def _broker_publish(self, topic: str, payload: Any, idem: str, deadline: float,
                              tenant: str = "default") -> bool:
        delay = 0.1
        path = f"/topics/{quote(topic, safe='')}/publish"
        while True:
            wait = delay
            try:
                st, hdrs, _b = await self.broker.request("POST", path, json_body={"payload": payload},
                                                         headers={"Idempotency-Key": idem})
                if st in (200, 201):
                    self.congested_until.pop(tenant, None)
                    return True
                if st == 429:
                    wait = _retry_after(hdrs)
                    self.congested_until[tenant] = max(self.congested_until.get(tenant, 0.0), time.monotonic() + wait)
                elif st < 500:
                    return True  # 永久性拒绝：放弃发布（死信仍已持久化）
            except DownstreamError:
                pass
            if time.monotonic() + wait > deadline:
                return False
            await asyncio.sleep(wait)
            delay = min(delay * 2, 1.0)

    async def _publish_dlq(self, job_id: str, rows: list[dict], conc: int, tenant: str = "default") -> bool:
        if not rows:
            return True
        deadline = time.monotonic() + BROKER_BUDGET
        sem = asyncio.Semaphore(max(conc, 8))

        async def one(r: dict) -> bool:
            async with sem:
                pub = {k: v for k, v in r.items() if not k.startswith("_")}
                return await self._broker_publish(f"dlq:{job_id}", pub, r["dlq_id"], deadline, tenant)

        return all(await asyncio.gather(*(one(r) for r in rows)))

    async def _os_put(self, key: str, data: bytes) -> None:
        idem = f"{key}:{hashlib.sha1(data).hexdigest()}"
        path = f"/buckets/{quote(self.bucket, safe='')}/objects/{quote(key, safe='/')}"
        deadline = time.monotonic() + OS_RETRY_BUDGET
        delay = 0.05
        while True:
            wait = delay
            try:
                st, hdrs, body = await self.objectstore.request(
                    "PUT", path, data=data,
                    headers={"Idempotency-Key": idem, "Content-Type": "application/x-ndjson"})
                if st in (200, 201):
                    return
                if st == 429 or st >= 500 or st == 408:
                    wait = _retry_after(hdrs, delay) if st == 429 else delay
                else:
                    raise RuntimeError(f"objectstore PUT {key} -> {st}: {body[:200]!r}")
            except DownstreamError:
                # 超时/断连：回执未知，沿用同一 Idempotency-Key 与同内容重试（覆盖写等价）
                pass
            if time.monotonic() + wait > deadline:
                raise RuntimeError(f"objectstore PUT {key} retries exhausted")
            await asyncio.sleep(wait)
            delay = min(delay * 2, 2.0)

    async def _cache_op(self, method: str, key: str, body: Any = None) -> tuple[bool, Any]:
        if time.monotonic() < self.cache_open_until:
            return False, None
        try:
            st, _h, raw = await self.cache.request(method, f"/kv/{quote(key, safe='')}", json_body=body,
                                                   timeout=CACHE_TIMEOUT)
        except DownstreamError:
            self.cache_open_until = time.monotonic() + CACHE_BREAK_SEC
            return False, None
        if st >= 500:
            self.cache_open_until = time.monotonic() + CACHE_BREAK_SEC
            return False, None
        self.cache_open_until = 0.0
        if st == 200 and method == "GET":
            try:
                return True, json.loads(raw).get("value")
            except ValueError:
                return True, None
        return True, None

    async def _cache_invalidate(self, job_id: str) -> None:
        tn = self.job_tenant.get(job_id)
        if tn is None:
            row = await self.db(self.store.get_job, job_id)
            tn = row["tenant_id"] if row else "default"
            self.job_tenant[job_id] = tn
        for k in (f"sf:{tn}:job:{job_id}", f"sf:{tn}:summary:{job_id}"):
            await self._cache_op("DELETE", k)

    # ------------------------------------------------------------------ 视图
    def job_view(self, j: dict) -> dict:
        s = j["stats"]
        data, ctrl = s.get("data_frames", 0), s.get("control_frames", 0)
        return {
            "job_id": j["job_id"], "tenant_id": j["tenant_id"], "status": j["status"], "sources": j["sources"],
            "priority": j["priority"], "max_concurrency": j["max_concurrency"],
            "total_frames": data + ctrl, "control_frames": ctrl,
            "corrupt_frames": s.get("corrupt_frames", 0),
            "encoding_fallbacks": s.get("encoding_fallbacks", 0),
            "total_records": j["total_records"], "valid_records": j["valid_records"],
            "duplicate_records": j["duplicate_records"], "dlq_records": j["dlq_records"],
            "degraded_cache": False,
            "created_at": j["created_at"], "updated_at": j["updated_at"], "completed_at": j["completed_at"],
            "error": j["error"],
        }

    def _build_summary(self, job_id: str, status: str | None = None) -> dict | None:
        j = self.store.get_job(job_id)
        if j is None:
            return None
        aggs = {}
        for a in self.store.get_aggs(job_id):
            cnt = a["cnt"]
            aggs[a["agg_key"]] = {
                "device_id": a["device_id"], "metric": a["metric"], "unit": a["unit"], "count": cnt,
                "min": a["vmin"], "max": a["vmax"], "sum": round(a["vsum"], 4),
                "avg": round(a["vsum"] / cnt, 4) if cnt else 0.0,
            }
        t, v, d, q = j["total_records"], j["valid_records"], j["duplicate_records"], j["dlq_records"]
        return {
            "job_id": job_id, "tenant_id": j["tenant_id"], "status": status or j["status"],
            "conservation": {"total_records": t, "valid_records": v, "duplicate_records": d,
                             "dlq_records": q, "balanced": t == v + d + q},
            "aggregates": aggs, "degraded_cache": False,
        }

    async def _cached_view(self, tenant: str, job_id: str, kind: str):
        """读穿缓存：终态可命中；运行态用写入探测缓存健康。返回 (view, degraded)。
        先以数据库校验租户归属，缓存键含租户，杜绝跨租户经缓存泄露。"""
        row = await self.db(self.store.get_job, job_id)
        if row is None or row["tenant_id"] != tenant:
            return None, False
        terminal = row["status"] in ("completed", "failed")
        key = f"sf:{tenant}:{kind}:{job_id}"
        degraded = False
        view = None
        if terminal:
            ok, val = await self._cache_op("GET", key)
            if not ok:
                degraded = True
            elif isinstance(val, dict):
                view = val
        if view is None:
            view = self.job_view(row) if kind == "job" else await self.db(self._build_summary, job_id)
            if not degraded:
                ok, _ = await self._cache_op("PUT", key, {"value": view, "ttl_sec": 60 if terminal else 2})
                if not ok:
                    degraded = True
        view = dict(view)
        view["degraded_cache"] = degraded
        return view, degraded

    # ------------------------------------------------------------------ 作业执行
    async def _run_job(self, job_id: str) -> None:
        job = await self.db(self.store.get_job, job_id)
        if job is None or job["status"] == "completed":
            return
        await self.db(self.store.set_status, job_id, "running", now_iso())
        await self._cache_invalidate(job_id)
        try:
            await self._process(job)
            await self._finalize(job_id)
            self.completed_jobs += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("job %s failed", job_id)
            self.failed_jobs += 1
            await self.db(self.store.set_status, job_id, "failed", now_iso(), f"{type(e).__name__}: {e}")
            await self._cache_invalidate(job_id)

    async def _process(self, job: dict) -> None:
        loop = asyncio.get_running_loop()
        job_id = job["job_id"]
        stats = dict(job["stats"])
        scanner = SourceScanner(job["files"], stats, job["cursor"])
        part_no = job["part_no"]
        conc = job["max_concurrency"]
        tenant = job["tenant_id"]
        q: asyncio.Queue = asyncio.Queue(maxsize=1)  # 预取一批：解析与落盘流水并行，同时形成背压

        async def producer() -> None:
            try:
                while True:
                    self.stages["ingest"]["inflight"] += 1
                    try:
                        item = await loop.run_in_executor(self.parse_pool, scanner.pull, BATCH_SIZE)
                    finally:
                        self.stages["ingest"]["inflight"] -= 1
                    await q.put(item)
                    if item[3]:
                        return
            except asyncio.CancelledError:
                raise
            except BaseException as e:  # noqa
                await q.put(e)

        ptask = asyncio.create_task(producer())
        try:
            while True:
                item = await q.get()
                if isinstance(item, BaseException):
                    raise item
                records, cursor, snap, done = item
                n = len(records)
                st = self.stages
                st["ingest"]["processed"] += n
                st["parse"]["processed"] += n
                st["clean_dedup"]["inflight"] += n
                try:
                    res = await loop.run_in_executor(
                        self.cpu_pool, lambda: classify_batch(
                            job_id, records, lambda ids: self.store.seen_lookup(job_id, ids),
                            job_tenant=tenant))
                finally:
                    st["clean_dedup"]["inflight"] -= n
                st["clean_dedup"]["processed"] += n
                st["aggregate_sink"]["inflight"] += n
                try:
                    if res.clean_lines:
                        part_no += 1
                        key = f"jobs/{job_id}/clean/part-{part_no:05d}.ndjson"
                        await self._os_put(key, ("\n".join(res.clean_lines) + "\n").encode("utf-8"))
                    published = await self._publish_dlq(job_id, res.dlq_rows, conc, tenant)
                    await self.db(
                        lambda: self.store.commit_batch(
                            job_id, now_iso(), total=res.total, valid=res.valid, duplicate=res.duplicate,
                            dlq=res.dlq, new_ids=res.new_ids, agg=res.agg, dlq_rows=res.dlq_rows,
                            published=published, cursor=cursor, stats=snap, part_no=part_no))
                finally:
                    st["aggregate_sink"]["inflight"] -= n
                st["aggregate_sink"]["processed"] += n
                if done:
                    break
        finally:
            ptask.cancel()
            await asyncio.gather(ptask, return_exceptions=True)

    async def _finalize(self, job_id: str) -> None:
        summary = await self.db(self._build_summary, job_id, "completed")
        await self._os_put(f"jobs/{job_id}/summary.json", json.dumps(summary, ensure_ascii=False).encode("utf-8"))
        t = now_iso()
        await self.db(self.store.set_status, job_id, "completed", t, None, t)
        await self._cache_invalidate(job_id)

    # ------------------------------------------------------------------ 死信重放
    @staticmethod
    def _replay_classify(store: StateStore, job_id: str, chunk: list[dict], fixes: dict | None,
                         job_tenant: str = "default"):
        ok_items: list[tuple[str, dict]] = []
        failed: list[str] = []
        for d in chunk:
            raw = dict(d["raw_record"] or {})
            if fixes:
                raw.update(fixes)
            norm, _c, _m = clean_record(raw)
            if norm is None:
                failed.append(d["dlq_id"])
            else:
                rt = d.get("_rec_tenant")
                norm["tenant_id"] = rt if rt else record_tenant({"raw_record": raw}, job_tenant)
                ok_items.append((d["dlq_id"], norm))
        existing = store.seen_lookup(job_id, [n["event_id"] for _i, n in ok_items]) if ok_items else set()
        batch_seen: set[str] = set()
        resolved: list[str] = []
        valid = dup = 0
        lines: list[str] = []
        new_ids: list[str] = []
        agg: dict[str, list] = {}
        for did, norm in ok_items:
            resolved.append(did)
            eid = norm["event_id"]
            if eid in existing or eid in batch_seen:
                dup += 1
                continue
            batch_seen.add(eid)
            valid += 1
            new_ids.append(eid)
            lines.append(dumps_line(norm))
            _agg_add(agg, norm)
        return resolved, failed, valid, dup, lines, new_ids, agg

    async def replay(self, tenant: str, job_id: str, ec: str | None, stage: str | None, ids: list[str] | None,
                     dry: bool, fixes: dict | None) -> dict:
        lock = self.replay_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            job = await self.db(self.store.get_job, job_id)
            if job is None or job["tenant_id"] != tenant:
                raise ApiError(404, "JOB_NOT_FOUND", f"job {job_id} not found")
            if job["status"] in ("queued", "running"):
                raise ApiError(409, "JOB_ACTIVE", "job is still active; replay after it finishes")
            matched, skipped = await self.db(self.store.dlq_match_counts, job_id, ec, stage, ids)
            resolved_total = failed_total = 0
            after = 0
            part_no = job["part_no"]
            loop = asyncio.get_running_loop()
            changed = False
            while True:
                chunk = await self.db(self.store.dlq_pending_chunk, job_id, ec, stage, ids, after, 1000)
                if not chunk:
                    break
                after = chunk[-1]["_id"]
                resolved, failed, valid, dup, lines, new_ids, agg = await loop.run_in_executor(
                    self.cpu_pool, self._replay_classify, self.store, job_id, chunk, fixes, job["tenant_id"])
                resolved_total += len(resolved)
                failed_total += len(failed)
                if dry:
                    continue
                if lines:
                    part_no += 1
                    await self._os_put(f"jobs/{job_id}/clean/part-{part_no:05d}.ndjson",
                                       ("\n".join(lines) + "\n").encode("utf-8"))
                await self.db(lambda: self.store.commit_replay(
                    job_id, now_iso(), resolved_ids=resolved, failed_ids=failed, valid=valid, duplicate=dup,
                    new_ids=new_ids, agg=agg, part_no=part_no))
                changed = True
            if changed:
                summary = await self.db(self._build_summary, job_id, "completed" if job["status"] == "completed"
                                        else job["status"])
                await self._os_put(f"jobs/{job_id}/summary.json",
                                   json.dumps(summary, ensure_ascii=False).encode("utf-8"))
                await self._cache_invalidate(job_id)
            return {"job_id": job_id, "matched": matched, "replayed": resolved_total + failed_total,
                    "resolved": resolved_total, "still_failed": failed_total,
                    "skipped_already_replayed": skipped, "dry_run": dry}

    # ------------------------------------------------------------------ 组件探测
    async def _probe(self, d: Downstream, timeout: float) -> str:
        try:
            st, _h, _b = await d.request("GET", "/health", timeout=timeout)
            ok = st == 200
        except DownstreamError:
            ok = False
        d.status = "ok" if ok else "down"
        if d is self.cache:
            self.cache_open_until = 0.0 if ok else time.monotonic() + CACHE_BREAK_SEC
        return d.status

    async def probe_all(self) -> dict[str, str]:
        b, c, o = await asyncio.gather(self._probe(self.broker, 1.5), self._probe(self.cache, CACHE_TIMEOUT),
                                       self._probe(self.objectstore, 1.5))
        return {"broker": b, "cache": c, "objectstore": o}


# ---------------------------------------------------------------------- HTTP 层
def _json(data: Any, status: int = 200, headers: dict | None = None) -> web.Response:
    return web.json_response(data, status=status, headers=headers)


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except ApiError as e:
        return _json({"error": {"code": e.code, "message": e.message}}, e.status, e.headers)
    except web.HTTPException as e:
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(e.status, f"HTTP_{e.status}")
        return _json({"error": {"code": code, "message": e.reason}}, e.status)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # pragma: no cover
        log.exception("unhandled")
        return _json({"error": {"code": "INTERNAL_ERROR", "message": f"{type(e).__name__}: {e}"}}, 500)


async def _body_obj(request: web.Request, allow_empty: bool = False) -> dict:
    raw = await request.read()
    if not raw.strip():
        if allow_empty:
            return {}
        raise ApiError(400, "INVALID_JSON", "request body is empty")
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "INVALID_JSON", "request body is not valid JSON")
    if not isinstance(obj, dict):
        raise ApiError(400, "INVALID_BODY", "request body must be a JSON object")
    return obj


def _int_param(request: web.Request, name: str, default: int, lo: int, hi: int) -> int:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise ApiError(400, "INVALID_PARAM", f"{name} must be an integer")
    if v < lo or v > hi:
        raise ApiError(400, "INVALID_PARAM", f"{name} must be in [{lo}, {hi}]")
    return v


def _tenant(request: web.Request, body_tenant: Any = None) -> str:
    h = request.headers.get("X-Tenant-ID")
    h = h.strip() if h is not None else None
    if h is not None and not TENANT_RE.match(h):
        raise ApiError(400, "INVALID_TENANT", "X-Tenant-ID must match [A-Za-z0-9._-]{1,64}")
    if body_tenant is not None:
        if not isinstance(body_tenant, str) or not TENANT_RE.match(body_tenant):
            raise ApiError(422, "INVALID_TENANT", "tenant_id must match [A-Za-z0-9._-]{1,64}")
        if h is not None and h != body_tenant:
            raise ApiError(422, "TENANT_MISMATCH", "X-Tenant-ID header and body tenant_id differ")
        return body_tenant
    return h or "default"


def build_app(args: argparse.Namespace) -> web.Application:
    hub = Hub(args)
    app = web.Application(middlewares=[error_middleware], client_max_size=8 * 1024 * 1024)
    app["hub"] = hub

    async def on_start(_app):
        await hub.start()

    async def on_stop(_app):
        await hub.stop()

    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)

    async def health(_r):
        comps = await hub.probe_all()
        status = "ok" if all(v == "ok" for v in comps.values()) else "degraded"
        return _json({"status": status, "components": comps, "uptime_sec": round(time.monotonic() - hub.started, 3)})

    async def own_job(tenant: str, jid: str) -> dict:
        row = await hub.db(hub.store.get_job, jid)
        if row is None or row["tenant_id"] != tenant:
            raise ApiError(404, "JOB_NOT_FOUND", f"job {jid} not found")
        return row

    async def post_job(request: web.Request):
        body = await _body_obj(request)
        tenant = _tenant(request, body.get("tenant_id"))
        sources = body.get("sources")
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
            raise ApiError(422, "INVALID_SOURCES", "sources must be a non-empty list of paths")
        for s in sources:
            if not os.path.exists(s):
                raise ApiError(422, "SOURCE_NOT_FOUND", f"source path does not exist: {s}")
        mc = body.get("max_concurrency", 4)
        if isinstance(mc, bool) or not isinstance(mc, int) or not (1 <= mc <= 64):
            raise ApiError(422, "INVALID_MAX_CONCURRENCY", "max_concurrency must be an integer in [1, 64]")
        prio = body.get("priority", "normal")
        if not isinstance(prio, str) or prio not in PRIORITY_RANK:
            raise ApiError(422, "INVALID_PRIORITY", "priority must be one of low|normal|high")
        job_id = body.get("job_id")
        if job_id is not None and (not isinstance(job_id, str) or not JOB_ID_RE.match(job_id)):
            raise ApiError(422, "INVALID_JOB_ID", "job_id must match [A-Za-z0-9_.:-]{1,128}")
        idem = (request.headers.get("Idempotency-Key") or "").strip() or None
        norm_sources = [os.path.abspath(s) for s in sources]

        async with hub.submit_lock:
            existing = None
            if idem:
                jid = await hub.db(hub.store.job_by_idem, tenant, idem)
                if jid:
                    existing = await hub.db(hub.store.get_job, jid)
                    if job_id is not None and job_id != jid:
                        raise ApiError(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key bound to a different job_id")
            if existing is None and job_id is not None:
                existing = await hub.db(hub.store.get_job, job_id)
                if existing is not None and existing["tenant_id"] != tenant:
                    raise ApiError(409, "JOB_ID_TAKEN", "job_id is already in use")
            if existing is not None:
                if [os.path.abspath(s) for s in existing["sources"]] != norm_sources:
                    raise ApiError(409, "JOB_CONFLICT", "job already exists with different sources")
                return _json(hub.job_view(existing), 200)

            # ---- 背压 ----
            now = time.monotonic()
            if len(hub.queued) >= args.queue_capacity:
                ra = max(1, min(30, math.ceil((len(hub.queued) + 1) / max(1, args.max_concurrency))))
                raise ApiError(429, "QUEUE_FULL", "job queue is at capacity", {"Retry-After": str(ra)})
            if now < hub.congested_until.get(tenant, 0.0):
                ra = max(1, math.ceil(hub.congested_until[tenant] - now))
                raise ApiError(429, "BROKER_CONGESTED", "downstream broker is congested", {"Retry-After": str(ra)})
            new_id = job_id or f"job-{uuid.uuid4().hex[:16]}"
            topic = "jobs" if tenant == "default" else f"jobs:{tenant}"
            for attempt in range(3):
                try:
                    st, hdrs, _b = await hub.broker.request(
                        "POST", f"/topics/{quote(topic, safe='')}/publish", json_body={"payload": {"job_id": new_id, "sources": sources}},
                        headers={"Idempotency-Key": f"job:{new_id}"}, timeout=2.0)
                except DownstreamError:
                    break  # Broker 不可达：事件通知可降级，作业状态以本地持久化为准
                if st in (200, 201):
                    hub.jobs_events_pending += 1
                    hub.job_topics.add(topic)
                    break
                if st == 429:
                    ra = max(1, math.ceil(_retry_after(hdrs)))
                    hub.congested_until[tenant] = time.monotonic() + ra
                    raise ApiError(429, "BROKER_CONGESTED", "downstream broker is congested", {"Retry-After": str(ra)})
                if st >= 500 and attempt < 2:
                    await asyncio.sleep(0.1 * (attempt + 1))
                    continue
                if st >= 500:
                    raise ApiError(503, "BROKER_UNAVAILABLE", "downstream broker unavailable", {"Retry-After": "1"})
                break
            try:
                files = await asyncio.get_running_loop().run_in_executor(hub.parse_pool, expand_sources, norm_sources)
            except (FileNotFoundError, OSError) as e:
                raise ApiError(422, "SOURCE_NOT_FOUND", str(e))
            await hub.db(hub.store.create_job, {
                "job_id": new_id, "tenant_id": tenant, "idem_key": idem, "sources": norm_sources, "files": files,
                "max_concurrency": mc, "priority": prio, "now": now_iso()})
            row = await hub.db(hub.store.get_job, new_id)
            hub._enqueue(new_id, prio, row["seq"], tenant)
        return _json(hub.job_view(row), 202)

    async def list_jobs(request: web.Request):
        tenant = _tenant(request)
        status = request.query.get("status") or None
        limit = _int_param(request, "limit", 100, 1, 1000)
        offset = _int_param(request, "offset", 0, 0, 10**12)
        total, rows = await hub.db(hub.store.list_jobs, tenant, status, limit, offset)
        return _json({"tenant_id": tenant, "total": total, "offset": offset, "limit": limit,
                      "items": [hub.job_view(r) for r in rows]})

    async def get_job(request: web.Request):
        jid = request.match_info["job_id"]
        view, _d = await hub._cached_view(_tenant(request), jid, "job")
        if view is None:
            raise ApiError(404, "JOB_NOT_FOUND", f"job {jid} not found")
        return _json(view)

    async def get_summary(request: web.Request):
        jid = request.match_info["job_id"]
        view, _d = await hub._cached_view(_tenant(request), jid, "summary")
        if view is None:
            raise ApiError(404, "JOB_NOT_FOUND", f"job {jid} not found")
        return _json(view)

    async def get_dlq(request: web.Request):
        jid = request.match_info["job_id"]
        await own_job(_tenant(request), jid)
        limit = _int_param(request, "limit", 100, 1, 1000)
        offset = _int_param(request, "offset", 0, 0, 10**12)
        total, items = await hub.db(hub.store.dlq_page, jid, request.query.get("error_code") or None,
                                    request.query.get("stage") or None, limit, offset)
        return _json({"job_id": jid, "total": total, "offset": offset, "limit": limit, "items": items})

    async def post_replay(request: web.Request):
        jid = request.match_info["job_id"]
        tenant = _tenant(request)
        body = await _body_obj(request, allow_empty=True)
        ec, stage = body.get("error_code"), body.get("stage")
        ids, dry, fixes = body.get("dlq_ids"), body.get("dry_run", False), body.get("override_fixes")
        if ec is not None and not isinstance(ec, str):
            raise ApiError(400, "INVALID_BODY", "error_code must be a string")
        if stage is not None and not isinstance(stage, str):
            raise ApiError(400, "INVALID_BODY", "stage must be a string")
        if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
            raise ApiError(400, "INVALID_BODY", "dlq_ids must be a list of strings")
        if not isinstance(dry, bool):
            raise ApiError(400, "INVALID_BODY", "dry_run must be a boolean")
        if fixes is not None and not isinstance(fixes, dict):
            raise ApiError(400, "INVALID_BODY", "override_fixes must be an object")
        await own_job(tenant, jid)
        res = await hub.replay(tenant, jid, ec or None, stage or None, ids, dry, fixes)
        return _json(res)

    async def post_resume(request: web.Request):
        jid = request.match_info["job_id"]
        row = await own_job(_tenant(request), jid)
        if row["status"] == "completed" or jid in hub.running or jid in hub.queued:
            return _json(hub.job_view(row), 200)
        await hub.db(hub.store.set_status, jid, "queued", now_iso(), None)
        hub._enqueue(jid, row["priority"], row["seq"], row["tenant_id"])
        row = await hub.db(hub.store.get_job, jid)
        await hub._cache_invalidate(jid)
        return _json(hub.job_view(row), 202)

    async def metrics(_r):
        comps = await hub.probe_all()
        return _json({
            "queue_depth": len(hub.queued), "queue_capacity": args.queue_capacity,
            "active_jobs": len(hub.running), "completed_jobs": hub.completed_jobs, "failed_jobs": hub.failed_jobs,
            "stages": hub.stages,
            "components": {
                "broker": {"status": comps["broker"], "errors": hub.broker.errors},
                "cache": {"status": comps["cache"], "errors": hub.cache.errors},
                "objectstore": {"status": comps["objectstore"], "errors": hub.objectstore.errors},
            },
            "degraded_mode": any(v != "ok" for v in comps.values()),
        })

    app.router.add_get("/health", health)
    app.router.add_post("/api/v1/jobs", post_job)
    app.router.add_get("/api/v1/jobs", list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", post_replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", post_resume)
    app.router.add_get("/api/v1/metrics", metrics)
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
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    sys.setswitchinterval(0.002)
    app = build_app(args)
    web.run_app(app, host=args.host, port=args.port, print=None, access_log=None, handle_signals=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
