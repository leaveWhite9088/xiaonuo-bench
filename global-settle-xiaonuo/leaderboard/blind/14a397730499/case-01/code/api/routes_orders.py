# -*- coding: utf-8 -*-
"""#07 创建订单 / #08 完单结算 / #09 取消结算 / #12 单笔订单拆解与账本解释。"""
from __future__ import annotations

from api.router import Router
from core import validate as v
from domain.order import EVENT_CANCEL, EVENT_COMPLETE


def register(router: Router) -> None:
    router.post("/api/v1/orders/create", create_order)
    router.post(r"^/api/v1/orders/(?P<order_id>[^/]+)/complete$", complete_order)
    router.post(r"^/api/v1/orders/(?P<order_id>[^/]+)/cancel$", cancel_order)
    router.get(r"^/api/v1/orders/(?P<order_id>[^/]+)/explain$", explain_order)


def create_order(app, conn, params, query, payload) -> tuple[int, dict]:
    return app.services.orders.ingest_create(conn, payload)


def complete_order(app, conn, params, query, payload) -> tuple[int, dict]:
    return app.services.orders.ingest_terminal(conn, params["order_id"], payload, EVENT_COMPLETE)


def cancel_order(app, conn, params, query, payload) -> tuple[int, dict]:
    return app.services.orders.ingest_terminal(conn, params["order_id"], payload, EVENT_CANCEL)


def explain_order(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.queries.explain(conn, params["order_id"], as_of=v.optional_time(query, "as_of"))
