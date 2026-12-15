# -*- coding: utf-8 -*-
"""#16 商家 / 门店专属协议覆盖。"""
from __future__ import annotations

from api.router import Router


def register(router: Router) -> None:
    router.post("/api/v1/contracts/override", override_contract)


def override_contract(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.contracts.upsert(conn, payload)
