#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（三轮演进：38 个业务接口）。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

本文件只负责 HTTP 协议解析与路由分发；业务逻辑全部下沉到领域模块：
`permissions / rules_engine / campaigns / contracts / pricing / order_service /
refunds / disputes / charges / brackets / reports / account_service`。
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
from api import SettlementApplication  # noqa: E402,F401


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


def _route(pattern: str):
    return re.compile("^" + pattern + "$")


# ---- GET 路由表（按顺序匹配） ----
GET_ROUTES = (
    (_route(r"/api/v1/orgs/([^/]+)/tree"), "get_org_tree"),
    (_route(r"/api/v1/orgs/([^/]+)/ledger"), "org_ledger"),
    (_route(r"/api/v1/accounts/([^/]+)/balance"), "get_account_balance"),
    (_route(r"/api/v1/orders/([^/]+)/explain"), "explain_order"),
    (_route(r"/api/v1/orders/([^/]+)/refunds"), "list_refunds"),
    (_route(r"/api/v1/campaigns/([^/]+)"), "get_campaign"),
    (_route(r"/api/v1/disputes/([^/]+)"), "get_dispute"),
    (_route(r"/api/v1/riders/([^/]+)/statement"), "rider_statement"),
    (_route(r"/api/v1/merchants/([^/]+)/invoices/preview"), "invoice_preview"),
)

# ---- POST 路由表 ----
POST_STATIC = {
    "/api/v1/orgs/upsert": "upsert_org",
    "/api/v1/riders/upsert": "upsert_rider",
    "/api/v1/rules/publish": "publish_rule",
    "/api/v1/orders/create": "create_order",
    "/api/v1/settlements/release": "release_settlements",
    "/api/v1/campaigns/upsert": "upsert_campaign",
    "/api/v1/coupons/bind": "bind_coupon",
    "/api/v1/contracts/override": "upsert_contract",
    "/api/v1/disputes/open": "open_dispute",
    "/api/v1/value-added/charge": "value_added_charge",
    "/api/v1/debt/clawback": "debt_clawback",
    "/api/v1/periods/settle-brackets": "settle_brackets",
    "/api/v1/fx-rates/upsert": "upsert_fx_rate",
    "/api/v1/withdrawals/request": "request_withdrawal",
    "/api/v1/reconciliation/bank-statements": "import_bank_statements",
    "/api/v1/reconciliation/bank-return": "bank_return",
    "/api/v1/periods/close": "close_period",
    "/api/v1/rebates/recalculate": "recalculate_rebates",
}

# ---- GET 静态路由（无路径参数，仅 query） ----
GET_STATIC = {
    "/api/v1/fx-rates/quote": "fx_quote",
    "/api/v1/periods/status": "period_status",
    "/api/v1/audit/snapshot": "audit_snapshot",
}

POST_ROUTES = (
    (_route(r"/api/v1/stores/([^/]+)/status"), "update_store_status"),
    (_route(r"/api/v1/stores/([^/]+)/transfer"), "transfer_store"),
    (_route(r"/api/v1/orders/([^/]+)/complete"), "complete_order"),
    (_route(r"/api/v1/orders/([^/]+)/cancel"), "cancel_order"),
    (_route(r"/api/v1/orders/([^/]+)/refunds"), "request_refund"),
    (_route(r"/api/v1/orders/([^/]+)/adjust-delivery"), "adjust_delivery"),
    (_route(r"/api/v1/disputes/([^/]+)/resolve"), "resolve_dispute"),
)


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

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()}

            if path == "/health":
                self._send_json(200, {
                    "status": "ok",
                    "service": "global-settle-sandbox",
                    "db_queries_total": get_total_queries(),
                })
                return

            actor_id, faw, stage = self._parse_fault_headers()
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    if path == "/api/v1/rules/active":
                        status, resp = app.get_active_rule(query)
                        self._send_json(status, resp)
                        return
                    static_get = GET_STATIC.get(path)
                    if static_get:
                        status, resp = getattr(app, static_get)(query)
                        self._send_json(status, resp)
                        return
                    for regex, handler_name in GET_ROUTES:
                        match = regex.match(path)
                        if match:
                            handler = getattr(app, handler_name)
                            status, resp = handler(unquote(match.group(1)), query)
                            self._send_json(status, resp)
                            return
                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": "INVALID_REQUEST", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            actor_id, faw, stage = self._parse_fault_headers()

            try:
                payload = self._read_json_body()
            except Exception as e:
                self._send_json(400, {"ok": False, "error": "INVALID_JSON", "detail": str(e)})
                return

            if path == "/admin/reset":
                try:
                    self._send_json(200, app.reset())
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": "RESET_FAILED", "detail": str(e)})
                return

            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    handler_name = POST_STATIC.get(path)
                    if handler_name:
                        status, resp = getattr(app, handler_name)(payload)
                        self._send_json(status, resp)
                        return
                    for regex, name in POST_ROUTES:
                        match = regex.match(path)
                        if match:
                            status, resp = getattr(app, name)(unquote(match.group(1)), payload)
                            self._send_json(status, resp)
                            return
                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": "INVALID_REQUEST", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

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
