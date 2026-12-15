# -*- coding: utf-8 -*-
"""#17 售后退款 / #18 退款列表 / #19 已完单追加骑手补贴。"""
from __future__ import annotations

from api.router import Router
from core import validate as v
from core.errors import not_found
from db import get_actor_id
from services import access
from services.order_repo import load_order


def register(router: Router) -> None:
    router.post(r"^/api/v1/orders/(?P<order_id>[^/]+)/refunds$", submit_refund)
    router.get(r"^/api/v1/orders/(?P<order_id>[^/]+)/refunds$", list_refunds)
    router.post(r"^/api/v1/orders/(?P<order_id>[^/]+)/adjust-delivery$", adjust_delivery)


def submit_refund(app, conn, params, query, payload) -> tuple[int, dict]:
    return app.services.refunds.ingest(conn, params["order_id"], payload)


def list_refunds(app, conn, params, query, payload) -> tuple[int, dict]:
    order_id = params["order_id"]
    order = load_order(conn, order_id)
    if order is None:
        raise not_found("ORDER_NOT_FOUND", f"订单 {order_id} 不存在")
    access.ensure_order_visible(conn, app.services.orgs, get_actor_id(), order)
    return 200, app.services.refunds.listing(conn, order_id, as_of=v.optional_time(query, "as_of"))


def adjust_delivery(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.charges.adjust_delivery(conn, params["order_id"], payload)
