# -*- coding: utf-8 -*-
"""售后退款（多次部分退、累计轧差零尾差、乱序暂存）与已完单骑手补贴调整。

核心思路：对每个订单维护「累计已退」状态，按累计比例直接算出各方累计应回冲额，本次分录 = 新累计 - 旧累计，
因此无论分几次退、每次如何舍入，累计退满 100% 时各方剩余净额必然精确归零。
"""
from __future__ import annotations

from decimal import Decimal

import funds
import ledger
import orgs
import pricing
import rules
import transfers
from db import check_stage_fault
from money import ONE, ZERO, ApiError, dec, fmt, jdump, jload, parse_ts, quant, require_str

REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")


def _D(x) -> Decimal:
    return Decimal(str(x))


def facts_for(conn, order) -> dict:
    """订单结算事实；第 1 轮老订单没有 facts，用原单数据 + 老总账反推（保证老单可退款）。"""
    if order["facts"]:
        return jload(order["facts"])
    row = rules.find_rule(conn, order["country"], order["ordered_at"])
    rule = rules.rule_view(row)
    payload = jload(order["payload"])
    price = pricing.price_order(payload, rule, [])
    e = conn.execute("SELECT * FROM ledger_entries WHERE order_id=? AND entry_type='SETTLEMENT' ORDER BY seq LIMIT 1",
                     (order["order_id"],)).fetchone()
    rider = _D(e["rider_delta"])
    agent = _D(e["agent_delta"])
    pc = _D(order["plat_comm_net"]) if order["plat_comm_net"] is not None else _D(e["platform_delta"]) - (
        price["delivery"]["customer_delivery_fee"] - rider)
    facts = {"N": str(price["goods_net"]), "T": str(price["tax_total"]), "G": str(price["goods_gross"]),
             "WT": str(price["goods_with_tax"]), "DF": str(price["delivery"]["customer_delivery_fee"]),
             "R": str(rider), "pc": str(pc), "ac": str(agent), "psub": "0", "asub": "0",
             "cash": str(e["customer_cash_delta"]), "inclusive": price["inclusive"], "CB": str(price["goods_net"])}
    conn.execute("UPDATE orders SET facts=? WHERE order_id=?", (jdump(facts), order["order_id"]))
    return facts


def _state(order) -> dict:
    st = jload(order["refund_state"]) if order["refund_state"] else None
    return st or {"items": "0", "lines": {}, "deliv_ab": "0", "deliv_other": "0", "goodwill": "0", "cust": "0",
                  "applied": {"tax": "0", "merchant": "0", "agent": "0", "rider": "0", "platform": "0", "cust": "0"}}


def _resp(refund_id, order_id, status, duplicate=False) -> dict:
    return {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": duplicate, "status": status}


def _validate(payload: dict) -> dict:
    refund_id = require_str(payload, "refund_id")
    event_id = payload.get("event_id") or refund_id
    reason = payload.get("reason")
    if reason not in REASONS:
        raise ApiError(400, "INVALID_REASON", "reason 非法")
    lr = payload.get("line_refunds") or []
    if not isinstance(lr, list):
        raise ApiError(400, "INVALID_LINE_REFUNDS", "line_refunds 非法")
    for x in lr:
        if not isinstance(x, dict) or not x.get("line_id"):
            raise ApiError(400, "INVALID_LINE_REFUNDS", "line_id 缺失")
        dec(x.get("refund_amount"), "refund_amount")
    for k in ("refund_items_amount", "refund_delivery_amount", "refund_tax_amount", "total_refund_to_customer", "fx_rate"):
        dec(payload.get(k), k, allow_none=True)
    refunded_at = parse_ts(payload.get("refunded_at"), "refunded_at")
    recorded_at = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or refunded_at
    return {"refund_id": refund_id, "event_id": str(event_id), "reason": reason, "refunded_at": refunded_at,
            "recorded_at": recorded_at}


def refund_order(db, order_id: str, payload: dict) -> tuple[int, dict]:
    meta = _validate(payload)
    payload = {**payload, **meta}
    with db.transaction() as conn:
        prev = conn.execute("SELECT * FROM refunds WHERE refund_id=? OR event_id=?",
                            (meta["refund_id"], meta["event_id"])).fetchone()
        if prev is not None:
            code = 202 if prev["status"] == "PENDING_ORDER" else 200
            return code, _resp(prev["refund_id"], prev["order_id"], prev["status"], True)
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None or order["status"] == "CREATED":
            conn.execute("INSERT INTO refunds(refund_id,event_id,order_id,reason,status,total_refund,refunded_at,recorded_at,payload)"
                         " VALUES (?,?,?,?,?,?,?,?,?)",
                         (meta["refund_id"], meta["event_id"], order_id, meta["reason"], "PENDING_ORDER",
                          payload.get("total_refund_to_customer"), meta["refunded_at"], meta["recorded_at"], jdump(payload)))
            return 202, _resp(meta["refund_id"], order_id, "PENDING_ORDER")
        if order["status"] != "COMPLETED":
            raise ApiError(409, "ORDER_NOT_REFUNDABLE", order["status"])
        total = _apply(conn, order, payload)
        conn.execute("INSERT INTO refunds(refund_id,event_id,order_id,reason,status,total_refund,refunded_at,recorded_at,payload)"
                     " VALUES (?,?,?,?,?,?,?,?,?)",
                     (meta["refund_id"], meta["event_id"], order_id, meta["reason"], "APPLIED", str(total),
                      meta["refunded_at"], meta["recorded_at"], jdump(payload)))
        return 200, _resp(meta["refund_id"], order_id, "APPLIED")


def drain_pending(conn, order_id: str) -> None:
    rows = conn.execute("SELECT * FROM refunds WHERE order_id=? AND status='PENDING_ORDER' ORDER BY refunded_at, rowid",
                        (order_id,)).fetchall()
    for r in rows:
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        try:
            total = _apply(conn, order, jload(r["payload"]))
            conn.execute("UPDATE refunds SET status='APPLIED', total_refund=? WHERE refund_id=?", (str(total), r["refund_id"]))
        except ApiError:
            conn.execute("UPDATE refunds SET status='REJECTED' WHERE refund_id=?", (r["refund_id"],))


def _apply(conn, order, payload: dict) -> Decimal:
    d = order["decimals"]
    ccy = order["settlement_currency"]
    f = facts_for(conn, order)
    st = _state(order)
    reason = payload["reason"]
    N, T, G, DF, R = _D(f["N"]), _D(f["T"]), _D(f["G"]), _D(f["DF"]), _D(f["R"])
    pc, ac, cash = _D(f["pc"]), _D(f["ac"]), _D(f["cash"])
    cb = _D(f.get("CB", f["N"]))
    inclusive = bool(f["inclusive"])
    pl = jload(order["payload"])
    if pl.get("order_currency") in (None, ccy):
        fx = ONE
    elif payload.get("fx_rate") not in (None, ""):
        fx = _D(payload["fx_rate"])  # 售后单独指定汇率
    else:
        fx = _D(pl.get("fx_rate") or order["fx_rate"] or "1")  # 沿用原单锁定汇率
    items_cum = _D(st["items"])
    lines_cum = {k: _D(v) for k, v in st["lines"].items()}
    deliv_ab, deliv_other, goodwill, cust = _D(st["deliv_ab"]), _D(st["deliv_other"]), _D(st["goodwill"]), _D(st["cust"])
    old = {k: _D(v) for k, v in st["applied"].items()}

    # ---- 解析本次退款
    items_new = ZERO
    line_refunds = payload.get("line_refunds") or []
    if reason != "GOODWILL":
        caps = {}
        for ln in pricing.parse_lines(pl):
            caps[ln["line_id"]] = quant(ln["unit_price"] * ln["qty"] * fx, d)
        if line_refunds:
            for x in line_refunds:
                lid = x["line_id"]
                if lid not in caps:
                    raise ApiError(400, "UNKNOWN_LINE", lid)
                amt = quant(_D(x["refund_amount"]) * fx, d)
                if lines_cum.get(lid, ZERO) + amt > caps[lid]:
                    raise ApiError(409, "OVER_REFUND", f"行 {lid} 超退")
                lines_cum[lid] = lines_cum.get(lid, ZERO) + amt
                items_new += amt
        elif payload.get("refund_items_amount") is not None:
            amt = quant(_D(payload["refund_items_amount"]) * fx, d)
            ids = [k for k in caps if caps[k] - lines_cum.get(k, ZERO) > 0]
            room = [caps[k] - lines_cum.get(k, ZERO) for k in ids]
            if amt > sum(room, ZERO):
                raise ApiError(409, "OVER_REFUND", "商品超退")
            for k, part in zip(ids, pricing.spread(amt, room, d)):
                lines_cum[k] = lines_cum.get(k, ZERO) + part
            items_new = amt
    deliv_new = quant(_D(payload.get("refund_delivery_amount") or "0") * fx, d)
    if reason != "GOODWILL" and deliv_ab + deliv_other + deliv_new > DF:
        raise ApiError(409, "OVER_REFUND", "配送费超退")
    items_all = items_cum + items_new
    if items_all > G:
        raise ApiError(409, "OVER_REFUND", "商品累计超退")
    rho = ONE if G > 0 and items_all >= G else (items_all / G if G > 0 else ZERO)
    full = rho >= ONE

    tax_new_expl = payload.get("refund_tax_amount")
    # ---- 本次应退顾客金额
    if reason == "GOODWILL":
        this_cust = quant(_D(payload.get("total_refund_to_customer") or "0") * fx, d)
        if payload.get("total_refund_to_customer") is None:
            this_cust = quant((_D(payload.get("refund_items_amount") or "0") + _D(payload.get("refund_delivery_amount") or "0")) * fx, d)
        goodwill += this_cust
    else:
        if reason == "ORDER_ABORTED":
            deliv_ab += deliv_new
        else:
            deliv_other += deliv_new
        if payload.get("total_refund_to_customer") is not None:
            this_cust = quant(_D(payload["total_refund_to_customer"]) * fx, d)
        else:
            tax_inc = ZERO
            if not inclusive:
                tax_inc = (quant(_D(tax_new_expl) * fx, d) if tax_new_expl is not None
                           else (T if full else quant(T * rho, d)) - old["tax"])
            this_cust = items_new + deliv_new + tax_inc
    if cust + this_cust > cash:
        raise ApiError(409, "OVER_REFUND", "累计退款超过顾客实付")
    cust += this_cust

    # ---- 累计目标（非 GOODWILL 部分按商品累计退还比例）
    if full:
        tax_c, pc_c, ac_c, n_c = T, pc, ac, N
    else:
        tax_c, pc_c, ac_c, n_c = quant(T * rho, d), quant(pc * rho, d), quant(ac * rho, d), quant(N * rho, d)
    if not inclusive and tax_new_expl is not None and reason != "GOODWILL" and not full:
        tax_c = min(T, old["tax"] + quant(_D(tax_new_expl) * fx, d))
    merch_c = n_c - pc_c - ac_c + deliv_other
    rider_c = R if (DF > 0 and deliv_ab >= DF) else (quant(R * deliv_ab / DF, d) if DF > 0 else ZERO)
    plat_c = cust - tax_c - merch_c - ac_c - rider_c
    new = {"tax": tax_c, "merchant": merch_c, "agent": ac_c, "rider": rider_c, "platform": plat_c, "cust": cust}
    delta = {k: new[k] - old[k] for k in new}
    splits = {"customer": -delta["cust"], "merchant": -delta["merchant"], "platform": -delta["platform"],
              "agent": -delta["agent"], "rider": -delta["rider"], "tax": -delta["tax"]}
    if any(v != 0 for v in splits.values()):
        rec = payload["recorded_at"]
        l_merchant, l_agent = transfers.liable(conn, order, payload["refunded_at"])
        seq = ledger.insert_entry(
            conn, order_id=order["order_id"], entry_type="REFUND", ccy=ccy, decimals=d, store_id=order["store_id"],
            merchant_id=l_merchant, agent_id=l_agent, rider_id=order["rider_id"], splits=splits,
            occurred_at=payload["refunded_at"], recorded_at=rec, explanation=f"Refund {payload['refund_id']} ({reason})")
        check_stage_fault("FAIL_MID_REFUND")
        pend = order["funds_stage"] == "PENDING"
        oid, sid = order["order_id"], order["store_id"]
        funds.move(conn, seq, oid, l_merchant or "UNKNOWN_MERCHANT", "MERCHANT", sid, ccy, splits["merchant"], rec, pend)
        if l_agent:
            funds.move(conn, seq, oid, l_agent, "AGENT", sid, ccy, splits["agent"], rec, pend)
        if order["rider_id"]:
            funds.move(conn, seq, oid, order["rider_id"], "RIDER", sid, ccy, splits["rider"], rec, pend)
        funds.direct(conn, seq, oid, funds.PLATFORM, "PLATFORM", sid, ccy, splits["platform"], rec)
        funds.direct(conn, seq, oid, funds.TAX_ENTITY, "TAX", sid, ccy, splits["tax"], rec)
    st = {"items": str(items_all), "lines": {k: str(v) for k, v in lines_cum.items()}, "deliv_ab": str(deliv_ab),
          "deliv_other": str(deliv_other), "goodwill": str(goodwill), "cust": str(cust),
          "applied": {k: str(v) for k, v in new.items()}}
    eff = ZERO if full else quant(cb * (ONE - rho), d)
    conn.execute("UPDATE orders SET refund_state=?, eff_gmv=?, plat_comm_net=?, agent_comm_net=? WHERE order_id=?",
                 (jdump(st), str(eff), str(pc - pc_c), str(ac - ac_c), order["order_id"]))
    return this_cust


# ------------------------------------------------------------------ 查询
def list_refunds(db, actor: str, order_id: str, query: dict) -> tuple[int, dict]:
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            rows = conn.execute("SELECT 1 FROM refunds WHERE order_id=? LIMIT 1", (order_id,)).fetchone()
            if rows is None:
                raise ApiError(404, "ORDER_NOT_FOUND", order_id)
            if not orgs.is_super(actor):
                raise ApiError(403, "FORBIDDEN")
            d = 2
        else:
            allowed = orgs.is_super(actor) or actor in (order["merchant_id"], order["agent_id"], order["rider_id"]) \
                or orgs.can_view_node(conn, actor, order["store_id"])
            if not allowed:
                raise ApiError(403, "FORBIDDEN")
            d = order["decimals"] if order["decimals"] is not None else 2
        sql = "SELECT * FROM refunds WHERE order_id=?"
        args: list = [order_id]
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(as_of)
        rows = conn.execute(sql + " ORDER BY refunded_at, rowid", args).fetchall()
        out, total = [], ZERO
        for r in rows:
            amt = _D(r["total_refund"] or "0")
            if r["status"] == "APPLIED":
                total += amt
            out.append({"refund_id": r["refund_id"], "reason": r["reason"], "total_refund_to_customer": fmt(amt, d),
                        "status": r["status"], "refunded_at": r["refunded_at"]})
        return 200, {"ok": True, "order_id": order_id, "refund_count": len(out), "refunded_total": fmt(total, d),
                     "refunds": out}
    finally:
        conn.close()


# ------------------------------------------------------------------ 骑手补贴调整
def adjust_delivery(db, order_id: str, payload: dict) -> tuple[int, dict]:
    adj_id = require_str(payload, "adjustment_id")
    extra = dec(payload.get("extra_rider_payout"), "extra_rider_payout")
    pr = dec(payload.get("platform_share_ratio", "1"), "platform_share_ratio")
    ar = dec(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
    if pr + ar != ONE:
        raise ApiError(400, "INVALID_RATIOS", "platform_share_ratio + agent_share_ratio 必须等于 1")
    occurred = parse_ts(payload.get("occurred_at"), "occurred_at")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or occurred
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM delivery_adjustments WHERE adjustment_id=?", (adj_id,)).fetchone()
        if prev:
            return 200, {**jload(prev["response"]), "duplicate": True}
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", order_id)
        if order["status"] != "COMPLETED":
            raise ApiError(409, "ORDER_NOT_COMPLETED", order["status"])
        d, ccy = order["decimals"], order["settlement_currency"]
        agent_part = quant(extra * ar, d) if order["agent_id"] else ZERO
        plat_part = extra - agent_part
        splits = {"customer": ZERO, "merchant": ZERO, "platform": -plat_part, "agent": -agent_part, "rider": extra, "tax": ZERO}
        seq = ledger.insert_entry(
            conn, order_id=order_id, entry_type="DELIVERY_ADJUSTMENT", ccy=ccy, decimals=d, store_id=order["store_id"],
            merchant_id=order["merchant_id"], agent_id=order["agent_id"], rider_id=order["rider_id"], splits=splits,
            occurred_at=occurred, recorded_at=rec, explanation=payload.get("reason") or "Delivery subsidy adjustment")
        check_stage_fault("FAIL_MID_ADJUST")
        pend = order["funds_stage"] == "PENDING"
        sid = order["store_id"]
        if order["rider_id"]:
            funds.move(conn, seq, order_id, order["rider_id"], "RIDER", sid, ccy, extra, rec, pend)
        if order["agent_id"]:
            funds.move(conn, seq, order_id, order["agent_id"], "AGENT", sid, ccy, -agent_part, rec, pend)
        funds.direct(conn, seq, order_id, funds.PLATFORM, "PLATFORM", sid, ccy, -plat_part, rec)
        resp = {"ok": True, "adjustment_id": adj_id, "order_id": order_id, "duplicate": False}
        conn.execute("INSERT INTO delivery_adjustments(adjustment_id,order_id,response) VALUES (?,?,?)",
                     (adj_id, order_id, jdump(resp)))
        return 200, resp
