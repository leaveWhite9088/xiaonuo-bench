# -*- coding: utf-8 -*-
"""#29–#38：汇率牌价、门店过户、提现、银行水单对账与退汇、会计期间关账、年度重算、审计快照。"""
from __future__ import annotations

from api.router import Router
from core import validate as v
from core.errors import bad_request


def register(router: Router) -> None:
    router.post("/api/v1/fx-rates/upsert", upsert_fx_rate)
    router.get("/api/v1/fx-rates/quote", fx_quote)
    router.post(r"^/api/v1/stores/(?P<store_id>[^/]+)/transfer$", transfer_store)
    router.post("/api/v1/withdrawals/request", request_withdrawal)
    router.post("/api/v1/reconciliation/bank-statements", bank_statements)
    router.post("/api/v1/reconciliation/bank-return", bank_return)
    router.post("/api/v1/periods/close", close_period)
    router.get("/api/v1/periods/status", periods_status)
    router.post("/api/v1/rebates/recalculate", recalculate_rebates)
    router.get("/api/v1/audit/snapshot", audit_snapshot)


def upsert_fx_rate(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.fx.upsert(conn, payload)


def fx_quote(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.fx.quote(conn, query.get("base"), query.get("quote"), query.get("date"),
                                     as_of=v.optional_time(query, "as_of"))


def transfer_store(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.transfers.transfer(conn, params["store_id"], payload)


def request_withdrawal(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.withdrawals.request(conn, payload)


def bank_statements(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.reconciliation.statements(conn, payload)


def bank_return(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.reconciliation.bank_return(conn, payload)


def close_period(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.periods.close(conn, payload)


def periods_status(app, conn, params, query, payload) -> tuple[int, dict]:
    country = (query.get("country") or "").strip().upper()
    if not country:
        raise bad_request("INVALID_REQUEST", "country 必填")
    return 200, app.services.periods.status(conn, country, as_of=v.optional_time(query, "as_of"))


def recalculate_rebates(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.rebates.recalculate(conn, payload)


def audit_snapshot(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.audit.snapshot(conn, as_of=v.optional_time(query, "as_of"))
