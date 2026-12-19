# -*- coding: utf-8 -*-
"""订单生命周期：创建 / 完单 / 取消 / 乱序暂存汇合 / 幂等 / 订单账本解释。"""
from __future__ import annotations

from decimal import Decimal

import campaigns
import contracts
import ledger
import orgs
import pricing
import fx
import refunds
import rules
import transfers
from money import (ZERO, ApiError, add_days, dec, fmt, fmt_rate, jdump, jload, parse_ts, period_of, quant, require_str)

CANCEL_STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
FAULT_PARTIES = ("CUSTOMER", "MERCHANT", "PLATFORM")
SPLIT_KEYS = ("customer", "merchant", "platform", "agent", "rider", "tax")


def _splits_out(splits: dict, decimals: int) -> dict:
    return {
        "customer_paid": fmt(splits["customer"], decimals), "merchant_net": fmt(splits["merchant"], decimals),
        "platform_net": fmt(splits["platform"], decimals), "agent_net": fmt(splits["agent"], decimals),
        "rider_net": fmt(splits["rider"], decimals), "tax_amount": fmt(splits["tax"], decimals),
    }


def _log_event(conn, event_id, kind, order_id, status, resp) -> None:
    conn.execute("INSERT OR REPLACE INTO event_log(event_id,kind,order_id,response,status) VALUES (?,?,?,?,?)",
                 (event_id, kind, order_id, jdump(resp), status))


def _replay(conn, event_id):
    row = conn.execute("SELECT response, status FROM event_log WHERE event_id=?", (event_id,)).fetchone()
    if row is None:
        return None
    resp = jload(row["response"])
    resp["duplicate"] = True
    return row["status"], resp


# ------------------------------------------------------------------ 创建
def create_order(db, payload: dict) -> tuple[int, dict]:
    event_id = require_str(payload, "event_id")
    order_id = require_str(payload, "order_id")
    store_id = require_str(payload, "store_id")
    pricing.validate_order_payload(payload)
    ordered_at = parse_ts(payload.get("ordered_at"), "ordered_at")
    recorded_at = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or ordered_at
    with db.transaction() as conn:
        rp = _replay(conn, event_id)
        if rp:
            return rp
        existing = conn.execute("SELECT status FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if existing:
            resp = {"ok": True, "order_id": order_id, "duplicate": True, "status": existing["status"]}
            _log_event(conn, event_id, "CREATE", order_id, 200, {**resp, "duplicate": False})
            return 200, resp
        sv = orgs.node_version(conn, store_id)
        if sv is None or sv["node_type"] != "STORE":
            raise ApiError(404, "STORE_NOT_FOUND", store_id)
        st = orgs.store_status_at(conn, store_id, ordered_at)
        if st != "ACTIVE":
            raise ApiError(409, "STORE_NOT_ACTIVE", f"门店状态 {st}，拒绝接单")
        merchant, agent = orgs.resolve_attribution(conn, store_id, ordered_at)
        payload = _lock_fx(conn, payload, payload.get("country") or sv["country"], ordered_at, recorded_at)
        conn.execute(
            "INSERT INTO orders(order_id,country,store_id,merchant_id,agent_id,rider_id,order_currency,status,payload,"
            "ordered_at,recorded_at,create_event_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (order_id, payload.get("country") or sv["country"], store_id, merchant, agent, payload.get("rider_id"),
             payload.get("order_currency"), "CREATED", jdump(payload), ordered_at, recorded_at, event_id))
        campaigns.reserve_for_order(conn, order_id, payload, ordered_at, recorded_at,
                                    _fallback_rule(conn, payload, payload.get("country") or sv["country"], ordered_at))
        resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": "CREATED"}
        _log_event(conn, event_id, "CREATE", order_id, 200, resp)
        final = _drain_pending(conn, order_id)
        if final is not None:
            resp = {**resp, "status": final}
        return 200, resp


def _lock_fx(conn, payload: dict, country: str, ordered_at: str, recorded_at: str) -> dict:
    """跨境订单：未显式传 fx_rate 时按下单日期锁定最新已记录的中间牌价，之后售后沿用该汇率。"""
    row = rules.find_rule(conn, country, ordered_at)
    cur = payload.get("order_currency")
    if row is None or not cur or cur == row["settlement_currency"] or payload.get("fx_rate") not in (None, ""):
        return payload
    fr = fx.lookup(conn, cur, row["settlement_currency"], ordered_at[:10], recorded_at)
    if fr is None:
        raise ApiError(409, "FX_RATE_UNAVAILABLE", f"{cur}/{row['settlement_currency']} 无可用牌价")
    return {**payload, "fx_rate": fr["rate"]}


def _drain_pending(conn, order_id: str) -> str | None:
    """create 到达后汇合此前乱序暂存的 complete/cancel：按业务时间先后只采纳第一条，其余转为冲突。"""
    rows = conn.execute("SELECT * FROM pending_events WHERE order_id=? ORDER BY business_time, id", (order_id,)).fetchall()
    if not rows:
        return None
    final = None
    for r in rows:
        payload = jload(r["payload"])
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        try:
            if r["kind"] == "COMPLETE":
                st, resp = _apply_complete(conn, order, payload)
            else:
                st, resp = _apply_cancel(conn, order, payload)
            resp["duplicate"] = False
            _log_event(conn, r["event_id"], r["kind"], order_id, st, resp)
            final = final or resp.get("status")
        except ApiError as e:
            if e.error == "NO_ACTIVE_RULE":
                return final  # 规则尚未发布：保留暂存，待后续处理
            _log_event(conn, r["event_id"], r["kind"], order_id, e.status, e.body())
    conn.execute("DELETE FROM pending_events WHERE order_id=? AND id<=?", (order_id, rows[-1]["id"]))
    return final


# ------------------------------------------------------------------ 公共结算准备
def _fallback_rule(conn, payload, country, at) -> dict:
    row = rules.find_rule(conn, country, at)
    if row is not None:
        return rules.rule_view(row)
    ccy = payload.get("order_currency") or "EUR"
    return {"rule_id": None, "settlement_currency": ccy, "decimals": ledger.currency_decimals(conn, ccy),
            "tax_mode": "EXCLUSIVE", "default_tax_rate": ZERO, "category_tax_rates": {}, "delay_days": 0,
            "tiers": [], "rebates": [], "ext": {}}


def _prepare(conn, order):
    payload = jload(order["payload"])
    row = rules.find_rule(conn, order["country"], order["ordered_at"])
    if row is None:
        raise ApiError(409, "NO_ACTIVE_RULE", f"{order['country']} 在 {order['ordered_at']} 无生效规则")
    rule = rules.rule_view(row)
    ctr = contracts.resolve(conn, order["store_id"], order["merchant_id"], order["ordered_at"])
    if ctr["tiers"] is not None:
        rule["tiers"] = ctr["tiers"]
    if ctr["delay"] is not None:
        rule["delay_days"] = ctr["delay"]
    rule["contract_id"] = ctr["contract_id"]
    price = pricing.price_order(payload, rule, campaigns.load_order_coupons(conn, order["order_id"]))
    return payload, rule, price


def _prior_gmv(conn, merchant_id, period, exclude_order) -> Decimal:
    rows = conn.execute(
        "SELECT eff_gmv, goods_net FROM orders WHERE merchant_id=? AND period=? AND status='COMPLETED' AND order_id<>?",
        (merchant_id, period, exclude_order)).fetchall()
    return sum((Decimal(r["eff_gmv"] if r["eff_gmv"] is not None else r["goods_net"]) for r in rows), ZERO)


def _rates_fn(conn, order, rule, period):
    prior = _prior_gmv(conn, order["merchant_id"], period, order["order_id"])

    def fn(base: Decimal):
        pc, ac = pricing.progressive_rates(rule["tiers"], prior, base, rule["decimals"])
        return (pc, ac if order["agent_id"] else ZERO)
    return fn


def _rider_for(conn, order, rider_id, at):
    rid = rider_id or order["rider_id"]
    tier = "STANDARD"
    if rid:
        rv = orgs.rider_version(conn, rid, at)
        if rv is not None:
            tier = rv["tier"]
    return rid, tier


def _persist_result(conn, order, rule, price, splits, status, business_time, rider_id, entry_type,
                    recorded_at, explanation, fault=None, stage=None, facts=None, eff_gmv=None, pc=ZERO, ac=ZERO, liable=None) -> None:
    d = rule["decimals"]
    moves = any(splits[k] != 0 for k in SPLIT_KEYS)
    funds_stage = "NONE"
    release_due = None
    if moves:
        ledger.write_settlement_entry(conn, order, entry_type, splits, d, business_time, recorded_at, explanation, rider_id, liable)
        funds_stage = "PENDING"
        release_due = add_days(business_time, rule["delay_days"])
    conn.execute(
        "UPDATE orders SET status=?, rule_id=?, settlement_currency=?, decimals=?, fx_rate=?, goods_net=?, splits=?,"
        "tax_breakdown=?, business_time=?, period=?, funds_stage=?, release_due=?, rider_id=?, fault_party=?, cancel_stage=?,"
        "facts=?, contract_id=?, eff_gmv=?, plat_comm_net=?, agent_comm_net=? WHERE order_id=?",
        (status, rule["rule_id"], rule["settlement_currency"], d, fmt_rate(price["fx"]), str(price["goods_net"]),
         jdump(_splits_out(splits, d)), jdump({c: fmt(v, d) for c, v in price["tax_by_cat"].items()}),
         business_time, period_of(business_time), funds_stage, release_due, rider_id, fault, stage,
         jdump(facts) if facts else None, rule.get("contract_id"),
         None if eff_gmv is None else str(eff_gmv), str(pc), str(ac), order["order_id"]))


def _order_with_ccy(conn, order, rule):
    """补全结算币种，以便总账写入使用。"""
    conn.execute("UPDATE orders SET settlement_currency=? WHERE order_id=?", (rule["settlement_currency"], order["order_id"]))
    return conn.execute("SELECT * FROM orders WHERE order_id=?", (order["order_id"],)).fetchone()


# ------------------------------------------------------------------ 完单
def complete_order(db, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = require_str(payload, "event_id")
    completed_at = parse_ts(payload.get("completed_at"), "completed_at")
    recorded_at = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or completed_at
    payload = {**payload, "completed_at": completed_at, "recorded_at": recorded_at}
    with db.transaction() as conn:
        rp = _replay(conn, event_id)
        if rp:
            return rp
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            return _park(conn, order_id, "COMPLETE", event_id, completed_at, payload)
        st, resp = _apply_complete(conn, order, payload)
        _log_event(conn, event_id, "COMPLETE", order_id, st, resp)
        return st, resp


def _park(conn, order_id, kind, event_id, business_time, payload):
    conn.execute("INSERT INTO pending_events(order_id,kind,event_id,business_time,payload) VALUES (?,?,?,?,?)",
                 (order_id, kind, event_id, business_time, jdump(payload)))
    resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
    _log_event(conn, event_id, kind, order_id, 202, resp)
    return 202, resp


def _apply_complete(conn, order, payload):
    order_id = order["order_id"]
    if order["status"] == "COMPLETED":
        return 200, _completed_resp(order, True)
    if order["status"] == "CANCELLED":
        raise ApiError(409, "ORDER_ALREADY_CANCELLED", order_id)
    _payload, rule, price = _prepare(conn, order)
    at = payload["completed_at"]
    rid, tier = _rider_for(conn, order, payload.get("rider_id"), at)
    d = rule["decimals"]
    rates = _rates_fn(conn, order, rule, period_of(at))
    pc, ac = rates(price["commission_base"])
    rider_total, _bonus = pricing.rider_income(price["delivery"], tier, rule, d)
    splits = pricing.complete_splits(price, rider_total, pc, ac)
    facts = {"N": str(price["goods_net"]), "T": str(price["tax_total"]), "G": str(price["goods_gross"]),
             "WT": str(price["goods_with_tax"]), "DF": str(price["delivery"]["customer_delivery_fee"]),
             "R": str(rider_total), "pc": str(pc), "ac": str(ac), "psub": str(price["platform_sub"]),
             "asub": str(price["agent_sub"]), "cash": str(price["cash_full"]), "inclusive": price["inclusive"],
             "CB": str(price["commission_base"])}
    order = _order_with_ccy(conn, order, rule)
    liable = transfers.liable(conn, order, at)
    _persist_result(conn, order, rule, price, splits, "COMPLETED", at, rid, "SETTLEMENT",
                    payload["recorded_at"], "Order completion settlement", facts=facts,
                    eff_gmv=price["commission_base"], pc=pc, ac=ac, liable=liable)
    refunds.drain_pending(conn, order_id)
    order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
    return 200, _completed_resp(order, False)


def _completed_resp(order, duplicate: bool) -> dict:
    return {"ok": True, "order_id": order["order_id"], "duplicate": duplicate, "status": "COMPLETED",
            "settlement_currency": order["settlement_currency"], "splits": jload(order["splits"])}


# ------------------------------------------------------------------ 取消
def cancel_order(db, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = require_str(payload, "event_id")
    if payload.get("stage") not in CANCEL_STAGES:
        raise ApiError(400, "INVALID_STAGE", "stage 非法")
    if payload.get("fault_party") not in FAULT_PARTIES:
        raise ApiError(400, "INVALID_FAULT_PARTY", "fault_party 非法")
    cancelled_at = parse_ts(payload.get("cancelled_at"), "cancelled_at")
    recorded_at = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or cancelled_at
    payload = {**payload, "cancelled_at": cancelled_at, "recorded_at": recorded_at}
    with db.transaction() as conn:
        rp = _replay(conn, event_id)
        if rp:
            return rp
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            return _park(conn, order_id, "CANCEL", event_id, cancelled_at, payload)
        st, resp = _apply_cancel(conn, order, payload)
        _log_event(conn, event_id, "CANCEL", order_id, st, resp)
        return st, resp


def _apply_cancel(conn, order, payload):
    order_id = order["order_id"]
    if order["status"] == "CANCELLED":
        return 200, _cancelled_resp(order, True)
    if order["status"] == "COMPLETED":
        raise ApiError(409, "ORDER_ALREADY_COMPLETED", order_id)
    _payload, rule, price = _prepare(conn, order)
    at = payload["cancelled_at"]
    rid, tier = _rider_for(conn, order, None, at)
    d = rule["decimals"]
    rates = _rates_fn(conn, order, rule, period_of(at))
    rider_total, _b = pricing.rider_income(price["delivery"], tier, rule, d)
    splits, _ = pricing.cancel_splits(price, rule, payload["stage"], payload["fault_party"], rider_total, rates)
    order = _order_with_ccy(conn, order, rule)
    ratio = pricing.cancel_ratio(payload["stage"], payload["fault_party"])
    pc = ac = ZERO
    if ratio is not None:
        pc, ac = rates(quant(price["commission_base"] * ratio, d))
    liable = transfers.liable(conn, order, at)
    _persist_result(conn, order, rule, price, splits, "CANCELLED", at, rid, "CANCELLATION",
                    payload["recorded_at"], f"Cancellation {payload['stage']}/{payload['fault_party']}",
                    payload["fault_party"], payload["stage"], pc=pc, ac=ac, liable=liable)
    if payload["stage"] == "BEFORE_ACCEPT" or payload["fault_party"] == "PLATFORM":
        campaigns.restore_for_order(conn, order_id, payload["recorded_at"])
    order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
    return 200, _cancelled_resp(order, False)


def _cancelled_resp(order, duplicate: bool) -> dict:
    return {"ok": True, "order_id": order["order_id"], "duplicate": duplicate, "status": "CANCELLED",
            "settlement_currency": order["settlement_currency"], "splits": jload(order["splits"])}


# ------------------------------------------------------------------ 解释
def explain_order(db, actor: str, order_id: str, query: dict) -> tuple[int, dict]:
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", order_id)
        allowed = orgs.is_super(actor) or actor in (order["merchant_id"], order["agent_id"], order["rider_id"])
        if not allowed:
            allowed = orgs.can_view_node(conn, actor, order["store_id"])
        if not allowed:
            raise ApiError(403, "FORBIDDEN")
        sql = "SELECT * FROM ledger_entries WHERE order_id=?"
        args: list = [order_id]
        if as_of:
            sql += " AND recorded_at<=?"
            args.append(as_of)
        entries = conn.execute(sql + " ORDER BY seq", args).fetchall()
        settled = bool(entries)
        decimals = order["decimals"] if order["decimals"] is not None else 2
        status = order["status"] if (settled or order["status"] == "CREATED") else "CREATED"
        if not settled and order["status"] in ("COMPLETED", "CANCELLED") and as_of is None:
            status = order["status"]
        splits = jload(order["splits"]) if settled else None
        if splits is None:
            splits = _splits_out(pricing.zero_splits(), decimals)
        funds_stage = order["funds_stage"]
        if funds_stage == "RELEASED" and as_of and order["released_at"] and order["released_at"] > as_of:
            funds_stage = "PENDING"
        cm, ca = orgs.node_version(conn, order["store_id"]), None
        cur_merchant = cm["parent_id"] if cm else order["merchant_id"]
        mv = orgs.node_version(conn, cur_merchant) if cur_merchant else None
        cur_agent = mv["parent_id"] if mv else order["agent_id"]
        return 200, {
            "ok": True, "order_id": order_id, "status": status, "funds_stage": funds_stage, "as_of": as_of,
            "settlement_currency": order["settlement_currency"],
            "fx_rate_used": order["fx_rate"] or "1.0000", "rule_id_used": order["rule_id"],
            "attribution": {
                "store_id": order["store_id"], "merchant_id_at_occurrence": order["merchant_id"],
                "agent_id_at_occurrence": order["agent_id"], "current_merchant_id": cur_merchant,
                "current_agent_id": cur_agent},
            "tax_breakdown": jload(order["tax_breakdown"], {}) or {},
            "net_splits": splits,
            "ledger_entries": [ledger.entry_to_dict(e) for e in entries],
        }
    finally:
        conn.close()
