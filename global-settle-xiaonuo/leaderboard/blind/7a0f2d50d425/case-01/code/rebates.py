# -*- coding: utf-8 -*-
"""年度返点与累进佣金跨期追溯重算：自动推导落账期间（最早可用未关账月）、幂等写入 ADJUSTMENT 分录。"""
from __future__ import annotations

from decimal import Decimal

import acct_periods
import contracts
import funds
import ledger
import orgs
import pricing
import rules
import transfers
from db import check_stage_fault
from money import ONE, ZERO, ApiError, fmt, jdump, jload, parse_ts, quant, require_str


def _D(x) -> Decimal:
    return Decimal(str(x))


def recalculate(db, payload: dict) -> tuple[int, dict]:
    rid = require_str(payload, "recalc_id")
    country = require_str(payload, "country")
    year = payload.get("year")
    if isinstance(year, bool) or not isinstance(year, int) or not 1970 <= year <= 9999:
        raise ApiError(400, "INVALID_YEAR", "year 非法")
    at = parse_ts(payload.get("recalculated_at"), "recalculated_at")
    ys = f"{year:04d}"
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM rebate_recalcs WHERE recalc_id=?", (rid,)).fetchone()
        if prev:
            return 200, jload(prev["response"])
        resolved = acct_periods.route_period(conn, country, at[:7], at[:7])
        orders = conn.execute("SELECT * FROM orders WHERE country=? AND status='COMPLETED' AND business_time>=? AND business_time<?",
                              (country, f"{ys}-01-01T00:00:00Z", f"{year + 1:04d}-01-01T00:00:00Z")).fetchall()
        latest_rule = rules.find_rule(conn, country, at)
        exp_p: dict[tuple, Decimal] = {}
        exp_a: dict[tuple, Decimal] = {}
        annual: dict[tuple, Decimal] = {}
        groups: dict[tuple, Decimal] = {}
        gdec: dict[tuple, int] = {}
        for o in orders:
            m_a = transfers.annual_merchant(conn, o, at)
            ccy = o["settlement_currency"]
            ctr = contracts.resolve(conn, o["store_id"], m_a, at)
            if ctr["tiers"] is not None:
                tiers = ctr["tiers"]
            elif latest_rule is not None:
                tiers = jload(latest_rule["commission_tiers"], []) or []
            else:
                rr = conn.execute("SELECT commission_tiers FROM rules WHERE rule_id=?", (o["rule_id"],)).fetchone()
                tiers = jload(rr["commission_tiers"], []) or []
            gmv = _D(o["eff_gmv"] if o["eff_gmv"] is not None else o["goods_net"])
            key = (m_a, ccy, o["business_time"][:7], jdump(tiers))
            groups[key] = groups.get(key, ZERO) + gmv
            gdec[key] = o["decimals"]
            annual[(m_a, ccy)] = annual.get((m_a, ccy), ZERO) + gmv
        for (m_a, ccy, _month, tiers_json), gmv in groups.items():
            agent = orgs.node_version(conn, m_a)
            has_agent = bool(agent and agent["parent_id"])
            p, a = pricing.progressive_rates(jload(tiers_json), ZERO, gmv, gdec[(m_a, ccy, _month, tiers_json)])
            exp_p[(m_a, ccy)] = exp_p.get((m_a, ccy), ZERO) + p
            exp_a[(m_a, ccy)] = exp_a.get((m_a, ccy), ZERO) + (a if has_agent else ZERO)
        rebate_tiers = jload(latest_rule["annual_rebate_tiers"], []) if latest_rule is not None else []
        dec_by_ccy = {k[1]: v for k, v in gdec.items()}
        dec_by_ccy.update({k[1]: v for k, v in gdec.items()})
        for (m_a, ccy), total in annual.items():
            best = None
            for t in rebate_tiers or []:
                if Decimal(t["min_annual_gmv"]) <= total and (best is None or Decimal(t["min_annual_gmv"]) >= Decimal(best["min_annual_gmv"])):
                    best = t
            if best is not None:
                d = dec_by_ccy[ccy]
                exp_p[(m_a, ccy)] = exp_p.get((m_a, ccy), ZERO) - quant(total * Decimal(best["rebate_rate"]), d)
        act_p: dict[tuple, Decimal] = {}
        act_a: dict[tuple, Decimal] = {}
        for o in orders:
            k = (o["merchant_id"], o["settlement_currency"])
            act_p[k] = act_p.get(k, ZERO) + _D(o["plat_comm_net"] or "0")
            act_a[k] = act_a.get(k, ZERO) + _D(o["agent_comm_net"] or "0")
        for e in conn.execute(
                "SELECT merchant_id, currency, platform_delta, agent_delta FROM ledger_entries WHERE entry_type='ADJUSTMENT' "
                "AND country=? AND (order_id LIKE ? OR order_id LIKE ?)",
                (country, f"BRACKET:{ys}-%", f"REBATE:{ys}:%")).fetchall():
            k = (e["merchant_id"], e["currency"])
            act_p[k] = act_p.get(k, ZERO) + _D(e["platform_delta"])
            act_a[k] = act_a.get(k, ZERO) + _D(e["agent_delta"])
        adjustments = []
        keys = sorted(set(exp_p) | set(act_p) | set(act_a), key=lambda x: (str(x[0]), str(x[1])))
        for k in keys:
            merchant, ccy = k
            d = dec_by_ccy.get(ccy) or ledger.currency_decimals(conn, ccy)
            dp = exp_p.get(k, ZERO) - act_p.get(k, ZERO)
            da = exp_a.get(k, ZERO) - act_a.get(k, ZERO)
            if dp == 0 and da == 0:
                continue
            nv = orgs.node_version(conn, merchant)
            agent_id = nv["parent_id"] if nv else None
            if not agent_id:
                dp, da = dp + da, ZERO
            splits = {"customer": ZERO, "merchant": -(dp + da), "platform": dp, "agent": da, "rider": ZERO, "tax": ZERO}
            oid = f"REBATE:{ys}:{merchant}"
            seq = ledger.insert_entry(conn, order_id=oid, entry_type="ADJUSTMENT", ccy=ccy, decimals=d, store_id=None,
                                      merchant_id=merchant, agent_id=agent_id, rider_id=None, splits=splits, occurred_at=at,
                                      recorded_at=at, explanation=f"Annual rebate recalculation {rid}", period=resolved,
                                      country=country)
            check_stage_fault("FAIL_MID_REBATE")
            funds.move(conn, seq, oid, merchant, "MERCHANT", None, ccy, splits["merchant"], at, False)
            if agent_id and da != 0:
                funds.move(conn, seq, oid, agent_id, "AGENT", None, ccy, da, at, False)
            funds.direct(conn, seq, oid, funds.PLATFORM, "PLATFORM", None, ccy, dp, at)
            adjustments.append({"merchant_id": merchant, "currency": ccy, "delta_merchant_net": fmt(splits["merchant"], d),
                                "delta_platform_net": fmt(dp, d), "delta_agent_net": fmt(da, d)})
        resp = {"ok": True, "recalc_id": rid, "resolved_period": resolved, "adjustments": adjustments}
        conn.execute("INSERT INTO rebate_recalcs(recalc_id,response) VALUES (?,?)", (rid, jdump(resp)))
        return 200, resp
