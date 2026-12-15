# -*- coding: utf-8 -*-
"""OmniSync HTTP 运维与同步服务入口（omnisync/app.py）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import urllib.parse
from typing import Any

from .db import utc_now_iso
from .engine import OmniSyncEngine
from .topology import ValidationError


class OmniSyncHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: Any, engine: OmniSyncEngine) -> None:
        super().__init__(server_address, RequestHandlerClass)
        self.engine = engine

    def server_close(self) -> None:
        try:
            self.engine.close()
        except Exception:
            pass
        super().server_close()


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并返回 OmniSync HTTP 服务实例。"""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    engine = OmniSyncEngine(db_path=db_path, gateway_url=gateway_url, role=effective_role)

    class RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now_iso(self) -> str:
            mock_now = self.headers.get("X-Mock-Now")
            if mock_now and str(mock_now).strip():
                return str(mock_now).strip()
            return utc_now_iso()

        def _read_json(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(length_str)
            except Exception:
                length = 0
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            try:
                parsed = json.loads(raw)
            except Exception as exc:
                raise ValidationError(f"JSON 解析失败: {exc}", 400) from exc
            if not isinstance(parsed, dict):
                raise ValidationError("请求体必须为 JSON 对象", 400)
            return parsed

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_ok(self, data: Any, status: int = 200) -> None:
            self._send_json(status, {"code": 0, "data": data})

        def _send_err(self, status: int, message: str) -> None:
            self._send_json(status, {"code": status, "error": message})

        def _dispatch(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query_raw = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            query = {k: v[-1] for k, v in query_raw.items() if v}
            now_iso = self._now_iso()

            try:
                if method == "GET":
                    if path == "/api/health":
                        self._send_ok(engine.get_health())
                        return
                    if path == "/api/config":
                        self._send_ok(engine.get_config())
                        return
                    if path == "/api/store-groups":
                        self._send_ok(engine.list_stores())
                        return
                    if path == "/api/write-allowlist":
                        self._send_ok(engine.get_allowlist())
                        return
                    if path == "/api/overview":
                        self._send_ok(engine.get_overview())
                        return
                    if path == "/api/tasks":
                        self._send_ok(engine.list_tasks(query))
                        return
                    if path == "/api/write-ledger":
                        self._send_ok(engine.get_write_ledger())
                        return
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "items":
                        task_id = urllib.parse.unquote(parts[2])
                        self._send_ok(engine.get_task_items(task_id))
                        return
                    self._send_err(404, f"Not found: {method} {path}")
                    return

                if method == "PUT":
                    body = self._read_json()
                    if path == "/api/config":
                        self._send_ok(engine.update_config(body, now_iso=now_iso))
                        return
                    if path == "/api/write-allowlist":
                        self._send_ok(engine.put_allowlist(body, now_iso=now_iso))
                        return
                    self._send_err(404, f"Not found: {method} {path}")
                    return

                if method == "PATCH":
                    body = self._read_json()
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 3 and parts[0] == "api" and parts[1] == "store-groups":
                        store_code = urllib.parse.unquote(parts[2])
                        self._send_ok(engine.patch_store(store_code, body))
                        return
                    self._send_err(404, f"Not found: {method} {path}")
                    return

                if method == "POST":
                    body = self._read_json()
                    if path == "/api/store-groups":
                        self._send_ok(engine.create_store(body, now_iso=now_iso), status=200)
                        return
                    if path == "/api/overview/attention/ack":
                        self._send_ok(engine.ack_overview_attention(body, now_iso=now_iso))
                        return
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "retry":
                        task_id = urllib.parse.unquote(parts[2])
                        self._send_ok(engine.retry_task(task_id, now_iso=now_iso))
                        return
                    if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs":
                        job_id = urllib.parse.unquote(parts[2])
                        action = parts[3]
                        if action == "run":
                            self._send_ok(engine.run_job(job_id, body, now_iso=now_iso))
                            return
                        if action == "pause":
                            self._send_ok(engine.pause_job(job_id))
                            return
                        if action == "resume":
                            self._send_ok(engine.resume_job(job_id))
                            return
                    self._send_err(404, f"Not found: {method} {path}")
                    return

                self._send_err(405, f"Method not allowed: {method}")
            except ValidationError as verr:
                self._send_err(verr.status, verr.message)
            except Exception as exc:
                self._send_err(500, f"Internal server error: {exc}")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

    return OmniSyncHTTPServer((host, port), RequestHandler, engine)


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
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
