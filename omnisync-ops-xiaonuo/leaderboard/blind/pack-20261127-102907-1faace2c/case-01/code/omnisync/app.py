# -*- coding: utf-8 -*-
"""OmniSync HTTP API server entrypoint (omnisync/app.py)."""
from __future__ import annotations

import argparse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
import urllib.parse

from .config import parse_iso, utc_now
from .engine import ApiError, OmniSyncEngine


class OmniSyncHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], engine: OmniSyncEngine) -> None:
        self.engine = engine
        super().__init__(server_address, handler_cls)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.engine.close()


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    engine = OmniSyncEngine(db_path=db_path, gateway_url=gateway_url, role=effective_role)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now_dt(self) -> datetime:
            hdr = self.headers.get("X-Mock-Now")
            if hdr:
                parsed = parse_iso(hdr)
                if parsed is not None:
                    return parsed
            return utc_now()

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                n = int(raw_len)
            except ValueError as e:
                raise ApiError(400, f"invalid Content-Length: {raw_len}") from e
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            try:
                val = json.loads(raw)
            except json.JSONDecodeError as e:
                raise ApiError(400, f"invalid JSON body: {e}") from e
            if not isinstance(val, dict):
                raise ApiError(400, "JSON body must be an object")
            return val

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _dispatch(self, method: str) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=False).items()}
            now_dt = self._now_dt()
            eng: OmniSyncEngine = self.server.engine  # type: ignore[attr-defined]

            try:
                # 1. Health
                if method == "GET" and path == "/api/health":
                    self._send_json(200, {"code": 0, "data": eng.health()})
                    return

                # 2. Config
                if method == "GET" and path == "/api/config":
                    self._send_json(200, {"code": 0, "data": eng.get_config()})
                    return
                if method == "PUT" and path == "/api/config":
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": eng.put_config(body, now_dt)})
                    return

                # 3. Store groups
                if method == "GET" and path == "/api/store-groups":
                    self._send_json(200, {"code": 0, "data": eng.list_store_groups()})
                    return
                if method == "POST" and path == "/api/store-groups":
                    body = self._read_json()
                    self._send_json(201, {"code": 0, "data": eng.create_store_group(body, now_dt)})
                    return
                if method == "PATCH" and path.startswith("/api/store-groups/"):
                    store_code = urllib.parse.unquote(path[len("/api/store-groups/") :])
                    if "/" in store_code or not store_code:
                        raise ApiError(404, "not found")
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": eng.patch_store_group(store_code, body, now_dt)})
                    return

                # 4. Write allowlist
                if method == "GET" and path == "/api/write-allowlist":
                    self._send_json(200, {"code": 0, "data": eng.get_write_allowlist()})
                    return
                if method == "PUT" and path == "/api/write-allowlist":
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": eng.put_write_allowlist(body, now_dt)})
                    return

                # 5. Overview & Attention
                if method == "GET" and path == "/api/overview":
                    self._send_json(200, {"code": 0, "data": eng.get_overview()})
                    return
                if method == "POST" and path == "/api/overview/attention/ack":
                    body = self._read_json()
                    self._send_json(200, {"code": 0, "data": eng.ack_attention(body, now_dt)})
                    return

                # 6. Tasks & Ledger
                if method == "GET" and path == "/api/tasks":
                    self._send_json(200, {"code": 0, "data": eng.list_tasks(qs)})
                    return
                if method == "GET" and path.startswith("/api/tasks/") and path.endswith("/items"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") : -len("/items")])
                    if "/" in task_id or not task_id:
                        raise ApiError(404, "not found")
                    self._send_json(200, {"code": 0, "data": eng.get_task_items(task_id)})
                    return
                if method == "POST" and path.startswith("/api/tasks/") and path.endswith("/retry"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") : -len("/retry")])
                    if "/" in task_id or not task_id:
                        raise ApiError(404, "not found")
                    self._send_json(200, {"code": 0, "data": eng.retry_task(task_id, now_dt)})
                    return
                if method == "GET" and path == "/api/write-ledger":
                    self._send_json(200, {"code": 0, "data": eng.list_write_ledger(qs)})
                    return

                # 7. Jobs
                if method == "POST" and path.startswith("/api/jobs/"):
                    rest = path[len("/api/jobs/") :]
                    parts = rest.split("/")
                    if len(parts) == 2:
                        job_id = urllib.parse.unquote(parts[0])
                        action = parts[1]
                        if action == "run":
                            body = self._read_json()
                            self._send_json(200, {"code": 0, "data": eng.run_job(job_id, body, now_dt)})
                            return
                        if action == "pause":
                            self._send_json(200, {"code": 0, "data": eng.pause_job(job_id)})
                            return
                        if action == "resume":
                            self._send_json(200, {"code": 0, "data": eng.resume_job(job_id)})
                            return

                raise ApiError(404, f"route not found: {method} {path}")
            except ApiError as e:
                self._send_json(e.status, {"code": e.status, "error": e.message})
            except Exception as e:
                self._send_json(500, {"code": 500, "error": f"internal server error: {e}"})

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

    return OmniSyncHTTPServer((host, port), Handler, engine)


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "htt<REDACTED_PATH>"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(f"OmniSync backend listening on htt<REDACTED_PATH> (role={args.role})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
