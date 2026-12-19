# -*- coding: utf-8 -*-
"""OmniSync HTTP operations server entrypoint (omnisync/app.py)."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
import urllib.parse

from omnisync.config import resolve_now
from omnisync.engine import ApiError, OmniSyncEngine
from omnisync.topology import TopologyError


class OmniSyncHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        engine: OmniSyncEngine,
    ) -> None:
        self.engine = engine
        super().__init__(server_address, handler_cls)

    def server_close(self) -> None:
        try:
            self.engine.close()
        finally:
            super().server_close()


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> OmniSyncHTTPServer:
    engine = OmniSyncEngine(db_path=db_path, gateway_url=gateway_url, role=role)

    class OmniSyncHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_ok(self, data: Any, status: int = 200) -> None:
            self._send_json(status, {"code": 0, "data": data})

        def _send_err(self, status: int, message: str) -> None:
            self._send_json(status, {"code": status, "error": message})

        def _read_json_body(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(length_str)
            except ValueError:
                raise ApiError(400, "invalid Content-Length")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as e:
                raise ApiError(400, f"invalid JSON body: {e}") from e
            if not isinstance(parsed, dict):
                raise ApiError(400, "JSON body must be an object")
            return parsed

        def _now(self):
            try:
                return resolve_now(self.headers.get("X-Mock-Now"))
            except Exception as e:
                raise ApiError(400, f"invalid X-Mock-Now header: {e}") from e

        def _dispatch(self, method: str) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

            def q1(name: str) -> str | None:
                vals = qs.get(name)
                return vals[0] if vals else None

            try:
                now = self._now()

                if method == "GET":
                    if path == "/api/health":
                        self._send_ok(engine.health())
                        return
                    if path == "/api/config":
                        self._send_ok(engine.get_config())
                        return
                    if path == "/api/store-groups":
                        self._send_ok(engine.list_store_groups())
                        return
                    if path == "/api/write-allowlist":
                        self._send_ok(engine.get_write_allowlist())
                        return
                    if path == "/api/overview":
                        self._send_ok(engine.get_overview())
                        return
                    if path == "/api/tasks":
                        self._send_ok(
                            engine.list_tasks(
                                task_type=q1("type"),
                                status=q1("status"),
                                platform=q1("platform"),
                                barcode=q1("barcode"),
                                trigger=q1("trigger"),
                            )
                        )
                        return
                    if path == "/api/write-ledger":
                        self._send_ok(
                            engine.list_write_ledger(
                                platform=q1("platform"),
                                barcode=q1("barcode"),
                                task_id=q1("task_id"),
                            )
                        )
                        return
                    parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
                    if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "items":
                        self._send_ok(engine.get_task_items(parts[2]))
                        return
                    self._send_err(404, f"route not found: GET {path}")
                    return

                if method == "POST":
                    body = self._read_json_body()
                    if path == "/api/store-groups":
                        self._send_ok(engine.create_store_group(body, now), status=201)
                        return
                    if path == "/api/overview/attention/ack":
                        self._send_ok(engine.ack_attention(body, now))
                        return
                    parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
                    if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "retry":
                        self._send_ok(engine.retry_task(parts[2], now))
                        return
                    if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs":
                        job_id, action = parts[2], parts[3]
                        if action == "run":
                            self._send_ok(engine.run_job(job_id, body, now))
                            return
                        if action == "pause":
                            self._send_ok(engine.pause_job(job_id))
                            return
                        if action == "resume":
                            self._send_ok(engine.resume_job(job_id))
                            return
                    self._send_err(404, f"route not found: POST {path}")
                    return

                if method == "PUT":
                    body = self._read_json_body()
                    if path == "/api/config":
                        self._send_ok(engine.put_config(body, now))
                        return
                    if path == "/api/write-allowlist":
                        self._send_ok(engine.put_write_allowlist(body, now))
                        return
                    self._send_err(404, f"route not found: PUT {path}")
                    return

                if method == "PATCH":
                    body = self._read_json_body()
                    parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
                    if len(parts) == 3 and parts[0] == "api" and parts[1] == "store-groups":
                        self._send_ok(engine.patch_store_group(parts[2], body))
                        return
                    self._send_err(404, f"route not found: PATCH {path}")
                    return

                self._send_err(405, f"method not allowed: {method}")
            except (ApiError, TopologyError) as e:
                self._send_err(e.status, e.message)
            except Exception as e:
                self._send_err(500, f"internal server error: {e}")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

    return OmniSyncHTTPServer((host, port), OmniSyncHandler, engine)


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "http://127.0.0.1:8973"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(f"OmniSync backend listening on http://{args.host}:{srv.server_address[1]} (role={args.role})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
