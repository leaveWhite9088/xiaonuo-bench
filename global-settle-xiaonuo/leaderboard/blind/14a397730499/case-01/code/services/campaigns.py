# -*- coding: utf-8 -*-
"""联合营销活动池与单次核销券（#13–#15，以及 #07 下单时的券解析）。

预算纪律：平台与代理承担的补贴之和计入活动预算消耗，在**下单时**占用（与订单落库同一事务）；
活动剩余预算不足以支付当单补贴就当场 409 拒单，绝不扣穿。订单在 BEFORE_ACCEPT / 平台责任下全额无责取消时，
已核销的券退回可用并归还预算。并发抢单靠写闸门串行化，天然不会超扣。
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import asdict
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import ApiError, bad_request, conflict, not_found
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain.campaigns import (
    COUPON_ISSUED, COUPON_USED, Campaign, check_funding_ratios, parse_campaign, parse_coupon_bind,
)
from domain.coupons import CouponAllocation, CouponSpec, split_coupon
from domain.order import CreateRequest
from domain.pricing import OrderMoney
from services.rules import DEFAULT_DECIMALS, RuleService

USAGE_ACTIVE = "ACTIVE"
USAGE_RESTORED = "RESTORED"


class CampaignService:
    def __init__(self, rules: RuleService | None = None) -> None:
        self.rules = rules

    def _decimals(self, conn, currency: str, amount: Decimal) -> int:
        """活动金额的输出小数位：有国家规则定义了该币种就用规则的小数位，否则沿用报文自身的小数位。"""
        decimals = self.rules.decimals_for(conn, currency) if self.rules is not None else DEFAULT_DECIMALS
        has_rule = conn.execute("SELECT 1 FROM rules WHERE settlement_currency=? LIMIT 1", (currency,)).fetchone() is not None
        if not has_rule:
            return max(0, -amount.as_tuple().exponent)
        return decimals

    # -------------------- #13 创建或更新联合营销活动池 --------------------
    def upsert(self, conn, payload: dict) -> dict:
        campaign = parse_campaign(payload)
        decimals = self._decimals(conn, campaign.currency, campaign.budget_cap)
        chash = content_hash(payload)
        existing = conn.execute("SELECT content_hash FROM campaigns WHERE campaign_id=?", (campaign.campaign_id,)).fetchone()
        values = (
            campaign.country, campaign.currency, str(campaign.budget_cap), str(campaign.platform_ratio),
            str(campaign.agent_ratio), str(campaign.merchant_ratio), str(campaign.min_order_amount),
            None if campaign.allowed_categories is None else canonical_json(list(campaign.allowed_categories)),
            tu.key(campaign.effective_from), None if campaign.effective_to is None else tu.key(campaign.effective_to),
            tu.key(campaign.recorded_at), chash,
        )
        if existing is not None:
            if existing["content_hash"] != chash:
                # 更新活动配置；已占用的预算与订单数保持不动
                conn.execute(
                    "UPDATE campaigns SET country=?, currency=?, budget_cap=?, platform_ratio=?, agent_ratio=?,"
                    " merchant_ratio=?, min_order_amount=?, allowed_categories=?, effective_from=?, effective_to=?,"
                    " recorded_at=?, content_hash=? WHERE campaign_id=?",
                    (*values, campaign.campaign_id),
                )
        else:
            conn.execute(
                "INSERT INTO campaigns(campaign_id, country, currency, budget_cap, platform_ratio, agent_ratio,"
                " merchant_ratio, min_order_amount, allowed_categories, effective_from, effective_to, recorded_at,"
                " content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (campaign.campaign_id, *values),
            )
        fault_checkpoint("CAMPAIGN_UPSERTED")
        return {"ok": True, "campaign_id": campaign.campaign_id,
                "budget_cap": m.fmt_money(campaign.budget_cap, decimals),
                "duplicate": existing is not None and existing["content_hash"] == chash}

    # -------------------- #14 查询营销活动预算状态 --------------------
    def get(self, conn, campaign_id: str, as_of: dt.datetime | None = None) -> dict:
        row = self._row(conn, campaign_id)
        budget_used, orders_count = self.usage_totals(conn, campaign_id, as_of)
        cap = Decimal(row["budget_cap"])
        decimals = self._decimals(conn, row["currency"], cap)
        return {
            "ok": True, "campaign_id": campaign_id, "country": row["country"], "currency": row["currency"],
            "as_of": None if as_of is None else tu.fmt(as_of),
            "budget_cap": m.fmt_money(cap, decimals), "budget_used": m.fmt_money(budget_used, decimals),
            "budget_remaining": m.fmt_money(cap - budget_used, decimals), "orders_count": orders_count,
        }

    def usage_totals(self, conn, campaign_id: str, as_of: dt.datetime | None) -> tuple[Decimal, int]:
        """按核销流水重算预算占用与订单数；as_of 时点只看当时仍生效的核销（已退回的不计）。"""
        used = Decimal(0)
        count = 0
        rows = conn.execute(
            "SELECT platform_share, agent_share, status, recorded_at, restored_at FROM order_coupons WHERE campaign_id=?",
            (campaign_id,),
        )
        for row in rows:
            if as_of is not None:
                as_of_key = tu.key(as_of)
                if row["recorded_at"] > as_of_key:
                    continue
                if row["status"] != USAGE_ACTIVE and row["restored_at"] is not None and row["restored_at"] <= as_of_key:
                    continue
            elif row["status"] != USAGE_ACTIVE:
                continue
            used += Decimal(row["platform_share"]) + Decimal(row["agent_share"])
            count += 1
        return used, count

    # -------------------- #15 发放绑定单次优惠券 --------------------
    def bind_coupon(self, conn, payload: dict) -> dict:
        bind = parse_coupon_bind(payload)
        self._row(conn, bind.campaign_id)
        chash = content_hash(payload)
        existing = conn.execute("SELECT content_hash, status FROM coupons WHERE coupon_id=?", (bind.coupon_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("COUPON_CONFLICT", f"券 {bind.coupon_id} 已被内容不同的绑定请求占用")
            return {"ok": True, "coupon_id": bind.coupon_id, "campaign_id": bind.campaign_id,
                    "status": existing["status"], "duplicate": True}
        conn.execute(
            "INSERT INTO coupons(coupon_id, campaign_id, discount_amount, user_id, expires_at, status, bound_at,"
            " content_hash) VALUES (?,?,?,?,?,?,?,?)",
            (bind.coupon_id, bind.campaign_id, str(bind.discount_amount), bind.user_id,
             None if bind.expires_at is None else tu.key(bind.expires_at), COUPON_ISSUED, tu.key(bind.recorded_at), chash),
        )
        fault_checkpoint("COUPON_BOUND")
        return {"ok": True, "coupon_id": bind.coupon_id, "campaign_id": bind.campaign_id,
                "status": COUPON_ISSUED, "duplicate": False}

    # -------------------- 下单时的券解析 / 核销 / 退回 --------------------
    def resolve_for_order(self, conn, request: CreateRequest, money: OrderMoney,
                          ordered_at: dt.datetime) -> list[tuple[CouponSpec, CouponAllocation]]:
        """解析下单报文里的每一张券并摊到商品行；最后统一校验各活动的剩余预算。"""
        gross_by_line = {line.line_id: line.gross for line in money.lines}
        category_by_line = {line.line_id: line.category for line in money.lines}
        goods_gross = sum(gross_by_line.values(), Decimal(0))
        resolved: list[tuple[CouponSpec, CouponAllocation]] = []
        seen: set[str] = set()
        for index, item in enumerate(request.coupons):
            if not isinstance(item, dict):
                raise bad_request("INVALID_REQUEST", f"coupons[{index}] 必须是 JSON 对象")
            coupon_id = v.require_str(item, "coupon_id", max_len=64)
            if coupon_id in seen:
                raise ApiError(409, "COUPON_DUPLICATED", f"券 {coupon_id} 在同一订单里出现了多次")
            seen.add(coupon_id)
            row = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()
            campaign = None
            if row is not None:
                if row["status"] == COUPON_USED:
                    raise ApiError(409, "COUPON_ALREADY_USED", f"券 {coupon_id} 已被订单 {row['used_order_id']} 核销")
                if row["campaign_id"]:
                    campaign = self._campaign(conn, row["campaign_id"])
                allowed = json.loads(row["allowed_categories"]) if row["allowed_categories"] else (
                    campaign.allowed_categories if campaign is not None else None
                )
                # 预绑定的券没有自己的出资比例，继承所属活动当时的比例；临时券被退回后再用则沿用自带的
                def ratio(column: str, fallback: Decimal) -> Decimal:
                    return Decimal(row[column]) if row[column] is not None else fallback

                spec = CouponSpec(
                    coupon_id=coupon_id, campaign_id=row["campaign_id"], discount=Decimal(row["discount_amount"]),
                    platform_ratio=ratio("platform_ratio", campaign.platform_ratio if campaign else m.ONE),
                    agent_ratio=ratio("agent_ratio", campaign.agent_ratio if campaign else m.ZERO),
                    merchant_ratio=ratio("merchant_ratio", campaign.merchant_ratio if campaign else m.ZERO),
                    allowed_categories=tuple(allowed) if allowed else None,
                )
                if row["expires_at"] and ordered_at > tu.unkey(row["expires_at"]):
                    raise ApiError(409, "COUPON_EXPIRED", f"券 {coupon_id} 已于 {tu.fmt_key(row['expires_at'])} 过期")
            else:
                # 临时联合券：未预绑定，按报文给出的面额与出资比例现算（活动可选）
                spec = self._inline_spec(conn, item, index)
                if spec.campaign_id and not spec.allowed_categories:
                    # 没有限定品类的临时券沿用活动的限定品类
                    campaign = self._campaign(conn, spec.campaign_id)
                    spec = CouponSpec(
                        coupon_id=spec.coupon_id, campaign_id=spec.campaign_id, discount=spec.discount,
                        platform_ratio=spec.platform_ratio, agent_ratio=spec.agent_ratio, merchant_ratio=spec.merchant_ratio,
                        allowed_categories=campaign.allowed_categories,
                    )
            if campaign is not None:
                self._check_campaign(campaign, money, goods_gross, ordered_at)
            resolved.append((spec, split_coupon(spec, gross_by_line, category_by_line, money.decimals)))

        self._check_budget(conn, resolved, money.decimals)
        return resolved

    def _inline_spec(self, conn, item: dict, index: int) -> CouponSpec:
        prefix = f"coupons[{index}]"
        discount = item.get("discount_amount")
        if discount is None:
            raise bad_request("INVALID_AMOUNT", f"{prefix} 未预绑定的券必须提供 discount_amount")
        campaign_id = v.optional_str(item, "campaign_id", max_len=64)
        campaign = self._campaign(conn, campaign_id) if campaign_id else None
        # 出资比例：
        # - 一个都没传：挂了活动就整体继承活动当时的三方比例，没挂活动则必须给出比例；
        # - 传了任一比例：按契约 agent_ratio 缺省 0.00，商家 / 平台没传时继承活动（没挂活动则平台取“1 − 商家 − 代理”），
        #   最后校验三方之和为 1。
        given = {key: item[key] for key in ("platform_ratio", "agent_ratio", "merchant_ratio") if item.get(key) is not None}
        if not given:
            if campaign is None:
                raise bad_request("INVALID_REQUEST", f"{prefix} 未预绑定的券必须提供出资比例")
            platform_ratio, agent_ratio, merchant_ratio = campaign.platform_ratio, campaign.agent_ratio, campaign.merchant_ratio
        else:
            agent_ratio = m.parse_rate(given.get("agent_ratio", "0.00"), f"{prefix}.agent_ratio")
            merchant_ratio = m.parse_rate(
                given.get("merchant_ratio", campaign.merchant_ratio if campaign is not None else m.ZERO), f"{prefix}.merchant_ratio")
            if "platform_ratio" in given:
                platform_ratio = m.parse_rate(given["platform_ratio"], f"{prefix}.platform_ratio")
            elif campaign is not None:
                platform_ratio = campaign.platform_ratio
            else:
                platform_ratio = m.ONE - merchant_ratio - agent_ratio
                if platform_ratio < 0:
                    raise bad_request("INVALID_REQUEST", f"{prefix} 的 merchant_ratio + agent_ratio 不能大于 1")
            check_funding_ratios(platform_ratio, agent_ratio, merchant_ratio, prefix)
        allowed = item.get("allowed_categories")
        if allowed is not None and (not isinstance(allowed, list) or not all(isinstance(x, str) and x for x in allowed)):
            raise bad_request("INVALID_REQUEST", f"{prefix}.allowed_categories 必须是字符串数组")
        return CouponSpec(
            coupon_id=item["coupon_id"], campaign_id=campaign_id, discount=m.parse_positive(discount, f"{prefix}.discount_amount"),
            platform_ratio=platform_ratio, agent_ratio=agent_ratio, merchant_ratio=merchant_ratio,
            allowed_categories=tuple(allowed) if allowed else None,
        )

    def _check_campaign(self, campaign: Campaign, money: OrderMoney, goods_gross: Decimal, ordered_at: dt.datetime) -> None:
        if campaign.currency != money.currency:
            raise bad_request("INVALID_REQUEST", f"活动 {campaign.campaign_id} 的币种 {campaign.currency} 与订单结算币种 {money.currency} 不一致")
        if ordered_at < campaign.effective_from or (campaign.effective_to is not None and ordered_at > campaign.effective_to):
            raise ApiError(409, "CAMPAIGN_INACTIVE", f"活动 {campaign.campaign_id} 在下单时点不在有效期内的")
        if goods_gross < campaign.min_order_amount:
            raise ApiError(409, "CAMPAIGN_MIN_ORDER_NOT_MET",
                           f"订单商品金额 {m.fmt_money(goods_gross, money.decimals)} 低于活动 {campaign.campaign_id} 的起用门槛 {m.fmt_money(campaign.min_order_amount, money.decimals)}")

    def _check_budget(self, conn, resolved: list[tuple[CouponSpec, CouponAllocation]], money_decimals: int) -> None:
        needed: dict[str, Decimal] = {}
        for spec, allocation in resolved:
            if allocation.campaign_id:
                needed[allocation.campaign_id] = needed.get(allocation.campaign_id, Decimal(0)) + (
                    allocation.platform_share + allocation.agent_share
                )
        for campaign_id, amount in needed.items():
            row = conn.execute("SELECT budget_cap, budget_used FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if row is None:
                raise bad_request("INVALID_REQUEST", f"活动 {campaign_id} 不存在")
            remaining = Decimal(row["budget_cap"]) - Decimal(row["budget_used"])
            if amount > remaining:
                raise ApiError(409, "CAMPAIGN_BUDGET_EXHAUSTED",
                               f"活动 {campaign_id} 剩余预算 {m.fmt_money(remaining, money_decimals)}"
                               f" 不足以支付当单补贴 {m.fmt_money(amount, money_decimals)}")

    def consume(self, conn, order_id: str, resolved: list[tuple[CouponSpec, CouponAllocation]], recorded_at: dt.datetime) -> None:
        """下单落库：写核销流水、把券置为已使用、占用活动预算。"""
        recorded_key = tu.key(recorded_at)
        per_campaign: dict[str, Decimal] = {}
        counts: dict[str, int] = {}
        for spec, allocation in resolved:
            conn.execute(
                "INSERT INTO order_coupons(order_id, coupon_id, campaign_id, discount, merchant_share, platform_share,"
                " agent_share, status, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (order_id, spec.coupon_id, spec.campaign_id, str(allocation.discount), str(allocation.merchant_share),
                 str(allocation.platform_share), str(allocation.agent_share), USAGE_ACTIVE, recorded_key),
            )
            conn.execute(
                "INSERT INTO coupons(coupon_id, campaign_id, discount_amount, platform_ratio, agent_ratio, merchant_ratio,"
                " allowed_categories, status, bound_at, used_order_id, used_at, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(coupon_id) DO UPDATE SET status=excluded.status, used_order_id=excluded.used_order_id,"
                " used_at=excluded.used_at",
                (spec.coupon_id, spec.campaign_id, str(spec.discount), str(spec.platform_ratio), str(spec.agent_ratio),
                 str(spec.merchant_ratio), None if spec.allowed_categories is None else canonical_json(list(spec.allowed_categories)),
                 COUPON_USED, recorded_key, order_id, recorded_key, content_hash(asdict(spec))),
            )
            if spec.campaign_id:
                budget = allocation.platform_share + allocation.agent_share
                per_campaign[spec.campaign_id] = per_campaign.get(spec.campaign_id, Decimal(0)) + budget
                counts[spec.campaign_id] = counts.get(spec.campaign_id, 0) + 1
        for campaign_id, budget in per_campaign.items():
            conn.execute(
                "UPDATE campaigns SET budget_used = dec_add(budget_used, ?), orders_count = orders_count + ? WHERE campaign_id=?",
                (str(budget), counts[campaign_id], campaign_id),
            )

    def restore(self, conn, order_id: str, recorded_at: dt.datetime) -> int:
        """全额无责取消：把订单核销的券退回可用，并归还活动预算。"""
        recorded_key = tu.key(recorded_at)
        rows = conn.execute(
            "SELECT seq, coupon_id, campaign_id, platform_share, agent_share FROM order_coupons"
            " WHERE order_id=? AND status=? ORDER BY seq", (order_id, USAGE_ACTIVE),
        ).fetchall()
        for row in rows:
            conn.execute("UPDATE order_coupons SET status=?, restored_at=? WHERE seq=?", (USAGE_RESTORED, recorded_key, row["seq"]))
            conn.execute(
                "UPDATE coupons SET status=?, used_order_id=NULL, used_at=NULL WHERE coupon_id=? AND used_order_id=?",
                (COUPON_ISSUED, row["coupon_id"], order_id),
            )
            if row["campaign_id"]:
                conn.execute(
                    "UPDATE campaigns SET budget_used = dec_add(budget_used, ?), orders_count = orders_count - 1"
                    " WHERE campaign_id=?",
                    (str(-(Decimal(row["platform_share"]) + Decimal(row["agent_share"]))), row["campaign_id"]),
                )
        return len(rows)

    # -------------------- 内部 --------------------
    def _row(self, conn, campaign_id: str):
        row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
        if row is None:
            raise not_found("CAMPAIGN_NOT_FOUND", f"活动 {campaign_id} 不存在")
        return row

    def _campaign(self, conn, campaign_id: str) -> Campaign:
        row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
        if row is None:
            raise bad_request("INVALID_REQUEST", f"活动 {campaign_id} 不存在")
        allowed = json.loads(row["allowed_categories"]) if row["allowed_categories"] else None
        return Campaign(
            campaign_id=row["campaign_id"], country=row["country"], currency=row["currency"], budget_cap=Decimal(row["budget_cap"]),
            platform_ratio=Decimal(row["platform_ratio"]), agent_ratio=Decimal(row["agent_ratio"]),
            merchant_ratio=Decimal(row["merchant_ratio"]), min_order_amount=Decimal(row["min_order_amount"]),
            allowed_categories=tuple(allowed) if allowed else None, effective_from=tu.unkey(row["effective_from"]),
            effective_to=None if row["effective_to"] is None else tu.unkey(row["effective_to"]),
            recorded_at=tu.unkey(row["recorded_at"]),
        )
