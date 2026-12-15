# -*- coding: utf-8 -*-
"""门店所有权双模式并购过户。"""
from __future__ import annotations

from common import ApiError, now_iso, parse_time, try_parse_time
from db import DatabaseManager, check_stage_fault
from money import ZERO, dec

TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


class TransferService:
    def __init__(self, db: DatabaseManager, accounts, orgs) -> None:
        self.db = db
        self.accounts = accounts
        self.orgs = orgs

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        transfer_id = str(payload.get("transfer_id") or "").strip()
        new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
        mode = str(payload.get("transfer_mode") or "").strip().upper()
        effective_from = str(payload.get("effective_from") or "").strip()
        if not transfer_id or not new_merchant_id or not effective_from:
            raise ApiError(400, "INVALID_ARGUMENT", "transfer_id/new_merchant_id/effective_from 必填")
        if mode not in TRANSFER_MODES:
            raise ApiError(400, "INVALID_TRANSFER_MODE", f"非法 transfer_mode: {mode}")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM store_transfers WHERE transfer_id=?", (transfer_id,)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "transfer_id": transfer_id, "store_id": dup["store_id"],
                             "new_merchant_id": dup["new_merchant_id"],
                             "transfer_mode": dup["transfer_mode"]}
            nodes = self.orgs._version_map(conn)
            store = nodes.get(store_id)
            if store is None or store["node_type"] != "STORE":
                raise ApiError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
            new_merchant = nodes.get(new_merchant_id)
            if new_merchant is None or new_merchant["node_type"] != "MERCHANT":
                raise ApiError(400, "MERCHANT_NOT_FOUND", f"新商家不存在或不是 MERCHANT: {new_merchant_id}")
            old_merchant, old_agent = self.orgs.merchant_agent_of_store(conn, store_id)
            new_chain = self.orgs.ancestors_of(conn, new_merchant_id)
            new_agent = next((n["node_id"] for n in new_chain if n["node_type"] == "AGENT"), None)
            # 组织树从 effective_from 起切换归属
            check_stage_fault("FAIL_MID_TRANSFER")
            conn.execute(
                "INSERT INTO org_changes(change_id, node_id, node_type, parent_id, country, "
                "effective_from, recorded_at, metadata) VALUES(?,?,?,?,?,?,?,?)",
                (f"TRANSFER:{transfer_id}", store_id, "STORE", new_merchant_id,
                 store["country"], effective_from, payload.get("recorded_at"), "{}"),
            )
            if mode == "ASSUME_LIABILITIES":
                orders = conn.execute(
                    "SELECT * FROM orders WHERE store_id=? AND ordered_at < ? ORDER BY ordered_at",
                    (store_id, effective_from),
                ).fetchall()
                for o in orders:
                    conn.execute(
                        "UPDATE orders SET assume_merchant_id=?, assume_agent_id=?, assume_effective_from=? "
                        "WHERE order_id=?",
                        (new_merchant_id, new_agent, effective_from, o["order_id"]),
                    )
                    # 尚未释放的历史在途商家担保款改由新商家承接
                    if o["funds_stage"] == "PENDING" and o["merchant_id_at_occurrence"]:
                        pending = self.accounts._order_pending(
                            conn, o["merchant_id_at_occurrence"], o["settlement_currency"], o["order_id"])
                        if pending > 0:
                            self.accounts._move_amount(
                                conn, o["merchant_id_at_occurrence"], o["settlement_currency"],
                                "PENDING", -pending, o["order_id"], None, transfer_id,
                                "TRANSFER_ASSUME", effective_from, payload.get("recorded_at"),
                                "transfer pending out")
                            self.accounts._move_amount(
                                conn, new_merchant_id, o["settlement_currency"],
                                "PENDING", pending, o["order_id"], None, transfer_id,
                                "TRANSFER_ASSUME", effective_from, payload.get("recorded_at"),
                                "transfer pending in")
            conn.execute(
                "INSERT INTO store_transfers(transfer_id, store_id, old_merchant_id, old_agent_id, "
                "new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (transfer_id, store_id, old_merchant, old_agent, new_merchant_id, new_agent,
                 mode, effective_from, payload.get("recorded_at"), now_iso()),
            )
        return 200, {"ok": True, "transfer_id": transfer_id, "store_id": store_id,
                     "new_merchant_id": new_merchant_id, "transfer_mode": mode}


def effective_merchant_for_event(order: dict, event_time: str) -> tuple[str | None, str | None]:
    """按过户模式确定售后/争议责任主体（ASSUME 后归新商家，CLEAN 永远归原商家）。"""
    merchant = order.get("merchant_id_at_occurrence")
    agent = order.get("agent_id_at_occurrence")
    assume_merchant = order.get("assume_merchant_id")
    assume_from = order.get("assume_effective_from")
    if assume_merchant and assume_from:
        try:
            if parse_time(event_time) >= parse_time(assume_from):
                return assume_merchant, order.get("assume_agent_id") or agent
        except Exception:
            pass
    return merchant, agent
