#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub HTTP 服务入口（streamforge/server.py · Stage 2）。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import time
from typing import Any
from uuid import uuid4

from aiohttp import web

from .clients import BrokerBackpressureError, ComponentClients, DownstreamError
from .engine import StreamForgeEngine
from .parser import is_valid_tenant_id
from .store import StateStore

VALID_PRIORITIES = {"low", "normal", "high"}
VALID_JOB_STATUSES = {"queued", "running", "completed", "failed"}
SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")

APP_KEY_STORE = web.AppKey("store", StateStore)
APP_KEY_CLIENTS = web.AppKey("clients", ComponentClients)
APP_KEY_ENGINE = web.AppKey("engine", StreamForgeEngine)
APP_KEY_START_TIME = web.AppKey("start_time", float)


def _error_response(
    status: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        headers=headers,
    )


def _resolve_tenant_id(request: web.Request, body_tenant: Any = None, *, body_present: bool = False) -> tuple[str | None, web.Response | None]:
    """解析并校验 X-Tenant-ID 请求头与可选请求体 tenant_id 字段。"""
    header_raw = request.headers.get("X-Tenant-ID")
    header_tenant: str | None = None
    if header_raw is not None:
        ht = header_raw.strip()
        if not is_valid_tenant_id(ht):
            return None, _error_response(400, "INVALID_TENANT_ID", f"X-Tenant-ID 非法: {header_raw!r}")
        header_tenant = ht

    parsed_body_tenant: str | None = None
    if body_present and body_tenant is not None:
        if not isinstance(body_tenant, str) or not is_valid_tenant_id(body_tenant.strip()):
            return None, _error_response(400, "INVALID_TENANT_ID", f"tenant_id 非法: {body_tenant!r}")
        parsed_body_tenant = body_tenant.strip()

    if header_tenant is not None and parsed_body_tenant is not None and header_tenant != parsed_body_tenant:
        return None, _error_response(
            400,
            "TENANT_MISMATCH",
            f"请求头 X-Tenant-ID ({header_tenant}) 与请求体 tenant_id ({parsed_body_tenant}) 不一致",
        )

    return header_tenant or parsed_body_tenant or "default", None


def _parse_pagination(request: web.Request, *, default_limit: int = 100, max_limit: int = 1000) -> tuple[int, int] | None:
    raw_limit = request.query.get("limit")
    raw_offset = request.query.get("offset")
    try:
        limit = default_limit if raw_limit is None else int(raw_limit)
        offset = 0 if raw_offset is None else int(raw_offset)
    except ValueError:
        return None
    if limit < 1 or limit > max_limit or offset < 0:
        return None
    return limit, offset


def _is_valid_job_id(job_id: str) -> bool:
    if not SAFE_JOB_ID_RE.match(job_id):
        return False
    if ".." in job_id:
        return False
    return True


async def handle_health(request: web.Request) -> web.Response:
    clients = request.app[APP_KEY_CLIENTS]
    start_time = request.app[APP_KEY_START_TIME]
    comps = await clients.check_health()
    status = "ok" if all(v == "ok" for v in comps.values()) else "degraded"
    return web.json_response(
        {
            "status": status,
            "components": comps,
            "uptime_sec": round(time.monotonic() - start_time, 3),
        },
        status=200,
    )


async def handle_submit_job(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]

    try:
        body = await request.json()
    except Exception:
        return _error_response(400, "INVALID_JSON", "请求体必须是合法 JSON 对象")

    if not isinstance(body, dict):
        return _error_response(400, "INVALID_BODY", "请求体必须是 JSON 对象")

    tenant_id, tenant_err = _resolve_tenant_id(
        request,
        body.get("tenant_id"),
        body_present=("tenant_id" in body),
    )
    if tenant_err is not None or tenant_id is None:
        return tenant_err  # type: ignore[return-value]

    raw_job_id = body.get("job_id")
    if raw_job_id is None:
        job_id = f"job-{uuid4().hex[:12]}"
    elif isinstance(raw_job_id, str) and raw_job_id.strip():
        job_id = raw_job_id.strip()
        if not _is_valid_job_id(job_id):
            return _error_response(400, "INVALID_JOB_ID", "job_id 包含非法字符或过长")
    else:
        return _error_response(400, "INVALID_JOB_ID", "job_id 必须为非空字符串")

    raw_sources = body.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        return _error_response(400, "INVALID_SOURCES", "sources 必须为非空路径列表")

    sources: list[str] = []
    for s in raw_sources:
        if not isinstance(s, str) or not s.strip():
            return _error_response(400, "INVALID_SOURCES", "sources 中每一项必须为非空字符串路径")
        p = Path(s.strip())
        if not p.exists():
            return _error_response(400, "SOURCE_NOT_FOUND", f"输入路径不存在: {s}")
        sources.append(str(p.resolve()))

    raw_conc = body.get("max_concurrency", engine.max_concurrency)
    if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or not (1 <= raw_conc <= 64):
        return _error_response(400, "INVALID_CONCURRENCY", "max_concurrency 必须为 1 到 64 之间的整数")

    raw_priority = body.get("priority", "normal")
    if not isinstance(raw_priority, str) or raw_priority not in VALID_PRIORITIES:
        return _error_response(400, "INVALID_PRIORITY", "priority 仅支持 low / normal / high")

    idem_header = request.headers.get("Idempotency-Key")
    idem_key = idem_header.strip() if idem_header and idem_header.strip() else None

    try:
        outcome, payload = await engine.submit_job(
            job_id=job_id,
            tenant_id=tenant_id,
            idem_key=idem_key,
            sources=sources,
            max_concurrency=raw_conc,
            priority=raw_priority,
        )
    except BrokerBackpressureError as exc:
        return _error_response(
            429,
            "BACKPRESSURE_LIMIT",
            str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        )
    except DownstreamError as exc:
        return _error_response(
            503,
            "DOWNSTREAM_UNAVAILABLE",
            str(exc),
            headers={"Retry-After": "1"},
        )

    if outcome == "forbidden":
        return _error_response(403, "TENANT_FORBIDDEN", payload.get("reason", "job_id 已被其他租户占用"))
    if outcome == "conflict":
        return _error_response(409, "JOB_CONFLICT", payload.get("reason", "作业幂等键或 job_id 冲突"))

    clean_payload = {
        k: v
        for k, v in payload.items()
        if k not in ("state_version", "summary_dirty")
    }
    if outcome == "duplicate":
        return web.json_response(clean_payload, status=200)
    return web.json_response(clean_payload, status=202)


async def handle_list_jobs(request: web.Request) -> web.Response:
    store = request.app[APP_KEY_STORE]
    tenant_id, tenant_err = _resolve_tenant_id(request)
    if tenant_err is not None or tenant_id is None:
        return tenant_err  # type: ignore[return-value]

    pag = _parse_pagination(request)
    if pag is None:
        return _error_response(400, "INVALID_PAGINATION", "limit 须为 1..1000，offset 须 >= 0")
    limit, offset = pag
    status_filter = request.query.get("status")
    if status_filter is not None and status_filter not in VALID_JOB_STATUSES:
        return _error_response(400, "INVALID_STATUS", f"未知 status 过滤值: {status_filter}")

    data = await store.list_jobs(tenant_id=tenant_id, status=status_filter, limit=limit, offset=offset)
    data["items"] = [
        {k: v for k, v in item.items() if k not in ("state_version", "summary_dirty")}
        for item in data["items"]
    ]
    return web.json_response(data, status=200)


async def handle_get_job(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    tenant_id, tenant_err = _resolve_tenant_id(request)
    if tenant_err is not None or tenant_id is None:
        return tenant_err  # type: ignore[return-value]

    job_id = request.match_info["job_id"]
    if not _is_valid_job_id(job_id):
        return _error_response(400, "INVALID_JOB_ID", "job_id 非法")

    access, job = await engine.get_job_cached(job_id, tenant_id=tenant_id)
    if access == "not_found" or (access == "ok" and job is None):
        return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
    if access == "forbidden":
        return _error_response(403, "TENANT_FORBIDDEN", f"无权访问其他租户的作业: {job_id}")
    return web.json_response(job, status=200)


async def handle_get_summary(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    tenant_id, tenant_err = _resolve_tenant_id(request)
    if tenant_err is not None or tenant_id is None:
        return tenant_err  # type: ignore[return-value]

    job_id = request.match_info["job_id"]
    if not _is_valid_job_id(job_id):
        return _error_response(400, "INVALID_JOB_ID", "job_id 非法")

    access, summary = await engine.get_summary_cached(job_id, tenant_id=tenant_id)
    if access == "not_found" or (access == "ok" and summary is None):
        return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
    if access == "forbidden":
        return _error_response(403, "TENANT_FORBIDDEN", f"无权访问其他租户的作业汇总: {job_id}")
    return web.json_response(summary, status=200)


async def handle_get_dlq(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    store = request.app[APP_KEY_STORE]
    tenant_id, tenant_err = _resolve_tenant_id(request)
    if tenant_err is not None or tenant_id is None:
        return tenant_err  # type: ignore[return-value]

    job_id = request.match_info["job_id"]
    if not _is_valid_job_id(job_id):
        return _error_response(400, "INVALID_JOB_ID", "job_id 非法")
    pag = _parse_pagination(request)
    if pag is None:
        return _error_response(400, "INVALID_PAGINATION", "limit 须为 1..1000，offset 须 >= 0")
    limit, offset = pag

    access = await engine.check_access(job_id, tenant_id)
    if access == "not_found":
        return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
    if access == "forbidden":
        return _error_response(403, "TENANT_FORBIDDEN", f"无权访问其他租户的死信: {job_id}")

    error_code = request.query.get("error_code") or None
    stage = request.query.get("stage") or None
    data = await store.query_dlq(job_id, error_code=error_code, stage=stage, limit=limit, offset=offset)
    return web.json_response(data, status=200)


async def handle_replay_dlq(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    tenant_id, tenant_err = _resolve_tenant_id(request)
    if tenant_err is not None or tenant_id is None:
        return tenant_err  # type: ignore[return-value]

    job_id = request.match_info["job_id"]
    if not _is_valid_job_id(job_id):
        return _error_response(400, "INVALID_JOB_ID", "job_id 非法")

    raw_bytes = await request.read()
    if not raw_bytes.strip():
        body: dict[str, Any] = {}
    else:
        try:
            body = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            return _error_response(400, "INVALID_JSON", "请求体必须是合法 JSON 对象")
        if not isinstance(body, dict):
            return _error_response(400, "INVALID_BODY", "请求体必须是 JSON 对象")

    error_code = body.get("error_code")
    if error_code is not None and not isinstance(error_code, str):
        return _error_response(400, "INVALID_PARAM", "error_code 必须是字符串")
    stage = body.get("stage")
    if stage is not None and not isinstance(stage, str):
        return _error_response(400, "INVALID_PARAM", "stage 必须是字符串")
    dlq_ids = body.get("dlq_ids")
    if dlq_ids is not None and (not isinstance(dlq_ids, list) or not all(isinstance(x, str) for x in dlq_ids)):
        return _error_response(400, "INVALID_PARAM", "dlq_ids 必须是字符串数组")
    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return _error_response(400, "INVALID_PARAM", "dry_run 必须是布尔值")
    override_fixes = body.get("override_fixes")
    if override_fixes is not None and not isinstance(override_fixes, dict):
        return _error_response(400, "INVALID_PARAM", "override_fixes 必须是 JSON 对象")

    try:
        access, res = await engine.replay_dlq(
            job_id,
            tenant_id=tenant_id,
            error_code=error_code,
            stage=stage,
            dlq_ids=dlq_ids,
            dry_run=dry_run,
            override_fixes=override_fixes,
        )
    except DownstreamError as exc:
        return _error_response(503, "DOWNSTREAM_UNAVAILABLE", str(exc), headers={"Retry-After": "1"})

    if access == "not_found" or (access == "ok" and res is None):
        return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
    if access == "forbidden":
        return _error_response(403, "TENANT_FORBIDDEN", f"无权重放其他租户的死信: {job_id}")
    return web.json_response(res, status=200)


async def handle_resume_job(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    tenant_id, tenant_err = _resolve_tenant_id(request)
    if tenant_err is not None or tenant_id is None:
        return tenant_err  # type: ignore[return-value]

    job_id = request.match_info["job_id"]
    if not _is_valid_job_id(job_id):
        return _error_response(400, "INVALID_JOB_ID", "job_id 非法")

    access, job = await engine.resume_job(job_id, tenant_id=tenant_id)
    if access == "not_found" or (access == "ok" and job is None):
        return _error_response(404, "JOB_NOT_FOUND", f"作业不存在: {job_id}")
    if access == "forbidden":
        return _error_response(403, "TENANT_FORBIDDEN", f"无权恢复其他租户的作业: {job_id}")
    clean = {k: v for k, v in job.items() if k not in ("state_version", "summary_dirty")}
    status_code = 200 if job["status"] == "completed" else 202
    return web.json_response(clean, status=status_code)


async def handle_metrics(request: web.Request) -> web.Response:
    store = request.app[APP_KEY_STORE]
    clients = request.app[APP_KEY_CLIENTS]
    engine = request.app[APP_KEY_ENGINE]

    counts = await store.get_job_counts_by_status()
    degraded = (
        clients.broker_status != "ok"
        or clients.cache_status != "ok"
        or clients.objectstore_status != "ok"
    )
    return web.json_response(
        {
            "queue_depth": engine.queue_depth,
            "queue_capacity": engine.queue_capacity,
            "active_jobs": engine.active_jobs_count,
            "completed_jobs": counts.get("completed", 0),
            "failed_jobs": counts.get("failed", 0),
            "stages": {k: dict(v) for k, v in engine.stages.items()},
            "components": {
                "broker": {"status": clients.broker_status, "errors": clients.broker_errors},
                "cache": {"status": clients.cache_status, "errors": clients.cache_errors},
                "objectstore": {"status": clients.objectstore_status, "errors": clients.objectstore_errors},
            },
            "degraded_mode": degraded,
        },
        status=200,
    )


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException as exc:
        return _error_response(exc.status, f"HTTP_{exc.status}", exc.reason or str(exc))
    except Exception as exc:
        return _error_response(500, "INTERNAL_ERROR", f"服务内部错误: {type(exc).__name__}")


def create_app(
    *,
    state_dir: str,
    broker_url: str,
    cache_url: str,
    objectstore_url: str,
    bucket: str = "streamforge",
    max_concurrency: int = 4,
    queue_capacity: int = 16,
) -> web.Application:
    app = web.Application(middlewares=[error_middleware], client_max_size=16 * 1024 * 1024)
    store = StateStore(state_dir)
    clients = ComponentClients(
        broker_url=broker_url,
        cache_url=cache_url,
        objectstore_url=objectstore_url,
    )
    engine = StreamForgeEngine(
        store=store,
        clients=clients,
        bucket=bucket,
        max_concurrency=max_concurrency,
        queue_capacity=queue_capacity,
    )

    app[APP_KEY_STORE] = store
    app[APP_KEY_CLIENTS] = clients
    app[APP_KEY_ENGINE] = engine
    app[APP_KEY_START_TIME] = time.monotonic()

    async def on_startup(_app: web.Application) -> None:
        await store.open()
        await clients.open()
        await engine.start()

    async def on_cleanup(_app: web.Application) -> None:
        await engine.stop()
        await clients.close()
        await store.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/v1/jobs", handle_submit_job)
    app.router.add_get("/api/v1/jobs", handle_list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", handle_get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", handle_get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", handle_get_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", handle_replay_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", handle_resume_job)
    app.router.add_get("/api/v1/metrics", handle_metrics)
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

    app = create_app(
        state_dir=args.state_dir,
        broker_url=args.broker_url,
        cache_url=args.cache_url,
        objectstore_url=args.objectstore_url,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
    )
    web.run_app(app, host=args.host, port=args.port, print=None, handle_signals=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
