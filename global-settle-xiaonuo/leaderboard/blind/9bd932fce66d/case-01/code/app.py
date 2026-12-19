#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一 HTTP 网关入口（Round 3 终局：累计全部 38 个核心业务接口）。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db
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

from closing_service import ClosingService  # noqa: E402
from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope  # noqa: E402
from fx_service import FxService  # noqa: E402
from ledger_service import LedgerService  # noqa: E402
from money import ConflictError, ForbiddenError, NotFoundError, ValidationError  # noqa: E402
from order_service import OrderService  # noqa: E402
from org_service import OrgService  # noqa: E402
from payout_service import PayoutService  # noqa: E402
from promo_service import PromoService  # noqa: E402
from refund_service import RefundService  # noqa: E402
from report_service import ReportService  # noqa: E402
from risk_service import RiskService  # noqa: E402
from rule_service import RuleService  # noqa: E402
from schema import init_or_migrate_schema  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：组装组织、汇率、规则、营销、总账、退款、订单、风控、出款对账、封账追溯与报表服务。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()
        self.org_service = OrgService(self.db)
        self.rule_service = RuleService(self.db)
        self.fx_service = FxService(self.db)
        self.ledger_service = LedgerService(self.db, self.org_service, self.rule_service)
        self.promo_service = PromoService(self.db, self.rule_service)
        self.refund_service = RefundService(self.db, self.org_service, self.rule_service, self.ledger_service)
        self.order_service = OrderService(
            self.db,
            self.org_service,
            self.rule_service,
            self.ledger_service,
            self.promo_service,
            self.refund_service,
            self.fx_service,
        )
        self.risk_service = RiskService(self.db, self.org_service, self.rule_service, self.ledger_service)
        self.payout_service = PayoutService(
            self.db, self.org_service, self.rule_service, self.ledger_service, self.fx_service
        )
        self.closing_service = ClosingService(self.db, self.org_service, self.rule_service, self.ledger_service)
        self.report_service = ReportService(self.db, self.org_service, self.rule_service, self.ledger_service)

    def init_schema(self) -> None:
        """初始化或在线平滑迁移数据库表结构与索引（严禁删表清空已有线上数据）。"""
        with self.db.transaction(immediate=True) as conn:
            init_or_migrate_schema(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- Round 1 (#01–#12) --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return self.org_service.upsert_org(payload)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.org_service.get_org_tree(org_id, query)

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.org_service.update_store_status(store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        return self.org_service.upsert_rider(payload)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return self.rule_service.publish_rule(payload)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.rule_service.get_active_rule(query)

    def create_order(self, payload: dict) -> tuple[int, dict]:
        return self.order_service.create_order(payload)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.order_service.complete_order(order_id, payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.order_service.cancel_order(order_id, payload)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        return self.ledger_service.release_settlements(payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.ledger_service.get_account_balance(entity_id, query)

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.order_service.explain_order(order_id, query)

    # -------------------- Round 2 (#13–#28) --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        return self.promo_service.upsert_campaign(payload)

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.promo_service.get_campaign(campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        return self.promo_service.bind_coupon(payload)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        return self.rule_service.override_contract(payload)

    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.refund_service.create_refund(order_id, payload)

    def list_order_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.refund_service.list_order_refunds(order_id, query)

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.refund_service.adjust_delivery(order_id, payload)

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        return self.risk_service.open_dispute(payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        return self.risk_service.resolve_dispute(dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.risk_service.get_dispute(dispute_id, query)

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        return self.risk_service.charge_value_added(payload)

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        return self.risk_service.clawback_debt(payload)

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        return self.risk_service.settle_brackets(payload)

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.report_service.get_org_ledger(org_id, query)

    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.report_service.get_rider_statement(rider_id, query)

    def get_merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.report_service.get_merchant_invoice_preview(merchant_id, query)

    # -------------------- Round 3 (#29–#38) --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return self.fx_service.upsert_fx_rate(payload)

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.fx_service.get_fx_quote(query)

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.org_service.transfer_store(store_id, payload, self.ledger_service)

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return self.payout_service.request_withdrawal(payload)

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        return self.payout_service.import_bank_statements(payload)

    def process_bank_return(self, payload: dict) -> tuple[int, dict]:
        return self.payout_service.process_bank_return(payload)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        return self.closing_service.close_period(payload)

    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.closing_service.get_periods_status(query)

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        return self.closing_service.recalculate_rebates(payload)

    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.closing_service.get_audit_snapshot(query)


# GET 路由正则
_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_ORD_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_CAMPAIGN_GET_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_DISPUTE_GET_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_RIDER_STMT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_MERCH_INV_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")

# POST 路由正则
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_STORE_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORD_ADJ_DELIV_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")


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
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValidationError("JSON body must be an object")
            return data

        def _dispatch_error(self, exc: Exception) -> None:
            if isinstance(exc, ValidationError):
                self._send_json(400, {"ok": False, "error": "INVALID_INPUT", "detail": str(exc)})
            elif isinstance(exc, ForbiddenError):
                self._send_json(403, {"ok": False, "error": "FORBIDDEN", "detail": str(exc)})
            elif isinstance(exc, NotFoundError):
                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": str(exc)})
            elif isinstance(exc, ConflictError):
                self._send_json(409, {"ok": False, "error": "CONFLICT", "detail": str(exc)})
            elif isinstance(exc, FaultInjectedError):
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(exc)})
            else:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(exc)})

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()}

            if path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "global-settle-sandbox",
                        "db_queries_total": get_total_queries(),
                    },
                )
                return

            static_get = {
                "/api/v1/rules/active": app.get_active_rule,
                "/api/v1/fx-rates/quote": app.get_fx_quote,
                "/api/v1/periods/status": app.get_periods_status,
                "/api/v1/audit/snapshot": app.get_audit_snapshot,
            }
            actor_id, faw, stage = self._parse_fault_headers()
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    sfn = static_get.get(path)
                    if sfn is not None:
                        status, resp = sfn(query)
                        self._send_json(status, resp)
                        return

                    for regex, fn in (
                        (_ORG_TREE_RE, app.get_org_tree),
                        (_ORG_LEDGER_RE, app.get_org_ledger),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_EXPLAIN_RE, app.explain_order),
                        (_ORD_REFUNDS_RE, app.list_order_refunds),
                        (_CAMPAIGN_GET_RE, app.get_campaign),
                        (_DISPUTE_GET_RE, app.get_dispute),
                        (_RIDER_STMT_RE, app.get_rider_statement),
                        (_MERCH_INV_RE, app.get_merchant_invoice_preview),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = fn(unquote(m.group(1)), query)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except Exception as exc:
                self._dispatch_error(exc)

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
                "/api/v1/debt/clawback": app.clawback_debt,
                "/api/v1/periods/settle-brackets": app.settle_brackets,
                "/api/v1/fx-rates/upsert": app.upsert_fx_rate,
                "/api/v1/withdrawals/request": app.request_withdrawal,
                "/api/v1/reconciliation/bank-statements": app.import_bank_statements,
                "/api/v1/reconciliation/bank-return": app.process_bank_return,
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
                        (_ORD_ADJ_DELIV_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = pfn(unquote(m.group(1)), payload)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except Exception as exc:
                self._dispatch_error(exc)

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
