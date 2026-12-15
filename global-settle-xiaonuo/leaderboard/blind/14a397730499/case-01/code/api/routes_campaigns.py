# -*- coding: utf-8 -*-
"""#13 联合营销活动池 / #14 活动预算状态 / #15 发放绑定单次优惠券。"""
from __future__ import annotations

from api.router import Router
from core import validate as v


def register(router: Router) -> None:
    router.post("/api/v1/campaigns/upsert", upsert_campaign)
    router.get(r"^/api/v1/campaigns/(?P<campaign_id>[^/]+)$", get_campaign)
    router.post("/api/v1/coupons/bind", bind_coupon)


def upsert_campaign(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.campaigns.upsert(conn, payload)


def get_campaign(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.campaigns.get(conn, params["campaign_id"], as_of=v.optional_time(query, "as_of"))


def bind_coupon(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.campaigns.bind_coupon(conn, payload)
