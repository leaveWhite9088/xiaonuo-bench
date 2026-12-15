# -*- coding: utf-8 -*-
"""#10 担保期满待结算资金释放。"""
from __future__ import annotations

from api.router import Router


def register(router: Router) -> None:
    router.post("/api/v1/settlements/release", release_settlements)


def release_settlements(app, conn, params, query, payload) -> tuple[int, dict]:
    return app.services.releases.release(conn, payload)
