#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

HTTP 层只负责路由 / 请求头 / JSON 序列化与故障注入上下文；
业务规则全部收敛在 engine.py，表结构迁移收敛在 schema.py。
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
from engine import SettlementEngine  # noqa: E402
from growth import GrowthEngine  # noqa: E402
from reporting import ReportingEngine  # noqa: E402
from treasury import TreasuryEngine  # noqa: E402
import schema  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：组合引擎与在线表结构迁移。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.engine = SettlementEngine(db_manager)
        self.growth = GrowthEngine(db_manager, self.engine)
        self.engine.growth = self.growth
        self.reporting = ReportingEngine(db_manager, self.engine)
        self.treasury = TreasuryEngine(db_manager, self.engine)
        self.init_schema()

    def init_schema(self) -> None:
        """初始化或在线平滑迁移数据库表结构与索引（切勿删表清空已有线上数据！）。"""
        schema.init_schema(self.db)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- 委托给引擎的 12 个业务接口 --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return self.engine.upsert_org(payload)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.get_org_tree(org_id, query)

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.engine.update_store_status(store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        return self.engine.upsert_rider(payload)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return self.engine.publish_rule(payload)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.get_active_rule(query)

    def create_order(self, payload: dict) -> tuple[int, dict]:
        return self.engine.create_order(payload)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.engine.complete_order(order_id, payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.engine.cancel_order(order_id, payload)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        return self.engine.release_settlements(payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.get_account_balance(entity_id, query)

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.explain_order(order_id, query)

    # -------------------- Round 2 增量接口 --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        return self.growth.upsert_campaign(payload)

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.growth.get_campaign(campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        return self.growth.bind_coupon(payload)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        return self.growth.override_contract(payload)

    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.growth.refund_order(order_id, payload)

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.growth.list_refunds(order_id, query)

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.growth.adjust_delivery(order_id, payload)

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        return self.growth.open_dispute(payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        return self.growth.resolve_dispute(dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.growth.get_dispute(dispute_id, query)

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        return self.growth.charge_value_added(payload)

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        return self.growth.clawback_debt(payload)

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        return self.growth.settle_brackets(payload)

    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reporting.org_ledger(org_id, query)

    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reporting.rider_statement(rider_id, query)

    def invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reporting.invoice_preview(merchant_id, query)

    # -------------------- Round 3 增量接口 --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.upsert_fx_rate(payload)

    def quote_fx_rate(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.treasury.quote_fx_rate(query)

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.treasury.transfer_store(store_id, payload)

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.request_withdrawal(payload)

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.import_bank_statements(payload)

    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.bank_return(payload)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.close_period(payload)

    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.treasury.period_status(query)

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.recalculate_rebates(payload)

    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.treasury.audit_snapshot(query)


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORD_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORD_ADJUST_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_DISPUTE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_CAMPAIGN_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_DISPUTE_GET_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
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

                    for static_path, fn in (
                        ("/api/v1/fx-rates/quote", app.quote_fx_rate),
                        ("/api/v1/periods/status", app.period_status),
                        ("/api/v1/audit/snapshot", app.audit_snapshot),
                    ):
                        if path == static_path:
                            status, resp = fn(query)
                            self._send_json(status, resp)
                            return

                    for regex, fn in (
                        (_ORG_TREE_RE, app.get_org_tree),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_EXPLAIN_RE, app.explain_order),
                        (_CAMPAIGN_RE, app.get_campaign),
                        (_ORD_REFUNDS_RE, app.list_refunds),
                        (_DISPUTE_GET_RE, app.get_dispute),
                        (_ORG_LEDGER_RE, app.org_ledger),
                        (_RIDER_STMT_RE, app.rider_statement),
                        (_INVOICE_RE, app.invoice_preview),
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
                "/api/v1/debt/clawback": app.clawback_debt,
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
                        (_ORD_COMPLETE_RE, app.complete_order),
                        (_ORD_CANCEL_RE, app.cancel_order),
                        (_ORD_REFUNDS_RE, app.refund_order),
                        (_ORD_ADJUST_RE, app.adjust_delivery),
                        (_DISPUTE_RE, app.resolve_dispute),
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
