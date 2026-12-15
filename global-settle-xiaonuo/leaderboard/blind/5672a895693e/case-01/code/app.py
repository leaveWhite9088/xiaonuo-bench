#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP gateway for the versioned settlement service."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import argparse
import json
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope  # noqa: E402


from decimal import DecimalException
from core import Error, dispatch, DDL
import orders, aftercare, reports, accounting


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    def __init__(self, db_manager):
        self.db = db_manager
        self.init_schema()

    def init_schema(self):
        with self.db.transaction() as c:
            for sql in DDL:
                c.execute(sql)

    def reset(self):
        with self.db.transaction() as c:
            for row in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                c.execute('DELETE FROM "' + row[0].replace('"','""') + '"')
        return {"ok": True, "reset": True}


def make_handler(app: SettlementApplication):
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
            self.handle_api(True)

        def do_POST(self):
            self.handle_api(False)

        def handle_api(self, read):
            url = urlparse(self.path)
            path = url.path.rstrip('/')
            try:
                with request_scope(*self._parse_fault_headers()):
                    if read and path == '/health':
                        result = dict(status='ok', service='global-settle-sandbox',
                                      db_queries_total=get_total_queries())
                    elif not read and path == '/admin/reset':
                        self._read_json_body()
                        result = app.reset()
                    else:
                        data = ({k:v[-1] for k,v in parse_qs(url.query).items()}
                                if read else self._read_json_body())
                        result = dispatch(app.db, read, path, data)
                    self._send_json(202 if result.get('status')=='PENDING_ORDER' else 200, result)
            except Error as e:
                self._send_json(e.status, dict(ok=False, error=e.reason))
            except (DecimalException, ValueError, KeyError, TypeError, AttributeError):
                self._send_json(400, dict(ok=False, error='INVALID_REQUEST'))
            except FaultInjectedError:
                self._send_json(500, dict(ok=False, error='FAULT_INJECTED'))
            except Exception:
                import traceback
                traceback.print_exc()
                self._send_json(500, dict(ok=False, error='INTERNAL_ERROR'))

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Sandbox HTTP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    db_manager = DatabaseManager(args.db)
    app = SettlementApplication(db_manager)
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
