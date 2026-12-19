# -*- coding: utf-8 -*-
"""四级组织树、门店营业状态、骑手档案及基于双时间线的权限校验服务。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from decimal_utils import ValidationError, iso_key

VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}
VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


def get_assumed_liability_owner(
    conn: sqlite3.Connection,
    store_id: str,
    event_at_key: str,
    default_merchant_id: str,
    default_agent_id: str,
    *,
    as_of_key: str | None = None,
) -> tuple[str, str]:
    """若门店存在已生效的 ASSUME_LIABILITIES 过户且 event_at >= effective_from，返回新商家与新代理。"""
    clauses = [
        "store_id = ?",
        "transfer_mode = 'ASSUME_LIABILITIES'",
        "effective_from_key <= ?",
    ]
    params: list[Any] = [store_id, event_at_key]
    if as_of_key is not None:
        clauses.append("recorded_at_key <= ?")
        params.append(as_of_key)
    row = conn.execute(
        f"""
        SELECT new_merchant_id, new_agent_id
        FROM store_transfers
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from_key DESC, recorded_at_key DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row:
        return row["new_merchant_id"], row["new_agent_id"]
    return default_merchant_id, default_agent_id


def get_pending_owner_override_map(
    conn: sqlite3.Connection,
    *,
    as_of_key: str | None = None,
) -> dict[str, tuple[str, str, str]]:
    """加载因 ASSUME_LIABILITIES 过户改由新商家承接的在途订单归属映射 {order_id: (merchant_id, agent_id, recorded_at_key)}。"""
    clauses: list[str] = []
    params: list[Any] = []
    if as_of_key is not None:
        clauses.append("recorded_at_key <= ?")
        params.append(as_of_key)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT order_id, new_merchant_id, new_agent_id, recorded_at_key
        FROM store_transfer_pending_orders
        {where}
        ORDER BY recorded_at_key ASC, id ASC
        """,
        params,
    ).fetchall()
    mapping: dict[str, tuple[str, str, str]] = {}
    for r in rows:
        mapping[r["order_id"]] = (r["new_merchant_id"], r["new_agent_id"], r["recorded_at_key"])
    return mapping


def transfer_store(db_manager, store_id: str, payload: dict) -> tuple[int, dict]:
    """#31 门店所有权双模式并购过户（CLEAN_CUTOFF / ASSUME_LIABILITIES）。"""
    transfer_id = str(payload.get("transfer_id") or "").strip()
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    transfer_mode = str(payload.get("transfer_mode") or "").strip().upper()
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from

    if not transfer_id or not store_id or not new_merchant_id:
        return 400, {"ok": False, "error": "INVALID_TRANSFER_PAYLOAD"}
    if transfer_mode not in VALID_TRANSFER_MODES:
        return 400, {"ok": False, "error": f"INVALID_TRANSFER_MODE: {transfer_mode}"}
    try:
        eff_key = iso_key(effective_from, "effective_from")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT * FROM store_transfers WHERE transfer_id = ?",
            (transfer_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "transfer_id": existing["transfer_id"],
                "store_id": existing["store_id"],
                "new_merchant_id": existing["new_merchant_id"],
                "transfer_mode": existing["transfer_mode"],
            }

        snapshot = _load_org_snapshot(conn, effective_at_key=eff_key)
        if store_id not in snapshot:
            return 404, {"ok": False, "error": "STORE_NOT_FOUND"}
        if new_merchant_id not in snapshot:
            return 404, {"ok": False, "error": "NEW_MERCHANT_NOT_FOUND"}

        old_merchant_id, old_agent_id = resolve_store_hierarchy(conn, store_id, effective_at_key=eff_key)
        new_agent_id = "HQ"
        for anc in get_ancestor_chain(new_merchant_id, snapshot):
            if snapshot.get(anc, {}).get("node_type") == "AGENT":
                new_agent_id = anc
                break
        store_country = snapshot[store_id].get("country")

        # 写入组织树历史变更（自 effective_from 起切至 new_merchant_id 名下）
        conn.execute(
            """
            INSERT OR IGNORE INTO org_history(
                change_id, node_id, node_type, parent_id, country,
                effective_from, effective_from_key, recorded_at, recorded_at_key, metadata_json
            ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"TRF_ORG_{transfer_id}",
                store_id,
                new_merchant_id,
                store_country,
                str(effective_from),
                eff_key,
                str(recorded_at),
                rec_key,
                json.dumps({"transfer_id": transfer_id, "transfer_mode": transfer_mode}, ensure_ascii=False),
            ),
        )

        conn.execute(
            """
            INSERT INTO store_transfers(
                transfer_id, store_id, old_merchant_id, old_agent_id,
                new_merchant_id, new_agent_id, transfer_mode,
                effective_from, effective_from_key, recorded_at, recorded_at_key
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
                str(effective_from),
                eff_key,
                str(recorded_at),
                rec_key,
            ),
        )

        # ASSUME_LIABILITIES：将门店名下尚未释放的 PENDING 在途担保订单交割给新商家承接
        if transfer_mode == "ASSUME_LIABILITIES":
            pending_orders = conn.execute(
                """
                SELECT order_id
                FROM orders
                WHERE store_id = ?
                  AND funds_stage = 'PENDING'
                  AND ordered_at_key < ?
                """,
                (store_id, eff_key),
            ).fetchall()
            for prow in pending_orders:
                oid = prow["order_id"]
                conn.execute(
                    """
                    INSERT INTO store_transfer_pending_orders(
                        transfer_id, order_id, new_merchant_id, new_agent_id, recorded_at_key
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (transfer_id, oid, new_merchant_id, new_agent_id, rec_key),
                )
                conn.execute(
                    "UPDATE orders SET liability_merchant_id = ?, liability_agent_id = ? WHERE order_id = ?",
                    (new_merchant_id, new_agent_id, oid),
                )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": transfer_mode,
    }


def _load_org_snapshot(
    conn: sqlite3.Connection,
    *,
    effective_at_key: str | None = None,
    as_of_key: str | None = None,
) -> dict[str, dict[str, Any]]:
    """一次性加载所有组织节点在指定时间点下的有效版本（避免 N+1 查询）。"""
    clauses: list[str] = []
    params: list[Any] = []
    if effective_at_key is not None:
        clauses.append("effective_from_key <= ?")
        params.append(effective_at_key)
    if as_of_key is not None:
        clauses.append("recorded_at_key <= ?")
        params.append(as_of_key)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT id, node_id, node_type, parent_id, country,
               effective_from, effective_from_key,
               recorded_at, recorded_at_key, metadata_json
        FROM org_history
        {where}
        ORDER BY effective_from_key ASC, recorded_at_key ASC, id ASC
        """,
        params,
    ).fetchall()

    snapshot: dict[str, dict[str, Any]] = {}
    for r in rows:
        snapshot[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "effective_from": r["effective_from"],
            "recorded_at": r["recorded_at"],
            "metadata": json.loads(r["metadata_json"] or "{}"),
        }
    return snapshot


def _children_map(snapshot: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {}
    for nid, info in snapshot.items():
        pid = info["parent_id"]
        if pid is not None:
            children.setdefault(pid, []).append(nid)
    for lst in children.values():
        lst.sort()
    return children


def get_descendant_ids(org_id: str, snapshot: dict[str, dict[str, Any]]) -> list[str]:
    cmap = _children_map(snapshot)
    result: list[str] = []
    visited: set[str] = {org_id}
    stack = list(reversed(cmap.get(org_id, [])))
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        result.append(cur)
        stack.extend(reversed(cmap.get(cur, [])))
    return result


def get_ancestor_chain(node_id: str, snapshot: dict[str, dict[str, Any]]) -> list[str]:
    """返回从 node_id 向上至根的节点 ID 列表（含自身）。"""
    chain: list[str] = []
    seen: set[str] = set()
    cur: str | None = node_id
    while cur and cur not in seen:
        seen.add(cur)
        chain.append(cur)
        info = snapshot.get(cur)
        if not info:
            break
        cur = info["parent_id"]
    return chain


def resolve_store_hierarchy(
    conn: sqlite3.Connection,
    store_id: str,
    *,
    effective_at_key: str | None = None,
    as_of_key: str | None = None,
) -> tuple[str, str]:
    """解析门店在指定时间点下的 (merchant_id, agent_id)。"""
    snapshot = _load_org_snapshot(conn, effective_at_key=effective_at_key, as_of_key=as_of_key)
    if store_id not in snapshot:
        raise ValidationError(f"Unknown store_id: {store_id}")
    merchant_id = ""
    agent_id = ""
    cur: str | None = store_id
    seen: set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        info = snapshot.get(cur)
        if not info:
            break
        ntype = info["node_type"]
        if ntype == "MERCHANT" and not merchant_id:
            merchant_id = cur
        elif ntype == "AGENT" and not agent_id:
            agent_id = cur
        cur = info["parent_id"]
    if not merchant_id:
        merchant_id = store_id
    if not agent_id:
        agent_id = "HQ"
    return merchant_id, agent_id


def get_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    *,
    effective_at_key: str | None = None,
    as_of_key: str | None = None,
) -> str:
    clauses = ["store_id = ?"]
    params: list[Any] = [store_id]
    if effective_at_key is not None:
        clauses.append("effective_from_key <= ?")
        params.append(effective_at_key)
    if as_of_key is not None:
        clauses.append("recorded_at_key <= ?")
        params.append(as_of_key)
    row = conn.execute(
        f"""
        SELECT status
        FROM store_status_history
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from_key DESC, recorded_at_key DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    return row["status"] if row else "ACTIVE"


def get_rider_info(
    conn: sqlite3.Connection,
    rider_id: str | None,
    *,
    effective_at_key: str | None = None,
    as_of_key: str | None = None,
) -> dict[str, Any]:
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "tier": "STANDARD", "country": None}
    clauses = ["rider_id = ?"]
    params: list[Any] = [rider_id]
    if effective_at_key is not None:
        clauses.append("effective_from_key <= ?")
        params.append(effective_at_key)
    if as_of_key is not None:
        clauses.append("recorded_at_key <= ?")
        params.append(as_of_key)
    row = conn.execute(
        f"""
        SELECT rider_id, agent_id, country, tier
        FROM rider_history
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from_key DESC, recorded_at_key DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if not row:
        return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD", "country": None}
    return {
        "rider_id": row["rider_id"],
        "agent_id": row["agent_id"],
        "country": row["country"],
        "tier": row["tier"],
    }


def can_actor_view_entity(
    conn: sqlite3.Connection,
    actor_id: str,
    target_id: str,
    *,
    as_of_key: str | None = None,
) -> bool:
    """权限判定：HQ 全局可见；自身可见；上级可见下级（含代理查看名下骑手）。"""
    if actor_id == "HQ" or actor_id == target_id:
        return True
    snapshot = _load_org_snapshot(conn, effective_at_key=as_of_key, as_of_key=as_of_key)
    # 若 actor 是组织节点，检查 target 是否在其子树中
    if target_id in snapshot:
        ancestors = get_ancestor_chain(target_id, snapshot)
        return actor_id in ancestors
    # 若 target 是骑手，检查其归属代理或其上级
    rider = get_rider_info(conn, target_id, effective_at_key=as_of_key, as_of_key=as_of_key)
    if rider["agent_id"]:
        if actor_id == rider["agent_id"]:
            return True
        ancestors = get_ancestor_chain(rider["agent_id"], snapshot)
        return actor_id in ancestors
    return False


def can_actor_view_order(
    conn: sqlite3.Connection,
    actor_id: str,
    order_row: sqlite3.Row,
    *,
    as_of_key: str | None = None,
) -> bool:
    if actor_id == "HQ":
        return True
    store_id = order_row["store_id"]
    rider_id = order_row["rider_id"]
    if actor_id in {store_id, order_row["merchant_id"], order_row["agent_id"]} or (rider_id and actor_id == rider_id):
        return True
    snapshot = _load_org_snapshot(conn, effective_at_key=as_of_key, as_of_key=as_of_key)
    if store_id in snapshot and actor_id in get_ancestor_chain(store_id, snapshot):
        return True
    if order_row["merchant_id"] in snapshot and actor_id in get_ancestor_chain(order_row["merchant_id"], snapshot):
        return True
    if order_row["agent_id"] in snapshot and actor_id in get_ancestor_chain(order_row["agent_id"], snapshot):
        return True
    return False


def upsert_org(db_manager, payload: dict) -> tuple[int, dict]:
    change_id = str(payload.get("change_id") or "").strip()
    node_id = str(payload.get("node_id") or "").strip()
    node_type = str(payload.get("node_type") or "").strip().upper()
    parent_id = payload.get("parent_id")
    parent_id = str(parent_id).strip() if parent_id not in (None, "") else None
    country = payload.get("country")
    country = str(country).strip().upper() if country not in (None, "") else None
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from
    metadata = payload.get("metadata") or {}

    if not change_id or not node_id:
        return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}
    if node_type not in VALID_NODE_TYPES:
        return 400, {"ok": False, "error": f"INVALID_NODE_TYPE: {node_type}"}
    if parent_id == node_id:
        return 400, {"ok": False, "error": "SELF_PARENT_NOT_ALLOWED"}

    try:
        eff_key = iso_key(effective_from, "effective_from")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT node_id, node_type, parent_id, effective_from FROM org_history WHERE change_id = ?",
            (change_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "node_id": existing["node_id"],
                "node_type": existing["node_type"],
                "parent_id": existing["parent_id"],
                "effective_from": existing["effective_from"],
            }

        # 防止引入环路
        if parent_id is not None:
            snapshot = _load_org_snapshot(conn, effective_at_key=eff_key)
            if node_id in get_ancestor_chain(parent_id, snapshot):
                return 400, {"ok": False, "error": "CYCLE_DETECTED"}

        conn.execute(
            """
            INSERT INTO org_history(
                change_id, node_id, node_type, parent_id, country,
                effective_from, effective_from_key, recorded_at, recorded_at_key, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                change_id,
                node_id,
                node_type,
                parent_id,
                country,
                str(effective_from),
                eff_key,
                str(recorded_at),
                rec_key,
                json.dumps(metadata, ensure_ascii=False),
            ),
        )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": str(effective_from),
    }


def get_org_tree(db_manager, org_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of_raw = query.get("as_of")
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        snapshot = _load_org_snapshot(conn, effective_at_key=as_of_key, as_of_key=as_of_key)
        if org_id not in snapshot:
            return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
        if actor_id != "HQ" and actor_id not in get_ancestor_chain(org_id, snapshot):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        cmap = _children_map(snapshot)

        def build_children(nid: str, seen: set[str]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for cid in cmap.get(nid, []):
                if cid in seen:
                    continue
                seen.add(cid)
                info = snapshot[cid]
                out.append(
                    {
                        "node_id": cid,
                        "node_type": info["node_type"],
                        "parent_id": info["parent_id"],
                        "country": info["country"],
                        "children": build_children(cid, seen),
                    }
                )
            return out

        descendants = get_descendant_ids(org_id, snapshot)
        return 200, {
            "ok": True,
            "org_id": org_id,
            "node_type": snapshot[org_id]["node_type"],
            "descendant_ids": descendants,
            "children": build_children(org_id, {org_id}),
        }


def update_store_status(db_manager, store_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from

    if not event_id or not store_id:
        return 400, {"ok": False, "error": "INVALID_STORE_STATUS_PAYLOAD"}
    if status not in VALID_STORE_STATUSES:
        return 400, {"ok": False, "error": f"INVALID_STORE_STATUS: {status}"}

    try:
        eff_key = iso_key(effective_from, "effective_from")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT store_id, status FROM store_status_history WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "store_id": existing["store_id"],
                "status": existing["status"],
            }
        conn.execute(
            """
            INSERT INTO store_status_history(
                event_id, store_id, status, reason,
                effective_from, effective_from_key, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (event_id, store_id, status, reason, str(effective_from), eff_key, str(recorded_at), rec_key),
        )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def upsert_rider(db_manager, payload: dict) -> tuple[int, dict]:
    rider_id = str(payload.get("rider_id") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    country = payload.get("country")
    country = str(country).strip().upper() if country not in (None, "") else None
    tier = str(payload.get("tier") or "STANDARD").strip().upper()
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from

    if not rider_id or not agent_id:
        return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}
    if tier not in VALID_RIDER_TIERS:
        return 400, {"ok": False, "error": f"INVALID_RIDER_TIER: {tier}"}

    try:
        eff_key = iso_key(effective_from, "effective_from")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO rider_history(
                rider_id, agent_id, country, tier,
                effective_from, effective_from_key, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rider_id, agent_id, country, tier, str(effective_from), eff_key, str(recorded_at), rec_key),
        )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
