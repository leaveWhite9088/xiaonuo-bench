# -*- coding: utf-8 -*-
"""门店所有权双模式并购过户（#31 CLEAN_CUTOFF vs ASSUME_LIABILITIES）与历史订单责任归属解析。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from accounts import record_pool_movement
from auth_org import _refresh_materialized_org_node, build_org_snapshot
from db import check_any_stage_fault
from errors import ApiError
from utils import iso_epoch_ms, normalize_iso

VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


def resolve_order_liability_owner(
    conn: sqlite3.Connection,
    order: dict[str, Any] | sqlite3.Row,
    at_ms: int,
    as_of_ms: int | None = None,
) -> tuple[str, str]:
    """解析历史订单在业务时点 at_ms 下的责任归属 (merchant_id, agent_id)。

    - CLEAN_CUTOFF：过户前已下达的历史老订单始终保留原发生时商家与原代理；
    - ASSUME_LIABILITIES：自过户 effective_from 起，历史老订单的后续退款、关联争议扣罚与年度返点重算由新商家及新代理承接。
    """
    owner_merch = str(order["merchant_id_occ"])
    owner_agent = str(order["agent_id_occ"])
    store_id = str(order["store_id"])
    ordered_ms = int(order["ordered_ms"])

    if as_of_ms is None:
        rows = conn.execute(
            """
            SELECT transfer_mode, new_merchant_id, new_agent_id, effective_ms
            FROM store_transfers
            WHERE store_id = ? AND effective_ms <= ?
            ORDER BY effective_ms ASC, seq ASC
            """,
            (store_id, at_ms),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT transfer_mode, new_merchant_id, new_agent_id, effective_ms
            FROM store_transfers
            WHERE store_id = ? AND effective_ms <= ? AND recorded_ms <= ?
            ORDER BY effective_ms ASC, seq ASC
            """,
            (store_id, at_ms, as_of_ms),
        ).fetchall()

    for trf in rows:
        eff_ms = int(trf["effective_ms"])
        if eff_ms <= ordered_ms:
            owner_merch = trf["new_merchant_id"]
            owner_agent = trf["new_agent_id"]
        elif trf["transfer_mode"] == "ASSUME_LIABILITIES":
            owner_merch = trf["new_merchant_id"]
            owner_agent = trf["new_agent_id"]

    return owner_merch, owner_agent


def transfer_store_api(
    conn: sqlite3.Connection,
    store_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    transfer_id = str(payload.get("transfer_id") or "").strip()
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    transfer_mode = str(payload.get("transfer_mode") or "").strip().upper()
    eff_raw = payload.get("effective_from")
    rec_raw = payload.get("recorded_at") or eff_raw

    if not transfer_id or not store_id or not new_merchant_id or not eff_raw:
        raise ApiError(400, "INVALID_PAYLOAD", "transfer_id、store_id、new_merchant_id、effective_from 不能为空")
    if transfer_mode not in VALID_TRANSFER_MODES:
        raise ApiError(400, "INVALID_TRANSFER_MODE", f"非法门店过户模式: {transfer_mode}")

    dup = conn.execute(
        "SELECT * FROM store_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if dup is not None:
        return {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": dup["store_id"],
            "new_merchant_id": dup["new_merchant_id"],
            "transfer_mode": dup["transfer_mode"],
            "duplicate": True,
        }

    eff_iso = normalize_iso(eff_raw, "effective_from")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    eff_ms = iso_epoch_ms(eff_iso, "effective_from")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    nodes_now = build_org_snapshot(conn, at_ms=None, as_of_ms=None)
    if store_id not in nodes_now:
        raise ApiError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
    if nodes_now[store_id]["node_type"] != "STORE":
        raise ApiError(400, "NOT_A_STORE", f"目标节点并非门店: {store_id}")

    if new_merchant_id not in nodes_now:
        raise ApiError(404, "MERCHANT_NOT_FOUND", f"接收方新商家不存在: {new_merchant_id}")
    if nodes_now[new_merchant_id]["node_type"] != "MERCHANT":
        raise ApiError(400, "NOT_A_MERCHANT", f"接收方并非商家节点: {new_merchant_id}")

    store_country = nodes_now[store_id]["country"]
    if nodes_now[new_merchant_id]["country"] != store_country:
        raise ApiError(400, "COUNTRY_MISMATCH", "不支持跨国家主体过户门店")

    new_agent_id = nodes_now[new_merchant_id].get("parent_id")
    if not new_agent_id or new_agent_id not in nodes_now or nodes_now[new_agent_id]["node_type"] != "AGENT":
        raise ApiError(400, "INVALID_MERCHANT_LINEAGE", f"新商家缺少有效上级代理: {new_merchant_id}")

    # 解析过户生效前一刻门店的原归属商家与原代理
    nodes_pre = build_org_snapshot(conn, at_ms=eff_ms - 1, as_of_ms=None)
    pre_store = nodes_pre.get(store_id) or nodes_now[store_id]
    old_merchant_id = pre_store["parent_id"]
    old_merch_node = nodes_pre.get(old_merchant_id) or nodes_now.get(old_merchant_id) or {}
    old_agent_id = old_merch_node.get("parent_id") or new_agent_id

    # 1. 写入双时间线组织树变更历史并刷新物化节点
    change_id = f"ORG_TRF_{transfer_id}"
    meta_json = json.dumps(
        {"transfer_id": transfer_id, "transfer_mode": transfer_mode, "from_merchant_id": old_merchant_id},
        ensure_ascii=False,
    )
    conn.execute(
        """
        INSERT INTO org_changes (
            change_id, node_id, node_type, parent_id, country,
            effective_from, effective_ms, recorded_at, recorded_ms, metadata_json
        ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
        """,
        (change_id, store_id, new_merchant_id, store_country, eff_iso, eff_ms, rec_iso, rec_ms, meta_json),
    )
    _refresh_materialized_org_node(conn, store_id)

    # 2. 记录过户合同台账
    conn.execute(
        """
        INSERT INTO store_transfers (
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode,
            effective_from, effective_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            transfer_id,
            store_id,
            old_merchant_id,
            old_agent_id,
            new_merchant_id,
            new_agent_id,
            transfer_mode,
            eff_iso,
            eff_ms,
            rec_iso,
            rec_ms,
        ),
    )

    # 3. 若为承债收购（ASSUME_LIABILITIES），将该门店尚未释放（PENDING）的历史在途订单商家担保款结转至新商家名下
    if transfer_mode == "ASSUME_LIABILITIES":
        pending_orders = conn.execute(
            """
            SELECT order_id, settlement_currency, merchant_id_occ, escrow_holder_merchant_id, escrow_merchant
            FROM orders
            WHERE store_id = ? AND funds_stage = 'PENDING'
            ORDER BY ordered_ms ASC, order_id ASC
            """,
            (store_id,),
        ).fetchall()
        for pord in pending_orders:
            cur_holder = pord["escrow_holder_merchant_id"] or pord["merchant_id_occ"]
            esc_m = Decimal(pord["escrow_merchant"])
            ccy = pord["settlement_currency"]
            if cur_holder != new_merchant_id:
                if esc_m > Decimal("0"):
                    record_pool_movement(
                        conn,
                        entity_id=cur_holder,
                        currency=ccy,
                        pending_delta=-esc_m,
                        occurred_at=eff_iso,
                        recorded_at=rec_iso,
                        reason="STORE_TRANSFER_ESCROW_OUT",
                        ref_id=transfer_id,
                    )
                    record_pool_movement(
                        conn,
                        entity_id=new_merchant_id,
                        currency=ccy,
                        pending_delta=esc_m,
                        occurred_at=eff_iso,
                        recorded_at=rec_iso,
                        reason="STORE_TRANSFER_ESCROW_IN",
                        ref_id=transfer_id,
                    )
                conn.execute(
                    "UPDATE orders SET escrow_holder_merchant_id = ? WHERE order_id = ?",
                    (new_merchant_id, pord["order_id"]),
                )
    else:
        # CLEAN_CUTOFF：仅针对若已乱序提前入库但下单时间 >= effective_from 的新单移交归属
        late_new_orders = conn.execute(
            """
            SELECT order_id, settlement_currency, merchant_id_occ, escrow_holder_merchant_id, escrow_merchant, funds_stage
            FROM orders
            WHERE store_id = ? AND ordered_ms >= ?
            ORDER BY ordered_ms ASC, order_id ASC
            """,
            (store_id, eff_ms),
        ).fetchall()
        for nord in late_new_orders:
            cur_holder = nord["escrow_holder_merchant_id"] or nord["merchant_id_occ"]
            esc_m = Decimal(nord["escrow_merchant"])
            ccy = nord["settlement_currency"]
            if nord["funds_stage"] == "PENDING" and cur_holder != new_merchant_id and esc_m > Decimal("0"):
                record_pool_movement(
                    conn,
                    entity_id=cur_holder,
                    currency=ccy,
                    pending_delta=-esc_m,
                    occurred_at=eff_iso,
                    recorded_at=rec_iso,
                    reason="STORE_TRANSFER_CUTOFF_NEW_OUT",
                    ref_id=transfer_id,
                )
                record_pool_movement(
                    conn,
                    entity_id=new_merchant_id,
                    currency=ccy,
                    pending_delta=esc_m,
                    occurred_at=eff_iso,
                    recorded_at=rec_iso,
                    reason="STORE_TRANSFER_CUTOFF_NEW_IN",
                    ref_id=transfer_id,
                )
            conn.execute(
                "UPDATE orders SET merchant_id_occ = ?, agent_id_occ = ?, escrow_holder_merchant_id = ? WHERE order_id = ?",
                (new_merchant_id, new_agent_id, new_merchant_id, nord["order_id"]),
            )

    check_any_stage_fault("STORE_TRANSFER")
    return {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": transfer_mode,
    }
