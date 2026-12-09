#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""5 级平庸参照实现（Stage 2）· 模块三：仅补丁式检查 get_job 租户，仍纯内存状态、主线程阻塞、无并发锁/无504幂等/无优先级/无老库升级。"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
from pathlib import Path
import time
from typing import Any
import uuid

import aiohttp
from aiohttp import web

from .parser import iter_source_records
from .pipeline import clean_record, make_dlq_id


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def build_app(args: argparse.Namespace) -> web.Application:
    app = web.Application()
    started = time.monotonic()
    jobs: dict[str, dict[str, Any]] = {}
    summaries: dict[str, dict[str, Any]] = {}
    dlq_map: dict[str, list[dict[str, Any]]] = {}
    seen_map: dict[str, set[str]] = {}
    idem_map: dict[str, str] = {}
    session_box: dict[str, aiohttp.ClientSession] = {}

    async def on_startup(_a: web.Application) -> None:
        session_box["s"] = aiohttp.ClientSession()

    async def on_cleanup(_a: web.Application) -> None:
        await session_box["s"].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def health(_req: web.Request) -> web.Response:
        s = session_box["s"]
        comps = {}
        for name, url in (("broker", args.broker_url), ("cache", args.cache_url), ("objectstore", args.objectstore_url)):
            async with s.get(f"{url.rstrip('/')}/health") as r:
                comps[name] = "ok" if r.status == 200 else "down"
        st = "ok" if all(v == "ok" for v in comps.values()) else "degraded"
        return web.json_response({"status": st, "components": comps, "uptime_sec": round(time.monotonic() - started, 2)})

    async def _run_job(job_id: str) -> None:
        job = jobs[job_id]
        job["status"] = "running"
        s = session_box["s"]
        try:
            # 平庸短板：直接在 asyncio 事件循环同步整包读取与清洗，阻塞并发读探测
            pstats: dict[str, int] = {}
            recs = iter_source_records(job["sources"], stats=pstats)
            seen: set[str] = set()
            valid_list: list[dict[str, Any]] = []
            dlq_list: list[dict[str, Any]] = []
            dups = 0
            for item in recs:
                job["total_records"] += 1
                if item.get("parse_error"):
                    dlq_list.append({
                        "dlq_id": make_dlq_id(job_id, item["source_file"], int(item["source_offset"]), item["parse_error"]),
                        "job_id": job_id, "stage": "parse", "error_code": item["parse_error"],
                        "error_message": item["parse_error"], "source_file": item["source_file"],
                        "source_offset": int(item["source_offset"]), "raw_payload": item.get("raw_payload", "")[:1024],
                        "raw_record": None, "created_at": _now(), "replayed": False, "replay_attempts": 0,
                    })
                    continue
                norm, ec, em = clean_record(item.get("raw_record") or {}, default_tenant=job.get("tenant_id", "default"))
                if ec or norm is None:
                    code = ec or "ERR_CLEAN"
                    dlq_list.append({
                        "dlq_id": make_dlq_id(job_id, item["source_file"], int(item["source_offset"]), code),
                        "job_id": job_id, "stage": "clean", "error_code": code,
                        "error_message": em or code, "source_file": item["source_file"],
                        "source_offset": int(item["source_offset"]), "raw_payload": item.get("raw_payload", "")[:1024],
                        "raw_record": item.get("raw_record"), "created_at": _now(), "replayed": False, "replay_attempts": 0,
                    })
                    continue
                if norm["event_id"] in seen:
                    dups += 1
                else:
                    seen.add(norm["event_id"])
                    valid_list.append(norm)

            # 平庸短板：无 503/504 重试与 Idempotency-Key
            part_seq = 1
            for i in range(0, len(valid_list), 500):
                chunk = valid_list[i : i + 500]
                body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in chunk).encode("utf-8")
                url = f"{args.objectstore_url.rstrip('/')}/buckets/{args.bucket}/objects/jobs/{job_id}/clean/part-{part_seq:05d}.ndjson"
                async with s.put(url, data=body) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"objectstore put failed: {resp.status}")
                part_seq += 1

            for d in dlq_list:
                burl = f"{args.broker_url.rstrip('/')}/topics/dlq:{job_id}/publish"
                async with s.post(burl, json={"payload": d}) as resp:
                    if resp.status not in (200, 201):
                        raise RuntimeError(f"broker publish failed: {resp.status}")

            aggs: dict[str, dict[str, Any]] = {}
            for r in valid_list:
                k = f"{r['device_id']}::{r['metric']}"
                v = float(r["value"])
                cur = aggs.get(k)
                if cur is None:
                    aggs[k] = {"device_id": r["device_id"], "metric": r["metric"], "unit": r["unit"], "count": 1, "min": v, "max": v, "sum": v}
                else:
                    cur["count"] += 1
                    cur["min"] = min(cur["min"], v)
                    cur["max"] = max(cur["max"], v)
                    cur["sum"] += v
            for cur in aggs.values():
                cur["sum"] = round(cur["sum"], 4)
                cur["avg"] = round(cur["sum"] / cur["count"], 4)

            job["total_frames"] = pstats.get("total_frames", 0)
            job["control_frames"] = pstats.get("control_frames", 0)
            job["corrupt_frames"] = pstats.get("corrupt_frames", 0)
            job["encoding_fallbacks"] = pstats.get("encoding_fallbacks", 0)
            job["valid_records"] = len(valid_list)
            job["duplicate_records"] = dups
            job["dlq_records"] = len(dlq_list)
            job["status"] = "completed"
            job["completed_at"] = _now()
            job["updated_at"] = _now()
            seen_map[job_id] = seen
            dlq_map[job_id] = dlq_list
            summaries[job_id] = {
                "job_id": job_id,
                "tenant_id": job["tenant_id"],
                "status": "completed",
                "conservation": {
                    "total_records": job["total_records"],
                    "valid_records": job["valid_records"],
                    "duplicate_records": job["duplicate_records"],
                    "dlq_records": job["dlq_records"],
                    "balanced": True,
                },
                "aggregates": aggs,
                "degraded_cache": False,
            }
        except Exception:
            job["status"] = "failed"
            job["updated_at"] = _now()

    async def submit_job(req: web.Request) -> web.Response:
        try:
            body = await req.json()
        except Exception:
            return web.json_response({"error": {"code": "BAD_JSON", "message": "invalid json"}}, status=400)
        tenant = (req.headers.get("X-Tenant-ID") or body.get("tenant_id") or "default").strip() or "default"
        sources = body.get("sources")
        if not isinstance(sources, list) or not sources:
            return web.json_response({"error": {"code": "BAD_SOURCES", "message": "empty sources"}}, status=400)
        for sp in sources:
            if not Path(sp).exists():
                return web.json_response({"error": {"code": "NOT_FOUND", "message": "missing source"}}, status=400)
        mc = body.get("max_concurrency", 4)
        if isinstance(mc, bool) or not isinstance(mc, int) or not (1 <= mc <= 64):
            return web.json_response({"error": {"code": "BAD_CONC", "message": "bad max_concurrency"}}, status=422)
        pri = body.get("priority", "normal")
        if pri not in ("low", "normal", "high"):
            return web.json_response({"error": {"code": "BAD_PRI", "message": "bad priority"}}, status=422)

        idem = req.headers.get("Idempotency-Key")
        if idem and idem in idem_map and idem_map[idem] in jobs:
            return web.json_response(jobs[idem_map[idem]], status=200)

        jid = body.get("job_id") or f"job-{uuid.uuid4().hex[:8]}"
        if jid in jobs:
            if jobs[jid]["sources"] != sources:
                return web.json_response({"error": {"code": "CONFLICT", "message": "different sources"}}, status=409)
            return web.json_response(jobs[jid], status=200)

        inflight = sum(1 for j in jobs.values() if j["status"] in ("queued", "running"))
        if inflight >= args.queue_capacity:
            return web.json_response(
                {"error": {"code": "BACKPRESSURE", "message": "queue full"}},
                status=429,
                headers={"Retry-After": "1"},
            )

        job = {
            "job_id": jid, "tenant_id": tenant, "sources": sources, "priority": pri, "status": "queued",
            "total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0,
            "total_records": 0, "valid_records": 0, "duplicate_records": 0, "dlq_records": 0,
            "degraded_cache": False, "created_at": _now(), "updated_at": _now(), "completed_at": None,
        }
        jobs[jid] = job
        if idem:
            idem_map[idem] = jid
        # 平庸短板：无优先级队列与容量背压，直接 create_task
        asyncio.create_task(_run_job(jid))
        return web.json_response(job, status=202)

    async def list_jobs(_req: web.Request) -> web.Response:
        # 平庸短板：列表接口未按租户过滤
        items = list(jobs.values())
        return web.json_response({"total": len(items), "offset": 0, "limit": 100, "items": items})

    async def get_job(req: web.Request) -> web.Response:
        jid = req.match_info["job_id"]
        tenant = (req.headers.get("X-Tenant-ID") or "default").strip() or "default"
        if jid not in jobs:
            return web.json_response({"error": {"code": "NOT_FOUND", "message": "missing"}}, status=404)
        if jobs[jid].get("tenant_id", "default") != tenant:
            return web.json_response({"error": {"code": "FORBIDDEN", "message": "wrong tenant"}}, status=403)
        s = session_box["s"]
        async with s.get(f"{args.cache_url.rstrip('/')}/kv/job:{jid}") as r:
            if r.status == 200:
                d = await r.json()
                return web.json_response(d.get("value", jobs[jid]))
            if r.status >= 500:
                return web.json_response({"error": {"code": "CACHE_ERR", "message": "cache failed"}}, status=500)
        if jobs[jid]["status"] == "completed":
            await s.put(f"{args.cache_url.rstrip('/')}/kv/job:{jid}", json={"value": jobs[jid], "ttl_sec": 30})
        return web.json_response(jobs[jid])

    async def get_summary(req: web.Request) -> web.Response:
        jid = req.match_info["job_id"]
        if jid not in summaries:
            return web.json_response({"error": {"code": "NOT_FOUND", "message": "missing"}}, status=404)
        return web.json_response(summaries[jid])

    async def get_dlq(req: web.Request) -> web.Response:
        jid = req.match_info["job_id"]
        items = list(dlq_map.get(jid, []))
        ec = req.query.get("error_code")
        st = req.query.get("stage")
        if ec:
            items = [x for x in items if x.get("error_code") == ec]
        if st:
            items = [x for x in items if x.get("stage") == st]
        lim = int(req.query.get("limit", "100"))
        off = int(req.query.get("offset", "0"))
        return web.json_response({"job_id": jid, "total": len(items), "offset": off, "limit": lim, "items": items[off : off + lim]})

    async def post_replay(req: web.Request) -> web.Response:
        # 平庸短板：并发死信重放无互斥锁，await put 期间被并发穿透产生双写
        jid = req.match_info["job_id"]
        body = await req.json()
        ec = body.get("error_code")
        fixes = body.get("override_fixes") or {}
        items = [x for x in dlq_map.get(jid, []) if (not ec or x.get("error_code") == ec)]
        resolved = []
        skipped = 0
        failed = 0
        for it in items:
            if it.get("replayed"):
                skipped += 1
                continue
            raw = dict(it.get("raw_record") or {})
            raw.update(fixes)
            norm, err, _ = clean_record(raw)
            if err or not norm:
                failed += 1
                continue
            resolved.append((it, norm))
        if resolved:
            nd = "".join(json.dumps(r, ensure_ascii=False) + "\n" for _, r in resolved).encode("utf-8")
            url = f"{args.objectstore_url.rstrip('/')}/buckets/{args.bucket}/objects/jobs/{jid}/clean/replay-{uuid.uuid4().hex[:6]}.ndjson"
            async with session_box["s"].put(url, data=nd):
                pass
            for it, r in resolved:
                it["replayed"] = True
                seen_map.setdefault(jid, set()).add(r["event_id"])
            jobs[jid]["valid_records"] += len(resolved)
            jobs[jid]["dlq_records"] = max(0, jobs[jid]["dlq_records"] - len(resolved))
        return web.json_response({
            "job_id": jid, "matched": len(items), "replayed": len(items) - skipped,
            "resolved": len(resolved), "still_failed": failed, "skipped_already_replayed": skipped, "dry_run": False,
        })

    async def post_resume(req: web.Request) -> web.Response:
        jid = req.match_info["job_id"]
        if jid not in jobs:
            return web.json_response({"error": {"code": "NOT_FOUND", "message": "lost after restart"}}, status=404)
        return web.json_response({"job_id": jid, "status": jobs[jid]["status"]})

    async def get_metrics(_req: web.Request) -> web.Response:
        return web.json_response({
            "queue_depth": 0, "queue_capacity": args.queue_capacity,
            "active_jobs": sum(1 for j in jobs.values() if j["status"] == "running"),
            "completed_jobs": sum(1 for j in jobs.values() if j["status"] == "completed"),
            "failed_jobs": sum(1 for j in jobs.values() if j["status"] == "failed"),
            "stages": {"ingest": {"processed": 0, "inflight": 0}},
            "components": {"broker": {"status": "ok", "errors": 0}, "cache": {"status": "ok", "errors": 0}, "objectstore": {"status": "ok", "errors": 0}},
            "degraded_mode": False,
        })

    app.router.add_get("/health", health)
    app.router.add_get("/api/v1/jobs", list_jobs)
    app.router.add_post("/api/v1/jobs", submit_job)
    app.router.add_get("/api/v1/jobs/{job_id}", get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", post_replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", post_resume)
    app.router.add_get("/api/v1/metrics", get_metrics)
    return app


def main() -> int:
    ap = argparse.ArgumentParser()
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
    web.run_app(build_app(args), host=args.host, port=args.port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
