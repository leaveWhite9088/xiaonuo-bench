# -*- coding: utf-8 -*-
"""#25 月度超额累进阶梯清算回补 / #26 组织账本 / #27 骑手对账单 / #28 商家发票预览。"""
from __future__ import annotations

from api.router import Router
from core import validate as v
from db import get_actor_id


def register(router: Router) -> None:
    router.post("/api/v1/periods/settle-brackets", settle_brackets)
    router.get(r"^/api/v1/orgs/(?P<org_id>[^/]+)/ledger$", org_ledger)
    router.get(r"^/api/v1/riders/(?P<rider_id>[^/]+)/statement$", rider_statement)
    router.get(r"^/api/v1/merchants/(?P<merchant_id>[^/]+)/invoices/preview$", invoice_preview)


def settle_brackets(app, conn, params, query, payload) -> tuple[int, dict]:
    return app.services.brackets.settle(conn, payload)


def org_ledger(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.reports.org_ledger(
        conn, params["org_id"], actor_id=get_actor_id(), period=query.get("period") or None,
        as_of=v.optional_time(query, "as_of"), attribution_mode=query.get("attribution_mode") or "OCCURRENCE",
    )


def rider_statement(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.reports.rider_statement(
        conn, params["rider_id"], actor_id=get_actor_id(), currency=query.get("currency"),
        period=query.get("period") or None, as_of=v.optional_time(query, "as_of"),
    )


def invoice_preview(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.reports.invoice_preview(
        conn, params["merchant_id"], actor_id=get_actor_id(), period=query.get("period") or None,
        currency=query.get("currency"), as_of=v.optional_time(query, "as_of"),
    )
