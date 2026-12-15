#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（第 1 轮初始空壳模板，后续轮次请在此基础上增量演进）。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

请阅读同目录下的 TASK.md 与 CONTRACT.md 完成第 1 轮开发；
解锁第 2、3 轮后，请结合新增的 TASK_ROUND2.md / CONTRACT_ROUND2.md 等文件平滑扩展接口与表结构。
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import argparse
import json
import re
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256



import orders, reports, closing
from kernel import schema, call, Reject
from decimal import DecimalException


class SettlementApplication:
    def __init__(self, db):
        self.db = db
        with db.transaction() as tx:
            for ddl in schema:
                tx.execute(ddl)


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
            self.serve(True)

        def do_POST(self):
            self.serve(False)

        def serve(self, read):
            url = urlparse(self.path)
            try:
                with request_scope(*self._parse_fault_headers()):
                    params = ({k:v[-1] for k,v in parse_qs(url.query).items()}
                              if read else self._read_json_body())
                    if read and url.path == "/health":
                        result = dict(status="ok", service="global-settle-sandbox",
                                      db_queries_total=get_total_queries())
                    else:
                        result = call(app.db, read, url.path.rstrip('/'), params)
                self._send_json(202 if result.get('status')=='PENDING_ORDER' else 200,result)
            except Reject as exc:
                self._send_json(exc.code,dict(ok=False,error=exc.msg))
            except FaultInjectedError:
                self._send_json(500,dict(ok=False,error='FAULT_INJECTED'))
            except (KeyError,ValueError,DecimalException,TypeError,AttributeError,IndexError):
                self._send_json(400,dict(ok=False,error='INVALID_INPUT'))
            except Exception:
                import traceback
                traceback.print_exc()
                self._send_json(500,dict(ok=False,error='INTERNAL_ERROR'))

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
