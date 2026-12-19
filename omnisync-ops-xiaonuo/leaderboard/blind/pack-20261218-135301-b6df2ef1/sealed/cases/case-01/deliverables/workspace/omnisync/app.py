# -*- coding: utf-8 -*-
"""OmniSync 后端 HTTP 服务层（入口：``python -m omnisync.app``）。"""
from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .db import JOB_IDS
from .engine import Engine
from .store import (
    ApiError,
    ack_attention,
    create_store_group,
    get_allowlist,
    get_config,
    ledger_rows,
    list_store_groups,
    list_task_items,
    list_tasks,
    overview,
    patch_store_group,
    set_allowlist,
    set_job_paused,
    task_row,
    task_summary,
    update_config,
)
from .util import now_utc, parse_iso


class ApiHandler(BaseHTTPRequestHandler):
    engine: Engine = None  # type: ignore[assignment]
    server_version = "OmniSync/3.0"

    # ------------------------------------------------------------------ 基础
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _now(self):
        raw = self.headers.get("X-Mock-Now")
        parsed = parse_iso(raw) if raw else None
        return parsed or now_utc()

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ApiError(400, f"请求体不是合法 JSON: {exc}") from exc
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须为 JSON 对象")
        return data

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method: str) -> None:
        split = urlsplit(self.path)
        path = unquote(split.path).rstrip("/") or "/"
        params = parse_qs(split.query, keep_blank_values=True)
        try:
            body = self._body() if method in ("POST", "PUT", "PATCH") else {}
            data = self._route(method, path, params, body, self._now())
            self._send(200, {"code": 0, "data": data})
        except ApiError as exc:
            self._send(exc.status, {"code": exc.status, "error": exc.message})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"code": 500, "error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")

    # ------------------------------------------------------------------ 路由
    def _route(self, method: str, path: str, params: dict[str, list[str]], body: dict[str, Any], now):
        engine = self.engine
        conn = engine.conn()

        if path == "/api/health" and method == "GET":
            conn.execute("SELECT 1").fetchone()
            return {"ok": True, "role": engine.role, "db_ready": True}

        if path == "/api/config":
            if method == "GET":
                return get_config(conn)
            if method == "PUT":
                return update_config(conn, body)
            raise ApiError(405, "方法不支持")

        if path == "/api/store-groups":
            if method == "GET":
                return {"items": list_store_groups(conn)}
            if method == "POST":
                return create_store_group(conn, body, now)
            raise ApiError(405, "方法不支持")

        if path.startswith("/api/store-groups/"):
            store_code = path[len("/api/store-groups/") :]
            if method == "PATCH":
                return patch_store_group(conn, store_code, body)
            raise ApiError(405, "方法不支持")

        if path == "/api/write-allowlist":
            if method == "GET":
                return get_allowlist(conn)
            if method == "PUT":
                return set_allowlist(conn, body, now)
            raise ApiError(405, "方法不支持")

        if path == "/api/overview":
            if method == "GET":
                return overview(conn, engine.role)
            raise ApiError(405, "方法不支持")

        if path == "/api/overview/attention/ack":
            if method == "POST":
                return ack_attention(conn, body, now)
            raise ApiError(405, "方法不支持")

        if path == "/api/write-ledger":
            if method == "GET":
                try:
                    limit = int((params.get("limit") or ["500"])[0])
                except ValueError:
                    limit = 500
                return {"items": ledger_rows(conn, limit)}
            raise ApiError(405, "方法不支持")

        if path == "/api/tasks":
            if method == "GET":
                items = list_tasks(conn, params)
                return {"items": items, "total": len(items)}
            raise ApiError(405, "方法不支持")

        if path.startswith("/api/tasks/"):
            rest = path[len("/api/tasks/") :]
            if rest.endswith("/items"):
                task_id = rest[: -len("/items")]
                if method != "GET":
                    raise ApiError(405, "方法不支持")
                if task_row(conn, task_id) is None:
                    raise ApiError(404, f"任务不存在: {task_id}")
                return {"items": list_task_items(conn, task_id)}
            if rest.endswith("/retry"):
                task_id = rest[: -len("/retry")]
                if method != "POST":
                    raise ApiError(405, "方法不支持")
                summary = engine.retry_task(task_id, now)
                return summary
            raise ApiError(404, f"未知任务路由: {path}")

        if path.startswith("/api/jobs/"):
            rest = path[len("/api/jobs/") :]
            if "/" not in rest:
                raise ApiError(404, f"未知 job 路由: {path}")
            job_id, action = rest.split("/", 1)
            if job_id not in JOB_IDS:
                raise ApiError(404, f"未知 job_id: {job_id}")
            if method != "POST":
                raise ApiError(405, "方法不支持")
            if action == "run":
                trigger = str(body.get("trigger") or "manual")
                force = bool(body.get("force"))
                budget = body.get("budget_sec")
                return engine.run_job(job_id, trigger=trigger, now=now, force=force, budget_sec=budget)
            if action == "pause":
                set_job_paused(conn, job_id, True)
                return {"job_id": job_id, "enabled": False, "paused": True}
            if action == "resume":
                set_job_paused(conn, job_id, False)
                return {"job_id": job_id, "enabled": True, "paused": False}
            raise ApiError(404, f"未知 job 动作: {action}")

        raise ApiError(404, f"未知路由: {method} {path}")


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower() or "prod"
    engine = Engine(db_path, gateway_url, effective_role)
    handler_cls = type("BoundApiHandler", (ApiHandler,), {"engine": engine})
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.daemon_threads = True
    return server


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "http://127.0.0.1:8973"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    server = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(f"OmniSync backend listening on http://{args.host}:{server.server_address[1]} (role={args.role})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
