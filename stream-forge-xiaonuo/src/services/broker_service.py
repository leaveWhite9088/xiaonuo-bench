#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""官方只读多进程中间件：队列代理服务（Broker Service）。

特性：
- 独立进程运行，通过 HTTP 提供 topic 级发布/消费/确认/只读查询与统计；
- 支持 Idempotency-Key 去重发布；
- 支持有界队列深度（超限时返回 429 Too Many Requests + Retry-After）；
- 内置管理密钥保护的故障注入控制面（/_admin/fault, /_admin/reset, /_admin/shutdown），
  选手侧绝不持有 admin token。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import random
import sys
import uuid
from typing import Any

from aiohttp import web

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class BrokerState:
    def __init__(self, admin_token: str, default_capacity: int = 5000) -> None:
        self.admin_token = admin_token
        self.default_capacity = max(1, int(default_capacity))
        self.reset()

    def reset(self) -> None:
        self.topics: dict[str, list[dict[str, Any]]] = {}
        self.topic_capacities: dict[str, int] = {}
        self.acked_ids: set[str] = set()
        self.idempotency_map: dict[tuple[str, str], dict[str, Any]] = {}
        self.stats = {
            "published": 0,
            "deduped": 0,
            "consumed": 0,
            "acked": 0,
            "rejected_429": 0,
            "injected_errors": 0,
        }
        self.fault: dict[str, Any] = {
            "mode": "none",
            "delay_ms": 0,
            "fail_rate": 0.0,
            "fail_next": 0,
            "fail_every_n": 0,
            "topic_filter": None,
            "max_queue_depth": None,
        }
        self._fault_req_seq = 0
        self.rng = random.Random(20261129)

    def _capacity_for(self, topic: str) -> int:
        if self.fault.get("max_queue_depth") is not None:
            return int(self.fault["max_queue_depth"])
        return self.topic_capacities.get(topic, self.default_capacity)

    def _unacked_depth(self, topic: str) -> int:
        return sum(1 for m in self.topics.get(topic, []) if not m.get("acked"))

    async def maybe_inject_fault(self, topic: str | None = None, *, is_write: bool = True) -> web.Response | None:
        mode = self.fault.get("mode", "none")
        if mode == "none":
            return None
        tf = self.fault.get("topic_filter")
        if tf and topic and not topic.startswith(tf):
            return None

        delay_ms = int(self.fault.get("delay_ms") or 0)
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
        elif mode in ("503", "429"):
            should_fail = True

        if not should_fail:
            return None

        self.stats["injected_errors"] += 1
        if mode == "429":
            if is_write:
                self.stats["rejected_429"] += 1
            return web.json_response(
                {"error": "queue_full", "message": "broker backpressure active", "retry_after": 1},
                status=429,
                headers={"Retry-After": "1"},
            )
        return web.json_response(
            {"error": "service_unavailable", "message": "broker transient unavailable"},
            status=503,
            headers={"Retry-After": "1"},
        )


def build_app(state: BrokerState, shutdown_event: asyncio.Event) -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)

    def _check_admin(req: web.Request) -> bool:
        return req.headers.get("X-Admin-Token", "") == state.admin_token

    async def health(req: web.Request) -> web.Response:
        if (
            state.fault.get("mode") == "503"
            and not state.fault.get("fail_next")
            and not state.fault.get("fail_rate")
            and not state.fault.get("fail_every_n")
            and not state.fault.get("topic_filter")
        ):
            return web.json_response({"status": "down", "service": "broker"}, status=503)
        return web.json_response(
            {
                "status": "ok",
                "service": "broker",
                "topics": len(state.topics),
                "total_depth": sum(state._unacked_depth(t) for t in state.topics),
            }
        )

    async def publish(req: web.Request) -> web.Response:
        topic = req.match_info["topic"]
        fault_resp = await state.maybe_inject_fault(topic, is_write=True)
        if fault_resp is not None:
            return fault_resp

        try:
            body = await req.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)

        idem_key = (req.headers.get("Idempotency-Key") or "").strip()
        if idem_key:
            cached = state.idempotency_map.get((topic, idem_key))
            if cached is not None:
                state.stats["deduped"] += 1
                return web.json_response(cached, status=200)

        cap = state._capacity_for(topic)
        depth = state._unacked_depth(topic)
        if depth >= cap:
            state.stats["rejected_429"] += 1
            return web.json_response(
                {
                    "error": "queue_full",
                    "topic": topic,
                    "depth": depth,
                    "capacity": cap,
                    "retry_after": 1,
                },
                status=429,
                headers={"Retry-After": "1"},
            )

        msg_id = str(uuid.uuid4())
        rec = {
            "msg_id": msg_id,
            "topic": topic,
            "payload": body.get("payload") if isinstance(body, dict) and "payload" in body else body,
            "created_at": _now_iso(),
            "acked": False,
            "attempts": 0,
        }
        state.topics.setdefault(topic, []).append(rec)
        state.stats["published"] += 1
        resp_body = {"msg_id": msg_id, "topic": topic, "depth": depth + 1}
        if idem_key:
            state.idempotency_map[(topic, idem_key)] = resp_body
        return web.json_response(resp_body, status=201)

    async def consume(req: web.Request) -> web.Response:
        topic = req.match_info["topic"]
        fault_resp = await state.maybe_inject_fault(topic, is_write=False)
        if fault_resp is not None:
            return fault_resp
        try:
            limit = max(1, min(1000, int(req.query.get("limit", "50"))))
        except ValueError:
            return web.json_response({"error": "invalid_limit"}, status=400)

        msgs = state.topics.get(topic, [])
        out = []
        for m in msgs:
            if not m.get("acked"):
                m["attempts"] = int(m.get("attempts", 0)) + 1
                out.append(
                    {
                        "msg_id": m["msg_id"],
                        "topic": topic,
                        "payload": m["payload"],
                        "created_at": m["created_at"],
                        "attempts": m["attempts"],
                    }
                )
                if len(out) >= limit:
                    break
        state.stats["consumed"] += len(out)
        return web.json_response({"topic": topic, "messages": out, "remaining": state._unacked_depth(topic)})

    async def ack(req: web.Request) -> web.Response:
        topic = req.match_info["topic"]
        try:
            body = await req.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        msg_ids = set(body.get("msg_ids") or [])
        acked = 0
        for m in state.topics.get(topic, []):
            if m["msg_id"] in msg_ids and not m.get("acked"):
                m["acked"] = True
                state.acked_ids.add(m["msg_id"])
                acked += 1
        state.stats["acked"] += acked
        return web.json_response({"topic": topic, "acked": acked, "remaining": state._unacked_depth(topic)})

    async def list_messages(req: web.Request) -> web.Response:
        topic = req.match_info["topic"]
        try:
            limit = max(1, min(1000, int(req.query.get("limit", "100"))))
            offset = max(0, int(req.query.get("offset", "0")))
        except ValueError:
            return web.json_response({"error": "invalid_pagination"}, status=400)
        err_code = req.query.get("error_code")
        stage = req.query.get("stage")
        include_acked = req.query.get("include_acked", "true").lower() == "true"

        rows = []
        for m in state.topics.get(topic, []):
            if not include_acked and m.get("acked"):
                continue
            p = m.get("payload")
            if isinstance(p, dict):
                if err_code and p.get("error_code") != err_code:
                    continue
                if stage and p.get("stage") != stage:
                    continue
            elif err_code or stage:
                continue
            rows.append(m)
        page = rows[offset : offset + limit]
        return web.json_response({"topic": topic, "total": len(rows), "offset": offset, "limit": limit, "items": page})

    async def stats(req: web.Request) -> web.Response:
        depths = {t: state._unacked_depth(t) for t in sorted(state.topics)}
        totals = {t: len(state.topics[t]) for t in sorted(state.topics)}
        return web.json_response(
            {
                "service": "broker",
                "default_capacity": state.default_capacity,
                "depths": depths,
                "totals": totals,
                "stats": dict(state.stats),
            }
        )

    async def admin_fault(req: web.Request) -> web.Response:
        if not _check_admin(req):
            return web.json_response({"error": "forbidden"}, status=403)
        body = await req.json()
        for k in ("mode", "delay_ms", "fail_rate", "fail_next", "fail_every_n", "topic_filter", "max_queue_depth"):
            if k in body:
                state.fault[k] = body[k]
        if any(k in body for k in ("mode", "fail_every_n", "fail_next")):
            state._fault_req_seq = 0
        if "topic_capacity" in body and isinstance(body["topic_capacity"], dict):
            for t, cap in body["topic_capacity"].items():
                state.topic_capacities[str(t)] = int(cap)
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
    app.router.add_post("/topics/{topic}/publish", publish)
    app.router.add_post("/topics/{topic}/consume", consume)
    app.router.add_post("/topics/{topic}/ack", ack)
    app.router.add_get("/topics/{topic}/messages", list_messages)
    app.router.add_post("/_admin/fault", admin_fault)
    app.router.add_post("/_admin/reset", admin_reset)
    app.router.add_post("/_admin/shutdown", admin_shutdown)
    return app


async def _run_server(host: str, port: int, admin_token: str, default_capacity: int) -> None:
    shutdown_event = asyncio.Event()
    state = BrokerState(admin_token=admin_token, default_capacity=default_capacity)
    app = build_app(state, shutdown_event)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    print(f"BROKER_READY http://{host}:{port}", flush=True)
    try:
        await shutdown_event.wait()
    finally:
        await runner.cleanup()


def main() -> int:
    ap = argparse.ArgumentParser(description="StreamForge Official Broker Service")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--admin-token", required=True)
    ap.add_argument("--default-capacity", type=int, default=5000)
    args = ap.parse_args()
    try:
        asyncio.run(_run_server(args.host, args.port, args.admin_token, args.default_capacity))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
