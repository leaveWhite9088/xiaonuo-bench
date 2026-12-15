# -*- coding: utf-8 -*-
"""Round 2 营销活动池、单次优惠券、商家/门店专属协议与联合券解析服务。"""
from __future__ import annotations

from decimal import Decimal
import json

from db import DatabaseManager
from money import ApiError, fmt_money, iso_to_str, now_iso, parse_decimal, parse_ts, quantize
from org_service import norm_ts, norm_ts_or
from settle_math import ResolvedCoupon, RuleView, view_rule


VALID_TARGET_TYPES = {"MERCHANT", "STORE"}
VALID_RATIO_TOLERANCE = Decimal("0")


def decimals_for_currency(conn, currency: str, fallback_text: str | None = None) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency=? "
        "ORDER BY effective_from DESC, published_at DESC LIMIT 1",
        (currency,),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    ccy = str(currency or "").upper()
    if ccy in ("JPY", "KRW", "VND", "CLP", "ISK", "HUF"):
        return 0
    if ccy in ("BHD", "KWD", "IQD", "JOD", "OMR", "TND"):
        return 3
    if fallback_text:
        s = str(fallback_text).strip()
        if "." in s:
            return min(6, len(s.split(".", 1)[1]))
        return 0
    return 2


class PromoService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # #13 / #14 营销活动池
    # ------------------------------------------------------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        campaign_id = str(payload.get("campaign_id") or "").strip()
        if not campaign_id:
            raise ApiError(400, "INVALID_BODY", "campaign_id is required")
        country = str(payload.get("country") or "").strip().upper()
        currency = str(payload.get("currency") or "").strip().upper()
        if not country or not currency:
            raise ApiError(400, "INVALID_BODY", "country and currency are required")
        budget_cap_raw = payload.get("budget_cap")
        budget_cap = parse_decimal(budget_cap_raw, "budget_cap")
        platform_ratio = parse_decimal(payload.get("platform_ratio"), "platform_ratio")
        agent_ratio = parse_decimal(payload.get("agent_ratio"), "agent_ratio", default="0")
        merchant_ratio = parse_decimal(payload.get("merchant_ratio"), "merchant_ratio")
        if platform_ratio > 1 or agent_ratio > 1 or merchant_ratio > 1:
            raise ApiError(400, "INVALID_AMOUNT", "ratios must be <= 1")
        if platform_ratio + agent_ratio + merchant_ratio != Decimal("1"):
            raise ApiError(400, "INVALID_RATIOS", "platform_ratio + agent_ratio + merchant_ratio must equal 1")
        min_order = parse_decimal(payload.get("min_order_amount"), "min_order_amount", default="0")
        allowed = payload.get("allowed_categories") or []
        if not isinstance(allowed, list):
            raise ApiError(400, "INVALID_BODY", "allowed_categories must be list")
        allowed = [str(c).upper() for c in allowed]
        effective_from = norm_ts(payload.get("effective_from"), "effective_from")
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = norm_ts(effective_to, "effective_to")
            if effective_to <= effective_from:
                raise ApiError(400, "INVALID_VALUE", "effective_to must be after effective_from")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        with self.db.transaction() as conn:
            decimals = decimals_for_currency(conn, currency, str(budget_cap_raw))
            existing = conn.execute(
                "SELECT budget_used, orders_count FROM campaigns WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()
            budget_used = existing["budget_used"] if existing is not None else fmt_money(Decimal("0"), decimals)
            orders_count = int(existing["orders_count"]) if existing is not None else 0
            conn.execute(
                "INSERT INTO campaigns(campaign_id,country,currency,currency_decimals,budget_cap,"
                "budget_used,orders_count,platform_ratio,agent_ratio,merchant_ratio,"
                "min_order_amount,allowed_categories_json,effective_from,effective_to,"
                "recorded_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(campaign_id) DO UPDATE SET country=excluded.country, "
                "currency=excluded.currency, currency_decimals=excluded.currency_decimals, "
                "budget_cap=excluded.budget_cap, platform_ratio=excluded.platform_ratio, "
                "agent_ratio=excluded.agent_ratio, merchant_ratio=excluded.merchant_ratio, "
                "min_order_amount=excluded.min_order_amount, "
                "allowed_categories_json=excluded.allowed_categories_json, "
                "effective_from=excluded.effective_from, effective_to=excluded.effective_to, "
                "recorded_at=excluded.recorded_at, updated_at=excluded.updated_at",
                (
                    campaign_id, country, currency, decimals,
                    fmt_money(budget_cap, decimals), budget_used, orders_count,
                    str(platform_ratio), str(agent_ratio), str(merchant_ratio),
                    fmt_money(min_order, decimals),
                    json.dumps(allowed, ensure_ascii=False),
                    effective_from, effective_to, recorded_at, recorded_at,
                ),
            )
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "budget_cap": fmt_money(budget_cap, decimals),
            }

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, "NOT_FOUND", f"campaign {campaign_id} not found")
            decimals = int(row["currency_decimals"])
            if as_of_norm is None:
                used = parse_decimal(row["budget_used"], "budget_used", allow_negative=True)
                orders_count = int(row["orders_count"])
            else:
                events = conn.execute(
                    "SELECT delta_budget, delta_orders FROM campaign_events "
                    "WHERE campaign_id=? AND recorded_at <= ?",
                    (campaign_id, as_of_norm),
                ).fetchall()
                used = Decimal("0")
                orders_count = 0
                for ev in events:
                    used += parse_decimal(ev["delta_budget"], "delta_budget", allow_negative=True)
                    orders_count += int(ev["delta_orders"])
                used = quantize(used, decimals)
            cap = parse_decimal(row["budget_cap"], "budget_cap")
            remaining = cap - used
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": row["currency"],
                "budget_cap": fmt_money(cap, decimals),
                "budget_used": fmt_money(used, decimals),
                "budget_remaining": fmt_money(remaining, decimals),
                "orders_count": orders_count,
            }

    # ------------------------------------------------------------------
    # #15 单次优惠券 bind
    # ------------------------------------------------------------------
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        coupon_id = str(payload.get("coupon_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        if not coupon_id or not campaign_id:
            raise ApiError(400, "INVALID_BODY", "coupon_id and campaign_id are required")
        discount_raw = payload.get("discount_amount")
        discount = parse_decimal(discount_raw, "discount_amount")
        if discount <= 0:
            raise ApiError(400, "INVALID_AMOUNT", "discount_amount must be positive")
        user_id = payload.get("user_id")
        if user_id is not None:
            user_id = str(user_id)
        expires_raw = payload.get("expires_at")
        expires_at = norm_ts(expires_raw, "expires_at") if expires_raw else None
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        with self.db.transaction() as conn:
            camp = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
            if camp is None:
                raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"campaign {campaign_id} not found")
            decimals = int(camp["currency_decimals"])
            existing = conn.execute(
                "SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "coupon_id": coupon_id,
                    "campaign_id": existing["campaign_id"],
                    "status": existing["status"],
                }
            conn.execute(
                "INSERT INTO coupons(coupon_id,campaign_id,discount_amount,user_id,expires_at,"
                "status,recorded_at) VALUES (?,?,?,?,?,?,?)",
                (coupon_id, campaign_id, fmt_money(discount, decimals), user_id,
                 expires_at, "ISSUED", recorded_at),
            )
            return 200, {
                "ok": True,
                "coupon_id": coupon_id,
                "campaign_id": campaign_id,
                "status": "ISSUED",
            }

    # ------------------------------------------------------------------
    # #16 商家/门店专属协议覆盖
    # ------------------------------------------------------------------
    def override_contract(self, payload: dict) -> tuple[int, dict]:
        contract_id = str(payload.get("contract_id") or "").strip()
        target_id = str(payload.get("target_id") or "").strip()
        target_type = str(payload.get("target_type") or "").upper()
        if not contract_id or not target_id:
            raise ApiError(400, "INVALID_BODY", "contract_id and target_id are required")
        if target_type not in VALID_TARGET_TYPES:
            raise ApiError(400, "INVALID_TARGET_TYPE", f"invalid target_type {target_type}")
        tiers_raw = payload.get("commission_tiers")
        tiers_json = None
        if tiers_raw is not None:
            if not isinstance(tiers_raw, list):
                raise ApiError(400, "INVALID_BODY", "commission_tiers must be list")
            tiers: list[dict] = []
            for i, t in enumerate(tiers_raw):
                if not isinstance(t, dict):
                    raise ApiError(400, "INVALID_BODY", f"commission_tiers[{i}] must be object")
                mn = parse_decimal(t.get("min_gmv", "0"), f"commission_tiers[{i}].min_gmv", default="0")
                mx_raw = t.get("max_gmv")
                mx = parse_decimal(mx_raw, f"commission_tiers[{i}].max_gmv") if mx_raw is not None else None
                pr = parse_decimal(t.get("platform_rate", "0"), f"commission_tiers[{i}].platform_rate", default="0")
                ar = parse_decimal(t.get("agent_rate", "0"), f"commission_tiers[{i}].agent_rate", default="0")
                if pr > 1 or ar > 1:
                    raise ApiError(400, "INVALID_AMOUNT", "commission rates must be <= 1")
                tiers.append({
                    "min_gmv": str(mn),
                    "max_gmv": None if mx is None else str(mx),
                    "platform_rate": str(pr),
                    "agent_rate": str(ar),
                })
            tiers_json = json.dumps(tiers, ensure_ascii=False)
        delay_raw = payload.get("settlement_delay_days")
        delay = None
        if delay_raw is not None:
            try:
                delay = int(delay_raw)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "INVALID_VALUE", "settlement_delay_days must be integer") from exc
            if delay < 0:
                raise ApiError(400, "INVALID_VALUE", "settlement_delay_days must be >= 0")
        effective_from = norm_ts(payload.get("effective_from"), "effective_from")
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = norm_ts(effective_to, "effective_to")
            if effective_to <= effective_from:
                raise ApiError(400, "INVALID_VALUE", "effective_to must be after effective_from")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        response = {"ok": True, "contract_id": contract_id, "target_id": target_id}
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO contracts(contract_id,target_id,target_type,commission_tiers_json,"
                "settlement_delay_days,effective_from,effective_to,recorded_at,response_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (contract_id, target_id, target_type, tiers_json, delay,
                 effective_from, effective_to, recorded_at,
                 json.dumps(response, ensure_ascii=False)),
            )
        return 200, response

    def resolve_contract(
        self, conn, store_id: str, merchant_id: str | None, at_ts: str, rule: RuleView
    ) -> tuple[str | None, list[dict], int]:
        row = None
        if store_id:
            row = conn.execute(
                "SELECT * FROM contracts WHERE target_type='STORE' AND target_id=? "
                "AND effective_from <= ? AND (effective_to IS NULL OR effective_to > ?) "
                "ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1",
                (store_id, at_ts, at_ts),
            ).fetchone()
        if row is None and merchant_id:
            row = conn.execute(
                "SELECT * FROM contracts WHERE target_type='MERCHANT' AND target_id=? "
                "AND effective_from <= ? AND (effective_to IS NULL OR effective_to > ?) "
                "ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1",
                (merchant_id, at_ts, at_ts),
            ).fetchone()
        if row is None:
            return None, list(rule.commission_tiers), rule.settlement_delay_days
        tiers = rule.commission_tiers
        if row["commission_tiers_json"]:
            loaded = json.loads(row["commission_tiers_json"] or "[]")
            if loaded:
                tiers = loaded
        delay = rule.settlement_delay_days
        if row["settlement_delay_days"] is not None:
            delay = int(row["settlement_delay_days"])
        return row["contract_id"], list(tiers), delay

    # ------------------------------------------------------------------
    # 优惠券解析与活动预算扣减/回退（供 orders/create 与取消调用）
    # ------------------------------------------------------------------
    def resolve_coupons(
        self,
        conn,
        payload: dict,
        rule: RuleView,
        ordered_at: str,
        gross_goods_settled: Decimal,
        settlement_currency: str,
        decimals: int,
    ) -> list[ResolvedCoupon]:
        raw_list = payload.get("coupons") or []
        if not isinstance(raw_list, list):
            raise ApiError(400, "INVALID_BODY", "coupons must be list")
        resolved: list[ResolvedCoupon] = []
        seen_coupon_ids: set[str] = set()
        campaign_subsidy: dict[str, Decimal] = {}
        for raw in raw_list:
            if not isinstance(raw, dict):
                raise ApiError(400, "INVALID_BODY", "coupon item must be object")
            coupon_id_raw = raw.get("coupon_id")
            coupon_id = str(coupon_id_raw).strip() if coupon_id_raw else None
            bound_row = None
            if coupon_id:
                if coupon_id in seen_coupon_ids:
                    raise ApiError(409, "COUPON_USED", "duplicate coupon in one order")
                seen_coupon_ids.add(coupon_id)
                bound_row = conn.execute(
                    "SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)
                ).fetchone()
            campaign_id = raw.get("campaign_id")
            if bound_row is not None:
                if bound_row["status"] != "ISSUED":
                    raise ApiError(409, "COUPON_USED", f"coupon {coupon_id} already used")
                expires_at = bound_row["expires_at"]
                if expires_at and ordered_at >= expires_at:
                    raise ApiError(409, "COUPON_EXPIRED", f"coupon {coupon_id} expired")
                campaign_id = bound_row["campaign_id"]
                discount = parse_decimal(bound_row["discount_amount"], "discount_amount")
                bound = True
                user_id = bound_row["user_id"]
                expires_value = expires_at
            else:
                campaign_id = str(campaign_id).strip() if campaign_id else None
                discount = parse_decimal(raw.get("discount_amount"), "discount_amount")
                if discount <= 0:
                    raise ApiError(400, "INVALID_AMOUNT", "discount_amount must be positive")
                bound = False
                user_id = raw.get("user_id")
                expires_raw = raw.get("expires_at")
                expires_value = norm_ts(expires_raw, "expires_at") if expires_raw else None
                if expires_value and ordered_at >= expires_value:
                    raise ApiError(409, "COUPON_EXPIRED", "coupon expired")

            camp = None
            if campaign_id:
                camp = conn.execute(
                    "SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)
                ).fetchone()
                if camp is None:
                    raise ApiError(409, "INVALID_COUPON", f"campaign {campaign_id} not found")
                if camp["country"] != rule.country:
                    raise ApiError(409, "INVALID_COUPON", "campaign country mismatch")
                if camp["currency"] != settlement_currency:
                    raise ApiError(409, "INVALID_COUPON", "campaign currency mismatch")
                if not (camp["effective_from"] <= ordered_at and
                        (camp["effective_to"] is None or ordered_at < camp["effective_to"])):
                    raise ApiError(409, "INVALID_COUPON", "campaign not effective")
                min_order = parse_decimal(camp["min_order_amount"], "min_order_amount")
                if gross_goods_settled < min_order:
                    raise ApiError(409, "COUPON_MIN_ORDER_NOT_MET", "order amount below campaign min_order_amount")

            def ratio_value(name: str, camp_value: str | None, default: str | None = None) -> Decimal:
                if raw.get(name) is not None:
                    return parse_decimal(raw.get(name), name)
                if camp_value is not None:
                    return parse_decimal(camp_value, name)
                if default is not None:
                    return parse_decimal(default, name)
                raise ApiError(400, "INVALID_RATIOS", f"{name} is required")

            platform_ratio = ratio_value("platform_ratio", camp["platform_ratio"] if camp else None)
            agent_ratio = ratio_value("agent_ratio", camp["agent_ratio"] if camp else None, "0.00")
            if raw.get("merchant_ratio") is not None:
                merchant_ratio = parse_decimal(raw.get("merchant_ratio"), "merchant_ratio")
            elif camp is not None:
                merchant_ratio = parse_decimal(camp["merchant_ratio"], "merchant_ratio")
            else:
                merchant_ratio = Decimal("1") - platform_ratio - agent_ratio
            if platform_ratio > 1 or agent_ratio > 1 or merchant_ratio > 1 or merchant_ratio < 0:
                raise ApiError(400, "INVALID_RATIOS", "invalid coupon ratio")
            if platform_ratio + agent_ratio + merchant_ratio != Decimal("1"):
                raise ApiError(400, "INVALID_RATIOS", "coupon ratios must sum to 1")

            allowed_categories = raw.get("allowed_categories")
            if allowed_categories is None and camp is not None:
                allowed_categories = json.loads(camp["allowed_categories_json"] or "[]")
            if allowed_categories is None:
                allowed_categories = []
            if not isinstance(allowed_categories, list):
                raise ApiError(400, "INVALID_BODY", "allowed_categories must be list")
            allowed_categories = [str(c).upper() for c in allowed_categories]

            platform_share = quantize(discount * platform_ratio, decimals)
            agent_share = quantize(discount * agent_ratio, decimals)
            merchant_share = quantize(discount - platform_share - agent_share, decimals)
            rc = ResolvedCoupon(
                coupon_id=coupon_id,
                campaign_id=campaign_id,
                discount_amount=quantize(discount, decimals),
                platform_ratio=platform_ratio,
                agent_ratio=agent_ratio,
                merchant_ratio=merchant_ratio,
                platform_share=platform_share,
                agent_share=agent_share,
                merchant_share=merchant_share,
                allowed_categories=allowed_categories,
                bound=bound,
                user_id=user_id,
                expires_at=expires_value,
            )
            resolved.append(rc)
            if campaign_id:
                campaign_subsidy[campaign_id] = (
                    campaign_subsidy.get(campaign_id, Decimal("0"))
                    + platform_share + agent_share
                )

        # 预算校验（在 BEGIN IMMEDIATE 事务内，防并发扣穿）
        for campaign_id, subsidy in campaign_subsidy.items():
            camp = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
            if camp is None:
                raise ApiError(409, "INVALID_COUPON", f"campaign {campaign_id} not found")
            c_dec = int(camp["currency_decimals"])
            cap = parse_decimal(camp["budget_cap"], "budget_cap")
            used = parse_decimal(camp["budget_used"], "budget_used", allow_negative=True)
            if used + subsidy > cap:
                raise ApiError(409, "BUDGET_EXCEEDED", "campaign budget insufficient")
        return resolved

    def consume_campaigns(
        self,
        conn,
        order_id: str,
        resolved: list[ResolvedCoupon],
        recorded_at: str,
    ) -> None:
        """扣减活动预算、核销绑定券，并记录订单级活动使用明细。"""
        grouped: dict[str, dict] = {}
        for cp in resolved:
            if cp.campaign_id is None:
                continue
            g = grouped.setdefault(cp.campaign_id, {
                "coupon_ids": [], "discount": Decimal("0"), "subsidy": Decimal("0"),
                "platform": Decimal("0"), "agent": Decimal("0"), "merchant": Decimal("0"),
                "decimals": None,
            })
            if cp.bound and cp.coupon_id:
                g["coupon_ids"].append(cp.coupon_id)
            g["discount"] += cp.discount_amount
            g["subsidy"] += cp.platform_share + cp.agent_share
            g["platform"] += cp.platform_share
            g["agent"] += cp.agent_share
            g["merchant"] += cp.merchant_share
        for campaign_id, g in grouped.items():
            camp = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
            decimals = int(camp["currency_decimals"])
            cap = parse_decimal(camp["budget_cap"], "budget_cap")
            used = parse_decimal(camp["budget_used"], "budget_used", allow_negative=True)
            subsidy = quantize(g["subsidy"], decimals)
            if used + subsidy > cap:
                raise ApiError(409, "BUDGET_EXCEEDED", "campaign budget insufficient")
            new_used = quantize(used + subsidy, decimals)
            conn.execute(
                "UPDATE campaigns SET budget_used=?, orders_count=orders_count+1, updated_at=? "
                "WHERE campaign_id=?",
                (fmt_money(new_used, decimals), recorded_at, campaign_id),
            )
            conn.execute(
                "INSERT INTO campaign_events(campaign_id,order_id,event_type,delta_budget,"
                "delta_orders,recorded_at) VALUES (?,?,?,?,?,?)",
                (campaign_id, order_id, "CONSUME", fmt_money(subsidy, decimals), 1, recorded_at),
            )
            conn.execute(
                "INSERT INTO order_campaign_usage(order_id,campaign_id,coupon_ids_json,"
                "discount_total,subsidy_amount,platform_share,agent_share,merchant_share,"
                "reversed,created_at,currency,decimals) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    order_id, campaign_id, json.dumps(g["coupon_ids"], ensure_ascii=False),
                    fmt_money(g["discount"], decimals), fmt_money(subsidy, decimals),
                    fmt_money(g["platform"], decimals), fmt_money(g["agent"], decimals),
                    fmt_money(g["merchant"], decimals), 0, recorded_at,
                    camp["currency"], decimals,
                ),
            )
            for cid in g["coupon_ids"]:
                conn.execute(
                    "UPDATE coupons SET status='USED', used_order_id=?, used_at=? "
                    "WHERE coupon_id=? AND status='ISSUED'",
                    (order_id, recorded_at, cid),
                )

    def reverse_campaign_usage(self, conn, order_id: str, recorded_at: str) -> None:
        """BEFORE_ACCEPT / 平台无责全额取消时退回活动预算与单次券。"""
        rows = conn.execute(
            "SELECT * FROM order_campaign_usage WHERE order_id=? AND reversed=0", (order_id,)
        ).fetchall()
        for r in rows:
            campaign_id = r["campaign_id"]
            camp = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
            if camp is None:
                continue
            decimals = int(r["decimals"])
            subsidy = parse_decimal(r["subsidy_amount"], "subsidy_amount", allow_negative=True)
            cap = parse_decimal(camp["budget_cap"], "budget_cap")
            used = parse_decimal(camp["budget_used"], "budget_used", allow_negative=True)
            new_used = quantize(used - subsidy, decimals)
            if new_used < 0:
                new_used = Decimal("0")
            new_count = max(0, int(camp["orders_count"]) - 1)
            conn.execute(
                "UPDATE campaigns SET budget_used=?, orders_count=?, updated_at=? "
                "WHERE campaign_id=?",
                (fmt_money(new_used, decimals), new_count, recorded_at, campaign_id),
            )
            conn.execute(
                "INSERT INTO campaign_events(campaign_id,order_id,event_type,delta_budget,"
                "delta_orders,recorded_at) VALUES (?,?,?,?,?,?)",
                (campaign_id, order_id, "REVERSE",
                 fmt_money(-subsidy, decimals), -1, recorded_at),
            )
            conn.execute(
                "UPDATE order_campaign_usage SET reversed=1 WHERE id=?", (r["id"],)
            )
            coupon_ids = json.loads(r["coupon_ids_json"] or "[]")
            for cid in coupon_ids:
                conn.execute(
                    "UPDATE coupons SET status='ISSUED', used_order_id=NULL, used_at=NULL "
                    "WHERE coupon_id=? AND used_order_id=?",
                    (cid, order_id),
                )
