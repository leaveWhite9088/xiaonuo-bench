#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""官方只读多进程中间件：缓存服务（Cache Service）。

特性：
- 独立进程运行，通过 HTTP 提供 KV + TTL 读写；
- 内置管理密钥保护的故障注入控制面（支持 503、慢响应/超时挂起、抖动失效率），
  用于验证选手服务端在缓存故障时的平滑降级与恢复后的自动自愈。
"""
from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time
from typing import Any

from aiohttp import web

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


class CacheState:
    def __init__(self, admin_token: str) -> None:
        self.admin_token = admin_token
        self.reset()

    def reset(self) -> None:
        self.store: dict[str, tuple[Any, float]] = {}
        self.stats = {
            "gets": 0,
            "hits": 0,
            "misses": 0,
            "puts": 0,
            "deletes": 0,
            "injected_errors": 0,
        }
        self.fault: dict[str, Any] = {
            "mode": "none",
            "delay_ms": 0,
            "fail_rate": 0.0,
            "fail_next": 0,
            "fail_every_n": 0,
        }
        self._fault_req_seq = 0
        self.rng = random.Random(20261130)

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [k for k, (_, exp) in self.store.items() if exp <= now]
        for k in expired:
            del self.store[k]

    async def maybe_inject_fault(self) -> web.Response | None:
        mode = self.fault.get("mode", "none")
        if mode == "none":
            return None
        delay_ms = int(self.fault.get("delay_ms") or 0)
        if mode == "timeout":
            await asyncio.sleep(max(delay_ms, 5000) / 1000.0)
            self.stats["injected_errors"] += 1
            return web.json_response({"error": "cache_timeout"}, status=504)
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000.0)
        if mode == "latency":
            return None

        should_fail = False
        fail_every_n = int(self.fault.get("fail_every_n") or 0)
        if int(self.fault.get("fail_next") or 0) > 0:
            self.fault["fail_next"] = int(self.fault["fail_next"]) - 1
            if self.fault["fail_next"] == 0 and float(self.fault.get("fail_rate") or 0.0) <= 0.0 and fail_every_n <= 0:
                self.fault["mode"] = "none"
            should_fail = True
        elif fail_every_n > 0:
            self._fault_req_seq += 1
            if self._fault_req_seq % fail_every_n == 0:
                should_fail = True
        elif float(self.fault.get("fail_rate") or 0.0) > 0.0:
            if self.rng.random() < float(self.fault["fail_rate"]):
                should_fail = True
        elif mode == "503":
            should_fail = True

        if should_fail:
            self.stats["injected_errors"] += 1
            return web.json_response({"error": "cache_unavailable"}, status=503)
        return None


def build_app(state: CacheState, shutdown_event: asyncio.Event) -> web.Application:
    app = web.Application(client_max_size=8 * 1024 * 1024)

    def _check_admin(req: web.Request) -> bool:
        return req.headers.get("X-Admin-Token", "") == state.admin_token

    async def health(req: web.Request) -> web.Response:
        mode = state.fault.get("mode", "none")
        if mode == "timeout":
            await asyncio.sleep(max(int(state.fault.get("delay_ms") or 5000), 3000) / 1000.0)
            return web.json_response({"status": "down", "service": "cache"}, status=504)
        if (
            mode == "503"
            and not state.fault.get("fail_next")
            and not state.fault.get("fail_rate")
            and not state.fault.get("fail_every_n")
        ):
            return web.json_response({"status": "down", "service": "cache"}, status=503)
        state._evict_expired()
        return web.json_response({"status": "ok", "service": "cache", "keys": len(state.store)})

    async def get_kv(req: web.Request) -> web.Response:
        fault_resp = await state.maybe_inject_fault()
        if fault_resp is not None:
            return fault_resp
        key = req.match_info["key"]
        state.stats["gets"] += 1
        item = state.store.get(key)
        now = time.monotonic()
        if item is None or item[1] <= now:
            if item is not None:
                del state.store[key]
            state.stats["misses"] += 1
            return web.json_response({"error": "not_found", "key": key}, status=404)
        state.stats["hits"] += 1
        return web.json_response({"key": key, "value": item[0], "ttl_remaining": round(item[1] - now, 2)})

    async def put_kv(req: web.Request) -> web.Response:
        fault_resp = await state.maybe_inject_fault()
        if fault_resp is not None:
            return fault_resp
        key = req.match_info["key"]
        try:
            body = await req.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        ttl_sec = float(body.get("ttl_sec", 60.0)) if isinstance(body, dict) else 60.0
        ttl_sec = max(1.0, min(86400.0, ttl_sec))
        val = body.get("value") if isinstance(body, dict) and "value" in body else body
        state.store[key] = (val, time.monotonic() + ttl_sec)
        state.stats["puts"] += 1
        return web.json_response({"ok": True, "key": key, "ttl_sec": ttl_sec})

    async def delete_kv(req: web.Request) -> web.Response:
        fault_resp = await state.maybe_inject_fault()
        if fault_resp is not None:
            return fault_resp
        key = req.match_info["key"]
        existed = key in state.store
        state.store.pop(key, None)
        state.stats["deletes"] += 1
        return web.json_response({"ok": True, "deleted": existed})

    async def stats(req: web.Request) -> web.Response:
        state._evict_expired()
        return web.json_response({"service": "cache", "keys": len(state.store), "stats": dict(state.stats)})

    async def admin_fault(req: web.Request) -> web.Response:
        if not _check_admin(req):
            return web.json_response({"error": "forbidden"}, status=403)
        body = await req.json()
        for k in ("mode", "delay_ms", "fail_rate", "fail_next", "fail_every_n"):
            if k in body:
                state.fault[k] = body[k]
        if any(k in body for k in ("mode", "fail_every_n", "fail_next")):
            state._fault_req_seq = 0
        return web.json_response({"ok": True, "fault": state.fault})

    async def admin_reset(req: web.Request) -> web.Response:
        if not _check_admin(req):
            return web.json_response({"error": "forbidden"}, status=403)
        state.reset()
        return web.json_response({"ok": True})

    async def admin_shutdown(req: web.Request) -> web.Response:
        if not _check_admin(req):
            return web.json_response({"error": "forbidden"}, status=403)
        shutdown_event.set()
        return web.json_response({"ok": True})

    app.router.add_get("/health", health)
    app.router.add_get("/stats", stats)
    app.router.add_get("/kv/{key:.+}", get_kv)
    app.router.add_put("/kv/{key:.+}", put_kv)
    app.router.add_delete("/kv/{key:.+}", delete_kv)
    app.router.add_post("/_admin/fault", admin_fault)
    app.router.add_post("/_admin/reset", admin_reset)
    app.router.add_post("/_admin/shutdown", admin_shutdown)
    return app


async def _run_server(host: str, port: int, admin_token: str) -> None:
    shutdown_event = asyncio.Event()
    state = CacheState(admin_token=admin_token)
    app = build_app(state, shutdown_event)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    print(f"CACHE_READY http://{host}:{port}", flush=True)
    try:
        await shutdown_event.wait()
    finally:
        await runner.cleanup()


def main() -> int:
    ap = argparse.ArgumentParser(description="StreamForge Official Cache Service")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--admin-token", required=True)
    args = ap.parse_args()
    try:
        asyncio.run(_run_server(args.host, args.port, args.admin_token))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
