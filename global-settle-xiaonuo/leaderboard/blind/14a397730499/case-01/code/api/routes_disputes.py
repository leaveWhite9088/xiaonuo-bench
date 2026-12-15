# -*- coding: utf-8 -*-
"""#20 立案冻结 / #21 仲裁结案 / #22 争议详情 / #23 增值服务费 / #24 穿仓欠款追偿。"""
from __future__ import annotations

from api.router import Router
from core import validate as v
from db import get_actor_id


def register(router: Router) -> None:
    router.post("/api/v1/disputes/open", open_dispute)
    router.post(r"^/api/v1/disputes/(?P<dispute_id>[^/]+)/resolve$", resolve_dispute)
    router.get(r"^/api/v1/disputes/(?P<dispute_id>[^/]+)$", get_dispute)
    router.post("/api/v1/value-added/charge", value_added_charge)
    router.post("/api/v1/debt/clawback", clawback)


def open_dispute(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.disputes.open(conn, payload)


def resolve_dispute(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.disputes.resolve(conn, params["dispute_id"], payload)


def get_dispute(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.disputes.get(
        conn, params["dispute_id"], actor_id=get_actor_id(), as_of=v.optional_time(query, "as_of")
    )


def value_added_charge(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.charges.value_added_charge(conn, payload)


def clawback(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.debt.clawback(conn, payload)
