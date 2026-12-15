#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP gateway for the incremental global-settlement benchmark."""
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

from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope
from money import MoneyError
from service import APIError, SettlementService


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


GET_ROUTES = (
    (re.compile(r"^/api/v1/orgs/([^/]+)/tree$"), "get_org_tree"),
    (re.compile(r"^/api/v1/orgs/([^/]+)/ledger$"), "org_ledger"),
    (re.compile(r"^/api/v1/accounts/([^/]+)/balance$"), "get_account_balance"),
    (re.compile(r"^/api/v1/orders/([^/]+)/explain$"), "explain_order"),
    (re.compile(r"^/api/v1/orders/([^/]+)/refunds$"), "list_refunds"),
    (re.compile(r"^/api/v1/campaigns/([^/]+)$"), "get_campaign"),
    (re.compile(r"^/api/v1/disputes/([^/]+)$"), "get_dispute"),
    (re.compile(r"^/api/v1/riders/([^/]+)/statement$"), "rider_statement"),
    (re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$"), "invoice_preview"),
)
STATIC_GET_ROUTES = {
    "/api/v1/fx-rates/quote": "get_fx_quote",
    "/api/v1/periods/status": "period_status",
    "/api/v1/audit/snapshot": "audit_snapshot",
}
POST_ROUTES = (
    (re.compile(r"^/api/v1/stores/([^/]+)/status$"), "update_store_status"),
    (re.compile(r"^/api/v1/orders/([^/]+)/complete$"), "complete_order"),
    (re.compile(r"^/api/v1/orders/([^/]+)/cancel$"), "cancel_order"),
    (re.compile(r"^/api/v1/orders/([^/]+)/refunds$"), "refund_order"),
    (re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$"), "adjust_delivery"),
    (re.compile(r"^/api/v1/disputes/([^/]+)/resolve$"), "resolve_dispute"),
    (re.compile(r"^/api/v1/stores/([^/]+)/transfer$"), "transfer_store"),
)
STATIC_POST_ROUTES = {
    "/api/v1/orgs/upsert": "upsert_org",
    "/api/v1/riders/upsert": "upsert_rider",
    "/api/v1/rules/publish": "publish_rule",
    "/api/v1/orders/create": "create_order",
    "/api/v1/settlements/release": "release_settlements",
    "/api/v1/campaigns/upsert": "upsert_campaign",
    "/api/v1/coupons/bind": "bind_coupon",
    "/api/v1/contracts/override": "upsert_contract",
    "/api/v1/disputes/open": "open_dispute",
    "/api/v1/value-added/charge": "charge_value_added",
    "/api/v1/debt/clawback": "clawback_debt",
    "/api/v1/periods/settle-brackets": "settle_brackets",
    "/api/v1/fx-rates/upsert": "upsert_fx_rate",
    "/api/v1/withdrawals/request": "request_withdrawal",
    "/api/v1/reconciliation/bank-statements": "import_bank_statements",
    "/api/v1/reconciliation/bank-return": "bank_return",
    "/api/v1/periods/close": "close_period",
    "/api/v1/rebates/recalculate": "recalculate_rebates",
}


def make_handler(app: SettlementService):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, status: int, data: dict) -> None:
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _request_context(self) -> tuple[str | None, int | None, str | None]:
            actor = self.headers.get("X-Actor-Id")
            raw_writes = self.headers.get("X-Fault-After-Writes")
            try:
                writes = int(raw_writes) if raw_writes and raw_writes.strip() else None
            except ValueError:
                writes = None
            return actor, writes, self.headers.get("X-Fault-Inject")

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            value = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("JSON body must be an object")
            return value

        def _error(self, error: Exception) -> None:
            if isinstance(error, APIError):
                data = {"ok": False, "error": error.code}
                if error.detail:
                    data["detail"] = error.detail
                self._send_json(error.status, data)
            elif isinstance(error, FaultInjectedError):
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(error)})
            elif isinstance(error, MoneyError):
                self._send_json(400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(error)})
            elif isinstance(error, (ValueError, KeyError, TypeError, json.JSONDecodeError)):
                self._send_json(400, {"ok": False, "error": "INVALID_REQUEST", "detail": str(error)})
            else:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(error)})

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()}
            if path == "/health":
                self._send_json(200, {"status": "ok", "service": "global-settle-sandbox", "db_queries_total": get_total_queries()})
                return
            actor, writes, stage = self._request_context()
            try:
                with request_scope(actor_id=actor, fault_after_writes=writes, fault_stage=stage):
                    if path == "/api/v1/rules/active":
                        status, response = app.get_active_rule(query)
                    elif path in STATIC_GET_ROUTES:
                        status, response = getattr(app, STATIC_GET_ROUTES[path])(query)
                    else:
                        match = next(((regex, method) for regex, method in GET_ROUTES if (match := regex.match(path))), None)
                        if match is None:
                            self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
                            return
                        regex, method = match
                        status, response = getattr(app, method)(unquote(regex.match(path).group(1)), query)
                    self._send_json(status, response)
            except Exception as error:
                self._error(error)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            try:
                payload = self._read_json()
            except Exception as error:
                self._send_json(400, {"ok": False, "error": "INVALID_JSON", "detail": str(error)})
                return
            if path == "/admin/reset":
                try:
                    self._send_json(200, app.reset())
                except Exception as error:
                    self._error(error)
                return
            actor, writes, stage = self._request_context()
            try:
                with request_scope(actor_id=actor, fault_after_writes=writes, fault_stage=stage):
                    method = STATIC_POST_ROUTES.get(path)
                    if method is not None:
                        status, response = getattr(app, method)(payload)
                    else:
                        route = next(((regex, name) for regex, name in POST_ROUTES if (match := regex.match(path))), None)
                        if route is None:
                            self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
                            return
                        regex, method = route
                        status, response = getattr(app, method)(unquote(regex.match(path).group(1)), payload)
                    self._send_json(status, response)
            except Exception as error:
                self._error(error)

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Sandbox HTTP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()
    application = SettlementApplication = SettlementService(DatabaseManager(args.db))
    server = HighConcurrencyHTTPServer((args.host, args.port), make_handler(application))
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
