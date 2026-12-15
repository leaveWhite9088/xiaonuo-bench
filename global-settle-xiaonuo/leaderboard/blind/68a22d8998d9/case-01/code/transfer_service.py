# -*- coding: utf-8 -*-
"""Round 3 门店所有权并购过户（CLEAN_CUTOFF / ASSUME_LIABILITIES）。"""
from __future__ import annotations

from decimal import Decimal
import json

import accounting as acct
from db import DatabaseManager
from money import ApiError, fmt_money, now_iso, parse_decimal
from org_service import OrgService, maybe_inject_mid_fault, norm_ts, norm_ts_or


VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


class TransferService:
    def __init__(self, db: DatabaseManager, org: OrgService) -> None:
        self.db = db
        self.org = org

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        transfer_id = str(payload.get("transfer_id") or "").strip()
        new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
        mode = str(payload.get("transfer_mode") or "").upper()
        if not transfer_id or not new_merchant_id:
            raise ApiError(400, "INVALID_BODY", "transfer_id and new_merchant_id are required")
        if mode not in VALID_TRANSFER_MODES:
            raise ApiError(400, "INVALID_TRANSFER_MODE", f"invalid transfer_mode {mode}")
        effective_from = norm_ts(payload.get("effective_from"), "effective_from")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        response = {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": store_id,
            "new_merchant_id": new_merchant_id,
            "transfer_mode": mode,
        }
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM store_transfers WHERE transfer_id=?",
                (transfer_id,),
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            store = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id=?", (store_id,)
            ).fetchone()
            if store is None or store["node_type"] != "STORE":
                raise ApiError(404, "STORE_NOT_FOUND", f"store {store_id} not found")
            new_merchant = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id=?", (new_merchant_id,)
            ).fetchone()
            if new_merchant is None or new_merchant["node_type"] != "MERCHANT":
                raise ApiError(404, "MERCHANT_NOT_FOUND", f"merchant {new_merchant_id} not found")
            old_merchant_id = store["parent_id"]
            old_agent_id = None
            if old_merchant_id:
                om = conn.execute(
                    "SELECT parent_id FROM org_nodes WHERE node_id=?", (old_merchant_id,)
                ).fetchone()
                old_agent_id = om["parent_id"] if om is not None else None
            new_agent_id = new_merchant["parent_id"]
            conn.execute(
                "INSERT INTO store_transfers(transfer_id,store_id,old_merchant_id,"
                "new_merchant_id,transfer_mode,effective_from,recorded_at,response_json) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (transfer_id, store_id, old_merchant_id, new_merchant_id, mode,
                 effective_from, recorded_at, json.dumps(response, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT INTO org_versions(change_id,node_id,node_type,parent_id,country,"
                "effective_from,recorded_at,metadata_json) VALUES (?,?,?,?,?,?,?,?)",
                (f"TRF:{transfer_id}", store_id, "STORE", new_merchant_id,
                 store["country"], effective_from, recorded_at, store["metadata_json"] or "{}"),
            )
            conn.execute(
                "UPDATE org_nodes SET parent_id=?, effective_from=?, recorded_at=? "
                "WHERE node_id=?",
                (new_merchant_id, effective_from, recorded_at, store_id),
            )
            maybe_inject_mid_fault()
            if mode == "ASSUME_LIABILITIES":
                orders = conn.execute(
                    "SELECT * FROM orders WHERE store_id=? ORDER BY recorded_at ASC, order_id ASC",
                    (store_id,),
                ).fetchall()
                for order in orders:
                    order_id = order["order_id"]
                    old_merchant = order["merchant_id"]
                    old_agent = order["agent_id"]
                    currency = order["settlement_currency"]
                    decimals = int(order["currency_decimals"])
                    if order["funds_stage"] == "PENDING" and order["status"] in ("COMPLETED", "CANCELLED"):
                        acct.ensure_order_pending(conn, order)
                        prows = conn.execute(
                            "SELECT * FROM order_pending WHERE order_id=? AND role IN ('merchant','agent')",
                            (order_id,),
                        ).fetchall()
                        for prow in prows:
                            role = prow["role"]
                            amt = parse_decimal(prow["amount"], "amount", allow_negative=True)
                            entity_old = prow["entity_id"]
                            entity_new = new_merchant_id if role == "merchant" else new_agent_id
                            if entity_new and entity_old != entity_new:
                                if amt != 0 and entity_old:
                                    acct.adjust_account(
                                        conn, entity_old, currency, decimals,
                                        event_type="TRANSFER_ASSUME",
                                        pending_delta=-amt, order_id=order_id,
                                        occurred_at=effective_from, recorded_at=recorded_at,
                                    )
                                    acct.adjust_account(
                                        conn, entity_new, currency, decimals,
                                        event_type="TRANSFER_ASSUME",
                                        pending_delta=amt, order_id=order_id,
                                        occurred_at=effective_from, recorded_at=recorded_at,
                                    )
                                conn.execute(
                                    "UPDATE order_pending SET entity_id=? WHERE order_id=? AND role=?",
                                    (entity_new, order_id, role),
                                )
                    conn.execute(
                        "UPDATE orders SET merchant_id=?, agent_id=? WHERE order_id=?",
                        (new_merchant_id, new_agent_id, order_id),
                    )
                    maybe_inject_mid_fault()
        return 200, response
