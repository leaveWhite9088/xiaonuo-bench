# -*- coding: utf-8 -*-
"""#05 国家清结算规则发布 / #06 查询当前命中规则。"""
from __future__ import annotations

from api.router import Router
from core import validate as v
from core.errors import bad_request, not_found


def register(router: Router) -> None:
    router.post("/api/v1/rules/publish", publish_rule)
    router.get("/api/v1/rules/active", active_rule)


def publish_rule(app, conn, params, query, payload) -> tuple[int, dict]:
    return 200, app.services.rules.publish(conn, payload)


def active_rule(app, conn, params, query, payload) -> tuple[int, dict]:
    country = (query.get("country") or "").strip().upper()
    if not country:
        raise bad_request("INVALID_REQUEST", "country 必填")
    rule = app.services.rules.active_at(
        conn, country, at=v.optional_time(query, "at"), as_of=v.optional_time(query, "as_of")
    )
    if rule is None:
        raise not_found("RULE_NOT_FOUND", f"国家 {country} 没有命中的清结算规则")
    return 200, {
        "ok": True,
        "rule_id": rule.rule_id,
        "country": rule.country,
        "settlement_currency": rule.settlement_currency,
        "currency_decimals": rule.currency_decimals,
        "tax_mode": rule.tax_mode,
    }
