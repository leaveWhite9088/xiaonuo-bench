#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（HTTP 适配层）。

启动方式（契约固定）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

本文件只负责路由、请求头解析与 JSON 序列化；业务逻辑全部在 service.py，
金额计算在 pricing.py，账本在 ledger.py，表结构演进在 migrations.py。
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
from errors import ApiError  # noqa: E402
from service import SettlementService  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORD_REFUND_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORD_ADJUST_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_CAMPAIGN_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_DISPUTE_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_RIDER_STATEMENT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_INVOICE_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")
_STORE_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")

GET_ROUTES = (
    (_ORG_TREE_RE, "get_org_tree"),
    (_ORG_LEDGER_RE, "get_org_ledger"),
    (_ACCOUNT_RE, "get_account_balance"),
    (_EXPLAIN_RE, "explain_order"),
    (_ORD_REFUND_RE, "list_refunds"),
    (_CAMPAIGN_RE, "get_campaign"),
    (_DISPUTE_RE, "get_dispute"),
    (_RIDER_STATEMENT_RE, "get_rider_statement"),
    (_INVOICE_RE, "get_invoice_preview"),
)

GET_STATIC_ROUTES = {
    "/api/v1/fx-rates/quote": "get_fx_quote",
    "/api/v1/periods/status": "get_period_status",
    "/api/v1/audit/snapshot": "audit_snapshot",
}

POST_STATIC_ROUTES = {
    "/api/v1/orgs/upsert": "upsert_org",
    "/api/v1/riders/upsert": "upsert_rider",
    "/api/v1/rules/publish": "publish_rule",
    "/api/v1/orders/create": "create_order",
    "/api/v1/settlements/release": "release_settlements",
    "/api/v1/campaigns/upsert": "upsert_campaign",
    "/api/v1/coupons/bind": "bind_coupon",
    "/api/v1/contracts/override": "override_contract",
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

POST_PARAM_ROUTES = (
    (_STORE_STATUS_RE, "update_store_status"),
    (_ORD_COMPLETE_RE, "complete_order"),
    (_ORD_CANCEL_RE, "cancel_order"),
    (_ORD_REFUND_RE, "create_refund"),
    (_ORD_ADJUST_RE, "adjust_delivery"),
    (_DISPUTE_RESOLVE_RE, "resolve_dispute"),
    (_STORE_TRANSFER_RE, "transfer_store"),
)


def make_handler(app: SettlementService):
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

        def _dispatch(self, method_name: str, *args) -> None:
            try:
                status, resp = getattr(app, method_name)(*args)
                self._send_json(status, resp)
            except ApiError as exc:
                self._send_json(exc.status, exc.to_dict())
            except FaultInjectedError as exc:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(exc)})
            except Exception as exc:  # noqa: BLE001 - 兜底，避免线程崩溃
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(exc)})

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
            with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                if path == "/api/v1/rules/active":
                    self._dispatch("get_active_rule", query)
                    return
                static_get = GET_STATIC_ROUTES.get(path)
                if static_get is not None:
                    self._dispatch(static_get, query)
                    return
                for regex, method_name in GET_ROUTES:
                    m = regex.match(path)
                    if m:
                        self._dispatch(method_name, unquote(m.group(1)), query)
                        return
                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            actor_id, faw, stage = self._parse_fault_headers()

            try:
                payload = self._read_json_body()
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, {"ok": False, "error": "INVALID_JSON", "detail": str(exc)})
                return

            if path == "/admin/reset":
                try:
                    self._send_json(200, app.reset())
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"ok": False, "error": "RESET_FAILED", "detail": str(exc)})
                return

            with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                method_name = POST_STATIC_ROUTES.get(path)
                if method_name is not None:
                    self._dispatch(method_name, payload)
                    return
                for regex, method_name in POST_PARAM_ROUTES:
                    m = regex.match(path)
                    if m:
                        self._dispatch(method_name, unquote(m.group(1)), payload)
                        return
                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Sandbox HTTP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    db_manager = DatabaseManager(args.db)
    app = SettlementService(db_manager)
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
