# -*- coding: utf-8 -*-
"""投诉争议（冻结/仲裁/总账闭环）、增值服务费扣收、穿仓欠款主动追偿。"""
from __future__ import annotations

from decimal import Decimal

import funds
import ledger
import orgs
import transfers
from db import check_stage_fault
from money import ONE, ZERO, ApiError, dec, fmt, jdump, jload, parse_ts, quant, require_str


def _agent_of(conn, merchant_id: str | None, order=None):
    if order is not None and order["agent_id"]:
        return order["agent_id"]
    if merchant_id:
        mv = orgs.node_version(conn, merchant_id)
        if mv is not None:
            return mv["parent_id"]
    return None


def _dispute_view(r, d: int, h=None) -> dict:
    src = h if h is not None else r
    return {"ok": True, "dispute_id": r["dispute_id"], "order_id": r["order_id"], "merchant_id": r["merchant_id"],
            "currency": r["currency"], "status": src["status"], "verdict": src["verdict"],
            "frozen_amount": fmt(Decimal(src["frozen_amount"] or "0"), d),
            "penalty_total": fmt(Decimal(src["penalty_total"] or "0"), d) if src["penalty_total"] is not None else None}


def open_dispute(db, payload: dict) -> tuple[int, dict]:
    did = require_str(payload, "dispute_id")
    merchant_id = require_str(payload, "merchant_id")
    amount = dec(payload.get("freeze_amount"), "freeze_amount")
    ccy = payload.get("currency") or "EUR"
    opened = parse_ts(payload.get("opened_at"), "opened_at")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or opened
    with db.transaction() as conn:
        d = ledger.currency_decimals(conn, ccy)
        prev = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (did,)).fetchone()
        if prev is not None:
            return 200, {"ok": True, "dispute_id": did, "status": prev["status"],
                         "frozen_amount": fmt(Decimal(prev["frozen_amount"] or "0"), d), "duplicate": True}
        order_id = payload.get("order_id")
        store_id = None
        if order_id:
            o = conn.execute("SELECT store_id FROM orders WHERE order_id=?", (order_id,)).fetchone()
            store_id = o["store_id"] if o else None
        amount = quant(amount, d)
        conn.execute("INSERT INTO disputes(dispute_id,order_id,merchant_id,currency,status,frozen_amount,reason,opened_at,"
                     "recorded_at,store_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (did, order_id, merchant_id, ccy, "OPEN", str(amount), payload.get("reason"), opened, rec, store_id))
        conn.execute("INSERT INTO dispute_history(dispute_id,status,frozen_amount,penalty_total,verdict,recorded_at)"
                     " VALUES (?,?,?,?,?,?)", (did, "OPEN", str(amount), None, None, rec))
        check_stage_fault("FAIL_MID_DISPUTE")
        funds.post(conn, 0, order_id or f"DISPUTE:{did}", merchant_id, "MERCHANT", store_id, ccy, "FROZEN", amount, rec)
        return 200, {"ok": True, "dispute_id": did, "status": "OPEN", "frozen_amount": fmt(amount, d)}


def resolve_dispute(db, dispute_id: str, payload: dict) -> tuple[int, dict]:
    event_id = require_str(payload, "event_id")
    verdict = payload.get("verdict")
    if verdict not in ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"):
        raise ApiError(400, "INVALID_VERDICT", "verdict 非法")
    penalty = dec(payload.get("penalty_total", "0"), "penalty_total")
    ratio = dec(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
    if ratio > ONE:
        raise ApiError(400, "INVALID_RATIO", "merchant_penalty_ratio 必须在 [0,1]")
    occurred = parse_ts(payload.get("occurred_at"), "occurred_at")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or occurred
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
        if row is None:
            raise ApiError(404, "DISPUTE_NOT_FOUND", dispute_id)
        if row["status"] == "RESOLVED":
            if row["resolve_event_id"] == event_id:
                return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": row["verdict"], "duplicate": True}
            raise ApiError(409, "DISPUTE_ALREADY_RESOLVED", dispute_id)
        ccy, merchant = row["currency"], row["merchant_id"]
        d = ledger.currency_decimals(conn, ccy)
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (row["order_id"],)).fetchone() if row["order_id"] else None
        agent = _agent_of(conn, merchant, order)
        freeze_entity = merchant
        if order is not None:
            merchant, agent = transfers.liable(conn, order, occurred)  # 承债收购后老单争议扣罚改由新商家承担
        oid = row["order_id"] or f"DISPUTE:{dispute_id}"
        frozen = Decimal(row["frozen_amount"] or "0")
        pt = quant(penalty, d)
        stored_penalty = ZERO
        if verdict != "DISMISS":
            m_part = pt if verdict == "MERCHANT_PENALTY" else quant(pt * ratio, d)
            a_part = ZERO if verdict == "MERCHANT_PENALTY" else pt - m_part
            if a_part > 0 and not agent:
                m_part, a_part = pt, ZERO
            stored_penalty = pt
            splits = {"customer": ZERO, "merchant": -m_part, "platform": pt, "agent": -a_part, "rider": ZERO, "tax": ZERO}
            etype = "DISPUTE_PENALTY"
            seq = ledger.insert_entry(
                conn, order_id=oid, entry_type=etype, ccy=ccy, decimals=d, store_id=row["store_id"], merchant_id=merchant,
                agent_id=agent, rider_id=None, splits=splits, occurred_at=occurred, recorded_at=rec,
                explanation=f"Dispute {dispute_id} {verdict}")
            check_stage_fault("FAIL_MID_DISPUTE")
            funds.move(conn, seq, oid, merchant, "MERCHANT", row["store_id"], ccy, -m_part, rec, False)
            if a_part > 0:
                funds.move(conn, seq, oid, agent, "AGENT", row["store_id"], ccy, -a_part, rec, False)
            funds.direct(conn, seq, oid, funds.PLATFORM, "PLATFORM", row["store_id"], ccy, pt, rec)
        funds.post(conn, 0, oid, freeze_entity, "MERCHANT", row["store_id"], ccy, "FROZEN", -frozen, rec)
        conn.execute("UPDATE disputes SET status='RESOLVED', verdict=?, frozen_amount='0', penalty_total=?, resolved_at=?,"
                     " resolve_event_id=? WHERE dispute_id=?", (verdict, str(stored_penalty), occurred, event_id, dispute_id))
        conn.execute("INSERT INTO dispute_history(dispute_id,status,frozen_amount,penalty_total,verdict,recorded_at)"
                     " VALUES (?,?,?,?,?,?)", (dispute_id, "RESOLVED", "0", str(stored_penalty), verdict, rec))
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict, "duplicate": False}


def get_dispute(db, actor: str, dispute_id: str, query: dict) -> tuple[int, dict]:
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        r = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
        if r is None:
            raise ApiError(404, "DISPUTE_NOT_FOUND", dispute_id)
        if not (orgs.is_super(actor) or orgs.can_view_node(conn, actor, r["merchant_id"])):
            raise ApiError(403, "FORBIDDEN")
        d = ledger.currency_decimals(conn, r["currency"])
        hist = None
        if as_of:
            hist = conn.execute("SELECT * FROM dispute_history WHERE dispute_id=? AND recorded_at<=? ORDER BY id DESC LIMIT 1",
                                (dispute_id, as_of)).fetchone()
            if hist is None:
                raise ApiError(404, "DISPUTE_NOT_FOUND", dispute_id)
        out = _dispute_view(r, d, hist)
        if out["penalty_total"] is None:
            out["penalty_total"] = fmt(ZERO, d)
        return 200, out
    finally:
        conn.close()


def charge_value_added(db, payload: dict) -> tuple[int, dict]:
    cid = require_str(payload, "charge_id")
    merchant = require_str(payload, "merchant_id")
    ex = dec(payload.get("amount_ex_tax"), "amount_ex_tax")
    rate = dec(payload.get("tax_rate", "0"), "tax_rate")
    ccy = payload.get("currency") or "EUR"
    occurred = parse_ts(payload.get("occurred_at"), "occurred_at")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or occurred
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM vas_charges WHERE charge_id=?", (cid,)).fetchone()
        if prev:
            return 200, {**jload(prev["response"]), "duplicate": True}
        d = ledger.currency_decimals(conn, ccy)
        ex = quant(ex, d)
        tax = quant(ex * rate, d)
        total = ex + tax
        agent = _agent_of(conn, merchant)
        oid = f"VAS:{cid}"
        splits = {"customer": ZERO, "merchant": -total, "platform": ex, "agent": ZERO, "rider": ZERO, "tax": tax}
        seq = ledger.insert_entry(conn, order_id=oid, entry_type="VALUE_ADDED_FEE", ccy=ccy, decimals=d, store_id=None,
                                  merchant_id=merchant, agent_id=agent, rider_id=None, splits=splits, occurred_at=occurred,
                                  country=payload.get("country"),
                                  recorded_at=rec, explanation=f"Value-added service {payload.get('service_type') or ''}".strip())
        check_stage_fault("FAIL_MID_VAS")
        debt = funds.move(conn, seq, oid, merchant, "MERCHANT", None, ccy, -total, rec, False)
        funds.direct(conn, seq, oid, funds.PLATFORM, "PLATFORM", None, ccy, ex, rec)
        funds.direct(conn, seq, oid, funds.TAX_ENTITY, "TAX", None, ccy, tax, rec)
        resp = {"ok": True, "charge_id": cid, "total_charged": fmt(total, d), "debt_incurred": fmt(debt, d), "duplicate": False}
        conn.execute("INSERT INTO vas_charges(charge_id,response) VALUES (?,?)", (cid, jdump(resp)))
        return 200, resp


def clawback_debt(db, payload: dict) -> tuple[int, dict]:
    cid = require_str(payload, "clawback_id")
    merchant = require_str(payload, "merchant_id")
    ccy = payload.get("currency") or "EUR"
    rec = parse_ts(payload.get("recorded_at"), "recorded_at")
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM clawbacks WHERE clawback_id=?", (cid,)).fetchone()
        if prev:
            return 200, {**jload(prev["response"]), "duplicate": True}
        d = ledger.currency_decimals(conn, ccy)
        before = funds.pool_sum(conn, merchant, ccy, "DEBT")
        if before > 0:
            rows = conn.execute(
                "SELECT DISTINCT p.order_id, p.role, p.store_id FROM postings p JOIN orders o ON o.order_id=p.order_id "
                "WHERE p.entity_id=? AND p.currency=? AND p.pool='PENDING' AND o.release_due<=?",
                (merchant, ccy, rec)).fetchall()
            for r in rows:
                funds.release_pending(conn, merchant, r["role"], r["store_id"], ccy, r["order_id"], rec)
                check_stage_fault("FAIL_MID_CLAWBACK")
            debt = funds.pool_sum(conn, merchant, ccy, "DEBT")
            settled = funds.pool_sum(conn, merchant, ccy, "SETTLED")
            pay = min(debt, settled) if debt > 0 and settled > 0 else ZERO
            if pay > 0:
                funds.post(conn, 0, f"CLAWBACK:{cid}", merchant, "MERCHANT", None, ccy, "DEBT", -pay, rec)
                funds.post(conn, 0, f"CLAWBACK:{cid}", merchant, "MERCHANT", None, ccy, "SETTLED", -pay, rec)
        after = funds.pool_sum(conn, merchant, ccy, "DEBT")
        resp = {"ok": True, "clawback_id": cid, "merchant_id": merchant, "recovered_amount": fmt(before - after, d),
                "remaining_debt": fmt(after, d), "duplicate": False}
        conn.execute("INSERT INTO clawbacks(clawback_id,response) VALUES (?,?)", (cid, jdump(resp)))
        return 200, resp
