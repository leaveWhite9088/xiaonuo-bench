#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（全量三轮 #01–#38 共 38 个业务接口）。

启动方式（契约固定）：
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

from campaign_service import bind_coupon, get_campaign_status, upsert_campaign  # noqa: E402
from contract_service import override_contract, settle_monthly_brackets  # noqa: E402
from db import (  # noqa: E402
    DatabaseManager,
    FaultInjectedError,
    get_actor_id,
    get_total_queries,
    request_scope,
)
from fx_service import get_fx_quote, upsert_fx_rate  # noqa: E402
from ledger_service import get_account_balance, release_settlements  # noqa: E402
from money import ConflictError, ForbiddenError, NotFoundError, ValidationError  # noqa: E402
from order_service import cancel_order, complete_order, create_order, explain_order  # noqa: E402
from org_service import (  # noqa: E402
    get_org_tree,
    transfer_store,
    update_store_status,
    upsert_org,
    upsert_rider,
)
from period_service import (  # noqa: E402
    close_period,
    get_audit_snapshot,
    get_periods_status,
    recalculate_rebates,
)
from refund_service import adjust_delivery, create_refund, list_order_refunds  # noqa: E402
from report_service import (  # noqa: E402
    get_merchant_invoice_preview,
    get_org_ledger,
    get_rider_statement,
)
from risk_service import (  # noqa: E402
    charge_value_added,
    clawback_debt,
    get_dispute,
    open_dispute,
    resolve_dispute,
)
from rule_service import get_active_rule, publish_rule  # noqa: E402
from schema import init_and_migrate_schema  # noqa: E402
from treasury_service import (  # noqa: E402
    import_bank_statements,
    process_bank_return,
    request_withdrawal,
)


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：组装各领域模块并统一管理事务边界与异常映射。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        """初始化或在线平滑迁移数据库表结构与索引（严禁删表清空已有线上数据）。"""
        with self.db.transaction(immediate=True) as conn:
            init_and_migrate_schema(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    def _run_tx(self, fn, *, immediate: bool = True) -> tuple[int, dict]:
        try:
            with self.db.transaction(immediate=immediate) as conn:
                res = fn(conn)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], int):
                return res
            return 200, res
        except ValidationError as exc:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(exc)}
        except ForbiddenError:
            return 403, {"ok": False, "error": "FORBIDDEN"}
        except NotFoundError as exc:
            return 404, {"ok": False, "error": "NOT_FOUND", "detail": str(exc)}
        except ConflictError as exc:
            return 409, {"ok": False, "error": str(exc)}

    # -------------------- Round 1 (#01–#12) --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: upsert_org(conn, payload), immediate=True)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(lambda conn: get_org_tree(conn, actor, org_id, as_of=query.get("as_of")), immediate=False)

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: update_store_status(conn, store_id, payload), immediate=True)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: upsert_rider(conn, payload), immediate=True)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: publish_rule(conn, payload), immediate=True)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        def _q(conn):
            rule = get_active_rule(conn, query.get("country", ""), query.get("at", ""), as_of=query.get("as_of"))
            return {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": rule["currency_decimals"],
                "tax_mode": rule["tax_mode"],
            }

        return self._run_tx(_q, immediate=False)

    def create_order(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: create_order(conn, payload), immediate=True)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: complete_order(conn, order_id, payload), immediate=True)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: cancel_order(conn, order_id, payload), immediate=True)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: release_settlements(conn, payload), immediate=True)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(
            lambda conn: get_account_balance(conn, actor, entity_id, query.get("currency", ""), as_of=query.get("as_of")),
            immediate=False,
        )

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(lambda conn: explain_order(conn, actor, order_id, as_of=query.get("as_of")), immediate=False)

    # -------------------- Round 2 (#13–#28) --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: upsert_campaign(conn, payload), immediate=True)

    def get_campaign_status(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self._run_tx(
            lambda conn: get_campaign_status(conn, campaign_id, as_of=query.get("as_of")),
            immediate=False,
        )

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: bind_coupon(conn, payload), immediate=True)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: override_contract(conn, payload), immediate=True)

    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: create_refund(conn, order_id, payload), immediate=True)

    def list_order_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(
            lambda conn: list_order_refunds(conn, actor, order_id, as_of=query.get("as_of")),
            immediate=False,
        )

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: adjust_delivery(conn, order_id, payload), immediate=True)

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: open_dispute(conn, payload), immediate=True)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: resolve_dispute(conn, dispute_id, payload), immediate=True)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(
            lambda conn: get_dispute(conn, actor, dispute_id, as_of=query.get("as_of")),
            immediate=False,
        )

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: charge_value_added(conn, payload), immediate=True)

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: clawback_debt(conn, payload), immediate=True)

    def settle_monthly_brackets(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: settle_monthly_brackets(conn, payload), immediate=True)

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(
            lambda conn: get_org_ledger(
                conn,
                actor,
                org_id,
                period=query.get("period"),
                as_of=query.get("as_of"),
                attribution_mode=query.get("attribution_mode", "OCCURRENCE"),
            ),
            immediate=False,
        )

    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(
            lambda conn: get_rider_statement(
                conn,
                actor,
                rider_id,
                currency=query.get("currency"),
                period=query.get("period"),
                as_of=query.get("as_of"),
            ),
            immediate=False,
        )

    def get_merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(
            lambda conn: get_merchant_invoice_preview(
                conn,
                actor,
                merchant_id,
                period=query.get("period", ""),
                currency=query.get("currency", ""),
                as_of=query.get("as_of"),
            ),
            immediate=False,
        )

    # -------------------- Round 3 (#29–#38) --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: upsert_fx_rate(conn, payload), immediate=True)

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        return self._run_tx(
            lambda conn: get_fx_quote(
                conn,
                query.get("base", ""),
                query.get("quote", ""),
                query.get("date", ""),
                as_of=query.get("as_of"),
            ),
            immediate=False,
        )

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: transfer_store(conn, store_id, payload), immediate=True)

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: request_withdrawal(conn, payload), immediate=True)

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: import_bank_statements(conn, payload), immediate=True)

    def process_bank_return(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: process_bank_return(conn, payload), immediate=True)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: close_period(conn, payload), immediate=True)

    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        return self._run_tx(
            lambda conn: get_periods_status(conn, query.get("country", ""), as_of=query.get("as_of")),
            immediate=False,
        )

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        return self._run_tx(lambda conn: recalculate_rebates(conn, payload), immediate=True)

    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        return self._run_tx(lambda conn: get_audit_snapshot(conn, actor, as_of=query.get("as_of")), immediate=False)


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
            static_get = {
                "/api/v1/rules/active": app.get_active_rule,
                "/api/v1/fx-rates/quote": app.get_fx_quote,
                "/api/v1/periods/status": app.get_periods_status,
                "/api/v1/audit/snapshot": app.get_audit_snapshot,
            }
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
                        (_CAMPAIGN_GET_RE, app.get_campaign_status),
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
                "/api/v1/periods/settle-brackets": app.settle_monthly_brackets,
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
