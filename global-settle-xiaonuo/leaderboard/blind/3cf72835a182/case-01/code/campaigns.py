# -*- coding: utf-8 -*-
"""Marketing campaigns, single-use coupons, and merchant/store contract overrides."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from ledger import get_currency_decimals
from money import D, fmt_amount, iso_lt, parse_iso, q_amount


def upsert_campaign(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    campaign_id = payload.get("campaign_id")
    country = payload.get("country")
    currency = payload.get("currency")
    budget_cap = payload.get("budget_cap")
    platform_ratio = D(payload.get("platform_ratio", "0"))
    agent_ratio = D(payload.get("agent_ratio", "0"))
    merchant_ratio = D(payload.get("merchant_ratio", "0"))
    min_order_amount = str(payload.get("min_order_amount", "0"))
    allowed_categories = payload.get("allowed_categories") or []
    effective_from = payload.get("effective_from")
    effective_to = payload.get("effective_to")
    recorded_at = payload.get("recorded_at") or effective_from

    if not campaign_id or not country or not currency or budget_cap is None or not effective_from:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}

    if platform_ratio + agent_ratio + merchant_ratio != Decimal("1"):
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_RATIOS"}

    decimals = get_currency_decimals(conn, currency)
    cap_str = fmt_amount(D(budget_cap), decimals)

    existing = conn.execute(
        "SELECT budget_used, orders_count FROM campaigns WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE campaigns
            SET country = ?, currency = ?, budget_cap = ?,
                platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                min_order_amount = ?, allowed_categories_json = ?,
                effective_from = ?, effective_to = ?, recorded_at = ?
            WHERE campaign_id = ?
            """,
            (
                country,
                currency,
                cap_str,
                str(platform_ratio),
                str(agent_ratio),
                str(merchant_ratio),
                min_order_amount,
                json.dumps(allowed_categories),
                effective_from,
                effective_to,
                recorded_at,
                campaign_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO campaigns (
                campaign_id, country, currency, budget_cap, budget_used, orders_count,
                platform_ratio, agent_ratio, merchant_ratio, min_order_amount,
                allowed_categories_json, effective_from, effective_to, recorded_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id,
                country,
                currency,
                cap_str,
                fmt_amount(Decimal("0"), decimals),
                str(platform_ratio),
                str(agent_ratio),
                str(merchant_ratio),
                min_order_amount,
                json.dumps(allowed_categories),
                effective_from,
                effective_to,
                recorded_at,
            ),
        )

    return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": cap_str}


def get_campaign(conn: sqlite3.Connection, campaign_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    decimals = get_currency_decimals(conn, row["currency"])
    cap = D(row["budget_cap"])

    if as_of:
        as_of_dt = parse_iso(as_of)
        holds = conn.execute(
            "SELECT amount, status, recorded_at FROM campaign_budget_holds WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchall()
        used = Decimal("0")
        cnt = 0
        for h in holds:
            rec_dt = parse_iso(h["recorded_at"])
            if as_of_dt is not None and rec_dt is not None and rec_dt > as_of_dt:
                continue
            if h["status"] == "HELD":
                used += D(h["amount"])
                cnt += 1
    else:
        used = D(row["budget_used"])
        cnt = int(row["orders_count"])

    rem = cap - used
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_amount(cap, decimals),
        "budget_used": fmt_amount(used, decimals),
        "budget_remaining": fmt_amount(rem, decimals),
        "orders_count": cnt,
    }


def bind_coupon(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    coupon_id = payload.get("coupon_id")
    campaign_id = payload.get("campaign_id")
    discount_amount = payload.get("discount_amount")
    user_id = payload.get("user_id")
    expires_at = payload.get("expires_at")
    recorded_at = payload.get("recorded_at") or ""

    if not coupon_id or not campaign_id or discount_amount is None:
        return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}

    camp = conn.execute("SELECT campaign_id FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if camp is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    conn.execute(
        """
        INSERT OR IGNORE INTO coupons (
            coupon_id, campaign_id, discount_amount, user_id, expires_at, status, recorded_at
        ) VALUES (?, ?, ?, ?, ?, 'ISSUED', ?)
        """,
        (coupon_id, campaign_id, str(discount_amount), user_id, expires_at, recorded_at),
    )
    row = conn.execute("SELECT status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    return 200, {
        "ok": True,
        "coupon_id": coupon_id,
        "campaign_id": campaign_id,
        "status": row["status"] if row else "ISSUED",
    }


def apply_coupons_on_create(
    conn: sqlite3.Connection,
    order_id: str,
    coupons_input: list[dict[str, Any]],
    ordered_at: str,
    recorded_at: str,
    decimals: int,
) -> tuple[int, str | None, list[dict[str, Any]]]:
    """Validate & reserve coupons/campaign budgets on order creation.

    Returns (http_status, error_code_or_none, resolved_coupons_list).
    """
    resolved: list[dict[str, Any]] = []
    if not coupons_input:
        return 200, None, resolved

    ordered_dt = parse_iso(ordered_at)

    for c in coupons_input:
        cid = c.get("coupon_id")
        camp_id = c.get("campaign_id")
        disc_raw = c.get("discount_amount")
        p_ratio = c.get("platform_ratio")
        a_ratio = c.get("agent_ratio")
        m_ratio = c.get("merchant_ratio")
        allowed_cats = c.get("allowed_categories")

        bound_row = None
        if cid:
            bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (cid,)).fetchone()
            if bound_row is not None:
                if bound_row["status"] != "ISSUED":
                    return 409, "COUPON_ALREADY_USED", []
                if bound_row["expires_at"] and ordered_dt is not None:
                    exp_dt = parse_iso(bound_row["expires_at"])
                    if exp_dt is not None and ordered_dt > exp_dt:
                        return 409, "COUPON_EXPIRED", []
                camp_id = bound_row["campaign_id"]
                if disc_raw is None:
                    disc_raw = bound_row["discount_amount"]

        camp_row = None
        if camp_id:
            camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
            if camp_row is not None:
                if p_ratio is None:
                    p_ratio = camp_row["platform_ratio"]
                if a_ratio is None:
                    a_ratio = camp_row["agent_ratio"]
                if m_ratio is None:
                    m_ratio = camp_row["merchant_ratio"]
                if allowed_cats is None:
                    allowed_cats = json.loads(camp_row["allowed_categories_json"] or "[]")

        disc = q_amount(D(disc_raw or "0"), decimals)
        pr = D(p_ratio if p_ratio is not None else "0")
        ar = D(a_ratio if a_ratio is not None else "0")
        mr = D(m_ratio if m_ratio is not None else "0")
        if pr + ar + mr == 0:
            pr = Decimal("1")

        plat_share = q_amount(disc * pr, decimals)
        agent_share = q_amount(disc * ar, decimals)
        merch_share = disc - plat_share - agent_share

        # Check campaign budget cap for platform + agent share
        if camp_row is not None:
            budget_hit = plat_share + agent_share
            cap = D(camp_row["budget_cap"])
            used = D(camp_row["budget_used"])
            if used + budget_hit > cap:
                return 409, "CAMPAIGN_BUDGET_EXCEEDED", []
            new_used = fmt_amount(used + budget_hit, decimals)
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + 1 WHERE campaign_id = ?",
                (new_used, camp_id),
            )
            conn.execute(
                """
                INSERT INTO campaign_budget_holds (campaign_id, order_id, amount, status, recorded_at)
                VALUES (?, ?, ?, 'HELD', ?)
                """,
                (camp_id, order_id, fmt_amount(budget_hit, decimals), recorded_at),
            )

        if bound_row is not None:
            conn.execute(
                "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, cid),
            )

        resolved.append(
            {
                "coupon_id": cid,
                "campaign_id": camp_id,
                "discount_amount": fmt_amount(disc, decimals),
                "platform_ratio": str(pr),
                "agent_ratio": str(ar),
                "merchant_ratio": str(mr),
                "platform_share": fmt_amount(plat_share, decimals),
                "agent_share": fmt_amount(agent_share, decimals),
                "merchant_share": fmt_amount(merch_share, decimals),
                "allowed_categories": allowed_cats or [],
            }
        )

    return 200, None, resolved


def refund_coupons_on_cancel(conn: sqlite3.Connection, order_id: str, decimals: int) -> None:
    """Return bound coupons to ISSUED and release campaign budget holds on BEFORE_ACCEPT cancel."""
    conn.execute(
        "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE used_order_id = ?",
        (order_id,),
    )
    holds = conn.execute(
        "SELECT id, campaign_id, amount FROM campaign_budget_holds WHERE order_id = ? AND status = 'HELD'",
        (order_id,),
    ).fetchall()
    for h in holds:
        camp = conn.execute(
            "SELECT budget_used, orders_count FROM campaigns WHERE campaign_id = ?", (h["campaign_id"],)
        ).fetchone()
        if camp:
            new_used = max(Decimal("0"), D(camp["budget_used"]) - D(h["amount"]))
            new_cnt = max(0, int(camp["orders_count"]) - 1)
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
                (fmt_amount(new_used, decimals), new_cnt, h["campaign_id"]),
            )
        conn.execute("UPDATE campaign_budget_holds SET status = 'REFUNDED' WHERE id = ?", (h["id"],))


def upsert_contract_override(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    contract_id = payload.get("contract_id")
    target_id = payload.get("target_id")
    target_type = payload.get("target_type")
    commission_tiers = payload.get("commission_tiers") or []
    settlement_delay_days = payload.get("settlement_delay_days")
    effective_from = payload.get("effective_from")
    effective_to = payload.get("effective_to")
    recorded_at = payload.get("recorded_at") or effective_from

    if not contract_id or not target_id or target_type not in ("MERCHANT", "STORE") or not effective_from:
        return 400, {"ok": False, "error": "INVALID_CONTRACT_PAYLOAD"}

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
            target_type,
            json.dumps(commission_tiers),
            int(settlement_delay_days) if settlement_delay_days is not None else None,
            effective_from,
            effective_to,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def get_effective_contract(
    conn: sqlite3.Connection,
    store_id: str | None,
    merchant_id: str | None,
    rule: dict[str, Any],
    at: str,
    as_of: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return (commission_tiers, settlement_delay_days) with priority: STORE > MERCHANT > RULE."""
    at_dt = parse_iso(at)
    as_of_dt = parse_iso(as_of) if as_of else None

    def _find_for(tid: str | None, ttype: str) -> sqlite3.Row | None:
        if not tid:
            return None
        rows = conn.execute(
            """
            SELECT * FROM contract_overrides
            WHERE target_id = ? AND target_type = ?
            ORDER BY effective_from ASC, recorded_at ASC, contract_id ASC
            """,
            (tid, ttype),
        ).fetchall()
        matched = None
        for r in rows:
            if as_of_dt is not None:
                rec_dt = parse_iso(r["recorded_at"])
                if rec_dt is not None and rec_dt > as_of_dt:
                    continue
            eff_from = parse_iso(r["effective_from"])
            eff_to = parse_iso(r["effective_to"]) if r["effective_to"] else None
            if at_dt is not None:
                if eff_from is not None and at_dt < eff_from:
                    continue
                if eff_to is not None and at_dt >= eff_to:
                    continue
            matched = r
        return matched

    store_ctr = _find_for(store_id, "STORE")
    merch_ctr = _find_for(merchant_id, "MERCHANT")

    tiers = rule.get("commission_tiers") or []
    delay = int(rule.get("settlement_delay_days", 0))

    if merch_ctr is not None:
        mt = json.loads(merch_ctr["commission_tiers_json"] or "[]")
        if mt:
            tiers = mt
        if merch_ctr["settlement_delay_days"] is not None:
            delay = int(merch_ctr["settlement_delay_days"])

    if store_ctr is not None:
        st = json.loads(store_ctr["commission_tiers_json"] or "[]")
        if st:
            tiers = st
        if store_ctr["settlement_delay_days"] is not None:
            delay = int(store_ctr["settlement_delay_days"])

    return tiers, delay


def calc_progressive_commission(
    cum_gmv_before: Decimal,
    this_gmv: Decimal,
    tiers: list[dict[str, Any]],
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """Compute progressive (超额累进) platform & agent commission for [cum_gmv_before, cum_gmv_before + this_gmv)."""
    if this_gmv <= 0 or not tiers:
        zero = q_amount(Decimal("0"), decimals)
        return zero, zero

    start = cum_gmv_before
    end = cum_gmv_before + this_gmv
    plat_total = Decimal("0")
    agent_total = Decimal("0")

    sorted_tiers = sorted(tiers, key=lambda t: D(t.get("min_gmv", "0")))
    for t in sorted_tiers:
        t_min = D(t.get("min_gmv", "0"))
        t_max_raw = t.get("max_gmv")
        t_max = D(t_max_raw) if t_max_raw is not None else None
        lo = max(start, t_min)
        hi = end if t_max is None else min(end, t_max)
        if hi > lo:
            slice_gmv = hi - lo
            plat_total += slice_gmv * D(t.get("platform_rate", "0"))
            agent_total += slice_gmv * D(t.get("agent_rate", "0"))

    return q_amount(plat_total, decimals), q_amount(agent_total, decimals)
