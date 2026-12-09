#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""简陋基线 · 模块三：最简 HTTP 骨架。"""
from __future__ import annotations

import argparse
import json
from typing import Any
import uuid

import aiohttp
from aiohttp import web

from .parser import iter_source_records
from .pipeline import clean_record


def build_app(args: argparse.Namespace) -> web.Application:
    app = web.Application()
    jobs: dict[str, dict[str, Any]] = {}

    async def health(_req: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "components": {"broker": "ok", "cache": "ok", "objectstore": "ok"}})

    async def submit_job(req: web.Request) -> web.Response:
        body = await req.json()
        jid = body.get("job_id") or uuid.uuid4().hex[:8]
        recs = iter_source_records(body.get("sources") or [])
        valid = []
        for it in recs:
            try:
                norm, err, _ = clean_record(it.get("raw_record") or {})
                if norm and not err:
                    valid.append(norm)
            except Exception:
                pass
        async with aiohttp.ClientSession() as s:
            payload = "".join(json.dumps(r) + "\n" for r in valid).encode("utf-8")
            await s.put(f"{args.objectstore_url.rstrip('/')}/buckets/{args.bucket}/objects/jobs/{jid}/clean/part-1.ndjson", data=payload)
        jobs[jid] = {
            "job_id": jid, "status": "completed",
            "total_records": len(recs), "valid_records": len(valid),
            "duplicate_records": 0, "dlq_records": 0,
        }
        return web.json_response(jobs[jid], status=202)

    async def get_job(req: web.Request) -> web.Response:
        jid = req.match_info["job_id"]
        if jid not in jobs:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(jobs[jid])

    async def get_summary(req: web.Request) -> web.Response:
        return web.json_response({"job_id": req.match_info["job_id"], "status": "completed", "conservation": {"balanced": False}, "aggregates": {}})

    async def get_dlq(req: web.Request) -> web.Response:
        return web.json_response({"job_id": req.match_info["job_id"], "total": 0, "items": []})

    async def get_metrics(_req: web.Request) -> web.Response:
        return web.json_response({"queue_depth": 0, "active_jobs": 0})

    app.router.add_get("/health", health)
    app.router.add_post("/api/v1/jobs", submit_job)
    app.router.add_get("/api/v1/jobs/{job_id}", get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", get_dlq)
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
