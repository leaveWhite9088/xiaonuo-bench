# -*- coding: utf-8 -*-
"""OmniSync HTTP 服务入口（omnisync/app.py）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import urllib.parse
from typing import Any

from omnisync.engine import APIError, SyncEngine
from omnisync.utils import utc_now


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并返回挂载完整 OmniSync 路由的 HTTP 服务实例。"""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    engine = SyncEngine(db_path=db_path, gateway_url=gateway_url, role=effective_role)

    class OmniSyncHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            n = int(raw_len)
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as e:
                raise APIError(400, f"非法 JSON 请求体: {e}") from e
            if not isinstance(data, dict):
                raise APIError(400, "请求体必须为 JSON 对象")
            return data

        def _now(self):
            mock_now = self.headers.get("X-Mock-Now")
            try:
                return utc_now(mock_now)
            except Exception as e:
                raise APIError(400, f"非法 X-Mock-Now 时间格式: {mock_now}") from e

        def _dispatch(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}

            try:
                now = self._now()

                if method == "GET" and path == "/api/health":
                    self._send_json(200, {"code": 0, "data": engine.health()})
                    return

                if method == "GET" and path == "/api/config":
                    self._send_json(200, {"code": 0, "data": engine.get_config()})
                    return

                if method == "PUT" and path == "/api/config":
                    data = engine.update_config(self._read_json())
                    self._send_json(200, {"code": 0, "data": data})
                    return

                if method == "GET" and path == "/api/store-groups":
                    self._send_json(200, {"code": 0, "data": engine.list_store_groups()})
                    return

                if method == "POST" and path == "/api/store-groups":
                    data = engine.create_store_group(self._read_json(), now)
                    self._send_json(201, {"code": 0, "data": data})
                    return

                if method == "PATCH" and path.startswith("/api/store-groups/"):
                    store_code = urllib.parse.unquote(path[len("/api/store-groups/") :])
                    data = engine.patch_store_group(store_code, self._read_json(), now)
                    self._send_json(200, {"code": 0, "data": data})
                    return

                if method == "GET" and path == "/api/write-allowlist":
                    self._send_json(200, {"code": 0, "data": engine.get_write_allowlist()})
                    return

                if method == "PUT" and path == "/api/write-allowlist":
                    data = engine.put_write_allowlist(self._read_json(), now)
                    self._send_json(200, {"code": 0, "data": data})
                    return

                if method == "GET" and path == "/api/overview":
                    self._send_json(200, {"code": 0, "data": engine.get_overview()})
                    return

                if method == "POST" and path == "/api/overview/attention/ack":
                    data = engine.ack_attention(self._read_json(), now)
                    self._send_json(200, {"code": 0, "data": data})
                    return

                if method == "GET" and path == "/api/tasks":
                    self._send_json(200, {"code": 0, "data": engine.list_tasks(qs)})
                    return

                if method == "GET" and path.startswith("/api/tasks/") and path.endswith("/items"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") : -len("/items")])
                    self._send_json(200, {"code": 0, "data": engine.list_task_items(task_id)})
                    return

                if method == "POST" and path.startswith("/api/tasks/") and path.endswith("/retry"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") : -len("/retry")])
                    data = engine.retry_task_api(task_id, now)
                    self._send_json(200, {"code": 0, "data": data})
                    return

                if method == "GET" and path == "/api/write-ledger":
                    self._send_json(200, {"code": 0, "data": engine.list_write_ledger()})
                    return

                if method == "POST" and path.startswith("/api/jobs/"):
                    parts = path[len("/api/jobs/") :].split("/")
                    if len(parts) == 2:
                        job_id = urllib.parse.unquote(parts[0])
                        action = parts[1]
                        if action == "run":
                            data = engine.run_job(job_id, self._read_json(), now)
                            self._send_json(200, {"code": 0, "data": data})
                            return
                        if action == "pause":
                            data = engine.pause_job(job_id)
                            self._send_json(200, {"code": 0, "data": data})
                            return
                        if action == "resume":
                            data = engine.resume_job(job_id)
                            self._send_json(200, {"code": 0, "data": data})
                            return

                self._send_json(404, {"code": 404, "error": f"路由不存在: {method} {path}"})
            except APIError as e:
                self._send_json(e.status, {"code": e.status, "error": e.message})
            except Exception as e:
                self._send_json(500, {"code": 500, "error": f"内部错误: {e}"})

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

    srv = ThreadingHTTPServer((host, port), OmniSyncHandler)
    srv.daemon_threads = True
    srv.engine = engine  # type: ignore[attr-defined]
    return srv


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "htt<REDACTED_PATH>"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(
        f"OmniSync backend listening on htt<REDACTED_PATH> (role={args.role})",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
