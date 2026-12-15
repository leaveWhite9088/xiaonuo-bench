# -*- coding: utf-8 -*-
"""三方联合营销活动预算池与单次核销券。"""
from __future__ import annotations

from common import ApiError, dumps, loads, now_iso, parse_time, try_parse_time
from db import DatabaseManager
from money import AmountError, ZERO, dec, fmt, quant


class CampaignService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # ------------------------------------------------------------------ 活动池
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        campaign_id = str(payload.get("campaign_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        currency = str(payload.get("currency") or "").strip().upper()
        if not campaign_id or not country or not currency:
            raise ApiError(400, "INVALID_ARGUMENT", "campaign_id/country/currency 必填")
        try:
            cap = dec(payload.get("budget_cap"), "budget_cap")
            p = dec(payload.get("platform_ratio", "0"), "platform_ratio")
            a = dec(payload.get("agent_ratio", "0"), "agent_ratio")
            m = dec(payload.get("merchant_ratio", "0"), "merchant_ratio")
            min_order = dec(payload.get("min_order_amount", "0"), "min_order_amount")
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if cap < 0 or min_order < 0:
            raise ApiError(400, "INVALID_AMOUNT", "预算/门槛不能为负")
        if p < 0 or a < 0 or m < 0 or abs((p + a + m) - dec("1")) > dec("0.000001"):
            raise ApiError(400, "INVALID_RATIO", "platform/agent/merchant 出资比例之和必须为 1")
        allowed = payload.get("allowed_categories")
        allowed_json = dumps([str(x).upper() for x in allowed]) if allowed else None

        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if existing is None:
                seq = conn.execute("SELECT COALESCE(MAX(rowid), 0) + 1 AS n FROM campaigns").fetchone()["n"]
                conn.execute(
                    "INSERT INTO campaigns(campaign_id, country, currency, budget_cap, budget_used, "
                    "platform_ratio, agent_ratio, merchant_ratio, min_order_amount, allowed_categories, "
                    "effective_from, effective_to, recorded_at, created_seq) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (campaign_id, country, currency, fmt(cap, 2), "0.00",
                     str(p), str(a), str(m), str(min_order), allowed_json,
                     str(payload.get("effective_from") or now_iso()),
                     payload.get("effective_to"), payload.get("recorded_at"), int(seq)),
                )
            else:
                # 更新配置但保留已消耗预算，绝不清零预算池
                conn.execute(
                    "UPDATE campaigns SET country=?, currency=?, budget_cap=?, platform_ratio=?, "
                    "agent_ratio=?, merchant_ratio=?, min_order_amount=?, allowed_categories=?, "
                    "effective_from=?, effective_to=?, recorded_at=? WHERE campaign_id=?",
                    (country, currency, fmt(cap, 2), str(p), str(a), str(m), str(min_order),
                     allowed_json, str(payload.get("effective_from") or existing["effective_from"]),
                     payload.get("effective_to", existing["effective_to"]),
                     payload.get("recorded_at"), campaign_id),
                )
        return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt(cap, 2)}

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if camp is None:
                raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {campaign_id}")
            usages = conn.execute(
                "SELECT * FROM campaign_usages WHERE campaign_id=? ORDER BY id", (campaign_id,)
            ).fetchall()
            cutoff = try_parse_time(as_of)
            used = ZERO
            orders: set[str] = set()
            for u in usages:
                if cutoff is not None:
                    created = try_parse_time(u["created_at"])
                    if created is not None and created > cutoff:
                        continue
                    refunded_at = try_parse_time(u["refunded_at"]) if u["refunded_at"] else None
                    if int(u["refunded"]) and refunded_at is not None and refunded_at <= cutoff:
                        continue
                if int(u["refunded"]) and cutoff is None:
                    continue
                used += dec(u["used_amount"])
                orders.add(u["order_id"])
            cap = dec(camp["budget_cap"])
        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "currency": camp["currency"],
            "budget_cap": fmt(cap, 2),
            "budget_used": fmt(used, 2),
            "budget_remaining": fmt(cap - used, 2),
            "orders_count": len(orders),
        }

    # ------------------------------------------------------------------ 券
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        coupon_id = str(payload.get("coupon_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        if not coupon_id or not campaign_id:
            raise ApiError(400, "INVALID_ARGUMENT", "coupon_id/campaign_id 必填")
        try:
            amount = dec(payload.get("discount_amount"), "discount_amount")
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if amount <= 0:
            raise ApiError(400, "INVALID_AMOUNT", "discount_amount 必须为正")
        with self.db.transaction() as conn:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if camp is None:
                raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {campaign_id}")
            existing = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()
            if existing is not None:
                return 200, {"ok": True, "coupon_id": coupon_id,
                             "campaign_id": existing["campaign_id"], "status": existing["status"]}
            seq = conn.execute("SELECT COALESCE(MAX(rowid), 0) + 1 AS n FROM coupons").fetchone()["n"]
            conn.execute(
                "INSERT INTO coupons(coupon_id, campaign_id, discount_amount, user_id, expires_at, "
                "recorded_at, status, created_seq) VALUES(?,?,?,?,?,?,'ISSUED',?)",
                (coupon_id, campaign_id, str(amount), payload.get("user_id"),
                 payload.get("expires_at"), payload.get("recorded_at"), int(seq)),
            )
        return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}

    # ------------------------------------------------------------------ 下单侧
    def resolve_coupons(self, conn, raw_coupons, at: str, order_goods_total) -> list[dict]:
        """解析券列表、校验预算与有效期，返回标准化券规格（不落账）。"""
        if not raw_coupons:
            return []
        if not isinstance(raw_coupons, list):
            raise ApiError(400, "INVALID_ARGUMENT", "coupons 必须是数组")
        specs = []
        seen_coupons: set[str] = set()
        campaign_cost: dict[str, object] = {}
        for idx, raw in enumerate(raw_coupons):
            if not isinstance(raw, dict):
                raise ApiError(400, "INVALID_ARGUMENT", f"coupons[{idx}] 必须是对象")
            coupon_id = str(raw.get("coupon_id") or "").strip()
            if coupon_id and coupon_id in seen_coupons:
                raise ApiError(409, "DUPLICATE_COUPON", f"同一订单不可重复使用券 {coupon_id}")
            if coupon_id:
                seen_coupons.add(coupon_id)
            bound = None
            if coupon_id:
                bound = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()
            if bound is not None:
                if bound["status"] == "USED":
                    raise ApiError(409, "COUPON_USED", f"券 {coupon_id} 已被使用")
                if bound["status"] != "ISSUED":
                    raise ApiError(409, "COUPON_NOT_USABLE", f"券 {coupon_id} 状态 {bound['status']}")
                expires = try_parse_time(bound["expires_at"]) if bound["expires_at"] else None
                if expires is not None and parse_time(at) > expires:
                    raise ApiError(409, "COUPON_EXPIRED", f"券 {coupon_id} 已过期")
                campaign_id = bound["campaign_id"]
                amount = dec(bound["discount_amount"])
                camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
                if camp is None:
                    raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {campaign_id}")
                ratios = {"platform_ratio": camp["platform_ratio"], "agent_ratio": camp["agent_ratio"],
                          "merchant_ratio": camp["merchant_ratio"]}
                allowed = loads(camp["allowed_categories"], None)
            else:
                if raw.get("discount_amount") is None:
                    raise ApiError(400, "INVALID_ARGUMENT", f"coupons[{idx}].discount_amount 必填")
                amount = dec(raw.get("discount_amount"), "discount_amount")
                campaign_id = str(raw.get("campaign_id") or "").strip() or None
                camp = None
                if campaign_id:
                    camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
                    if camp is None:
                        raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {campaign_id}")
                ratios = {
                    "platform_ratio": raw.get("platform_ratio", camp["platform_ratio"] if camp else "0"),
                    "agent_ratio": raw.get("agent_ratio", camp["agent_ratio"] if camp else "0"),
                    "merchant_ratio": raw.get("merchant_ratio", camp["merchant_ratio"] if camp else "1"),
                }
                allowed = raw.get("allowed_categories")
                if allowed is None and camp is not None:
                    allowed = loads(camp["allowed_categories"], None)
            if amount <= 0:
                raise ApiError(400, "INVALID_AMOUNT", f"coupons[{idx}] 折扣必须为正")
            try:
                rr = [dec(ratios["platform_ratio"]), dec(ratios["agent_ratio"]), dec(ratios["merchant_ratio"])]
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            if any(x < 0 for x in rr) or abs(sum(rr, ZERO) - dec("1")) > dec("0.000001"):
                raise ApiError(400, "INVALID_RATIO", f"coupons[{idx}] 出资比例之和必须为 1")
            if camp is not None:
                start = try_parse_time(camp["effective_from"])
                end = try_parse_time(camp["effective_to"]) if camp["effective_to"] else None
                point = parse_time(at)
                if start is not None and point < start:
                    raise ApiError(409, "CAMPAIGN_NOT_STARTED", f"活动 {campaign_id} 尚未开始")
                if end is not None and point > end:
                    raise ApiError(409, "CAMPAIGN_EXPIRED", f"活动 {campaign_id} 已结束")
                min_order = dec(camp["min_order_amount"])
                if order_goods_total < min_order:
                    raise ApiError(409, "CAMPAIGN_MIN_ORDER",
                                   f"活动 {campaign_id} 门槛 {min_order} 未达标")
                p = quant(amount * dec(ratios["platform_ratio"]), 2)
                a = quant(amount * dec(ratios["agent_ratio"]), 2)
                cost = quant(p + a, 2)
                campaign_cost[campaign_id] = campaign_cost.get(campaign_id, ZERO) + cost
            specs.append({
                "coupon_id": coupon_id or None,
                "campaign_id": campaign_id,
                "discount_amount": str(amount),
                "platform_ratio": str(ratios["platform_ratio"]),
                "agent_ratio": str(ratios["agent_ratio"]),
                "merchant_ratio": str(ratios["merchant_ratio"]),
                "allowed_categories": allowed or [],
                "bound": bound is not None,
            })
        # 预算池硬约束：同活动多张券合并检查
        for campaign_id, cost in campaign_cost.items():
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            remaining = dec(camp["budget_cap"]) - dec(camp["budget_used"])
            if cost > remaining:
                raise ApiError(409, "CAMPAIGN_BUDGET_EXHAUSTED",
                               f"活动 {campaign_id} 剩余预算 {remaining} 不足以承担 {cost}")
        return specs

    def consume_coupons(self, conn, specs: list[dict], order_id: str, at: str) -> None:
        for spec in specs:
            campaign_id = spec.get("campaign_id")
            if campaign_id:
                p = quant(dec(spec["discount_amount"]) * dec(spec["platform_ratio"]), 2)
                a = quant(dec(spec["discount_amount"]) * dec(spec["agent_ratio"]), 2)
                cost = quant(p + a, 2)
                camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
                used = dec(camp["budget_used"]) + cost
                conn.execute("UPDATE campaigns SET budget_used=? WHERE campaign_id=?",
                             (str(used), campaign_id))
                conn.execute(
                    "INSERT INTO campaign_usages(campaign_id, order_id, coupon_id, used_amount, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (campaign_id, order_id, spec.get("coupon_id"), str(cost), at),
                )
            if spec.get("bound") and spec.get("coupon_id"):
                conn.execute(
                    "UPDATE coupons SET status='USED', used_order_id=?, used_at=? WHERE coupon_id=?",
                    (order_id, at, spec["coupon_id"]),
                )

    def refund_coupons_for_order(self, conn, order_id: str, at: str) -> None:
        """BEFORE_ACCEPT 全额无责取消：退回券状态并退还活动预算。"""
        usages = conn.execute(
            "SELECT * FROM campaign_usages WHERE order_id=? AND refunded=0", (order_id,)
        ).fetchall()
        for u in usages:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (u["campaign_id"],)).fetchone()
            if camp is not None:
                used = dec(camp["budget_used"]) - dec(u["used_amount"])
                if used < 0:
                    used = ZERO
                conn.execute("UPDATE campaigns SET budget_used=? WHERE campaign_id=?",
                             (str(used), u["campaign_id"]))
            conn.execute("UPDATE campaign_usages SET refunded=1, refunded_at=? WHERE id=?",
                         (at, u["id"]))
        conn.execute(
            "UPDATE coupons SET status='ISSUED', used_order_id=NULL, used_at=NULL "
            "WHERE used_order_id=? AND status='USED'", (order_id,),
        )
