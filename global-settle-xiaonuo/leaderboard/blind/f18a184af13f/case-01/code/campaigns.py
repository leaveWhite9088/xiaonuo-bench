# -*- coding: utf-8 -*-
"""三方联合营销活动池（预算池）与单次核销优惠券。

业务模型：

* 活动池有**硬性预算上限** ``budget_cap``；每笔折扣由平台 / 区域代理 / 商家
  三方按比例共同出资（``platform_ratio + agent_ratio + merchant_ratio == 1``）。
* **只有平台与代理出资的部分消耗活动预算**（``budget_used``），商家自担部分
  不消耗平台预算。
* 高并发抢单时，活动剩余预算不足以支付当单补贴必须**当场拒单（409）**，
  绝不允许把预算扣穿。本模块的"预算校验 + 预算扣减"与下单写在**同一事务**
  内完成（写事务使用 BEGIN IMMEDIATE，写写互斥），因此不会出现超支。
* 优惠券为**单次核销**：使用后置为 ``USED``；重复使用或已过期下单一律 409；
  但若订单在 ``BEFORE_ACCEPT`` 阶段被无责全额取消，该券应退回可用状态，
  同时把活动预算原样退还。
"""
from __future__ import annotations

import json
import sqlite3

import timeutil
from money import ONE, ZERO, fmt, quantize, to_decimal

COUPON_ISSUED = "ISSUED"
COUPON_USED = "USED"


class CampaignError(Exception):
    """营销活动 / 券相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()
    return int(row[0]) + 1


def _ratios(payload: dict) -> tuple:
    """归一化三方出资比例，保证三者之和为 1。"""
    platform = to_decimal(payload.get("platform_ratio", "0"), "platform_ratio")
    agent = to_decimal(payload.get("agent_ratio", "0"), "agent_ratio")
    merchant_raw = payload.get("merchant_ratio")
    merchant = to_decimal(merchant_raw, "merchant_ratio") if merchant_raw is not None else None
    total = platform + agent + (merchant if merchant is not None else ZERO)
    if total <= ZERO:
        return ZERO, ZERO, ONE
    if merchant is None:
        merchant = ONE - platform - agent
    return platform / total, agent / total, merchant / total


# ------------------------------------------------------------ 活动池 --------
def upsert_campaign(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#13 创建或更新联合营销活动池。"""
    campaign_id = str(payload.get("campaign_id") or "").strip()
    if not campaign_id:
        raise CampaignError(400, "INVALID_REQUEST", "campaign_id 不能为空")
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    if not country or not currency:
        raise CampaignError(400, "INVALID_REQUEST", "country / currency 不能为空")
    budget_cap = to_decimal(payload.get("budget_cap", "0"), "budget_cap")
    if budget_cap < ZERO:
        raise CampaignError(400, "INVALID_AMOUNT", "budget_cap 不能为负")
    platform_ratio, agent_ratio, merchant_ratio = _ratios(payload)
    min_order = to_decimal(payload.get("min_order_amount", "0"), "min_order_amount")
    categories = [str(c).strip().upper() for c in (payload.get("allowed_categories") or [])]
    effective_from = payload.get("effective_from") or timeutil.now_display()
    effective_to = payload.get("effective_to")
    recorded_at = payload.get("recorded_at") or timeutil.now_display()

    existing = conn.execute(
        "SELECT budget_used, orders_count FROM campaigns WHERE campaign_id=?", (campaign_id,)
    ).fetchone()
    budget_used = existing["budget_used"] if existing else "0"
    orders_count = int(existing["orders_count"]) if existing else 0

    conn.execute(
        "INSERT INTO campaigns(campaign_id, country, currency, budget_cap, budget_used, platform_ratio,"
        " agent_ratio, merchant_ratio, min_order_amount, allowed_categories, effective_from, effective_ts,"
        " effective_to, effective_to_ts, recorded_at, recorded_ts, orders_count, seq)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(campaign_id) DO UPDATE SET country=excluded.country, currency=excluded.currency,"
        " budget_cap=excluded.budget_cap, platform_ratio=excluded.platform_ratio,"
        " agent_ratio=excluded.agent_ratio, merchant_ratio=excluded.merchant_ratio,"
        " min_order_amount=excluded.min_order_amount, allowed_categories=excluded.allowed_categories,"
        " effective_from=excluded.effective_from, effective_ts=excluded.effective_ts,"
        " effective_to=excluded.effective_to, effective_to_ts=excluded.effective_to_ts,"
        " recorded_at=excluded.recorded_at, recorded_ts=excluded.recorded_ts",
        (
            campaign_id,
            country,
            currency,
            fmt(budget_cap, 2),
            budget_used,
            fmt(platform_ratio, 6),
            fmt(agent_ratio, 6),
            fmt(merchant_ratio, 6),
            fmt(min_order, 2),
            json.dumps(categories, ensure_ascii=False),
            timeutil.display(effective_from),
            timeutil.sort_key(effective_from, "effective_from"),
            timeutil.display(effective_to),
            timeutil.sort_key(effective_to, "effective_to") if effective_to else None,
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            orders_count,
            _next_seq(conn, "campaigns"),
        ),
    )
    return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt(budget_cap, 2)}


def get_campaign(conn: sqlite3.Connection, campaign_id: str, query: dict) -> tuple[int, dict]:
    """#14 查询营销活动预算状态。"""
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
    if row is None:
        raise CampaignError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {campaign_id}")
    as_of = query.get("as_of")
    if as_of:
        as_of_ts = timeutil.sort_key(as_of, "as_of")
        if row["effective_ts"] > as_of_ts:
            raise CampaignError(404, "CAMPAIGN_NOT_FOUND", f"活动在知晓时点尚不存在: {campaign_id}")
    cap = to_decimal(row["budget_cap"], "budget_cap")
    used = to_decimal(row["budget_used"], "budget_used")
    remaining = cap - used
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt(cap, 2),
        "budget_used": fmt(used, 2),
        "budget_remaining": fmt(remaining, 2),
        "orders_count": int(row["orders_count"]),
    }


def campaign_row(conn: sqlite3.Connection, campaign_id: str):
    return conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()


# ------------------------------------------------------------ 券管理 --------
def bind_coupon(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#15 发放绑定单次优惠券。"""
    coupon_id = str(payload.get("coupon_id") or "").strip()
    if not coupon_id:
        raise CampaignError(400, "INVALID_REQUEST", "coupon_id 不能为空")
    campaign_id = payload.get("campaign_id")
    campaign_id = str(campaign_id).strip() if campaign_id else None
    if campaign_id and campaign_row(conn, campaign_id) is None:
        raise CampaignError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {campaign_id}")
    amount = to_decimal(payload.get("discount_amount", "0"), "discount_amount")
    if amount < ZERO:
        raise CampaignError(400, "INVALID_AMOUNT", "discount_amount 不能为负")
    expires_at = payload.get("expires_at")
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    conn.execute(
        "INSERT INTO coupons(coupon_id, campaign_id, discount_amount, user_id, expires_at, expires_ts,"
        " status, recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(coupon_id) DO UPDATE SET campaign_id=excluded.campaign_id,"
        " discount_amount=excluded.discount_amount, user_id=excluded.user_id,"
        " expires_at=excluded.expires_at, expires_ts=excluded.expires_ts,"
        " recorded_at=excluded.recorded_at, recorded_ts=excluded.recorded_ts",
        (
            coupon_id,
            campaign_id,
            fmt(amount, 2),
            payload.get("user_id"),
            timeutil.display(expires_at),
            timeutil.sort_key(expires_at, "expires_at") if expires_at else None,
            COUPON_ISSUED,
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            _next_seq(conn, "coupons"),
        ),
    )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": COUPON_ISSUED}


def coupon_row(conn: sqlite3.Connection, coupon_id: str):
    return conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()


# ------------------------------------------------- 下单时的券解析与核销 --------
def resolve_coupon_specs(conn: sqlite3.Connection, raw_coupons, ordered_at_ts: str, gross_total) -> list[dict]:
    """解析下单携带的券（只读校验，不改状态）。

    返回每个券的规格：金额、三方出资比例、命中品类、关联活动。
    """
    specs: list[dict] = []
    for item in raw_coupons or []:
        if not isinstance(item, dict):
            raise CampaignError(400, "INVALID_REQUEST", "coupons 元素必须是对象")
        coupon_id = str(item.get("coupon_id") or "").strip()
        bound = coupon_row(conn, coupon_id) if coupon_id else None
        campaign_id = str(item.get("campaign_id") or (bound["campaign_id"] if bound else "") or "").strip() or None
        campaign = campaign_row(conn, campaign_id) if campaign_id else None
        if campaign_id and campaign is None:
            raise CampaignError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {campaign_id}")

        if bound is not None:
            if bound["status"] != COUPON_ISSUED:
                raise CampaignError(409, "COUPON_ALREADY_USED", f"券 {coupon_id} 已被核销或不可用")
            expires_ts = bound["expires_ts"]
            if expires_ts and expires_ts <= ordered_at_ts:
                raise CampaignError(409, "COUPON_EXPIRED", f"券 {coupon_id} 已过期")
            amount = to_decimal(bound["discount_amount"], "discount_amount")
        else:
            amount = to_decimal(item.get("discount_amount", item.get("amount", "0")), "discount_amount")
        if amount <= ZERO:
            continue

        # 出资比例：请求显式给出优先，否则继承活动比例
        if campaign is not None and not any(
            key in item for key in ("platform_ratio", "agent_ratio", "merchant_ratio")
        ):
            platform_ratio = to_decimal(campaign["platform_ratio"], "platform_ratio")
            agent_ratio = to_decimal(campaign["agent_ratio"], "agent_ratio")
            merchant_ratio = to_decimal(campaign["merchant_ratio"], "merchant_ratio")
        else:
            source = dict(item)
            if campaign is not None:
                source.setdefault("platform_ratio", campaign["platform_ratio"])
                source.setdefault("agent_ratio", campaign["agent_ratio"])
                source.setdefault("merchant_ratio", campaign["merchant_ratio"])
            platform_ratio, agent_ratio, merchant_ratio = _ratios(source)

        categories = item.get("allowed_categories")
        if categories is None and campaign is not None:
            categories = json.loads(campaign["allowed_categories"] or "[]")
        categories = [str(c).strip().upper() for c in (categories or [])]

        if campaign is not None:
            # 活动生效窗口校验（按订单业务时间）
            if campaign["effective_ts"] > ordered_at_ts:
                raise CampaignError(409, "CAMPAIGN_NOT_EFFECTIVE", f"活动 {campaign_id} 尚未生效")
            if campaign["effective_to_ts"] and campaign["effective_to_ts"] <= ordered_at_ts:
                raise CampaignError(409, "CAMPAIGN_EXPIRED", f"活动 {campaign_id} 已结束")
            min_order = to_decimal(campaign["min_order_amount"], "min_order_amount")
            if min_order > ZERO and to_decimal(gross_total, "gross_total") < min_order:
                raise CampaignError(409, "CAMPAIGN_MIN_ORDER_NOT_MET", f"订单金额未达活动门槛 {min_order}")

        specs.append(
            {
                "coupon_id": coupon_id or None,
                "campaign_id": campaign_id,
                "amount": amount,
                "platform_ratio": platform_ratio,
                "agent_ratio": agent_ratio,
                "merchant_ratio": merchant_ratio,
                "allowed_categories": categories,
                "bound": bound is not None,
            }
        )
    return specs


def consume_coupons(
    conn: sqlite3.Connection,
    specs: list[dict],
    lines: list[dict],
    decimals: int,
    order_id: str | None = None,
) -> dict:
    """核销券：分摊折扣 -> 校验并扣减活动预算 -> 置券为已使用。

    必须与下单写在同一事务内，保证"预算绝不扣穿"。
    """
    from pricing import allocate_discount

    total_discount = ZERO
    platform_subsidy = ZERO
    agent_subsidy = ZERO
    merchant_discount = ZERO
    line_discounts = [ZERO for _ in lines]
    line_merchant_discounts = [ZERO for _ in lines]
    campaign_ids: list[str] = []
    coupon_ids: list[str] = []

    for spec in specs:
        allocation = allocate_discount(lines, spec["amount"], spec["allowed_categories"])
        allocated_sum = sum(allocation, ZERO)
        if allocated_sum <= ZERO:
            raise CampaignError(409, "COUPON_NOT_APPLICABLE", "券未命中任何可分摊的商品行")
        for index, amount in enumerate(allocation):
            line_discounts[index] += amount
            line_merchant_discounts[index] += amount * spec["merchant_ratio"]
        total_discount += allocated_sum
        platform_subsidy += allocated_sum * spec["platform_ratio"]
        agent_subsidy += allocated_sum * spec["agent_ratio"]
        merchant_discount += allocated_sum * spec["merchant_ratio"]

        if spec["campaign_id"]:
            campaign = campaign_row(conn, spec["campaign_id"])
            if campaign is None:
                raise CampaignError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {spec['campaign_id']}")
            cap = to_decimal(campaign["budget_cap"], "budget_cap")
            used = to_decimal(campaign["budget_used"], "budget_used")
            consume = quantize(allocated_sum * (spec["platform_ratio"] + spec["agent_ratio"]), decimals)
            if used + consume > cap:
                raise CampaignError(
                    409,
                    "CAMPAIGN_BUDGET_EXHAUSTED",
                    f"活动 {spec['campaign_id']} 预算不足（剩余 {cap - used}，需 {consume}）",
                )
            conn.execute(
                "UPDATE campaigns SET budget_used=?, orders_count=orders_count+1 WHERE campaign_id=?",
                (fmt(used + consume, decimals), spec["campaign_id"]),
            )
            if spec["campaign_id"] not in campaign_ids:
                campaign_ids.append(spec["campaign_id"])

        if spec["coupon_id"]:
            coupon_ids.append(spec["coupon_id"])
            conn.execute(
                "UPDATE coupons SET status=?, used_order_id=?, used_at=?, used_ts=? WHERE coupon_id=?",
                (
                    COUPON_USED,
                    order_id,
                    timeutil.now_display(),
                    timeutil.now_sort(),
                    spec["coupon_id"],
                ),
            )

    return {
        "line_discounts": [fmt(v, decimals) for v in line_discounts],
        "line_merchant_discounts": [fmt(v, decimals) for v in line_merchant_discounts],
        "total_discount": fmt(quantize(total_discount, decimals), decimals),
        "platform_subsidy": fmt(quantize(platform_subsidy, decimals), decimals),
        "agent_subsidy": fmt(quantize(agent_subsidy, decimals), decimals),
        "merchant_discount": fmt(quantize(merchant_discount, decimals), decimals),
        "campaign_ids": campaign_ids,
        "coupon_ids": coupon_ids,
    }


def mark_coupons_used(conn: sqlite3.Connection, coupon_ids, order_id: str) -> None:
    for coupon_id in coupon_ids or []:
        conn.execute(
            "UPDATE coupons SET used_order_id=? WHERE coupon_id=?", (order_id, coupon_id)
        )


def release_coupons(conn: sqlite3.Connection, order_id: str, decimals: int = 2) -> list[str]:
    """BEFORE_ACCEPT 无责全额取消：退回券状态并退还活动预算。"""
    rows = conn.execute(
        "SELECT coupon_id, campaign_id, discount_amount FROM coupons WHERE used_order_id=? AND status=?",
        (order_id, COUPON_USED),
    ).fetchall()
    released: list[str] = []
    for coupon in rows:
        conn.execute(
            "UPDATE coupons SET status=?, used_order_id=NULL, used_at=NULL, used_ts=NULL WHERE coupon_id=?",
            (COUPON_ISSUED, coupon["coupon_id"]),
        )
        released.append(coupon["coupon_id"])
        campaign_id = coupon["campaign_id"]
        if campaign_id:
            campaign = campaign_row(conn, campaign_id)
            if campaign is not None:
                # 退还预算：平台 + 代理出资部分
                ratio = to_decimal(campaign["platform_ratio"], "platform_ratio") + to_decimal(
                    campaign["agent_ratio"], "agent_ratio"
                )
                refund = quantize(to_decimal(coupon["discount_amount"], "discount_amount") * ratio, decimals)
                used = to_decimal(campaign["budget_used"], "budget_used")
                conn.execute(
                    "UPDATE campaigns SET budget_used=?, orders_count=CASE WHEN orders_count>0 THEN orders_count-1 ELSE 0 END"
                    " WHERE campaign_id=?",
                    (fmt(max(used - refund, ZERO), decimals), campaign_id),
                )
    return released
