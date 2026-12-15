# -*- coding: utf-8 -*-
"""接口适配层（api）：解析路径/查询参数 → 调用应用服务 → 返回状态码与响应体。按业务域分模块登记路由。"""
from __future__ import annotations

from api import (
    routes_accounts,
    routes_campaigns,
    routes_contracts,
    routes_disputes,
    routes_orders,
    routes_orgs,
    routes_refunds,
    routes_riders,
    routes_reports,
    routes_rules,
    routes_settlements,
    routes_treasury,
)
from api.router import Router


def build_router() -> Router:
    router = Router()
    routes_orgs.register(router)
    routes_riders.register(router)
    routes_rules.register(router)
    routes_orders.register(router)
    routes_settlements.register(router)
    routes_accounts.register(router)
    routes_campaigns.register(router)
    routes_contracts.register(router)
    routes_refunds.register(router)
    routes_disputes.register(router)
    routes_reports.register(router)
    routes_treasury.register(router)
    return router
