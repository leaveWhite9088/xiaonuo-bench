#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（三轮增量演进：当前已装配 Round 1 全部 12 个接口）。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

模块拆分：
    money/timeutil  定点货币与时间基础设施
    schema          幂等建表与在线平滑迁移
    orgs            组织/门店/骑手档案与可见性 ACL
    rules           国家清结算规则多版本
    settlement      五方分账纯计算引擎
    orders          订单两阶段生命周期、乱序暂存与幂等
    ledger          分录账本、T+N 释放、账户余额与订单解释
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

from db import (  # noqa: E402
    DatabaseManager,
    FaultInjectedError,
    get_actor_id,
    get_total_queries,
    request_scope,
)
import accounts  # noqa: E402
import audit  # noqa: E402
import brackets  # noqa: E402
import campaigns  # noqa: E402
import contracts  # noqa: E402
import disputes  # noqa: E402
import fx  # noqa: E402
import ledger  # noqa: E402
import orders  # noqa: E402
import orgs  # noqa: E402
import periods  # noqa: E402
import rebates  # noqa: E402
import refunds  # noqa: E402
import reports  # noqa: E402
import rules  # noqa: E402
import transfers  # noqa: E402
import treasury  # noqa: E402
from schema import init_schema  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：按模块装配各轮契约方法。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        """初始化或在线平滑迁移数据库表结构与索引（切勿删表清空已有线上数据！）。"""
        with self.db.transaction() as conn:
            init_schema(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- Round 1：组织 / 门店 / 骑手 --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return orgs.upsert_org(conn, payload)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return orgs.get_org_tree(conn, org_id, query)

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return orgs.update_store_status(conn, store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return orgs.upsert_rider(conn, payload)

    # -------------------- Round 1：规则 --------------------
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return rules.publish_rule(conn, payload)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return rules.get_active_rule_endpoint(conn, query)

    # -------------------- Round 1：订单生命周期 --------------------
    def create_order(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            try:
                return orders.create_order(conn, payload)
            except orders.OrderError as e:
                return e.status, e.payload

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            try:
                return orders.complete_order(conn, order_id, payload)
            except orders.OrderError as e:
                return e.status, e.payload

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            try:
                return orders.cancel_order(conn, order_id, payload)
            except orders.OrderError as e:
                return e.status, e.payload

    # -------------------- Round 1：结算释放 / 账户 / 解释 --------------------
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return ledger.release_settlements(conn, payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            can_view = orgs.can_view_account(conn, get_actor_id(), entity_id)
            return accounts.get_account_balance(conn, can_view, entity_id, query)

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return ledger.explain_order(conn, get_actor_id(), order_id, query)

    # -------------------- Round 2：活动池 / 优惠券 / 协议 --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return campaigns.upsert_campaign(conn, payload)

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return campaigns.get_campaign(conn, campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return campaigns.bind_coupon(conn, payload)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return contracts.upsert_contract(conn, payload)

    # -------------------- Round 2：退款 / 补贴调整 --------------------
    def submit_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return refunds.submit_refund(conn, order_id, payload)

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return refunds.list_refunds(conn, get_actor_id(), order_id, query)

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return refunds.adjust_delivery(conn, order_id, payload)

    # -------------------- Round 2：争议 / 扣费 / 欠款 / 阶梯清算 --------------------
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return disputes.open_dispute(conn, payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return disputes.resolve_dispute(conn, dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return disputes.get_dispute(conn, get_actor_id(), dispute_id, query)

    def value_added_charge(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return disputes.value_added_charge(conn, payload)

    def debt_clawback(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return accounts.clawback(conn, payload)

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return brackets.settle_brackets(conn, payload)

    # -------------------- Round 2：多视角审计报表 --------------------
    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return reports.org_ledger(conn, get_actor_id(), org_id, query)

    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return reports.rider_statement(conn, get_actor_id(), rider_id, query)

    def invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return reports.invoice_preview(conn, get_actor_id(), merchant_id, query)

    # -------------------- Round 3：汇率 / 过户 --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return fx.upsert_fx_rate(conn, payload)

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return fx.get_fx_quote(conn, query)

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return transfers.transfer_store(conn, store_id, payload)

    # -------------------- Round 3：司库（提现 / 水单 / 退汇） --------------------
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return treasury.request_withdrawal(conn, payload)

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        try:
            with self.db.transaction() as conn:
                return treasury.import_bank_statements(conn, payload)
        except treasury.TreasuryError as e:
            # atomic 批次：异常已触发整批回滚
            return e.status, e.payload

    def bank_return(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return treasury.bank_return(conn, payload)

    # -------------------- Round 3：关账 / 返点 / 审计 --------------------
    def close_period(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return periods.close_period(conn, payload)

    def periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return periods.periods_status(conn, query)

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return rebates.recalculate_rebates(conn, payload)

    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            return audit.audit_snapshot(conn, get_actor_id(), query)


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_CAMPAIGN_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_ORD_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORD_ADJUST_DELIVERY_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_DISPUTE_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_RIDER_STATEMENT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_INVOICE_PREVIEW_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")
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
                        status, resp = app.get_fx_quote(query)
                        self._send_json(status, resp)
                        return
                    if path == "/api/v1/periods/status":
                        status, resp = app.periods_status(query)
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
                        (_ORD_REFUNDS_RE, app.list_refunds),
                        (_DISPUTE_RE, app.get_dispute),
                        (_ORG_LEDGER_RE, app.org_ledger),
                        (_RIDER_STATEMENT_RE, app.rider_statement),
                        (_INVOICE_PREVIEW_RE, app.invoice_preview),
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
                "/api/v1/value-added/charge": app.value_added_charge,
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
                        (_ORD_COMPLETE_RE, app.complete_order),
                        (_ORD_CANCEL_RE, app.cancel_order),
                        (_ORD_REFUNDS_RE, app.submit_refund),
                        (_ORD_ADJUST_DELIVERY_RE, app.adjust_delivery),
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
