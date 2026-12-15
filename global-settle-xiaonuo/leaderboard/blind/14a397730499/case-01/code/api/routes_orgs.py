# -*- coding: utf-8 -*-
"""#01 组织节点注册与变更 / #02 组织子树查询 / #03 门店营业状态变更。"""
from __future__ import annotations

from api.router import Router
from core import validate as v
from db import get_actor_id


def register(router: Router) -> None:
    router.post("/api/v1/orgs/upsert", upsert_org)
    router.get(r"^/api/v1/orgs/(?P<org_id>[^/]+)/tree$", org_tree)
    router.post(r"^/api/v1/stores/(?P<store_id>[^/]+)/status$", store_status)


def upsert_org(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.orgs.upsert(conn, payload)


def org_tree(app, conn, params, query, payload) -> tuple[int, dict]:
    body = app.services.orgs.subtree(
        conn, params["org_id"], as_of=v.optional_time(query, "as_of"), actor_id=get_actor_id()
    )
    return 200, body


def store_status(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.orgs.set_store_status(conn, params["store_id"], payload)
