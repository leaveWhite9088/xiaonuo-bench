#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一网关入口（Round 3 终局：累计全部 #01–#38 共 38 个业务接口）。"""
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

from core.accounts import get_account_balance as svc_get_account_balance  # noqa: E402
from core.campaigns import (  # noqa: E402
    bind_coupon as svc_bind_coupon,
    get_campaign as svc_get_campaign,
    upsert_campaign as svc_upsert_campaign,
)
from core.contracts_brackets import (  # noqa: E402
    override_contract as svc_override_contract,
    settle_period_brackets as svc_settle_period_brackets,
)
from core.fx_transfer import (  # noqa: E402
    get_fx_quote as svc_get_fx_quote,
    transfer_store_ownership as svc_transfer_store,
    upsert_fx_rate as svc_upsert_fx_rate,
)
from core.orders import (  # noqa: E402
    cancel_order as svc_cancel_order,
    complete_order as svc_complete_order,
    create_order as svc_create_order,
    explain_order as svc_explain_order,
    release_settlements as svc_release_settlements,
)
from core.org_rider import (  # noqa: E402
    get_org_tree as svc_get_org_tree,
    update_store_status as svc_update_store_status,
    upsert_org as svc_upsert_org,
    upsert_rider as svc_upsert_rider,
)
from core.periods import (  # noqa: E402
    close_period as svc_close_period,
    get_periods_status as svc_get_periods_status,
)
from core.recalculation import (  # noqa: E402
    export_audit_snapshot as svc_export_audit_snapshot,
    recalculate_annual_rebates as svc_recalculate_annual_rebates,
)
from core.refunds import (  # noqa: E402
    adjust_delivery_subsidy as svc_adjust_delivery,
    list_order_refunds as svc_list_order_refunds,
    refund_order as svc_refund_order,
)
from core.reports import (  # noqa: E402
    get_org_ledger as svc_get_org_ledger,
    get_rider_statement as svc_get_rider_statement,
    preview_merchant_invoice as svc_preview_merchant_invoice,
)
from core.risk_vas import (  # noqa: E402
    charge_value_added as svc_charge_value_added,
    clawback_debt as svc_clawback_debt,
    get_dispute as svc_get_dispute,
    open_dispute as svc_open_dispute,
    resolve_dispute as svc_resolve_dispute,
)
from core.rules import (  # noqa: E402
    get_active_rule as svc_get_active_rule,
    publish_rule as svc_publish_rule,
)
from core.schema import migrate_schema  # noqa: E402
from core.treasury import (  # noqa: E402
    process_bank_return as svc_process_bank_return,
    reconcile_bank_statements as svc_reconcile_bank_statements,
    request_withdrawal as svc_request_withdrawal,
)
from core.utils import BizError  # noqa: E402
from db import (  # noqa: E402
    DatabaseManager,
    FaultInjectedError,
    get_actor_id,
    get_total_queries,
    request_scope,
)


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：组装全部三轮子域模块并统一管理事务边界与在线平滑迁表。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        with self.db.transaction(immediate=True) as conn:
            migrate_schema(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- Round 1 (#01–#12) --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_upsert_org(conn, payload)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_org_tree(conn, get_actor_id(), org_id, query)

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_update_store_status(conn, store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_upsert_rider(conn, payload)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_publish_rule(conn, payload)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_active_rule(conn, query)

    def create_order(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_create_order(conn, payload)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_complete_order(conn, order_id, payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_cancel_order(conn, order_id, payload)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_release_settlements(conn, payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_account_balance(conn, get_actor_id(), entity_id, query)

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_explain_order(conn, get_actor_id(), order_id, query)

    # -------------------- Round 2 (#13–#28) --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_upsert_campaign(conn, payload)

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_campaign(conn, campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_bind_coupon(conn, payload)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_override_contract(conn, payload)

    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_refund_order(conn, order_id, payload)

    def list_order_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_list_order_refunds(conn, get_actor_id(), order_id, query)

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_adjust_delivery(conn, order_id, payload)

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_open_dispute(conn, payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_resolve_dispute(conn, dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_dispute(conn, get_actor_id(), dispute_id, query)

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_charge_value_added(conn, payload)

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_clawback_debt(conn, payload)

    def settle_period_brackets(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_settle_period_brackets(conn, payload)

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_org_ledger(conn, get_actor_id(), org_id, query)

    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_rider_statement(conn, get_actor_id(), rider_id, query)

    def preview_merchant_invoice(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_preview_merchant_invoice(conn, get_actor_id(), merchant_id, query)

    # -------------------- Round 3 (#29–#38) --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_upsert_fx_rate(conn, payload)

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_fx_quote(conn, query)

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_transfer_store(conn, store_id, payload)

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_request_withdrawal(conn, payload)

    def reconcile_bank_statements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_reconcile_bank_statements(conn, payload)

    def process_bank_return(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_process_bank_return(conn, payload)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_close_period(conn, payload)

    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_get_periods_status(conn, query)

    def recalculate_annual_rebates(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return svc_recalculate_annual_rebates(conn, payload)

    def export_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.read_conn() as conn:
            return svc_export_audit_snapshot(conn, get_actor_id(), query)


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
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("JSON body must be an object")
            return obj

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

            static_get_routes = {
                "/api/v1/rules/active": app.get_active_rule,
                "/api/v1/fx-rates/quote": app.get_fx_quote,
                "/api/v1/periods/status": app.get_periods_status,
                "/api/v1/audit/snapshot": app.export_audit_snapshot,
            }

            actor_id, faw, stage = self._parse_fault_headers()
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    sfn = static_get_routes.get(path)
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
                        (_MERCH_INV_RE, app.preview_merchant_invoice),
                    ):
                        m = regex.match(path)
                        if m and unquote(m.group(1)) not in ("upsert", "open"):
                            status, resp = fn(unquote(m.group(1)), query)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except BizError as e:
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
                "/api/v1/debt/clawback": app.clawback_debt,
                "/api/v1/periods/settle-brackets": app.settle_period_brackets,
                "/api/v1/fx-rates/upsert": app.upsert_fx_rate,
                "/api/v1/withdrawals/request": app.request_withdrawal,
                "/api/v1/reconciliation/bank-statements": app.reconcile_bank_statements,
                "/api/v1/reconciliation/bank-return": app.process_bank_return,
                "/api/v1/periods/close": app.close_period,
                "/api/v1/rebates/recalculate": app.recalculate_annual_rebates,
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
                        (_ORD_REFUNDS_RE, app.refund_order),
                        (_ORD_ADJ_DELIV_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = pfn(unquote(m.group(1)), payload)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except BizError as e:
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
        db_manager.close_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
