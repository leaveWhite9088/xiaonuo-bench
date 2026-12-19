# -*- coding: utf-8 -*-
"""提现申请风控、银行回单核销对账（指定单号 / 自动凑单 / 乱序暂存补偿）、银行退汇冲正。"""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache

import funds
import fx
import ledger
import orgs
from db import check_stage_fault
from money import ZERO, ApiError, dec, fmt, jdump, jload, parse_ts, quant, require_str


def _role_of(conn, entity_id: str) -> str:
    nv = orgs.node_version(conn, entity_id)
    if nv is not None:
        return nv["node_type"] if nv["node_type"] in ("MERCHANT", "AGENT") else nv["node_type"]
    if orgs.rider_version(conn, entity_id) is not None:
        return "RIDER"
    return "ENTITY"


def _wd_view(w, conn, duplicate=False) -> dict:
    d = ledger.currency_decimals(conn, w["currency"])
    pd = ledger.currency_decimals(conn, w["payout_currency"])
    return {"ok": True, "withdrawal_id": w["withdrawal_id"], "duplicate": duplicate, "status": w["status"],
            "amount": fmt(Decimal(w["amount"]), d), "currency": w["currency"], "payout_currency": w["payout_currency"],
            "payout_amount": fmt(Decimal(w["payout_amount"]), pd)}


def request_withdrawal(db, payload: dict) -> tuple[int, dict]:
    wid = require_str(payload, "withdrawal_id")
    entity = require_str(payload, "entity_id")
    amount = dec(payload.get("amount"), "amount")
    if amount <= 0:
        raise ApiError(400, "INVALID_AMOUNT", "amount 必须 > 0")
    ccy = require_str(payload, "currency")
    payout_ccy = payload.get("payout_currency") or ccy
    req_at = parse_ts(payload.get("requested_at"), "requested_at")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or req_at
    with db.transaction() as conn:
        prev = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
        if prev is not None:
            return 200, _wd_view(prev, conn, True)
        if _role_of(conn, entity) == "ENTITY" and not conn.execute(
                "SELECT 1 FROM balances WHERE entity_id=? LIMIT 1", (entity,)).fetchone():
            raise ApiError(404, "ENTITY_NOT_FOUND", entity)
        d = ledger.currency_decimals(conn, ccy)
        amount = quant(amount, d)
        pools = ledger.pools_for(conn, entity, ccy, None)
        if pools["DEBT"] > 0:
            raise ApiError(409, "OUTSTANDING_DEBT", "存在未清偿穿仓欠款，拒绝提现")
        if amount > ledger.available_of(pools):
            raise ApiError(409, "INSUFFICIENT_AVAILABLE_BALANCE", "超出可用余额")
        if payout_ccy == ccy:
            payout = amount
        else:
            row = fx.lookup(conn, ccy, payout_ccy, requested_date(req_at), rec)
            if row is None:
                raise ApiError(409, "FX_RATE_UNAVAILABLE", f"{ccy}/{payout_ccy}")
            payout = quant(amount * fx.effective_rate(row), ledger.currency_decimals(conn, payout_ccy))
        conn.execute(
            "INSERT INTO withdrawals(withdrawal_id,entity_id,amount,currency,payout_currency,payout_amount,status,requested_at,"
            "recorded_at) VALUES (?,?,?,?,?,?,?,?,?)", (wid, entity, str(amount), ccy, payout_ccy, str(payout), "PENDING", req_at, rec))
        check_stage_fault("FAIL_MID_WITHDRAWAL")
        funds.post(conn, 0, f"WD:{wid}", entity, _role_of(conn, entity), None, ccy, "PENDING_WITHDRAWAL", amount, rec)
        _retry_unmatched(conn, entity, payout_ccy, rec)
        w = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
        return 200, _wd_view(w, conn)


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def requested_date(ts: str) -> str:
    return ts[:10]


# ------------------------------------------------------------------ 对账
def _reconcile(conn, w, txn_id: str, rec: str) -> None:
    funds.post(conn, 0, f"WD:{w['withdrawal_id']}", w["entity_id"], _role_of(conn, w["entity_id"]), None, w["currency"],
               "PENDING_WITHDRAWAL", -Decimal(w["amount"]), rec)
    funds.post(conn, 0, f"WD:{w['withdrawal_id']}", w["entity_id"], _role_of(conn, w["entity_id"]), None, w["currency"],
               "WITHDRAWN", Decimal(w["amount"]), rec)
    conn.execute("UPDATE withdrawals SET status='RECONCILED', bank_txn_id=?, reconciled_at=? WHERE withdrawal_id=?",
                 (txn_id, rec, w["withdrawal_id"]))


def _subset(items: list[tuple[str, int]], target: int) -> list[str] | None:
    """按申请时间的确定性顺序，优先包含更早的提现单，寻找和为 target（最小货币单位）的子集。"""
    n = len(items)

    @lru_cache(maxsize=None)
    def go(i: int, rem: int):
        if rem == 0:
            return ()
        if i >= n or rem < 0:
            return None
        inc = go(i + 1, rem - items[i][1])
        if inc is not None:
            return (items[i][0],) + inc
        return go(i + 1, rem)

    res = go(0, target)
    return list(res) if res is not None else None


def _match(conn, st: dict, rec: str) -> tuple[str, list[str]]:
    """尝试核销一张水单，返回 (状态, 命中提现单号)。st 含 entity_id/currency/paid/fee/withdrawal_ids/bank_txn_id。"""
    target = st["paid"] + st["fee"]
    ids = st["withdrawal_ids"] or []
    if ids:
        rows = {r["withdrawal_id"]: r for r in conn.execute(
            f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({','.join('?' * len(ids))})", ids).fetchall()}
        if any(i not in rows for i in ids):
            return "UNMATCHED", []
        ws = [rows[i] for i in dict.fromkeys(ids)]
        if any(w["status"] != "PENDING" or w["entity_id"] != st["entity_id"] or w["payout_currency"] != st["currency"] for w in ws):
            return "MISMATCH", []
        if sum((Decimal(w["payout_amount"]) for w in ws), ZERO) != target:
            return "MISMATCH", []
        for w in ws:
            _reconcile(conn, w, st["bank_txn_id"], rec)
        return "MATCHED", [w["withdrawal_id"] for w in ws]
    cands = conn.execute(
        "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status='PENDING' "
        "ORDER BY requested_at, recorded_at, withdrawal_id", (st["entity_id"], st["currency"])).fetchall()
    d = ledger.currency_decimals(conn, st["currency"])
    scale = Decimal(10) ** d
    items = [(w["withdrawal_id"], int(Decimal(w["payout_amount"]) * scale)) for w in cands]
    hit = _subset(items, int(target * scale)) if target > 0 else None
    if not hit:
        return "UNMATCHED", []
    byid = {w["withdrawal_id"]: w for w in cands}
    for i in hit:
        _reconcile(conn, byid[i], st["bank_txn_id"], rec)
    return "MATCHED", hit


def _stmt_dict(r) -> dict:
    return {"bank_txn_id": r["bank_txn_id"], "entity_id": r["entity_id"], "currency": r["currency"],
            "paid": Decimal(r["paid_amount"]), "fee": Decimal(r["bank_fee"]), "withdrawal_ids": jload(r["withdrawal_ids"], []) or []}


def _retry_unmatched(conn, entity: str, payout_ccy: str, rec: str) -> None:
    rows = conn.execute("SELECT * FROM bank_statements WHERE entity_id=? AND currency=? AND status='UNMATCHED' "
                        "ORDER BY paid_at, rowid", (entity, payout_ccy)).fetchall()
    for r in rows:
        status, matched = _match(conn, _stmt_dict(r), rec)
        if status != "UNMATCHED":
            conn.execute("UPDATE bank_statements SET status=?, matched_ids=? WHERE bank_txn_id=?",
                         (status, jdump(matched), r["bank_txn_id"]))


def import_statements(db, payload: dict) -> tuple[int, dict]:
    batch_id = require_str(payload, "batch_id")
    atomic = bool(payload.get("atomic", False))
    stmts = payload.get("statements")
    if not isinstance(stmts, list) or not stmts:
        raise ApiError(400, "INVALID_STATEMENTS", "statements 必须为非空数组")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or "1970-01-01T00:00:00Z"
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM bank_batches WHERE batch_id=?", (batch_id,)).fetchone()
        if prev:
            return 200, jload(prev["response"])
        results = []
        for s in stmts:
            try:
                if not isinstance(s, dict):
                    raise ApiError(400, "INVALID_STATEMENT", "水单非法")
                txn = require_str(s, "bank_txn_id")
                entity = require_str(s, "entity_id")
                ccy = require_str(s, "currency")
                paid = dec(s.get("paid_amount"), "paid_amount")
                fee = dec(s.get("bank_fee", "0") if s.get("bank_fee") is not None else "0", "bank_fee")
                paid_at = parse_ts(s.get("paid_at"), "paid_at", allow_none=True) or rec
                ids = s.get("withdrawal_ids")
                if ids is not None and not isinstance(ids, list):
                    raise ApiError(400, "INVALID_STATEMENT", "withdrawal_ids 非法")
            except ApiError:
                if atomic:
                    raise
                results.append({"bank_txn_id": s.get("bank_txn_id") if isinstance(s, dict) else None,
                                "status": "MISMATCH", "matched_withdrawal_ids": []})
                continue
            old = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?", (txn,)).fetchone()
            if old is not None:
                status, matched = old["status"], jload(old["matched_ids"], []) or []
                if status == "UNMATCHED":
                    status, matched = _match(conn, _stmt_dict(old), rec)
                    conn.execute("UPDATE bank_statements SET status=?, matched_ids=? WHERE bank_txn_id=?",
                                 (status, jdump(matched), txn))
                results.append({"bank_txn_id": txn, "status": status, "matched_withdrawal_ids": matched})
                continue
            d = ledger.currency_decimals(conn, ccy)
            st = {"bank_txn_id": txn, "entity_id": entity, "currency": ccy, "paid": quant(paid, d), "fee": quant(fee, d),
                  "withdrawal_ids": ids or []}
            conn.execute("INSERT INTO bank_statements(bank_txn_id,batch_id,entity_id,currency,paid_amount,bank_fee,paid_at,"
                         "withdrawal_ids,status,matched_ids,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (txn, batch_id, entity, ccy, str(st["paid"]), str(st["fee"]), paid_at, jdump(st["withdrawal_ids"]),
                          "UNMATCHED", "[]", rec))
            check_stage_fault("FAIL_MID_RECON")
            status, matched = _match(conn, st, rec)
            conn.execute("UPDATE bank_statements SET status=?, matched_ids=? WHERE bank_txn_id=?", (status, jdump(matched), txn))
            results.append({"bank_txn_id": txn, "status": status, "matched_withdrawal_ids": matched})
        resp = {"ok": True, "batch_id": batch_id, "results": results}
        conn.execute("INSERT INTO bank_batches(batch_id,response) VALUES (?,?)", (batch_id, jdump(resp)))
        return 200, resp


# ------------------------------------------------------------------ 退汇
def bank_return(db, payload: dict) -> tuple[int, dict]:
    rid = require_str(payload, "return_id")
    wid = require_str(payload, "withdrawal_id")
    fee = dec(payload.get("return_fee", "0") if payload.get("return_fee") is not None else "0", "return_fee")
    returned_at = (parse_ts(payload.get("returned_at"), "returned_at", allow_none=True)
                   or parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or _now())
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or returned_at
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM bank_returns WHERE return_id=?", (rid,)).fetchone()
        if prev:
            return 200, {**jload(prev["response"]), "duplicate": True}
        w = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
        if w is None:
            raise ApiError(404, "WITHDRAWAL_NOT_FOUND", wid)
        if w["status"] == "RETURNED":
            raise ApiError(409, "ALREADY_RETURNED", wid)
        ccy, entity = w["currency"], w["entity_id"]
        d = ledger.currency_decimals(conn, ccy)
        fee = quant(fee, d)
        amount = Decimal(w["amount"])
        role = _role_of(conn, entity)
        pool = "PENDING_WITHDRAWAL" if w["status"] == "PENDING" else "WITHDRAWN"
        funds.post(conn, 0, f"WD:{wid}", entity, role, None, ccy, pool, -amount, rec)
        conn.execute("UPDATE withdrawals SET status='RETURNED', returned_at=? WHERE withdrawal_id=?", (returned_at, wid))
        check_stage_fault("FAIL_MID_RETURN")
        if fee > 0:
            splits = {"customer": -fee, "merchant": ZERO, "platform": ZERO, "agent": ZERO, "rider": ZERO, "tax": ZERO}
            nv = orgs.node_version(conn, entity)
            merchant = agent = rider = None
            if role == "MERCHANT":
                splits["merchant"], merchant = -fee, entity
            elif role == "AGENT":
                splits["agent"], agent = -fee, entity
            elif role == "RIDER":
                splits["rider"], rider = -fee, entity
            else:
                splits["merchant"], merchant = -fee, entity
            country = nv["country"] if nv else (orgs.rider_version(conn, entity)["country"] if role == "RIDER" else None)
            seq = ledger.insert_entry(conn, order_id=f"RETURN:{rid}", entry_type="BANK_RETURN_FEE", ccy=ccy, decimals=d,
                                      store_id=None, merchant_id=merchant, agent_id=agent, rider_id=rider, splits=splits,
                                      occurred_at=returned_at, recorded_at=rec, explanation=payload.get("reason") or "Bank return fee",
                                      country=country)
            funds.move(conn, seq, f"RETURN:{rid}", entity, role, None, ccy, -fee, rec, False)
        resp = {"ok": True, "return_id": rid, "withdrawal_id": wid, "status": "RETURNED", "return_fee": fmt(fee, d),
                "duplicate": False}
        conn.execute("INSERT INTO bank_returns(return_id,response) VALUES (?,?)", (rid, jdump(resp)))
        return 200, resp
