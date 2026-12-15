#!/usr/bin/env python3
"""Settlement HTTP gateway."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from decimal import DecimalException
import argparse
import json
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope  # noqa: E402

from core import dispatch, Problem
import schema

# Import endpoint modules once to register their routes.
import orders
import risk
import reports
import treasury
import annual
import audit


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


def make_handler(app: DatabaseManager):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, status: int, data: dict) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _parse_fault_headers(self) -> tuple[str | None, int | None, str | None]:
            actor_id = self.headers.get("X-Actor-Id")
            faw_raw = self.headers.get("X-Fault-After-Writes")
            faw = None
            if faw_raw is not None and faw_raw.strip():
                try:
                    faw = int(faw_raw.strip())
                except ValueError:
                    faw = None
            stage = self.headers.get("X-Fault-Inject")
            return actor_id, faw, stage

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))


        def do_GET(self):
            self.handle_route("GET")

        def do_POST(self):
            self.handle_route("POST")

        def handle_route(self, method):
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            actor, limit, stage = self._parse_fault_headers()
            try:
                if method == "GET" and path == "/health":
                    result = dict(status="ok", service="global-settle-sandbox", db_queries_total=get_total_queries())
                elif method == "POST" and path == "/admin/reset":
                    app.reset_database()
                    with app.transaction() as conn:
                        schema.install(conn)
                    result = dict(ok=True, reset=True)
                else:
                    data = self._read_json_body() if method == 'POST' else {
                        k:v[-1] for k, v in parse_qs(parsed.query).items()}
                    with request_scope(actor, limit, stage):
                        result = dispatch(app, method, path, data)
                self._send_json(202 if result.get('status') == 'PENDING_ORDER' else 200, result)
            except Problem as error:
                self._send_json(error.status, dict(ok=False, error=error.code))
            except FaultInjectedError:
                self._send_json(500, dict(ok=False, error="FAULT_INJECTED"))
            except (ValueError, TypeError, KeyError, DecimalException, AttributeError, OverflowError):
                self._send_json(400, dict(ok=False, error="INVALID_REQUEST"))
            except Exception:
                self._send_json(500, dict(ok=False, error="INTERNAL_ERROR"))

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Sandbox HTTP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    app = DatabaseManager(args.db)
    with app.transaction() as conn:
        schema.install(conn)
    server = HighConcurrencyHTTPServer((args.host, args.port), make_handler(app))
    print(f"[sandbox] listening on htt<REDACTED_PATH> (db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
