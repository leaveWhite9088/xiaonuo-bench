#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（Round 3 终局：累计 #01–#38 共 38 个业务接口）。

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

from accounts import get_account_balance_api  # noqa: E402
from auth_org import get_org_tree, update_store_status, upsert_org, upsert_rider  # noqa: E402
from campaigns import bind_coupon_api, get_campaign_api, upsert_campaign_api  # noqa: E402
from db import (  # noqa: E402
    DatabaseManager,
    FaultInjectedError,
    get_actor_id,
    get_total_queries,
    request_scope,
)
from errors import ApiError  # noqa: E402
from orders import (  # noqa: E402
    adjust_delivery_api,
    cancel_order_api,
    complete_order_api,
    create_order_api,
    create_refund_api,
    explain_order_api,
    release_settlements_api,
    settle_brackets_api,
)
from periods_audit import (  # noqa: E402
    close_period_api,
    get_audit_snapshot_api,
    get_periods_status_api,
    recalculate_rebates_api,
)
from refunds import list_refunds_api  # noqa: E402
from reports import (  # noqa: E402
    get_merchant_invoice_preview_api,
    get_org_ledger_api,
    get_rider_statement_api,
)
from risk_vas import (  # noqa: E402
    charge_vas_api,
    clawback_debt_api,
    get_dispute_api,
    open_dispute_api,
    resolve_dispute_api,
)
from rules import get_active_rule_api, override_contract_api, publish_rule  # noqa: E402
from schema import init_schema  # noqa: E402
from transfers import transfer_store_api  # noqa: E402
from treasury import (  # noqa: E402
    bank_return_api,
    quote_fx_rate_api,
    reconcile_bank_statements_api,
    request_withdrawal_api,
    upsert_fx_rate_api,
)


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：组装 Round 1 + Round 2 + Round 3 共 38 个业务接口。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        init_schema(self.db)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- Round 1 (#01–#12) --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, upsert_org(conn, payload)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_org_tree(conn, org_id, query, get_actor_id())

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, update_store_status(conn, store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, upsert_rider(conn, payload)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, publish_rule(conn, payload)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_active_rule_api(conn, query)

    def create_order(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, create_order_api(conn, payload)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return complete_order_api(conn, order_id, payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return cancel_order_api(conn, order_id, payload)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, release_settlements_api(conn, payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_account_balance_api(conn, entity_id, query, get_actor_id())

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, explain_order_api(conn, order_id, query, get_actor_id())

    # -------------------- Round 2 (#13–#28) --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, upsert_campaign_api(conn, payload)

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_campaign_api(conn, campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, bind_coupon_api(conn, payload)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, override_contract_api(conn, payload)

    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return create_refund_api(conn, order_id, payload)

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, list_refunds_api(conn, order_id, query, get_actor_id())

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, adjust_delivery_api(conn, order_id, payload)

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, open_dispute_api(conn, payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, resolve_dispute_api(conn, dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_dispute_api(conn, dispute_id, query, get_actor_id())

    def charge_vas(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, charge_vas_api(conn, payload)

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, clawback_debt_api(conn, payload)

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, settle_brackets_api(conn, payload)

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_org_ledger_api(conn, org_id, query, get_actor_id())

    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_rider_statement_api(conn, rider_id, query, get_actor_id())

    def get_merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_merchant_invoice_preview_api(conn, merchant_id, query, get_actor_id())

    # -------------------- Round 3 (#29–#38) --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, upsert_fx_rate_api(conn, payload)

    def quote_fx_rate(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, quote_fx_rate_api(conn, query)

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, transfer_store_api(conn, store_id, payload)

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, request_withdrawal_api(conn, payload)

    def reconcile_bank_statements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, reconcile_bank_statements_api(conn, payload)

    def bank_return(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, bank_return_api(conn, payload)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, close_period_api(conn, payload)

    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_periods_status_api(conn, query)

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return 200, recalculate_rebates_api(conn, payload)

    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return 200, get_audit_snapshot_api(conn, query, get_actor_id())


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_STORE_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORD_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORD_ADJ_DELIV_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_CAMPAIGN_GET_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_DISPUTE_GET_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_RIDER_STMT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_MERCH_INV_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")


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
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("JSON 请求体必须为对象")
            return body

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
                    static_get_routes = {
                        "/api/v1/rules/active": app.get_active_rule,
                        "/api/v1/fx-rates/quote": app.quote_fx_rate,
                        "/api/v1/periods/status": app.get_periods_status,
                        "/api/v1/audit/snapshot": app.get_audit_snapshot,
                    }
                    gfn = static_get_routes.get(path)
                    if gfn is not None:
                        status, resp = gfn(query)
                        self._send_json(status, resp)
                        return

                    for regex, fn in (
                        (_ORG_TREE_RE, app.get_org_tree),
                        (_ORG_LEDGER_RE, app.get_org_ledger),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_EXPLAIN_RE, app.explain_order),
                        (_ORD_REFUNDS_RE, app.list_refunds),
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
            except ApiError as e:
                status, body = e.to_response()
                self._send_json(status, body)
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
                "/api/v1/value-added/charge": app.charge_vas,
                "/api/v1/debt/clawback": app.clawback_debt,
                "/api/v1/periods/settle-brackets": app.settle_brackets,
                "/api/v1/fx-rates/upsert": app.upsert_fx_rate,
                "/api/v1/withdrawals/request": app.request_withdrawal,
                "/api/v1/reconciliation/bank-statements": app.reconcile_bank_statements,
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
                        (_ORD_ADJ_DELIV_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = pfn(unquote(m.group(1)), payload)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except ApiError as e:
                status, body = e.to_response()
                self._send_json(status, body)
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
