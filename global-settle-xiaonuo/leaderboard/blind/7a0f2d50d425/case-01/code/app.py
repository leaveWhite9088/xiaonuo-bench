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
import functools
import json
import re
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from db import DatabaseManager, FaultInjectedError, get_actor_id, get_total_queries, request_scope  # noqa: E402
from money import ApiError  # noqa: E402
import acct_periods, audit, campaigns, contracts, disputes, fx, ledger, orders, orgs, rebates, refunds, reports, rules, schema, transfers, withdrawals  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


def _guard(fn):
    """统一把业务异常转换为 (status, body)；其余异常（含故障注入）继续上抛由网关返回 500。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ApiError as e:
            return e.status, e.body()
    return wrapper


class SettlementApplication:
    """业务服务门面：只做路由到各领域模块的薄委托，不含业务规则。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        """版本化在线迁移（幂等建表/加列，绝不删表清空老数据）。"""
        with self.db._init_lock:
            with self.db.transaction() as conn:
                schema.migrate(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- Round 1 --------------------
    @_guard
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return orgs.upsert_org(self.db, payload)

    @_guard
    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return orgs.get_org_tree(self.db, get_actor_id(), org_id, query)

    @_guard
    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return orgs.update_store_status(self.db, store_id, payload)

    @_guard
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        return orgs.upsert_rider(self.db, payload)

    @_guard
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return rules.publish_rule(self.db, payload)

    @_guard
    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        return rules.get_active_rule(self.db, query)

    @_guard
    def create_order(self, payload: dict) -> tuple[int, dict]:
        return orders.create_order(self.db, payload)

    @_guard
    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return orders.complete_order(self.db, order_id, payload)

    @_guard
    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return orders.cancel_order(self.db, order_id, payload)

    @_guard
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        return ledger.release_settlements(self.db, payload)

    @_guard
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return ledger.get_balance(self.db, get_actor_id(), entity_id, query)

    @_guard
    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return orders.explain_order(self.db, get_actor_id(), order_id, query)
    # -------------------- Round 2 --------------------
    @_guard
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        return campaigns.upsert_campaign(self.db, payload)

    @_guard
    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return campaigns.get_campaign(self.db, campaign_id, query)

    @_guard
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        return campaigns.bind_coupon(self.db, payload)

    @_guard
    def override_contract(self, payload: dict) -> tuple[int, dict]:
        return contracts.upsert_contract(self.db, payload)

    @_guard
    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return refunds.refund_order(self.db, order_id, payload)

    @_guard
    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return refunds.list_refunds(self.db, get_actor_id(), order_id, query)

    @_guard
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return refunds.adjust_delivery(self.db, order_id, payload)

    @_guard
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        return disputes.open_dispute(self.db, payload)

    @_guard
    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        return disputes.resolve_dispute(self.db, dispute_id, payload)

    @_guard
    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return disputes.get_dispute(self.db, get_actor_id(), dispute_id, query)

    @_guard
    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        return disputes.charge_value_added(self.db, payload)

    @_guard
    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        return disputes.clawback_debt(self.db, payload)

    @_guard
    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        return reports.settle_brackets(self.db, payload)

    @_guard
    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return reports.org_ledger(self.db, get_actor_id(), org_id, query)

    @_guard
    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return reports.rider_statement(self.db, get_actor_id(), rider_id, query)

    @_guard
    def invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return reports.invoice_preview(self.db, get_actor_id(), merchant_id, query)


    # -------------------- Round 3 --------------------
    @_guard
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return fx.upsert_rate(self.db, payload)

    @_guard
    def quote_fx(self, query: dict[str, str]) -> tuple[int, dict]:
        return fx.quote(self.db, query)

    @_guard
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return transfers.transfer_store(self.db, store_id, payload)

    @_guard
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return withdrawals.request_withdrawal(self.db, payload)

    @_guard
    def import_statements(self, payload: dict) -> tuple[int, dict]:
        return withdrawals.import_statements(self.db, payload)

    @_guard
    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return withdrawals.bank_return(self.db, payload)

    @_guard
    def close_period(self, payload: dict) -> tuple[int, dict]:
        return acct_periods.close_period(self.db, payload)

    @_guard
    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        return acct_periods.period_status(self.db, query)

    @_guard
    def recalc_rebates(self, payload: dict) -> tuple[int, dict]:
        return rebates.recalculate(self.db, payload)

    @_guard
    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        return audit.snapshot(self.db, get_actor_id() if get_actor_id() else "HQ", query)


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")
_CAMPAIGN_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ADJ_DELIV_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_DISPUTE_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_RIDER_STMT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_INVOICE_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")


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
                    if path == "/api/v1/rules/active":
                        status, resp = app.get_active_rule(query)
                        self._send_json(status, resp)
                        return

                    for regex, fn in (
                        (_ORG_TREE_RE, app.get_org_tree),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_EXPLAIN_RE, app.explain_order),
                        (_CAMPAIGN_RE, app.get_campaign),
                        (_REFUNDS_RE, app.list_refunds),
                        (_DISPUTE_RE, app.get_dispute),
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
                "/api/v1/reconciliation/bank-statements": app.import_statements,
                "/api/v1/reconciliation/bank-return": app.bank_return,
                "/api/v1/periods/close": app.close_period,
                "/api/v1/rebates/recalculate": app.recalc_rebates,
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
                        (_REFUNDS_RE, app.refund_order),
                        (_TRANSFER_RE, app.transfer_store),
                        (_ADJ_DELIV_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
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
