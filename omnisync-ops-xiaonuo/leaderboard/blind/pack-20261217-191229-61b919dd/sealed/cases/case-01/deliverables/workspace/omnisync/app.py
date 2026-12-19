# -*- coding: utf-8 -*-
"""OmniSync HTTP 服务入口（仅使用 Python 标准库）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import urllib.parse
from typing import Any

from gateway_sdk import GatewayError
from omnisync.service import OmniSyncService, ServiceError


def create_server(
    host: str,
    port: int,
    *,
    db_path: str,
    gateway_url: str,
    role: str = "prod",
) -> tuple[ThreadingHTTPServer, OmniSyncService]:
    svc = OmniSyncService(db_path=db_path, gateway_url=gateway_url, role=role)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            try:
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
            except Exception as e:
                raise ServiceError(400, f"无效 JSON 请求体: {e}") from e

        def _mock_now(self) -> str | None:
            val = self.headers.get("X-Mock-Now")
            return val.strip() if val else None

        def _handle(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
            mock_now = self._mock_now()

            try:
                # 1. Health
                if method == "GET" and path == "/api/health":
                    self._send_json(200, {"code": 0, "data": svc.health()})
                    return

                # 2. Config
                if method == "GET" and path == "/api/config":
                    self._send_json(200, {"code": 0, "data": svc.get_config()})
                    return
                if method == "PUT" and path == "/api/config":
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": svc.update_config(body)})
                    return

                # 3. Store groups
                if method == "GET" and path == "/api/store-groups":
                    self._send_json(200, {"code": 0, "data": svc.list_store_groups()})
                    return
                if method == "POST" and path == "/api/store-groups":
                    body = self._read_json()
                    self._send_json(201, {"code": 0, "data": svc.create_store_group(body, mock_now=mock_now)})
                    return
                if method == "PATCH" and path.startswith("/api/store-groups/"):
                    store_code = urllib.parse.unquote(path[len("/api/store-groups/") :])
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": svc.patch_store_group(store_code, body)})
                    return

                # 4. Write allowlist
                if method == "GET" and path == "/api/write-allowlist":
                    self._send_json(200, {"code": 0, "data": svc.get_write_allowlist()})
                    return
                if method == "PUT" and path == "/api/write-allowlist":
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": svc.put_write_allowlist(body, mock_now=mock_now)})
                    return

                # 5. Overview & Attention
                if method == "GET" and path == "/api/overview":
                    self._send_json(200, {"code": 0, "data": svc.get_overview()})
                    return
                if method == "POST" and path == "/api/overview/attention/ack":
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": svc.ack_attention(body, mock_now=mock_now)})
                    return

                # 6. Tasks
                if method == "GET" and path == "/api/tasks":
                    self._send_json(200, {"code": 0, "data": svc.list_tasks(qs)})
                    return
                if method == "GET" and path.startswith("/api/tasks/") and path.endswith("/items"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") : -len("/items")])
                    self._send_json(200, {"code": 0, "data": svc.get_task_items(task_id)})
                    return
                if method == "POST" and path.startswith("/api/tasks/") and path.endswith("/retry"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") : -len("/retry")])
                    self._send_json(200, {"code": 0, "data": svc.retry_task(task_id, mock_now=mock_now)})
                    return

                # 7. Write ledger
                if method == "GET" and path == "/api/write-ledger":
                    self._send_json(200, {"code": 0, "data": svc.list_write_ledger()})
                    return

                # 8. Jobs
                if method == "POST" and path.startswith("/api/jobs/"):
                    rest = path[len("/api/jobs/") :]
                    parts = rest.split("/")
                    if len(parts) == 2:
                        job_id, action = urllib.parse.unquote(parts[0]), parts[1]
                        if action == "run":
                            body = self._read_json()
                            self._send_json(200, {"code": 0, "data": svc.run_job(job_id, body, mock_now=mock_now)})
                            return
                        if action == "pause":
                            self._send_json(200, {"code": 0, "data": svc.pause_job(job_id)})
                            return
                        if action == "resume":
                            self._send_json(200, {"code": 0, "data": svc.resume_job(job_id)})
                            return

                self._send_json(404, {"code": 404, "error": f"路由不存在: {method} {path}"})
            except ServiceError as e:
                self._send_json(e.status, {"code": e.status, "error": e.message})
            except GatewayError as e:
                self._send_json(502, {"code": 502, "error": f"网关调用失败({e.status}): {e.message}"})
            except Exception as e:
                self._send_json(500, {"code": 500, "error": f"内部错误: {e}"})

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_PATCH(self) -> None:
            self._handle("PATCH")

    srv = ThreadingHTTPServer((host, port), Handler)
    return srv, svc


def main() -> int:
    parser = argparse.ArgumentParser(description="OmniSync 后端服务")
    parser.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    parser.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "http://127.0.0.1:18080"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = parser.parse_args()

    srv, svc = create_server(args.host, args.port, db_path=args.db, gateway_url=args.gateway, role=args.role)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        svc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
