# -*- coding: utf-8 -*-
"""联合营销活动预算池、单次核销券与商家/门店专属协议覆盖服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from money import fmt_amount, quantize_amount, to_decimal
from org_service import parse_iso


def upsert_campaign(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    cid = payload["campaign_id"]
    conn.execute(
        """
        INSERT INTO campaigns (
            campaign_id, country, currency, budget_cap, platform_ratio, agent_ratio,
            merchant_ratio, min_order_amount, allowed_categories_json, effective_from,
            effective_to, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(campaign_id) DO UPDATE SET
            country = excluded.country,
            currency = excluded.currency,
            budget_cap = excluded.budget_cap,
            platform_ratio = excluded.platform_ratio,
            agent_ratio = excluded.agent_ratio,
            merchant_ratio = excluded.merchant_ratio,
            min_order_amount = excluded.min_order_amount,
            allowed_categories_json = excluded.allowed_categories_json,
            effective_from = excluded.effective_from,
            effective_to = excluded.effective_to,
            recorded_at = excluded.recorded_at
        """,
        (
            cid,
            payload["country"],
            payload["currency"],
            str(payload["budget_cap"]),
            str(payload["platform_ratio"]),
            str(payload.get("agent_ratio", "0")),
            str(payload["merchant_ratio"]),
            str(payload.get("min_order_amount", "0")),
            json.dumps(payload.get("allowed_categories") or [], ensure_ascii=False),
            payload["effective_from"],
            payload.get("effective_to"),
            payload.get("recorded_at") or payload["effective_from"],
        ),
    )
    return 200, {"ok": True, "campaign_id": cid, "budget_cap": str(payload["budget_cap"])}


def get_campaign(conn: sqlite3.Connection, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if not row:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
    decimals = 0 if row["currency"] == "JPY" else 2
    cap = to_decimal(row["budget_cap"])
    used = to_decimal(row["budget_used"])
    rem = max(Decimal("0"), cap - used)
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_amount(cap, decimals),
        "budget_used": fmt_amount(used, decimals),
        "budget_remaining": fmt_amount(rem, decimals),
        "orders_count": int(row["orders_count"]),
    }


def bind_coupon(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    coupon_id = payload["coupon_id"]
    campaign_id = payload["campaign_id"]
    camp = conn.execute("SELECT campaign_id FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if not camp:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    conn.execute(
        """
        INSERT OR REPLACE INTO coupons (
            coupon_id, campaign_id, discount_amount, user_id, expires_at, recorded_at, status, order_id
        ) VALUES (?, ?, ?, ?, ?, ?, 'ISSUED', NULL)
        """,
        (
            coupon_id,
            campaign_id,
            str(payload["discount_amount"]),
            payload.get("user_id"),
            payload.get("expires_at"),
            payload.get("recorded_at") or "2026-01-01T00:00:00Z",
        ),
    )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


def override_contract(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    contract_id = payload["contract_id"]
    target_id = payload["target_id"]
    conn.execute(
        """
        INSERT OR REPLACE INTO contract_overrides (
            contract_id, target_id, target_type, commission_tiers_json,
            settlement_delay_days, effective_from, effective_to, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            contract_id,
            target_id,
            payload["target_type"],
            json.dumps(payload.get("commission_tiers") or [], ensure_ascii=False),
            payload.get("settlement_delay_days"),
            payload["effective_from"],
            payload.get("effective_to"),
            payload.get("recorded_at") or payload["effective_from"],
        ),
    )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def find_effective_contract(
    conn: sqlite3.Connection,
    store_id: str | None,
    merchant_id: str | None,
    at: str | None = None,
) -> dict | None:
    """优先级：门店协议 > 商家协议。"""
    at_dt = parse_iso(at)
    for tid, ttype in [(store_id, "STORE"), (merchant_id, "MERCHANT")]:
        if not tid:
            continue
        rows = conn.execute(
            "SELECT * FROM contract_overrides WHERE target_id = ? AND target_type = ? "
            "ORDER BY effective_from ASC, recorded_at ASC",
            (tid, ttype),
        ).fetchall()
        matched = None
        for r in rows:
            eff_from = parse_iso(r["effective_from"])
            eff_to = parse_iso(r["effective_to"])
            if at_dt:
                if eff_from and eff_from > at_dt:
                    continue
                if eff_to and at_dt >= eff_to:
                    continue
            matched = {
                "contract_id": r["contract_id"],
                "commission_tiers": json.loads(r["commission_tiers_json"] or "[]"),
                "settlement_delay_days": r["settlement_delay_days"],
            }
        if matched:
            return matched
    return None


def apply_order_coupons(
    conn: sqlite3.Connection,
    order_id: str,
    coupons_input: list[dict],
    ordered_at: str,
    decimals: int,
) -> tuple[bool, str | None, list[dict]]:
    """校验并核销优惠券与活动预算。返回 (ok, error_code, resolved_coupons)。"""
    resolved = []
    ord_dt = parse_iso(ordered_at)
    for c in coupons_input:
        cid = c.get("coupon_id")
        camp_id = c.get("campaign_id")
        disc = to_decimal(c.get("discount_amount", "0"))
        plat_r = to_decimal(c.get("platform_ratio", "0"))
        agent_r = to_decimal(c.get("agent_ratio", "0"))
        merch_r = to_decimal(c.get("merchant_ratio", "0"))
        allowed_cats = c.get("allowed_categories") or []

        if cid:
            cpn = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (cid,)).fetchone()
            if cpn:
                if cpn["status"] != "ISSUED":
                    return False, "COUPON_ALREADY_USED", []
                if cpn["expires_at"]:
                    exp_dt = parse_iso(cpn["expires_at"])
                    if ord_dt and exp_dt and ord_dt > exp_dt:
                        return False, "COUPON_EXPIRED", []
                camp_id = cpn["campaign_id"]
                disc = to_decimal(cpn["discount_amount"])
                camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
                if camp:
                    plat_r = to_decimal(camp["platform_ratio"])
                    agent_r = to_decimal(camp["agent_ratio"])
                    merch_r = to_decimal(camp["merchant_ratio"])
                    allowed_cats = json.loads(camp["allowed_categories_json"] or "[]")
                conn.execute(
                    "UPDATE coupons SET status = 'USED', order_id = ? WHERE coupon_id = ?",
                    (order_id, cid),
                )

        if camp_id:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
            if not camp:
                return False, "CAMPAIGN_NOT_FOUND", []
            budget_needed = quantize_amount(disc * (plat_r + agent_r), decimals)
            cap = to_decimal(camp["budget_cap"])
            used = to_decimal(camp["budget_used"])
            if used + budget_needed > cap:
                return False, "CAMPAIGN_BUDGET_EXCEEDED", []
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + 1 WHERE campaign_id = ?",
                (fmt_amount(used + budget_needed, decimals), camp_id),
            )

        resolved.append(
            {
                "coupon_id": cid,
                "campaign_id": camp_id,
                "discount_amount": fmt_amount(disc, decimals),
                "platform_ratio": str(plat_r),
                "agent_ratio": str(agent_r),
                "merchant_ratio": str(merch_r),
                "allowed_categories": allowed_cats,
            }
        )
    return True, None, resolved
