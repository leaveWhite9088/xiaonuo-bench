# -*- coding: utf-8 -*-
"""OmniSync HTTP 运维服务与命令行启动入口（omnisync/app.py）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from typing import Any
import urllib.parse

from .clock import resolve_now
from .engine import OmniSyncEngine
from .topology import ValidationError

_RE_STORE_PATCH = re.compile(r"^/api/store-groups/([^/]+)$")
_RE_TASK_ITEMS = re.compile(r"^/api/tasks/([^/]+)/items$")
_RE_TASK_RETRY = re.compile(r"^/api/tasks/([^/]+)/retry$")
_RE_JOB_ACTION = re.compile(r"^/api/jobs/([^/]+)/(run|pause|resume)$")


class OmniSyncHTTPServer(ThreadingHTTPServer):
    """支持连接快速复用与优雅释放数据库句柄的多线程 HTTP 服务器。"""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], engine: OmniSyncEngine) -> None:
        self.engine = engine
        super().__init__(server_address, handler_cls)

    def shutdown(self) -> None:
        try:
            super().shutdown()
        finally:
            self.engine.db.close()

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.engine.db.close()


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并返回完整实现的 OmniSync ThreadingHTTPServer 实例。"""
    effective_db = db_path or os.environ.get("OMNISYNC_DB_PATH") or "omnisync.db"
    effective_gw = gateway_url or os.environ.get("OMNISYNC_GATEWAY_URL") or "htt<REDACTED_PATH>"
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    engine = OmniSyncEngine(effective_db, effective_gw, role=effective_role)

    class RequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_ok(self, data: Any, status_code: int = 200) -> None:
            self._send_json(status_code, {"code": 0, "data": data})

        def _send_err(self, status_code: int, message: str) -> None:
            self._send_json(status_code, {"code": status_code, "error": str(message)})

        def _read_json_body(self, allow_empty: bool = False) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            length = int(raw_len) if raw_len and raw_len.strip().isdigit() else 0
            if length <= 0:
                if allow_empty:
                    return {}
                return {}
            raw_bytes = self.rfile.read(length)
            if not raw_bytes.strip():
                return {}
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                raise ValidationError(f"Invalid JSON body: {exc}", 400) from exc
            if not isinstance(parsed, dict):
                raise ValidationError("Request body must be a JSON object", 400)
            return parsed

        def _now(self):
            try:
                return resolve_now(self.headers.get("X-Mock-Now"))
            except ValueError as exc:
                raise ValidationError(str(exc), 400) from exc

        def _parse_url(self) -> tuple[str, dict[str, str]]:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            flat_qs = {k: v[-1] for k, v in qs.items() if v}
            return path, flat_qs

        def do_GET(self) -> None:
            try:
                _ = self._now()
                path, qs = self._parse_url()

                if path == "/api/health":
                    self._send_ok(engine.get_health())
                elif path == "/api/config":
                    self._send_ok(engine.topology.get_config())
                elif path == "/api/store-groups":
                    self._send_ok({"items": engine.topology.list_stores()})
                elif path == "/api/write-allowlist":
                    self._send_ok(engine.topology.get_allowlist())
                elif path == "/api/overview":
                    self._send_ok(engine.get_overview())
                elif path == "/api/tasks":
                    self._send_ok(engine.list_tasks(qs))
                elif path == "/api/write-ledger":
                    self._send_ok(engine.list_write_ledger(qs))
                else:
                    m_items = _RE_TASK_ITEMS.match(path)
                    if m_items:
                        tid = urllib.parse.unquote(m_items.group(1))
                        self._send_ok(engine.get_task_items(tid))
                    else:
                        self._send_err(404, f"Route not found: GET {path}")
            except ValidationError as exc:
                self._send_err(exc.status_code, exc.message)
            except Exception as exc:
                self._send_err(500, f"Internal server error: {exc}")

        def do_PUT(self) -> None:
            try:
                now_dt = self._now()
                path, _ = self._parse_url()
                body = self._read_json_body(allow_empty=False)

                if path == "/api/config":
                    self._send_ok(engine.topology.update_config(body))
                elif path == "/api/write-allowlist":
                    self._send_ok(engine.topology.set_allowlist(body, now_dt))
                else:
                    self._send_err(404, f"Route not found: PUT {path}")
            except ValidationError as exc:
                self._send_err(exc.status_code, exc.message)
            except Exception as exc:
                self._send_err(500, f"Internal server error: {exc}")

        def do_POST(self) -> None:
            try:
                now_dt = self._now()
                path, _ = self._parse_url()
                body = self._read_json_body(allow_empty=True)

                if path == "/api/store-groups":
                    created = engine.topology.create_store(body, now_dt)
                    self._send_ok(created, status_code=201)
                elif path == "/api/overview/attention/ack":
                    self._send_ok(engine.mapping.ack_attention(body, now_dt))
                else:
                    m_retry = _RE_TASK_RETRY.match(path)
                    if m_retry:
                        tid = urllib.parse.unquote(m_retry.group(1))
                        self._send_ok(engine.retry_task(tid, now_dt))
                        return

                    m_job = _RE_JOB_ACTION.match(path)
                    if m_job:
                        jid = urllib.parse.unquote(m_job.group(1))
                        act = m_job.group(2)
                        if act == "run":
                            self._send_ok(engine.run_job(jid, body, now_dt))
                        elif act == "pause":
                            self._send_ok(engine.pause_job(jid))
                        elif act == "resume":
                            self._send_ok(engine.resume_job(jid))
                        return

                    self._send_err(404, f"Route not found: POST {path}")
            except ValidationError as exc:
                self._send_err(exc.status_code, exc.message)
            except Exception as exc:
                self._send_err(500, f"Internal server error: {exc}")

        def do_PATCH(self) -> None:
            try:
                _ = self._now()
                path, _ = self._parse_url()
                body = self._read_json_body(allow_empty=False)

                m_store = _RE_STORE_PATCH.match(path)
                if m_store:
                    sc = urllib.parse.unquote(m_store.group(1))
                    self._send_ok(engine.topology.patch_store(sc, body))
                else:
                    self._send_err(404, f"Route not found: PATCH {path}")
            except ValidationError as exc:
                self._send_err(exc.status_code, exc.message)
            except Exception as exc:
                self._send_err(500, f"Internal server error: {exc}")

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
