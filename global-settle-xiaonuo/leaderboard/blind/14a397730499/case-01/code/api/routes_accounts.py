# -*- coding: utf-8 -*-
"""#11 实体多资金池账户查询。"""
from __future__ import annotations

from api.router import Router
from core import validate as v


def register(router: Router) -> None:
    router.get(r"^/api/v1/accounts/(?P<entity_id>[^/]+)/balance$", account_balance)


def account_balance(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.queries.balance(
        conn, params["entity_id"], query.get("currency"), as_of=v.optional_time(query, "as_of")
    )
