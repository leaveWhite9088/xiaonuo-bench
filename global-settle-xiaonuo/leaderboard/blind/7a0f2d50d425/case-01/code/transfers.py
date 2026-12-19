# -*- coding: utf-8 -*-
"""门店并购过户：组织树归属切换 + 双交割模式（CLEAN_CUTOFF / ASSUME_LIABILITIES）的责任主体判定。"""
from __future__ import annotations

from decimal import Decimal

import funds
import orgs
from money import ZERO, ApiError, parse_ts, require_str

MODES = ("CLEAN_CUTOFF", "ASSUME_LIABILITIES")


def transfers_of(conn, store_id: str):
    return conn.execute("SELECT * FROM store_transfers WHERE store_id=? ORDER BY effective_from, recorded_at, rowid",
                        (store_id,)).fetchall()


def liable(conn, order, event_time: str) -> tuple[str | None, str | None]:
    """订单在 event_time 发生新事件（迟到完单/售后/争议扣罚）时的责任商家与代理。

    - 默认：事发时商家/代理（merchant_id_at_occurrence）。
    - ASSUME_LIABILITIES 且过户已生效（event_time >= effective_from）且为过户前下单的历史老单：改由新商家及其上级代理承担。
    - CLEAN_CUTOFF：历史老单始终留在原商家。
    """
    merchant, agent = order["merchant_id"], order["agent_id"]
    for t in transfers_of(conn, order["store_id"]):
        if t["transfer_mode"] == "ASSUME_LIABILITIES" and t["effective_from"] <= event_time \
                and order["ordered_at"] < t["effective_from"]:
            merchant = t["new_merchant_id"]
            mv = orgs.node_version(conn, merchant)
            agent = mv["parent_id"] if mv else agent
    return merchant, agent


def annual_merchant(conn, order, as_of_time: str) -> str | None:
    """年度返点核算归属：承债收购下，该门店过户前历史订单整体并入新商家名下核算。"""
    merchant = order["merchant_id"]
    for t in transfers_of(conn, order["store_id"]):
        if t["transfer_mode"] == "ASSUME_LIABILITIES" and t["effective_from"] <= as_of_time \
                and order["ordered_at"] < t["effective_from"]:
            merchant = t["new_merchant_id"]
    return merchant


def transfer_store(db, store_id: str, payload: dict) -> tuple[int, dict]:
    tid = require_str(payload, "transfer_id")
    new_m = require_str(payload, "new_merchant_id")
    mode = payload.get("transfer_mode")
    if mode not in MODES:
        raise ApiError(400, "INVALID_TRANSFER_MODE", "transfer_mode 非法")
    eff = parse_ts(payload.get("effective_from"), "effective_from")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or eff
    with db.transaction() as conn:
        resp = {"ok": True, "transfer_id": tid, "store_id": store_id, "new_merchant_id": new_m, "transfer_mode": mode}
        prev = conn.execute("SELECT 1 FROM store_transfers WHERE transfer_id=?", (tid,)).fetchone()
        if prev:
            return 200, resp
        sv = orgs.node_version(conn, store_id)
        if sv is None or sv["node_type"] != "STORE":
            raise ApiError(404, "STORE_NOT_FOUND", store_id)
        mv = orgs.node_version(conn, new_m)
        if mv is None or mv["node_type"] != "MERCHANT":
            raise ApiError(404, "MERCHANT_NOT_FOUND", new_m)
        old_m = sv["parent_id"]
        conn.execute("INSERT INTO store_transfers(transfer_id,store_id,old_merchant_id,new_merchant_id,transfer_mode,"
                     "effective_from,recorded_at) VALUES (?,?,?,?,?,?,?)", (tid, store_id, old_m, new_m, mode, eff, rec))
        conn.execute("INSERT INTO org_versions(change_id,node_id,node_type,parent_id,country,effective_from,recorded_at,metadata)"
                     " VALUES (?,?,?,?,?,?,?,?)",
                     ("TRANSFER:" + tid, store_id, "STORE", new_m, sv["country"], eff, rec, sv["metadata"]))
        if mode == "ASSUME_LIABILITIES":
            _shift_pending(conn, store_id, new_m, eff, rec)
        return 200, resp


def _shift_pending(conn, store_id: str, new_m: str, eff: str, rec: str) -> None:
    """承债收购：门店名下仍在 PENDING 的历史在途订单，商家待结算担保款改由新商家承接。"""
    rows = conn.execute("SELECT order_id, settlement_currency, merchant_id FROM orders WHERE store_id=? AND funds_stage='PENDING' "
                        "AND ordered_at<?", (store_id, eff)).fetchall()
    for o in rows:
        pend = conn.execute(
            "SELECT entity_id, SUM(0) AS z, GROUP_CONCAT(amount,'|') AS amts FROM postings WHERE order_id=? AND role='MERCHANT' "
            "AND pool='PENDING' GROUP BY entity_id", (o["order_id"],)).fetchall()
        for p in pend:
            amt = sum((Decimal(a) for a in p["amts"].split("|")), ZERO)
            if amt == 0 or p["entity_id"] == new_m:
                continue
            ccy = o["settlement_currency"]
            funds.post(conn, 0, o["order_id"], p["entity_id"], "MERCHANT", store_id, ccy, "PENDING", -amt, rec)
            funds.post(conn, 0, o["order_id"], new_m, "MERCHANT", store_id, ccy, "PENDING", amt, rec)
