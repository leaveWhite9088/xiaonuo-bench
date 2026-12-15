#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（第 1 轮）。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

分层：本文件只负责 HTTP 协议适配（路由 / 请求头 / 状态码 / JSON 编解码），
业务逻辑全部下沉到 service.py 及其领域模块（orgs / rules / pricing /
orders / ledger / schema）。

请阅读同目录下的 TASK.md 与 CONTRACT.md 完成各轮需求；
解锁第 2、3 轮后，请结合新增的 TASK_ROUND2.md / CONTRACT_ROUND2.md 等文件
平滑扩展接口与表结构。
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
from audit import AuditError  # noqa: E402
from brackets import BracketError  # noqa: E402
from campaigns import CampaignError  # noqa: E402
from charges import ChargeError  # noqa: E402
from contracts import ContractError  # noqa: E402
from disputes import DisputeError  # noqa: E402
from fx import FxError  # noqa: E402
from ledger import LedgerError  # noqa: E402
from periods import PeriodError  # noqa: E402
from rebates import RebateError  # noqa: E402
from transfers import TransferError  # noqa: E402
from withdrawals import WithdrawalError  # noqa: E402
from money import AmountError  # noqa: E402
from orgs import DomainError  # noqa: E402
from orders import OrderError  # noqa: E402
from pricing import PricingError  # noqa: E402
from refunds import RefundError  # noqa: E402
from reports import ReportError  # noqa: E402
from service import SettlementService  # noqa: E402

# 统一映射为 HTTP 状态码的领域异常
DOMAIN_ERRORS = (
    DomainError,
    OrderError,
    LedgerError,
    CampaignError,
    ContractError,
    RefundError,
    DisputeError,
    ChargeError,
    BracketError,
    ReportError,
    FxError,
    TransferError,
    WithdrawalError,
    PeriodError,
    RebateError,
    AuditError,
)


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 512
    allow_reuse_address = True


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
# ------------------------------- 第 2 轮新增路由 ------------------------------
_CAMPAIGN_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_ORDER_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORDER_ADJUST_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_DISPUTE_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_RIDER_STATEMENT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_MERCHANT_INVOICE_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")
# ------------------------------- 第 3 轮新增路由 ------------------------------
_STORE_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")


class SettlementApplication:
    """业务服务门面：委托给 SettlementService，后续轮次在此扩展路由。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.service = SettlementService(db_manager)

    def init_schema(self) -> None:
        self.service.init_schema()

    def reset(self) -> dict:
        return self.service.reset()

    # -------------------- Round 1 业务接口 --------------------
    def upsert_org(self, payload: dict):
        return self.service.upsert_org(payload)

    def get_org_tree(self, org_id: str, query: dict):
        return self.service.get_org_tree(org_id, query)

    def update_store_status(self, store_id: str, payload: dict):
        return self.service.update_store_status(store_id, payload)

    def upsert_rider(self, payload: dict):
        return self.service.upsert_rider(payload)

    def publish_rule(self, payload: dict):
        return self.service.publish_rule(payload)

    def get_active_rule(self, query: dict):
        return self.service.get_active_rule(query)

    def create_order(self, payload: dict):
        return self.service.create_order(payload)

    def complete_order(self, order_id: str, payload: dict):
        return self.service.complete_order(order_id, payload)

    def cancel_order(self, order_id: str, payload: dict):
        return self.service.cancel_order(order_id, payload)

    def release_settlements(self, payload: dict):
        return self.service.release_settlements(payload)

    def get_account_balance(self, entity_id: str, query: dict):
        return self.service.get_account_balance(entity_id, query)

    def explain_order(self, order_id: str, query: dict):
        return self.service.explain_order(order_id, query)

    # -------------------- Round 2 业务接口 --------------------
    def upsert_campaign(self, payload: dict):
        return self.service.upsert_campaign(payload)

    def get_campaign(self, campaign_id: str, query: dict):
        return self.service.get_campaign(campaign_id, query)

    def bind_coupon(self, payload: dict):
        return self.service.bind_coupon(payload)

    def upsert_contract(self, payload: dict):
        return self.service.upsert_contract(payload)

    def create_refund(self, order_id: str, payload: dict):
        return self.service.create_refund(order_id, payload)

    def list_order_refunds(self, order_id: str, query: dict):
        return self.service.list_order_refunds(order_id, query)

    def adjust_delivery(self, order_id: str, payload: dict):
        return self.service.adjust_delivery(order_id, payload)

    def open_dispute(self, payload: dict):
        return self.service.open_dispute(payload)

    def resolve_dispute(self, dispute_id: str, payload: dict):
        return self.service.resolve_dispute(dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict):
        return self.service.get_dispute(dispute_id, query)

    def value_added_charge(self, payload: dict):
        return self.service.value_added_charge(payload)

    def debt_clawback(self, payload: dict):
        return self.service.debt_clawback(payload)

    def settle_brackets(self, payload: dict):
        return self.service.settle_brackets(payload)

    def org_ledger(self, org_id: str, query: dict):
        return self.service.org_ledger(org_id, query)

    def rider_statement(self, rider_id: str, query: dict):
        return self.service.rider_statement(rider_id, query)

    def merchant_invoice_preview(self, merchant_id: str, query: dict):
        return self.service.merchant_invoice_preview(merchant_id, query)

    # -------------------- Round 3 业务接口 --------------------
    def upsert_fx_rate(self, payload: dict):
        return self.service.upsert_fx_rate(payload)

    def quote_fx(self, query: dict):
        return self.service.quote_fx(query)

    def transfer_store(self, store_id: str, payload: dict):
        return self.service.transfer_store(store_id, payload)

    def request_withdrawal(self, payload: dict):
        return self.service.request_withdrawal(payload)

    def import_statements(self, payload: dict):
        return self.service.import_statements(payload)

    def bank_return(self, payload: dict):
        return self.service.bank_return(payload)

    def close_period(self, payload: dict):
        return self.service.close_period(payload)

    def period_status(self, query: dict):
        return self.service.period_status(query)

    def recalculate_rebates(self, payload: dict):
        return self.service.recalculate_rebates(payload)

    def audit_snapshot(self, query: dict):
        return self.service.audit_snapshot(query)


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

        def _error(self, exc: Exception) -> tuple[int, dict]:
            if isinstance(exc, DOMAIN_ERRORS):
                payload = {"ok": False, "error": exc.error}
                if exc.detail:
                    payload["detail"] = exc.detail
                return exc.status, payload
            if isinstance(exc, (PricingError, AmountError)):
                return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
            return 500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(exc)}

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
            query["__actor__"] = actor_id or "HQ"
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    if path == "/api/v1/rules/active":
                        status, resp = app.get_active_rule(query)
                        self._send_json(status, resp)
                        return
                    if path == "/api/v1/fx-rates/quote":
                        status, resp = app.quote_fx(query)
                        self._send_json(status, resp)
                        return
                    if path == "/api/v1/periods/status":
                        status, resp = app.period_status(query)
                        self._send_json(status, resp)
                        return
                    if path == "/api/v1/audit/snapshot":
                        status, resp = app.audit_snapshot(query)
                        self._send_json(status, resp)
                        return

                    for regex, fn in (
                        (_ORG_TREE_RE, app.get_org_tree),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_EXPLAIN_RE, app.explain_order),
                        (_CAMPAIGN_RE, app.get_campaign),
                        (_ORDER_REFUNDS_RE, app.list_order_refunds),
                        (_DISPUTE_RE, app.get_dispute),
                        (_ORG_LEDGER_RE, app.org_ledger),
                        (_RIDER_STATEMENT_RE, app.rider_statement),
                        (_MERCHANT_INVOICE_RE, app.merchant_invoice_preview),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = fn(unquote(m.group(1)), query)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                status, payload = self._error(e)
                self._send_json(status, payload)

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
                "/api/v1/contracts/override": app.upsert_contract,
                "/api/v1/disputes/open": app.open_dispute,
                "/api/v1/value-added/charge": app.value_added_charge,
                "/api/v1/debt/clawback": app.debt_clawback,
                "/api/v1/periods/settle-brackets": app.settle_brackets,
                "/api/v1/fx-rates/upsert": app.upsert_fx_rate,
                "/api/v1/withdrawals/request": app.request_withdrawal,
                "/api/v1/reconciliation/bank-statements": app.import_statements,
                "/api/v1/reconciliation/bank-return": app.bank_return,
                "/api/v1/periods/close": app.close_period,
                "/api/v1/rebates/recalculate": app.recalculate_rebates,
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
                        (_ORDER_REFUNDS_RE, app.create_refund),
                        (_ORDER_ADJUST_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
                        (_STORE_TRANSFER_RE, app.transfer_store),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = pfn(unquote(m.group(1)), payload)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                status, payload = self._error(e)
                self._send_json(status, payload)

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
