# -*- coding: utf-8 -*-
"""三方联合营销活动预算池与单次核销优惠券（#13–#15 + 下单券解析）。

- 预算消耗 budget_used = 平台 + 代理出资部分；高并发下在同一写事务内校验并扣减，
  剩余预算不足以支付当单补贴时当场 409 拒单，绝不扣穿；
- 绑定券单次核销：下单置 USED，重复用 / 已过期 409；
  BEFORE_ACCEPT（或平台责任）全额无责取消时退回可用并退还预算。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal

from money import MoneyError, fmt_money, parse_decimal, quantize
from settlement import DiscountAllocation, OrderLine, allocate_discount, combine_allocations
from timeutil import parse_ts


class CampaignError(Exception):
    def __init__(self, status: int, payload: dict) -> None:
        super().__init__(payload.get("error"))
        self.status = status
        self.payload = payload


@dataclass
class ResolvedCoupon:
    coupon_id: str | None          # 绑定券 id（临时券为 None）
    campaign_id: str | None
    discount: Decimal
    platform_ratio: Decimal
    agent_ratio: Decimal
    merchant_ratio: Decimal
    allowed_categories: list[str]

    @property
    def subsidy_platform(self) -> Decimal:
        return self.discount * self.platform_ratio

    @property
    def subsidy_agent(self) -> Decimal:
        return self.discount * self.agent_ratio


# ---------------------------------------------------------------- #13 活动池

def upsert_campaign(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    campaign_id = payload.get("campaign_id")
    if not campaign_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "campaign_id 必填"}
    try:
        budget_cap = parse_decimal(payload.get("budget_cap"), "budget_cap")
        pr = parse_decimal(payload.get("platform_ratio") or "0", "platform_ratio")
        ar = parse_decimal(payload.get("agent_ratio") or "0", "agent_ratio")
        mr = parse_decimal(payload.get("merchant_ratio") or "0", "merchant_ratio")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    if quantize(pr + ar + mr, 6) != Decimal("1"):
        return 400, {"ok": False, "error": "INVALID_RATIO",
                     "detail": "platform_ratio + agent_ratio + merchant_ratio 必须等于 1"}

    existing = conn.execute(
        "SELECT campaign_id FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if existing is not None:
        conn.execute(
            """UPDATE campaigns SET country = ?, currency = ?, budget_cap = ?,
               platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
               min_order_amount = ?, allowed_categories_json = ?,
               effective_from = ?, effective_to = ?, recorded_at = ?
               WHERE campaign_id = ?""",
            (payload.get("country"), payload.get("currency"), str(budget_cap),
             str(pr), str(ar), str(mr),
             payload.get("min_order_amount"),
             json.dumps(payload.get("allowed_categories") or []),
             payload.get("effective_from"), payload.get("effective_to"),
             payload.get("recorded_at"), campaign_id),
        )
    else:
        conn.execute(
            """INSERT INTO campaigns
               (campaign_id, country, currency, budget_cap, platform_ratio, agent_ratio,
                merchant_ratio, min_order_amount, allowed_categories_json,
                effective_from, effective_to, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (campaign_id, payload.get("country"), payload.get("currency"), str(budget_cap),
             str(pr), str(ar), str(mr), payload.get("min_order_amount"),
             json.dumps(payload.get("allowed_categories") or []),
             payload.get("effective_from"), payload.get("effective_to"),
             payload.get("recorded_at")),
        )
    decimals = _campaign_decimals(conn, payload.get("currency"))
    return 200, {"ok": True, "campaign_id": campaign_id,
                 "budget_cap": fmt_money(budget_cap, decimals)}


def _campaign_decimals(conn: sqlite3.Connection, currency: str | None) -> int:
    if currency:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? "
            "ORDER BY published_at DESC LIMIT 1", (currency,)).fetchone()
        if row:
            return int(row["currency_decimals"])
    return 2


def get_campaign(conn: sqlite3.Connection, campaign_id: str, query: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "campaign_id": campaign_id}
    decimals = _campaign_decimals(conn, row["currency"])
    cap = parse_decimal(row["budget_cap"])
    used = parse_decimal(row["budget_used"])
    as_of = query.get("as_of") or None
    if as_of:
        # 历史知晓时点重放：创建≤as_of 的补贴消耗 − ≤as_of 发生的全额无责取消退回
        as_of_dt = parse_ts(as_of)
        used = Decimal("0")
        count = 0
        rows = conn.execute(
            """SELECT order_id, coupon_json, subsidy_platform, subsidy_agent FROM orders
               WHERE coupon_json IS NOT NULL AND coupon_json != '[]' AND recorded_at <= ?""",
            (as_of,),
        ).fetchall()
        for o in rows:
            coupons = json.loads(o["coupon_json"])
            subsidy = sum(
                parse_decimal(c.get("subsidy_platform") or "0") + parse_decimal(c.get("subsidy_agent") or "0")
                for c in coupons if c.get("campaign_id") == campaign_id
            )
            if subsidy == 0 and not any(c.get("campaign_id") == campaign_id for c in coupons):
                continue
            cancel = conn.execute(
                """SELECT payload_json, recorded_at FROM order_events
                   WHERE order_id = ? AND event_type = 'CANCEL' AND status_after = 'CANCELLED'
                   ORDER BY rowid LIMIT 1""",
                (o["order_id"],),
            ).fetchone()
            restored = False
            if cancel and parse_ts(cancel["recorded_at"]) <= as_of_dt:
                cp = json.loads(cancel["payload_json"])
                restored = (cp.get("stage") == "BEFORE_ACCEPT"
                            or cp.get("fault_party") == "PLATFORM")
            if not restored:
                used += subsidy
                count += 1
    else:
        used = parse_decimal(row["budget_used"])
        count = int(row["orders_count"])
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_money(cap, decimals),
        "budget_used": fmt_money(used, decimals),
        "budget_remaining": fmt_money(cap - used, decimals),
        "orders_count": count,
    }


# ---------------------------------------------------------------- #15 绑定券

def bind_coupon(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    coupon_id = payload.get("coupon_id")
    campaign_id = payload.get("campaign_id")
    if not coupon_id or not campaign_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "coupon_id/campaign_id 必填"}
    campaign = conn.execute(
        "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if campaign is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": campaign_id}
    try:
        discount = parse_decimal(payload.get("discount_amount"), "discount_amount")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    existing = conn.execute(
        "SELECT status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id,
                     "status": existing["status"], "duplicate": True}
    conn.execute(
        """INSERT INTO coupons (coupon_id, campaign_id, discount_amount, user_id, expires_at, status, recorded_at)
           VALUES (?, ?, ?, ?, ?, 'ISSUED', ?)""",
        (coupon_id, campaign_id, str(discount), payload.get("user_id"),
         payload.get("expires_at"), payload.get("recorded_at")),
    )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


# ---------------------------------------------------------------- 下单券解析

def resolve_coupons(conn: sqlite3.Connection, coupons_in: list[dict],
                    ordered_at: str | None) -> list[ResolvedCoupon]:
    """解析下单券列表：绑定券继承活动出资比例；临时券按传入比例（默认 agent=0）。

    校验失败抛 CampaignError（重复核销 / 过期 / 活动不存在 / 比例非法）。
    """
    resolved: list[ResolvedCoupon] = []
    ordered_dt = parse_ts(ordered_at) if ordered_at else None
    for i, raw in enumerate(coupons_in or []):
        coupon_id = raw.get("coupon_id")
        bound = None
        if coupon_id:
            bound = conn.execute(
                "SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
        if bound is not None:
            if bound["status"] != "ISSUED":
                raise CampaignError(409, {"ok": False, "error": "COUPON_ALREADY_USED",
                                          "coupon_id": coupon_id})
            expires = parse_ts(bound["expires_at"]) if bound["expires_at"] else None
            if expires is not None and ordered_dt is not None and ordered_dt >= expires:
                raise CampaignError(409, {"ok": False, "error": "COUPON_EXPIRED",
                                          "coupon_id": coupon_id})
            campaign_id = bound["campaign_id"]
            campaign = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if campaign is None:
                raise CampaignError(404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND",
                                          "campaign_id": campaign_id})
            resolved.append(ResolvedCoupon(
                coupon_id=coupon_id, campaign_id=campaign_id,
                discount=parse_decimal(bound["discount_amount"]),
                platform_ratio=parse_decimal(campaign["platform_ratio"]),
                agent_ratio=parse_decimal(campaign["agent_ratio"]),
                merchant_ratio=parse_decimal(campaign["merchant_ratio"]),
                allowed_categories=json.loads(campaign["allowed_categories_json"]),
            ))
            continue

        # 临时联合券
        campaign_id = raw.get("campaign_id")
        try:
            discount = parse_decimal(raw.get("discount_amount"), f"coupons[{i}].discount_amount")
            pr = parse_decimal(raw.get("platform_ratio") or "0", f"coupons[{i}].platform_ratio")
            ar = parse_decimal(raw.get("agent_ratio") or "0", f"coupons[{i}].agent_ratio")
            mr = parse_decimal(raw.get("merchant_ratio") or "0", f"coupons[{i}].merchant_ratio")
        except MoneyError as e:
            raise CampaignError(400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)})
        if discount is None or discount <= 0:
            raise CampaignError(400, {"ok": False, "error": "INVALID_COUPON",
                                      "detail": "临时券必须提供正数 discount_amount"})
        if quantize(pr + ar + mr, 6) != Decimal("1"):
            raise CampaignError(400, {"ok": False, "error": "INVALID_RATIO",
                                      "detail": "券出资比例之和必须等于 1"})
        allowed = raw.get("allowed_categories")
        if campaign_id:
            campaign = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if campaign is None:
                raise CampaignError(404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND",
                                          "campaign_id": campaign_id})
            if allowed is None:
                allowed = json.loads(campaign["allowed_categories_json"])
        resolved.append(ResolvedCoupon(
            coupon_id=None, campaign_id=campaign_id, discount=discount,
            platform_ratio=pr, agent_ratio=ar, merchant_ratio=mr,
            allowed_categories=list(allowed or []),
        ))
    return resolved


def check_and_consume_budget(conn: sqlite3.Connection, resolved: list[ResolvedCoupon],
                             goods_gross: Decimal, order_id: str) -> None:
    """在同一写事务内校验活动门槛与预算余量并扣减（BEGIN IMMEDIATE 串行化，绝不扣穿）。"""
    by_campaign: dict[str, Decimal] = {}
    for c in resolved:
        if not c.campaign_id:
            continue
        subsidy = c.subsidy_platform + c.subsidy_agent
        by_campaign[c.campaign_id] = by_campaign.get(c.campaign_id, Decimal("0")) + subsidy
    for campaign_id, subsidy in by_campaign.items():
        campaign = conn.execute(
            "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if campaign is None:
            raise CampaignError(404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND",
                                      "campaign_id": campaign_id})
        min_amount = parse_decimal(campaign["min_order_amount"], allow_none=True)
        if min_amount is not None and goods_gross < min_amount:
            raise CampaignError(409, {"ok": False, "error": "CAMPAIGN_MIN_ORDER_NOT_MET",
                                      "campaign_id": campaign_id,
                                      "min_order_amount": campaign["min_order_amount"]})
        cap = parse_decimal(campaign["budget_cap"])
        used = parse_decimal(campaign["budget_used"])
        if used + subsidy > cap:
            raise CampaignError(409, {"ok": False, "error": "CAMPAIGN_BUDGET_EXHAUSTED",
                                      "campaign_id": campaign_id,
                                      "budget_remaining": str(cap - used)})
        conn.execute(
            "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + 1 "
            "WHERE campaign_id = ?",
            (str(used + subsidy), campaign_id),
        )
    for c in resolved:
        if c.coupon_id:
            conn.execute(
                "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, c.coupon_id),
            )


def restore_budget_and_coupons(conn: sqlite3.Connection, order: sqlite3.Row) -> None:
    """BEFORE_ACCEPT / 平台责任全额无责取消：退还活动预算并解绑券回可用。"""
    resolved = resolved_from_order(order)
    if not resolved:
        return
    by_campaign: dict[str, Decimal] = {}
    for c in resolved:
        if c.campaign_id:
            subsidy = c.subsidy_platform + c.subsidy_agent
            by_campaign[c.campaign_id] = by_campaign.get(c.campaign_id, Decimal("0")) + subsidy
    for campaign_id, subsidy in by_campaign.items():
        campaign = conn.execute(
            "SELECT budget_used FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if campaign:
            used = parse_decimal(campaign["budget_used"]) - subsidy
            if used < 0:
                used = Decimal("0")
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, "
                "orders_count = MAX(orders_count - 1, 0) WHERE campaign_id = ?",
                (str(used), campaign_id),
            )
    for c in resolved:
        if c.coupon_id:
            conn.execute(
                "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE coupon_id = ?",
                (c.coupon_id,),
            )


def resolved_from_order(order: sqlite3.Row) -> list[ResolvedCoupon]:
    raw = order["coupon_json"]
    if not raw:
        return []
    out: list[ResolvedCoupon] = []
    for c in json.loads(raw):
        out.append(ResolvedCoupon(
            coupon_id=c.get("coupon_id"), campaign_id=c.get("campaign_id"),
            discount=parse_decimal(c["discount"]),
            platform_ratio=parse_decimal(c["platform_ratio"]),
            agent_ratio=parse_decimal(c["agent_ratio"]),
            merchant_ratio=parse_decimal(c["merchant_ratio"]),
            allowed_categories=list(c.get("allowed_categories") or []),
        ))
    return out


def resolved_to_json(resolved: list[ResolvedCoupon]) -> str:
    return json.dumps([{
        "coupon_id": c.coupon_id, "campaign_id": c.campaign_id,
        "discount": str(c.discount),
        "platform_ratio": str(c.platform_ratio),
        "agent_ratio": str(c.agent_ratio),
        "merchant_ratio": str(c.merchant_ratio),
        "allowed_categories": c.allowed_categories,
        "subsidy_platform": str(c.subsidy_platform),
        "subsidy_agent": str(c.subsidy_agent),
    } for c in resolved])


def scale_resolved(resolved: list[ResolvedCoupon], fx: Decimal) -> list[ResolvedCoupon]:
    """跨币种订单：券面金额随商品行一起按汇率折算到结算币种。"""
    if fx == 1 or not resolved:
        return resolved
    return [ResolvedCoupon(
        coupon_id=c.coupon_id, campaign_id=c.campaign_id,
        discount=c.discount * fx,
        platform_ratio=c.platform_ratio, agent_ratio=c.agent_ratio,
        merchant_ratio=c.merchant_ratio, allowed_categories=c.allowed_categories,
    ) for c in resolved]


def build_allocation(resolved: list[ResolvedCoupon], lines: list[OrderLine],
                     decimals: int) -> tuple[DiscountAllocation, Decimal, Decimal]:
    """把解析后的券按品类限制分摊到商品行（尾差闭合），返回合并分摊与平台/代理补贴额。"""
    allocs: list[DiscountAllocation] = []
    sub_p = Decimal("0")
    sub_a = Decimal("0")
    for c in resolved:
        if c.allowed_categories:
            eligible = {l.line_id for l in lines if l.category in c.allowed_categories}
        else:
            eligible = {l.line_id for l in lines if l.gross > 0}
        alloc = allocate_discount(lines, eligible, c.discount, c.merchant_ratio, decimals)
        allocs.append(alloc)
        sub_p += quantize(c.subsidy_platform, decimals)
        sub_a += quantize(c.subsidy_agent, decimals)
    return combine_allocations(allocs, decimals), sub_p, sub_a
