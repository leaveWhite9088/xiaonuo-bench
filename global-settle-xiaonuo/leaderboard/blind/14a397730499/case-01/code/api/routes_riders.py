# -*- coding: utf-8 -*-
"""#04 骑手档案注册与更新。"""
from __future__ import annotations

from api.router import Router


def register(router: Router) -> None:
    router.post("/api/v1/riders/upsert", upsert_rider)


def upsert_rider(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.riders.upsert(conn, payload)
