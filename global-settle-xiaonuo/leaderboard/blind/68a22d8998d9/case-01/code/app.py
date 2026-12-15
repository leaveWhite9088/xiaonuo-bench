#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（Round 1 + Round 2 全量 28 接口）。"""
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

from db import (  # noqa: E402
    DatabaseManager,
    FaultInjectedError,
    get_actor_id,
    get_total_queries,
    request_scope,
)
from money import ApiError  # noqa: E402
from org_service import OrgService  # noqa: E402
from promo_service import PromoService  # noqa: E402
from fx_service import FxService  # noqa: E402
from order_service import OrderService  # noqa: E402
from after_sales import AfterSalesService  # noqa: E402
from report_service import ReportService  # noqa: E402
from transfer_service import TransferService  # noqa: E402
from payment_service import PaymentService  # noqa: E402
from period_service import PeriodService  # noqa: E402
from rebate_service import RebateService  # noqa: E402
from audit_service import AuditService  # noqa: E402
from schema import init_schema as init_db_schema  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：组合组织规则、营销协议、订单结算、售后风控与报表服务。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.org = OrgService(self.db)
        self.promo = PromoService(self.db)
        self.fx = FxService(self.db)
        self.orders = OrderService(self.db, self.org, self.promo, self.fx)
        self.after_sales = AfterSalesService(self.db, self.org, self.promo)
        self.reports = ReportService(self.db, self.org, self.promo)
        self.transfer = TransferService(self.db, self.org)
        self.payments = PaymentService(self.db, self.org, self.fx)
        self.periods = PeriodService(self.db)
        self.rebates = RebateService(self.db, self.org)
        self.audit = AuditService(self.db, self.org)
        self.orders.pending_refund_processor = self.after_sales.process_pending_refunds
        self.init_schema()

    def init_schema(self) -> None:
        """初始化或在线平滑迁移数据库表结构与索引（幂等，不删表不丢老数据）。"""
        init_db_schema(self.db)
        self.orders.backfill_legacy_data()

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- Round 1：12 个业务接口 --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return self.org.upsert_org(payload)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.org.get_org_tree(org_id, query, get_actor_id())

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.org.update_store_status(store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        return self.org.upsert_rider(payload)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return self.org.publish_rule(payload)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.org.get_active_rule(query, get_actor_id())

    def create_order(self, payload: dict) -> tuple[int, dict]:
        return self.orders.create_order(payload)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.orders.complete_order(order_id, payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.orders.cancel_order(order_id, payload)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        return self.orders.release_settlements(payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.orders.get_account_balance(entity_id, query, get_actor_id())

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.orders.explain_order(order_id, query, get_actor_id())

    # -------------------- Round 2：新增 16 个业务接口 --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        return self.promo.upsert_campaign(payload)

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.promo.get_campaign(campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        return self.promo.bind_coupon(payload)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        return self.promo.override_contract(payload)

    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.after_sales.create_refund(order_id, payload)

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.after_sales.list_refunds(order_id, query, get_actor_id())

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.after_sales.adjust_delivery(order_id, payload)

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        return self.after_sales.open_dispute(payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        return self.after_sales.resolve_dispute(dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.after_sales.get_dispute(dispute_id, query, get_actor_id())

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        return self.after_sales.charge_value_added(payload)

    def debt_clawback(self, payload: dict) -> tuple[int, dict]:
        return self.after_sales.debt_clawback(payload)

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        return self.reports.settle_brackets(payload)

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reports.get_org_ledger(org_id, query, get_actor_id())

    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reports.rider_statement(rider_id, query, get_actor_id())

    def invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reports.invoice_preview(merchant_id, query, get_actor_id())

    # -------------------- Round 3：新增 10 个业务接口 --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return self.fx.upsert_rate(payload)

    def quote_fx(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.fx.quote(query)

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.transfer.transfer_store(store_id, payload)

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return self.payments.request_withdrawal(payload)

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        return self.payments.import_bank_statements(payload)

    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return self.payments.bank_return(payload)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        return self.periods.close_period(payload)

    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.periods.period_status(query)

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        return self.rebates.recalculate(payload)

    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.audit.snapshot(query, get_actor_id())


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORD_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_ORD_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORD_ADJ_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_CAMPAIGN_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_DISPUTE_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_RIDER_STMT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_INVOICE_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")
_STORE_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")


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
                        (_ORG_LEDGER_RE, app.get_org_ledger),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_ORD_EXPLAIN_RE, app.explain_order),
                        (_ORD_REFUNDS_RE, app.list_refunds),
                        (_CAMPAIGN_RE, app.get_campaign),
                        (_DISPUTE_RE, app.get_dispute),
                        (_RIDER_STMT_RE, app.rider_statement),
                        (_INVOICE_RE, app.invoice_preview),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = fn(unquote(m.group(1)), query)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except ApiError as e:
                self._send_json(e.status, e.to_dict())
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
                "/api/v1/value-added/charge": app.charge_value_added,
                "/api/v1/debt/clawback": app.debt_clawback,
                "/api/v1/periods/settle-brackets": app.settle_brackets,
                "/api/v1/fx-rates/upsert": app.upsert_fx_rate,
                "/api/v1/withdrawals/request": app.request_withdrawal,
                "/api/v1/reconciliation/bank-statements": app.import_bank_statements,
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
                        (_STORE_TRANSFER_RE, app.transfer_store),
                        (_ORD_COMPLETE_RE, app.complete_order),
                        (_ORD_CANCEL_RE, app.cancel_order),
                        (_ORD_REFUNDS_RE, app.create_refund),
                        (_ORD_ADJ_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = pfn(unquote(m.group(1)), payload)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except ApiError as e:
                self._send_json(e.status, e.to_dict())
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
