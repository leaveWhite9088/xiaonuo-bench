# -*- coding: utf-8 -*-
"""联合营销活动预算池、单次核销券：下单预占预算（写锁串行防超支）、取消回滚。"""
from __future__ import annotations

from decimal import Decimal

import ledger
import pricing
from money import ONE, ZERO, ApiError, dec, fmt, jdump, jload, parse_ts, require_str


def _ratios(src: dict, default_agent: str = "0") -> tuple[Decimal, Decimal, Decimal]:
    p = dec(src.get("platform_ratio", "0"), "platform_ratio")
    a = dec(src.get("agent_ratio", default_agent), "agent_ratio")
    m = dec(src.get("merchant_ratio", "0"), "merchant_ratio")
    if p + a + m != ONE:
        raise ApiError(400, "INVALID_RATIOS", "platform_ratio + agent_ratio + merchant_ratio 必须等于 1")
    return p, a, m


def upsert_campaign(db, payload: dict) -> tuple[int, dict]:
    cid = require_str(payload, "campaign_id")
    ccy = payload.get("currency") or "EUR"
    cap = dec(payload.get("budget_cap"), "budget_cap")
    p, a, m = _ratios(payload)
    min_amt = dec(payload.get("min_order_amount", "0"), "min_order_amount")
    cats = payload.get("allowed_categories") or []
    if not isinstance(cats, list):
        raise ApiError(400, "INVALID_CATEGORIES", "allowed_categories 必须为数组")
    eff = parse_ts(payload.get("effective_from"), "effective_from", allow_none=True)
    eff_to = parse_ts(payload.get("effective_to"), "effective_to", allow_none=True)
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or eff
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO campaigns(campaign_id,country,currency,budget_cap,platform_ratio,agent_ratio,merchant_ratio,"
            "min_order_amount,allowed_categories,effective_from,effective_to,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(campaign_id) DO UPDATE SET country=excluded.country, currency=excluded.currency,"
            "budget_cap=excluded.budget_cap, platform_ratio=excluded.platform_ratio, agent_ratio=excluded.agent_ratio,"
            "merchant_ratio=excluded.merchant_ratio, min_order_amount=excluded.min_order_amount,"
            "allowed_categories=excluded.allowed_categories, effective_from=excluded.effective_from,"
            "effective_to=excluded.effective_to, recorded_at=excluded.recorded_at",
            (cid, payload.get("country"), ccy, str(cap), str(p), str(a), str(m), str(min_amt), jdump(cats), eff, eff_to, rec))
        d = ledger.currency_decimals(conn, ccy)
    return 200, {"ok": True, "campaign_id": cid, "budget_cap": fmt(cap, d)}


def _used(conn, campaign_id: str, as_of: str | None) -> tuple[Decimal, int]:
    sql = "SELECT amount, order_id FROM campaign_usage WHERE campaign_id=? AND released_at IS NULL"
    args: list = [campaign_id]
    if as_of:
        sql = ("SELECT amount, order_id FROM campaign_usage WHERE campaign_id=? AND recorded_at<=? "
               "AND (released_at IS NULL OR released_at>?)")
        args = [campaign_id, as_of, as_of]
    rows = conn.execute(sql, args).fetchall()
    return sum((Decimal(r["amount"]) for r in rows), ZERO), len({r["order_id"] for r in rows})


def get_campaign(db, campaign_id: str, query: dict) -> tuple[int, dict]:
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        c = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
        if c is None or (as_of and c["recorded_at"] and c["recorded_at"] > as_of):
            raise ApiError(404, "CAMPAIGN_NOT_FOUND", campaign_id)
        used, n = _used(conn, campaign_id, as_of)
        d = ledger.currency_decimals(conn, c["currency"])
        cap = Decimal(c["budget_cap"])
        return 200, {"ok": True, "campaign_id": campaign_id, "currency": c["currency"], "budget_cap": fmt(cap, d),
                     "budget_used": fmt(used, d), "budget_remaining": fmt(cap - used, d), "orders_count": n}
    finally:
        conn.close()


def bind_coupon(db, payload: dict) -> tuple[int, dict]:
    coupon_id = require_str(payload, "coupon_id")
    campaign_id = require_str(payload, "campaign_id")
    amount = dec(payload.get("discount_amount"), "discount_amount")
    expires = parse_ts(payload.get("expires_at"), "expires_at", allow_none=True)
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True)
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone() is None:
            raise ApiError(404, "CAMPAIGN_NOT_FOUND", campaign_id)
        row = conn.execute("SELECT status, campaign_id FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO coupons(coupon_id,campaign_id,discount_amount,user_id,expires_at,status,recorded_at)"
                         " VALUES (?,?,?,?,?,'ISSUED',?)",
                         (coupon_id, campaign_id, str(amount), payload.get("user_id"), expires, rec))
            status = "ISSUED"
        else:
            status = row["status"]
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": status}


# ------------------------------------------------------------------ 下单联动
def reserve_for_order(conn, order_id: str, payload: dict, ordered_at: str, recorded_at: str, fallback_rule: dict) -> None:
    """解析订单券、校验单次核销/有效期/活动规则、预占活动预算并落 order_coupons。必须在写事务内调用。"""
    raw = payload.get("coupons") or []
    if not raw:
        return
    resolved = []
    for cp in raw:
        coupon_id = cp.get("coupon_id")
        row = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone() if coupon_id else None
        campaign_id = cp.get("campaign_id") or (row["campaign_id"] if row else None)
        camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone() if campaign_id else None
        if row is not None:
            if row["status"] != "ISSUED":
                raise ApiError(409, "COUPON_NOT_AVAILABLE", f"{coupon_id} 状态 {row['status']}")
            if row["expires_at"] and row["expires_at"] < ordered_at:
                raise ApiError(409, "COUPON_EXPIRED", coupon_id)
        discount = cp.get("discount_amount")
        if discount is None and row is not None:
            discount = row["discount_amount"]
        if discount is None:
            raise ApiError(400, "INVALID_COUPON", "缺少 discount_amount")
        src = {}
        if camp is not None:
            src = {"platform_ratio": camp["platform_ratio"], "agent_ratio": camp["agent_ratio"],
                   "merchant_ratio": camp["merchant_ratio"]}
        for k in ("platform_ratio", "agent_ratio", "merchant_ratio"):
            if cp.get(k) is not None:
                src[k] = cp[k]
        p, a, m = _ratios(src)
        allowed = cp.get("allowed_categories")
        if not allowed and camp is not None:
            allowed = jload(camp["allowed_categories"], []) or None
        if camp is not None:
            if camp["effective_from"] and ordered_at < camp["effective_from"]:
                raise ApiError(409, "CAMPAIGN_NOT_STARTED", campaign_id)
            if camp["effective_to"] and ordered_at > camp["effective_to"]:
                raise ApiError(409, "CAMPAIGN_EXPIRED", campaign_id)
        resolved.append({"coupon_id": coupon_id, "campaign_id": campaign_id if camp is not None else None,
                         "discount": str(dec(discount, "discount_amount")), "p_ratio": str(p), "a_ratio": str(a),
                         "m_ratio": str(m), "allowed": allowed or None, "bound": row is not None})
    priced = pricing.price_order(payload, fallback_rule,
                                 [{**r, "discount": Decimal(r["discount"]), "p_ratio": Decimal(r["p_ratio"]),
                                   "a_ratio": Decimal(r["a_ratio"]), "m_ratio": Decimal(r["m_ratio"])} for r in resolved])
    need: dict[str, Decimal] = {}
    for r, eff in zip(resolved, priced["coupon_effects"]):
        r["effect_discount"] = str(eff["discount"])
        if r["campaign_id"]:
            need[r["campaign_id"]] = need.get(r["campaign_id"], ZERO) + eff["platform_sub"] + eff["agent_sub"]
    for cid, amt in need.items():
        camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (cid,)).fetchone()
        if Decimal(camp["min_order_amount"] or "0") > priced["goods_gross"]:
            raise ApiError(409, "BELOW_MIN_ORDER_AMOUNT", cid)
        used, _ = _used(conn, cid, None)
        if used + amt > Decimal(camp["budget_cap"]):
            raise ApiError(409, "CAMPAIGN_BUDGET_EXHAUSTED", cid)
    for r, eff in zip(resolved, priced["coupon_effects"]):
        if r["campaign_id"]:
            amt = eff["platform_sub"] + eff["agent_sub"]
            conn.execute("INSERT INTO campaign_usage(campaign_id,order_id,coupon_id,amount,recorded_at) VALUES (?,?,?,?,?)",
                         (r["campaign_id"], order_id, r["coupon_id"], str(amt), recorded_at))
        if r["bound"]:
            conn.execute("UPDATE coupons SET status='USED', order_id=? WHERE coupon_id=?", (order_id, r["coupon_id"]))
        conn.execute("INSERT INTO order_coupons(order_id,coupon_id,campaign_id,bound,detail) VALUES (?,?,?,?,?)",
                     (order_id, r["coupon_id"], r["campaign_id"], 1 if r["bound"] else 0, jdump(r)))


def load_order_coupons(conn, order_id: str) -> list[dict]:
    out = []
    for row in conn.execute("SELECT detail FROM order_coupons WHERE order_id=? ORDER BY id", (order_id,)).fetchall():
        d = jload(row["detail"])
        out.append({**d, "discount": Decimal(d["discount"]), "p_ratio": Decimal(d["p_ratio"]),
                    "a_ratio": Decimal(d["a_ratio"]), "m_ratio": Decimal(d["m_ratio"])})
    return out


def restore_for_order(conn, order_id: str, rec: str) -> None:
    """全额无责取消：券退回可用，活动预算退还。"""
    conn.execute("UPDATE campaign_usage SET released_at=? WHERE order_id=? AND released_at IS NULL", (rec, order_id))
    conn.execute("UPDATE coupons SET status='ISSUED', order_id=NULL WHERE order_id=? AND status='USED'", (order_id,))
