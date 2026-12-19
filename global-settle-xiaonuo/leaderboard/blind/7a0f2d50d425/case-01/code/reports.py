# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算回补（#25）与多视角审计报表（#26–#28）。"""
from __future__ import annotations

from decimal import Decimal

import contracts
import funds
import ledger
import orgs
import pricing
import rules
from db import check_stage_fault
from money import ZERO, ApiError, fmt, jdump, jload, parse_ts, require_str


def _D(x) -> Decimal:
    return Decimal(str(x))


# ------------------------------------------------------------------ #25 阶梯回补
def settle_brackets(db, payload: dict) -> tuple[int, dict]:
    sid = require_str(payload, "settlement_id")
    country = payload.get("country")
    period = require_str(payload, "period")
    settled_at = parse_ts(payload.get("settled_at"), "settled_at")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or settled_at
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM bracket_settlements WHERE settlement_id=?", (sid,)).fetchone()
        if prev:
            return 200, jload(prev["response"])
        sql = ("SELECT * FROM orders WHERE status='COMPLETED' AND period=?")
        args: list = [period]
        if country:
            sql += " AND country=?"
            args.append(country)
        by_m: dict[tuple, list] = {}
        for o in conn.execute(sql + " ORDER BY order_id", args).fetchall():
            by_m.setdefault((o["merchant_id"], o["settlement_currency"]), []).append(o)
        adjustments = []
        for (merchant, ccy), orders in sorted(by_m.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
            d = orders[0]["decimals"]
            groups: dict[str, Decimal] = {}
            group_rule: dict[str, tuple] = {}
            act_p = act_a = ZERO
            for o in orders:
                gk = o["contract_id"] or ("RULE:" + str(o["rule_id"]))
                gmv = _D(o["eff_gmv"] if o["eff_gmv"] is not None else o["goods_net"])
                groups[gk] = groups.get(gk, ZERO) + gmv
                group_rule[gk] = (o["rule_id"], o["contract_id"])
                act_p += _D(o["plat_comm_net"] or "0")
                act_a += _D(o["agent_comm_net"] or "0")
            exp_p = exp_a = ZERO
            agent_id = next((o["agent_id"] for o in orders if o["agent_id"]), None)
            for gk, gmv in groups.items():
                rid, cid = group_rule[gk]
                rr = conn.execute("SELECT * FROM rules WHERE rule_id=?", (rid,)).fetchone()
                tiers = contracts.tiers_for_group(conn, rr, cid)
                p, a = pricing.progressive_rates(tiers, ZERO, gmv, d)
                exp_p += p
                exp_a += a if agent_id else ZERO
            prev_adj = conn.execute(
                "SELECT platform_delta, agent_delta FROM ledger_entries WHERE entry_type='ADJUSTMENT' AND merchant_id=? "
                "AND period=? AND currency=?", (merchant, period, ccy)).fetchall()
            adj_p = sum((_D(r["platform_delta"]) for r in prev_adj), ZERO)
            adj_a = sum((_D(r["agent_delta"]) for r in prev_adj), ZERO)
            dp = exp_p - (act_p + adj_p)
            da = exp_a - (act_a + adj_a)
            if dp == 0 and da == 0:
                continue
            splits = {"customer": ZERO, "merchant": -(dp + da), "platform": dp, "agent": da, "rider": ZERO, "tax": ZERO}
            oid = f"BRACKET:{period}:{merchant}"
            seq = ledger.insert_entry(conn, order_id=oid, entry_type="ADJUSTMENT", ccy=ccy, decimals=d, store_id=None,
                                      merchant_id=merchant, agent_id=agent_id, rider_id=None, splits=splits,
                                      occurred_at=settled_at, recorded_at=rec, explanation=f"Bracket settlement {sid}",
                                      period=period, country=country or orders[0]["country"])
            check_stage_fault("FAIL_MID_BRACKET")
            funds.move(conn, seq, oid, merchant, "MERCHANT", None, ccy, splits["merchant"], rec, False)
            if agent_id and da != 0:
                funds.move(conn, seq, oid, agent_id, "AGENT", None, ccy, da, rec, False)
            funds.direct(conn, seq, oid, funds.PLATFORM, "PLATFORM", None, ccy, dp, rec)
            adjustments.append({"merchant_id": merchant, "currency": ccy, "delta_merchant_net": fmt(splits["merchant"], d),
                                "delta_platform_net": fmt(dp, d), "delta_agent_net": fmt(da, d)})
        resp = {"ok": True, "settlement_id": sid, "period": period, "adjusted_merchants_count": len(adjustments),
                "adjustments": adjustments}
        conn.execute("INSERT INTO bracket_settlements(settlement_id,response) VALUES (?,?)", (sid, jdump(resp)))
        return 200, resp


# ------------------------------------------------------------------ #26 组织账本
def org_ledger(db, actor: str, org_id: str, query: dict) -> tuple[int, dict]:
    period = query.get("period")
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    mode = (query.get("attribution_mode") or "OCCURRENCE").upper()
    if mode not in ("OCCURRENCE", "CURRENT"):
        raise ApiError(400, "INVALID_MODE", "attribution_mode 非法")
    conn = db.connect()
    try:
        node = orgs.node_version(conn, org_id)
        if node is None:
            raise ApiError(404, "ORG_NOT_FOUND", org_id)
        if not orgs.can_view_node(conn, actor, org_id):
            raise ApiError(403, "FORBIDDEN")
        sql = "SELECT * FROM ledger_entries WHERE 1=1"
        args: list = []
        if period:
            sql += " AND period=?"
            args.append(period)
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(as_of)
        rows = conn.execute(sql + " ORDER BY seq", args).fetchall()
        ntype = node["node_type"]
        cache: dict = {}

        def current(store_id, merchant_id):
            key = (store_id, merchant_id)
            if key not in cache:
                m, a = merchant_id, None
                if store_id:
                    sv = orgs.node_version(conn, store_id)
                    m = sv["parent_id"] if sv else merchant_id
                if m:
                    mv = orgs.node_version(conn, m)
                    a = mv["parent_id"] if mv else None
                cache[key] = (m, a)
            return cache[key]

        picked, totals = [], {}
        for r in rows:
            if mode == "CURRENT":
                m, a = current(r["store_id"], r["merchant_id"])
            else:
                m, a = r["merchant_id"], r["agent_id"]
            hit = (ntype == "HQ" or (ntype == "AGENT" and a == org_id) or (ntype == "MERCHANT" and m == org_id)
                   or (ntype == "STORE" and r["store_id"] == org_id))
            if not hit:
                continue
            picked.append(r)
            t = totals.setdefault(r["currency"], {k: ZERO for k in (
                "merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")})
            for k in t:
                t[k] += _D(r[k])
        out_totals = {}
        for ccy, t in totals.items():
            d = ledger.currency_decimals(conn, ccy)
            out_totals[ccy] = {k: fmt(v, d) for k, v in t.items()}
        return 200, {"ok": True, "org_id": org_id, "attribution_mode": mode, "entry_count": len(picked),
                     "totals_by_currency": out_totals, "entries": [ledger.entry_to_dict(r) for r in picked]}
    finally:
        conn.close()


# ------------------------------------------------------------------ #27 骑手对账单
def rider_statement(db, actor: str, rider_id: str, query: dict) -> tuple[int, dict]:
    ccy = query.get("currency")
    period = query.get("period")
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        has = orgs.rider_version(conn, rider_id) is not None or conn.execute(
            "SELECT 1 FROM ledger_entries WHERE rider_id=? LIMIT 1", (rider_id,)).fetchone() is not None
        if not has:
            if not orgs.is_super(actor) and actor != rider_id:
                raise ApiError(403, "FORBIDDEN")
            raise ApiError(404, "RIDER_NOT_FOUND", rider_id)
        if not orgs.can_view_rider(conn, actor, rider_id):
            raise ApiError(403, "FORBIDDEN")
        if not ccy:
            r = conn.execute("SELECT currency FROM ledger_entries WHERE rider_id=? ORDER BY seq LIMIT 1", (rider_id,)).fetchone()
            ccy = r["currency"] if r else "EUR"
        d = ledger.currency_decimals(conn, ccy)
        p = ledger.pools_for(conn, rider_id, ccy, as_of, period=period)
        sql = "SELECT * FROM ledger_entries WHERE rider_id=? AND currency=?"
        args: list = [rider_id, ccy]
        if period:
            sql += " AND period=?"
            args.append(period)
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(as_of)
        earned = ZERO
        completed, comp = set(), set()
        for e in conn.execute(sql, args).fetchall():
            earned += _D(e["rider_delta"])
            if e["entry_type"] == "SETTLEMENT":
                completed.add(e["order_id"])
            elif e["entry_type"] == "CANCELLATION" and _D(e["rider_delta"]) > 0:
                comp.add(e["order_id"])
        return 200, {"ok": True, "rider_id": rider_id, "currency": ccy, "pending_balance": fmt(p["PENDING"], d),
                     "settled_balance": fmt(p["SETTLED"], d), "total_earned": fmt(earned, d),
                     "completed_orders_count": len(completed), "cancelled_comp_count": len(comp)}
    finally:
        conn.close()


# ------------------------------------------------------------------ #28 发票预览
def invoice_preview(db, actor: str, merchant_id: str, query: dict) -> tuple[int, dict]:
    period = query.get("period")
    if not period:
        raise ApiError(400, "INVALID_REQUEST", "period 缺失")
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        node = orgs.node_version(conn, merchant_id)
        if node is None:
            raise ApiError(404, "MERCHANT_NOT_FOUND", merchant_id)
        if not orgs.can_view_node(conn, actor, merchant_id):
            raise ApiError(403, "FORBIDDEN")
        ccy = query.get("currency")
        if not ccy:
            r = conn.execute("SELECT currency FROM ledger_entries WHERE merchant_id=? AND period=? ORDER BY seq LIMIT 1",
                             (merchant_id, period)).fetchone()
            ccy = r["currency"] if r else "EUR"
        d = ledger.currency_decimals(conn, ccy)
        sql = "SELECT * FROM ledger_entries WHERE merchant_id=? AND period=? AND currency=?"
        args: list = [merchant_id, period, ccy]
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(as_of)
        gross = tax = vas_ex = vas_tax = revenue = ZERO
        order_tax: dict[str, Decimal] = {}
        for e in conn.execute(sql + " ORDER BY seq", args).fetchall():
            t = e["entry_type"]
            if t in ("SETTLEMENT", "CANCELLATION", "REFUND"):
                gross += _D(e["customer_cash_delta"])
                tax += _D(e["tax_delta"])
                revenue += _D(e["merchant_delta"])
                order_tax[e["order_id"]] = order_tax.get(e["order_id"], ZERO) + _D(e["tax_delta"])
            elif t == "ADJUSTMENT":
                revenue += _D(e["merchant_delta"])
            elif t == "VALUE_ADDED_FEE":
                vas_ex += _D(e["platform_delta"])
                vas_tax += _D(e["tax_delta"])
        by_cat: dict[str, Decimal] = {}
        for oid, net_tax in order_tax.items():
            o = conn.execute("SELECT tax_breakdown FROM orders WHERE order_id=?", (oid,)).fetchone()
            bd = {k: _D(v) for k, v in (jload(o["tax_breakdown"], {}) if o else {}).items()}
            if not bd:
                continue
            cats = sorted(bd)
            weights = [bd[c] for c in cats]
            if sum(weights, ZERO) == 0:
                parts = [ZERO] * len(cats)
                if cats and net_tax != 0:
                    parts[0] = net_tax
            else:
                parts = pricing.spread(net_tax, weights, d)
            for c, v in zip(cats, parts):
                by_cat[c] = by_cat.get(c, ZERO) + v
        return 200, {"ok": True, "merchant_id": merchant_id, "period": period, "currency": ccy,
                     "gross_customer_paid": fmt(gross, d), "total_tax": fmt(tax, d),
                     "tax_by_category": {c: fmt(v, d) for c, v in sorted(by_cat.items())},
                     "value_added_fees_ex_tax": fmt(vas_ex, d), "value_added_tax": fmt(vas_tax, d),
                     "net_merchant_revenue": fmt(revenue, d)}
    finally:
        conn.close()
