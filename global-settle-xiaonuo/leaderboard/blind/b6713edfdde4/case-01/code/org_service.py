# -*- coding: utf-8 -*-
"""组织层级（四级双时间线）、门店营业状态、骑手档案与 RBAC 权限服务。"""
from __future__ import annotations

import json
import sqlite3

from money import ForbiddenError, NotFoundError, ValidationError, to_sortable_ts

VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}
VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


def upsert_org(conn: sqlite3.Connection, payload: dict) -> dict:
    change_id = str(payload.get("change_id") or "").strip()
    node_id = str(payload.get("node_id") or "").strip()
    node_type = str(payload.get("node_type") or "").strip().upper()
    parent_id = payload.get("parent_id")
    if parent_id is not None:
        parent_id = str(parent_id).strip() or None
    country = str(payload.get("country") or "").strip().upper()
    effective_from_raw = str(payload.get("effective_from") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or effective_from_raw).strip()
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}

    if not change_id or not node_id or not country or not effective_from_raw:
        raise ValidationError("Missing required org fields")
    if node_type not in VALID_NODE_TYPES:
        raise ValidationError(f"Invalid node_type: {node_type}")

    eff_ts = to_sortable_ts(effective_from_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    existing = conn.execute(
        "SELECT node_id, node_type, parent_id, effective_from_raw FROM org_nodes_history WHERE change_id = ?",
        (change_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "node_id": existing["node_id"],
            "node_type": existing["node_type"],
            "parent_id": existing["parent_id"],
            "effective_from": existing["effective_from_raw"],
        }

    conn.execute(
        """
        INSERT INTO org_nodes_history (
            change_id, node_id, node_type, parent_id, country,
            effective_from, effective_from_raw, recorded_at, recorded_at_raw, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            change_id,
            node_id,
            node_type,
            parent_id,
            country,
            eff_ts,
            effective_from_raw,
            rec_ts,
            recorded_at_raw,
            json.dumps(metadata, ensure_ascii=False),
        ),
    )
    return {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from_raw,
    }


def get_org_snapshot(
    conn: sqlite3.Connection,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, dict]:
    """返回指定业务时间 at 与系统知晓时间 as_of 下各组织节点的最新有效状态。"""
    clauses: list[str] = []
    params: list[str] = []
    if at:
        clauses.append("effective_from <= ?")
        params.append(to_sortable_ts(at))
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(to_sortable_ts(as_of))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, seq, metadata_json
        FROM org_nodes_history
        {where}
        ORDER BY effective_from ASC, recorded_at ASC, seq ASC
        """,
        params,
    ).fetchall()

    snapshot: dict[str, dict] = {}
    for r in rows:
        snapshot[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "metadata": json.loads(r["metadata_json"] or "{}"),
        }
    return snapshot


def is_ancestor_or_self(snapshot: dict[str, dict], ancestor_id: str, target_id: str) -> bool:
    if ancestor_id == target_id:
        return True
    anc = snapshot.get(ancestor_id)
    if ancestor_id == "HQ" or (anc and anc["node_type"] == "HQ"):
        return True
    cur = target_id
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        node = snapshot.get(cur)
        if not node:
            break
        parent = node.get("parent_id")
        if parent == ancestor_id:
            return True
        cur = parent
    return False


def assert_can_access_org(
    conn: sqlite3.Connection,
    actor_id: str,
    target_org_id: str,
    as_of: str | None = None,
    snapshot: dict[str, dict] | None = None,
) -> dict[str, dict]:
    snap = snapshot if snapshot is not None else get_org_snapshot(conn, as_of=as_of)
    if target_org_id not in snap:
        raise NotFoundError(f"Org node not found: {target_org_id}")
    if not is_ancestor_or_self(snap, actor_id, target_org_id):
        raise ForbiddenError("FORBIDDEN")
    return snap


def assert_can_access_entity(
    conn: sqlite3.Connection,
    actor_id: str,
    entity_id: str,
    as_of: str | None = None,
) -> None:
    if actor_id == "HQ" or actor_id == entity_id:
        return
    snap = get_org_snapshot(conn, as_of=as_of)
    actor_node = snap.get(actor_id)
    if actor_node and actor_node["node_type"] == "HQ":
        return
    if entity_id in snap:
        if is_ancestor_or_self(snap, actor_id, entity_id):
            return
        raise ForbiddenError("FORBIDDEN")

    # 检查是否为骑手实体（骑手归属其 agent_id）
    rider = get_rider_profile(conn, entity_id, at=None, as_of=as_of)
    if rider and rider.get("agent_id"):
        if is_ancestor_or_self(snap, actor_id, rider["agent_id"]):
            return
    raise ForbiddenError("FORBIDDEN")


def get_org_tree(
    conn: sqlite3.Connection,
    actor_id: str,
    org_id: str,
    as_of: str | None = None,
) -> dict:
    snap = assert_can_access_org(conn, actor_id, org_id, as_of=as_of)

    children_map: dict[str, list[dict]] = {}
    for node in snap.values():
        pid = node.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(node)
    for lst in children_map.values():
        lst.sort(key=lambda x: x["node_id"])

    descendant_ids: list[str] = []

    def build_children(nid: str, visited: set[str]) -> list[dict]:
        res = []
        for child in children_map.get(nid, []):
            cid = child["node_id"]
            if cid in visited:
                continue
            visited.add(cid)
            descendant_ids.append(cid)
            res.append(
                {
                    "node_id": cid,
                    "node_type": child["node_type"],
                    "parent_id": child["parent_id"],
                    "country": child["country"],
                    "children": build_children(cid, visited),
                }
            )
        return res

    root = snap[org_id]
    tree_children = build_children(org_id, {org_id})
    descendant_ids.sort()
    return {
        "ok": True,
        "org_id": org_id,
        "node_type": root["node_type"],
        "descendant_ids": descendant_ids,
        "children": tree_children,
    }


def resolve_store_attribution(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> tuple[str, str]:
    """沿组织树解析门店在指定时刻归属的 (merchant_id, agent_id)。"""
    snap = get_org_snapshot(conn, at=at, as_of=as_of)
    store = snap.get(store_id)
    if not store:
        # 若按 at 未找到，回退到忽略 effective_from 的最新快照以兼容先下单后补录或边界时间
        snap = get_org_snapshot(conn, at=None, as_of=as_of)
        store = snap.get(store_id)
    if not store:
        raise NotFoundError(f"Store not found in org tree: {store_id}")

    merchant_id = ""
    agent_id = ""
    cur = store.get("parent_id")
    visited: set[str] = {store_id}
    while cur and cur not in visited:
        visited.add(cur)
        node = snap.get(cur)
        if not node:
            break
        if node["node_type"] == "MERCHANT" and not merchant_id:
            merchant_id = node["node_id"]
        elif node["node_type"] == "AGENT" and not agent_id:
            agent_id = node["node_id"]
        cur = node.get("parent_id")

    if not merchant_id:
        merchant_id = store.get("parent_id") or store_id
    if not agent_id:
        m_node = snap.get(merchant_id)
        agent_id = (m_node.get("parent_id") if m_node else None) or "HQ"
    return merchant_id, agent_id


def update_store_status(conn: sqlite3.Connection, store_id: str, payload: dict) -> dict:
    event_id = str(payload.get("event_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    effective_from_raw = str(payload.get("effective_from") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or effective_from_raw).strip()

    if not event_id or not store_id or not effective_from_raw:
        raise ValidationError("Missing required store status fields")
    if status not in VALID_STORE_STATUSES:
        raise ValidationError(f"Invalid store status: {status}")

    eff_ts = to_sortable_ts(effective_from_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    existing = conn.execute(
        "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if existing:
        return {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}

    conn.execute(
        """
        INSERT INTO store_status_events (
            event_id, store_id, status, reason,
            effective_from, effective_from_raw, recorded_at, recorded_at_raw
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, eff_ts, effective_from_raw, rec_ts, recorded_at_raw),
    )
    return {"ok": True, "store_id": store_id, "status": status}


def get_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    at: str,
    as_of: str | None = None,
) -> str:
    clauses = ["store_id = ?", "effective_from <= ?"]
    params: list[str] = [store_id, to_sortable_ts(at)]
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(to_sortable_ts(as_of))
    row = conn.execute(
        f"""
        SELECT status FROM store_status_events
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    return row["status"] if row else "ACTIVE"


def upsert_rider(conn: sqlite3.Connection, payload: dict) -> dict:
    rider_id = str(payload.get("rider_id") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    tier = str(payload.get("tier") or "STANDARD").strip().upper()
    effective_from_raw = str(payload.get("effective_from") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or effective_from_raw).strip()

    if not rider_id or not agent_id or not country or not effective_from_raw:
        raise ValidationError("Missing required rider fields")
    if tier not in VALID_RIDER_TIERS:
        raise ValidationError(f"Invalid rider tier: {tier}")

    eff_ts = to_sortable_ts(effective_from_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        INSERT OR REPLACE INTO rider_profiles_history (
            rider_id, agent_id, country, tier,
            effective_from, effective_from_raw, recorded_at, recorded_at_raw
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (rider_id, agent_id, country, tier, eff_ts, effective_from_raw, rec_ts, recorded_at_raw),
    )
    return {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def get_rider_profile(
    conn: sqlite3.Connection,
    rider_id: str | None,
    at: str | None = None,
    as_of: str | None = None,
) -> dict:
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "tier": "STANDARD"}
    clauses = ["rider_id = ?"]
    params: list[str] = [rider_id]
    if at:
        clauses.append("effective_from <= ?")
        params.append(to_sortable_ts(at))
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(to_sortable_ts(as_of))
    row = conn.execute(
        f"""
        SELECT rider_id, agent_id, country, tier
        FROM rider_profiles_history
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if not row:
        return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD"}
    return {
        "rider_id": row["rider_id"],
        "agent_id": row["agent_id"],
        "country": row["country"],
        "tier": row["tier"],
    }


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict) -> dict:
    """#31 门店所有权并购过户（CLEAN_CUTOFF 净资产切割 vs ASSUME_LIABILITIES 承债整体收购）。"""
    transfer_id = str(payload.get("transfer_id") or "").strip()
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    transfer_mode = str(payload.get("transfer_mode") or "").strip().upper()
    effective_from_raw = str(payload.get("effective_from") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or effective_from_raw).strip()

    if not transfer_id or not store_id or not new_merchant_id or not effective_from_raw:
        raise ValidationError("Missing required store transfer fields")
    if transfer_mode not in VALID_TRANSFER_MODES:
        raise ValidationError(f"Invalid transfer_mode: {transfer_mode}")

    existing = conn.execute(
        "SELECT transfer_id, store_id, new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "transfer_id": existing["transfer_id"],
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
        }

    snap = get_org_snapshot(conn)
    store_node = snap.get(store_id)
    if not store_node:
        raise NotFoundError(f"Store not found: {store_id}")
    new_merch_node = snap.get(new_merchant_id)
    if not new_merch_node:
        raise NotFoundError(f"New merchant not found: {new_merchant_id}")

    old_merchant_id, old_agent_id = resolve_store_attribution(conn, store_id)
    new_agent_id = new_merch_node.get("parent_id") or "HQ"

    eff_ts = to_sortable_ts(effective_from_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    # 在组织双时间线表中追加门店归属切换记录（从 effective_from 起生效）
    conn.execute(
        """
        INSERT INTO org_nodes_history (
            change_id, node_id, node_type, parent_id, country,
            effective_from, effective_from_raw, recorded_at, recorded_at_raw, metadata_json
        ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            f"TRF_ORG_{transfer_id}",
            store_id,
            new_merchant_id,
            store_node["country"],
            eff_ts,
            effective_from_raw,
            rec_ts,
            recorded_at_raw,
            json.dumps(store_node.get("metadata") or {}, ensure_ascii=False),
        ),
    )

    conn.execute(
        """
        INSERT INTO store_transfers (
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode,
            effective_from, effective_from_raw, recorded_at, recorded_at_raw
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
            eff_ts,
            effective_from_raw,
            rec_ts,
            recorded_at_raw,
        ),
    )

    # ASSUME_LIABILITIES 承债交割：该门店名下所有尚未释放（PENDING）的历史在途订单改由新商家承接
    if transfer_mode == "ASSUME_LIABILITIES":
        conn.execute(
            """
            UPDATE orders
            SET settlement_merchant_id = ?,
                settlement_agent_id = ?,
                transfer_recorded_at = ?
            WHERE store_id = ? AND funds_stage = 'PENDING'
            """,
            (new_merchant_id, new_agent_id, rec_ts, store_id),
        )

    return {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": transfer_mode,
    }


def get_assumed_transfer_for_store(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> dict | None:
    """查询门店在指定时刻是否处于 ASSUME_LIABILITIES 承债收购状态。"""
    clauses = ["store_id = ?"]
    params: list[str] = [store_id]
    if at:
        clauses.append("effective_from <= ?")
        params.append(to_sortable_ts(at))
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(to_sortable_ts(as_of))
    row = conn.execute(
        f"""
        SELECT * FROM store_transfers
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if not row or row["transfer_mode"] != "ASSUME_LIABILITIES":
        return None
    return {
        "transfer_id": row["transfer_id"],
        "new_merchant_id": row["new_merchant_id"],
        "new_agent_id": row["new_agent_id"],
        "effective_from": row["effective_from_raw"],
    }
