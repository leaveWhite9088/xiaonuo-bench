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
from service import ApiError, SettlementApplication  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORD_REFUND_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORD_ADJDELIV_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_CAMPAIGN_GET_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_DISPUTE_GET_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_RIDER_STMT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_MERCHANT_INVOICE_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")
_PERIODS_CLOSE = "/api/v1/periods/close"
_PERIODS_STATUS = "/api/v1/periods/status"
_REBATES_RECALC = "/api/v1/rebates/recalculate"
_AUDIT_SNAPSHOT = "/api/v1/audit/snapshot"
_FX_UPSERT = "/api/v1/fx-rates/upsert"
_FX_QUOTE = "/api/v1/fx-rates/quote"
_STORE_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")
_WITHDRAWAL = "/api/v1/withdrawals/request"
_BANK_STATEMENTS = "/api/v1/reconciliation/bank-statements"
_BANK_RETURN = "/api/v1/reconciliation/bank-return"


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

                    for regex, fn in (
                        (_ORG_TREE_RE, app.get_org_tree),
                        (_ORG_LEDGER_RE, app.org_ledger),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_EXPLAIN_RE, app.explain_order),
                        (_ORD_REFUND_RE, app.list_refunds),
                        (_CAMPAIGN_GET_RE, app.get_campaign_status),
                        (_DISPUTE_GET_RE, app.get_dispute),
                        (_RIDER_STMT_RE, app.rider_statement),
                        (_MERCHANT_INVOICE_RE, app.merchant_invoice_preview),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = fn(unquote(m.group(1)), query)
                            self._send_json(status, resp)
                            return

                    if path == _FX_QUOTE:
                        status, resp = app.fx_quote(query)
                        self._send_json(status, resp)
                        return
                    if path == _PERIODS_STATUS:
                        status, resp = app.periods_status(query)
                        self._send_json(status, resp)
                        return
                    if path == _AUDIT_SNAPSHOT:
                        status, resp = app.audit_snapshot(query)
                        self._send_json(status, resp)
                        return
                        m = regex.match(path)
                        if m:
                            status, resp = fn(unquote(m.group(1)), query)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except ApiError as e:
                self._send_json(e.status, e.to_response())
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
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
                    resp = app.reset()
                    self._send_json(200, resp)
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": "RESET_FAILED", "detail": str(e)})
                return

            static_routes = {
                "/api/v1/orgs/upsert": app.upsert_org,
                "/api/v1/riders/upsert": app.upsert_rider,
                "/api/v1/rules/publish": app.publish_rule,
                "/api/v1/orders/create": app.create_order,
                "/api/v1/settlements/release": app.release_settlements,
                "/api/v1/campaigns/upsert": app.upsert_campaign,
                "/api/v1/coupons/bind": app.bind_coupon,
                "/api/v1/contracts/override": app.override_contract,
                "/api/v1/disputes/open": app.open_dispute,
                "/api/v1/value-added/charge": app.value_added_charge,
                "/api/v1/debt/clawback": app.debt_clawback,
                "/api/v1/periods/settle-brackets": app.settle_brackets,
                _FX_UPSERT: app.upsert_fx_rate,
                _WITHDRAWAL: app.request_withdrawal,
                _BANK_STATEMENTS: app.reconcile_bank_statements,
                _BANK_RETURN: app.bank_return,
                _PERIODS_CLOSE: app.close_period,
                _REBATES_RECALC: app.rebates_recalculate,
            }
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    fn = static_routes.get(path)
                    if fn is not None:
                        status, resp = fn(payload)
                        self._send_json(status, resp)
                        return

                    for regex, pfn in (
                        (_STORE_STATUS_RE, app.update_store_status),
                        (_ORD_COMPLETE_RE, app.complete_order),
                        (_ORD_CANCEL_RE, app.cancel_order),
                        (_ORD_REFUND_RE, app.refund_order),
                        (_ORD_ADJDELIV_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
                        (_STORE_TRANSFER_RE, app.transfer_store),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = pfn(unquote(m.group(1)), payload)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except ApiError as e:
                self._send_json(e.status, e.to_response())
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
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
