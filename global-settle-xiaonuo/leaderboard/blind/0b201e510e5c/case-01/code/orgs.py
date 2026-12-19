# -*- coding: utf-8 -*-
"""组织树、门店营业状态、骑手档案及层级权限校验服务。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from utils import AppError, now_iso, parse_iso, to_iso


VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}


def get_org_snapshot(conn: sqlite3.Connection, as_of: str | None = None, at: str | None = None) -> dict[str, dict]:
    """根据系统知晓时间 as_of 与业务生效时间 at 构建组织节点快照。"""
    as_of_dt = parse_iso(as_of) if as_of else None
    at_dt = parse_iso(at) if at else None

    if as_of_dt is None and at_dt is None:
        rows = conn.execute("SELECT * FROM org_nodes").fetchall()
        res: dict[str, dict] = {}
        for r in rows:
            res[r["node_id"]] = {
                "node_id": r["node_id"],
                "node_type": r["node_type"],
                "parent_id": r["parent_id"],
                "country": r["country"],
                "effective_from": r["effective_from"],
                "recorded_at": r["recorded_at"],
                "metadata": json.loads(r["metadata_json"] or "{}"),
            }
        return res

    rows = conn.execute("SELECT * FROM org_changes ORDER BY seq ASC").fetchall()
    by_node: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        if at_dt is not None:
            eff_dt = parse_iso(r["effective_from"])
            if eff_dt and eff_dt > at_dt:
                continue
        by_node.setdefault(r["node_id"], []).append(r)

    res = {}
    for nid, changes in by_node.items():
        # 按 effective_from 最大优先，相同取最新 seq
        best = max(changes, key=lambda c: (parse_iso(c["effective_from"]) or datetime.min, c["seq"]))
        res[nid] = {
            "node_id": best["node_id"],
            "node_type": best["node_type"],
            "parent_id": best["parent_id"],
            "country": best["country"],
            "effective_from": best["effective_from"],
            "recorded_at": best["recorded_at"],
            "metadata": json.loads(best["metadata_json"] or "{}"),
        }
    return res


def get_ancestors(nodes: dict[str, dict], node_id: str) -> list[str]:
    """返回从自身往上的节点链：[node_id, parent_id, ...]。"""
    chain: list[str] = []
    visited: set[str] = set()
    curr: str | None = node_id
    while curr and curr not in visited:
        visited.add(curr)
        chain.append(curr)
        node = nodes.get(curr)
        if not node:
            break
        curr = node.get("parent_id")
    return chain


def resolve_store_lineage(conn: sqlite3.Connection, store_id: str, at: str | None = None, as_of: str | None = None) -> tuple[dict, str, str]:
    """解析门店在指定时间点的归属 (store_node, merchant_id, agent_id)。"""
    nodes = get_org_snapshot(conn, as_of=as_of, at=at)
    if store_id not in nodes and (at is not None or as_of is not None):
        # 若门店变更生效时间晚于订单时间但只有初始记录，回退当前节点兜底查询是否存在
        cur_nodes = get_org_snapshot(conn)
        if store_id in cur_nodes and at is not None:
            # 严格校验门店是否尚未生效：仅当没有任何 <= at 的记录时检查当前
            pass
    store = nodes.get(store_id)
    if not store or store["node_type"] != "STORE":
        raise AppError(404, "STORE_NOT_FOUND", f"Store not found or not effective: {store_id}")

    merchant_id = store.get("parent_id") or ""
    merch = nodes.get(merchant_id)
    if not merch:
        # 可能父节点在无时间过滤表里
        all_nodes = get_org_snapshot(conn, as_of=as_of)
        merch = all_nodes.get(merchant_id)
        nodes = {**all_nodes, **nodes}
    agent_id = (merch.get("parent_id") or "") if merch else ""
    return store, merchant_id, agent_id


def check_actor_can_view_entity(conn: sqlite3.Connection, actor_id: str, target_entity_id: str, as_of: str | None = None) -> None:
    """校验 X-Actor-Id 是否有权限查看目标组织节点、平台或骑手账户。无权限抛 403。"""
    actor = (actor_id or "HQ").strip() or "HQ"
    if actor == "HQ":
        return
    nodes = get_org_snapshot(conn, as_of=as_of)
    # 若 actor 是组织节点
    if actor in nodes:
        if actor["node_type"] == "HQ" if isinstance(actor, dict) else nodes[actor]["node_type"] == "HQ":
            return
        if target_entity_id == actor:
            return
        if target_entity_id in ("PLATFORM", "HQ", "TAX", "TAX_AUTHORITY"):
            raise AppError(403, "FORBIDDEN", f"Actor {actor} cannot access {target_entity_id}")
        if target_entity_id in nodes:
            ancestors = get_ancestors(nodes, target_entity_id)
            if actor in ancestors:
                return
            raise AppError(403, "FORBIDDEN", f"Actor {actor} is not ancestor of {target_entity_id}")
        # 目标可能是骑手
        rider = get_rider_at(conn, target_entity_id, as_of=as_of)
        if rider:
            r_agent = rider["agent_id"]
            if actor == r_agent:
                return
            ancestors = get_ancestors(nodes, r_agent)
            if actor in ancestors:
                return
        raise AppError(403, "FORBIDDEN", f"Actor {actor} cannot access {target_entity_id}")

    # 若 actor 是骑手，只能查看自己
    rider_actor = get_rider_at(conn, actor, as_of=as_of)
    if rider_actor:
        if target_entity_id == actor:
            return
        raise AppError(403, "FORBIDDEN", f"Rider {actor} can only view own data")

    # 未知 actor 一律 403
    raise AppError(403, "FORBIDDEN", f"Unknown or unauthorized actor: {actor}")


def check_actor_can_view_order(conn: sqlite3.Connection, actor_id: str, order_row: sqlite3.Row, as_of: str | None = None) -> None:
    actor = (actor_id or "HQ").strip() or "HQ"
    if actor == "HQ":
        return
    nodes = get_org_snapshot(conn, as_of=as_of)
    if actor in nodes and nodes[actor]["node_type"] == "HQ":
        return

    store_id = order_row["store_id"]
    occ_merch = order_row["merchant_id_at_occurrence"]
    occ_agent = order_row["agent_id_at_occurrence"]
    rider_id = order_row["rider_id"]

    if actor in (store_id, occ_merch, occ_agent, rider_id):
        return
    if store_id in nodes:
        ancestors = get_ancestors(nodes, store_id)
        if actor in ancestors:
            return
    raise AppError(403, "FORBIDDEN", f"Actor {actor} forbidden from viewing order {order_row['order_id']}")


def upsert_org(conn: sqlite3.Connection, payload: dict) -> dict:
    change_id = str(payload.get("change_id") or "").strip()
    node_id = str(payload.get("node_id") or "").strip()
    node_type = str(payload.get("node_type") or "").strip().upper()
    parent_id = payload.get("parent_id")
    if parent_id is not None:
        parent_id = str(parent_id).strip() or None
    country = str(payload.get("country") or "").strip().upper()
    eff_from = to_iso(payload.get("effective_from")) or now_iso()
    rec_at = to_iso(payload.get("recorded_at")) or eff_from
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}

    if not node_id or node_type not in VALID_NODE_TYPES:
        raise AppError(400, "INVALID_ORG", "Invalid node_id or node_type")
    if not change_id:
        change_id = f"CHG_{node_id}_{eff_from}_{rec_at}"

    # 幂等检查
    existing_chg = conn.execute("SELECT * FROM org_changes WHERE change_id = ?", (change_id,)).fetchone()
    if existing_chg:
        return {
            "ok": True,
            "node_id": existing_chg["node_id"],
            "node_type": existing_chg["node_type"],
            "parent_id": existing_chg["parent_id"],
            "effective_from": existing_chg["effective_from"],
        }

    # 层级合法性校验
    expected_parent_type = {
        "HQ": None,
        "AGENT": "HQ",
        "MERCHANT": "AGENT",
        "STORE": "MERCHANT",
    }[node_type]
    if expected_parent_type is None:
        parent_id = None
    else:
        if not parent_id:
            raise AppError(400, "INVALID_PARENT", f"{node_type} requires parent of type {expected_parent_type}")
        p_row = conn.execute("SELECT node_type FROM org_nodes WHERE node_id = ?", (parent_id,)).fetchone()
        if p_row and p_row["node_type"] != expected_parent_type:
            raise AppError(400, "INVALID_PARENT_TYPE", f"Expected parent {expected_parent_type}, got {p_row['node_type']}")

    meta_json = json.dumps(metadata, ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO org_changes (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (change_id, node_id, node_type, parent_id, country, eff_from, rec_at, meta_json),
    )

    # 更新当前最新视图 org_nodes（按最大 effective_from, seq）
    all_chgs = conn.execute("SELECT * FROM org_changes WHERE node_id = ? ORDER BY seq ASC", (node_id,)).fetchall()
    best = max(all_chgs, key=lambda c: (parse_iso(c["effective_from"]) or datetime.min, c["seq"]))
    conn.execute(
        """
        INSERT INTO org_nodes (node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(node_id) DO UPDATE SET
            node_type = excluded.node_type,
            parent_id = excluded.parent_id,
            country = excluded.country,
            effective_from = excluded.effective_from,
            recorded_at = excluded.recorded_at,
            metadata_json = excluded.metadata_json
        """,
        (best["node_id"], best["node_type"], best["parent_id"], best["country"], best["effective_from"], best["recorded_at"], best["metadata_json"]),
    )

    return {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": eff_from,
    }


def build_org_tree(conn: sqlite3.Connection, actor_id: str, org_id: str, as_of: str | None = None, at: str | None = None) -> dict:
    nodes = get_org_snapshot(conn, as_of=as_of, at=at)
    if org_id not in nodes:
        raise AppError(404, "ORG_NOT_FOUND", f"Org node not found: {org_id}")

    check_actor_can_view_entity(conn, actor_id, org_id, as_of=as_of)

    children_map: dict[str, list[dict]] = {}
    for n in nodes.values():
        pid = n.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(n)
    for lst in children_map.values():
        lst.sort(key=lambda x: x["node_id"])

    descendant_ids: list[str] = []

    def _build_node(nid: str) -> dict:
        nd = nodes[nid]
        ch_list = []
        for c in children_map.get(nid, []):
            cid = c["node_id"]
            descendant_ids.append(cid)
            ch_list.append(_build_node(cid))
        return {
            "node_id": nd["node_id"],
            "node_type": nd["node_type"],
            "parent_id": nd["parent_id"],
            "country": nd["country"],
            "children": ch_list,
        }

    root_tree = _build_node(org_id)
    return {
        "ok": True,
        "org_id": org_id,
        "node_type": nodes[org_id]["node_type"],
        "descendant_ids": descendant_ids,
        "children": root_tree["children"],
    }


def update_store_status(conn: sqlite3.Connection, store_id: str, payload: dict) -> dict:
    event_id = str(payload.get("event_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    eff_from = to_iso(payload.get("effective_from")) or now_iso()
    rec_at = to_iso(payload.get("recorded_at")) or eff_from

    if status not in VALID_STORE_STATUSES:
        raise AppError(400, "INVALID_STORE_STATUS", f"Invalid store status: {status}")
    if not event_id:
        event_id = f"ST_{store_id}_{status}_{eff_from}"

    existing = conn.execute("SELECT * FROM store_status_events WHERE event_id = ?", (event_id,)).fetchone()
    if existing:
        return {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}

    st_node = conn.execute("SELECT node_type FROM org_nodes WHERE node_id = ?", (store_id,)).fetchone()
    if not st_node or st_node["node_type"] != "STORE":
        raise AppError(404, "STORE_NOT_FOUND", f"Store not found: {store_id}")

    conn.execute(
        """
        INSERT INTO store_status_events (event_id, store_id, status, reason, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, eff_from, rec_at),
    )
    return {"ok": True, "store_id": store_id, "status": status}


def get_store_status_at(conn: sqlite3.Connection, store_id: str, at: str | None = None, as_of: str | None = None) -> str:
    rows = conn.execute(
        "SELECT * FROM store_status_events WHERE store_id = ? ORDER BY seq ASC",
        (store_id,),
    ).fetchall()
    if not rows:
        return "ACTIVE"
    at_dt = parse_iso(at) if at else None
    as_of_dt = parse_iso(as_of) if as_of else None
    valid: list[sqlite3.Row] = []
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        if at_dt is not None:
            eff_dt = parse_iso(r["effective_from"])
            if eff_dt and eff_dt > at_dt:
                continue
        valid.append(r)
    if not valid:
        return "ACTIVE"
    best = max(valid, key=lambda r: (parse_iso(r["effective_from"]) or datetime.min, r["seq"]))
    return best["status"]


def upsert_rider(conn: sqlite3.Connection, payload: dict) -> dict:
    rider_id = str(payload.get("rider_id") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    tier = str(payload.get("tier") or "STANDARD").strip().upper()
    eff_from = to_iso(payload.get("effective_from")) or now_iso()
    rec_at = to_iso(payload.get("recorded_at")) or eff_from

    if not rider_id or not agent_id or tier not in VALID_RIDER_TIERS:
        raise AppError(400, "INVALID_RIDER", "Invalid rider_id, agent_id, or tier")

    conn.execute(
        """
        INSERT INTO rider_changes (rider_id, agent_id, country, tier, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (rider_id, agent_id, country, tier, eff_from, rec_at),
    )

    all_chgs = conn.execute("SELECT * FROM rider_changes WHERE rider_id = ? ORDER BY seq ASC", (rider_id,)).fetchall()
    best = max(all_chgs, key=lambda c: (parse_iso(c["effective_from"]) or datetime.min, c["seq"]))
    conn.execute(
        """
        INSERT INTO riders (rider_id, agent_id, country, tier, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(rider_id) DO UPDATE SET
            agent_id = excluded.agent_id,
            country = excluded.country,
            tier = excluded.tier,
            effective_from = excluded.effective_from,
            recorded_at = excluded.recorded_at
        """,
        (best["rider_id"], best["agent_id"], best["country"], best["tier"], best["effective_from"], best["recorded_at"]),
    )
    return {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def get_rider_at(conn: sqlite3.Connection, rider_id: str | None, at: str | None = None, as_of: str | None = None) -> dict | None:
    if not rider_id:
        return None
    if at is None and as_of is None:
        r = conn.execute("SELECT * FROM riders WHERE rider_id = ?", (rider_id,)).fetchone()
        if not r:
            return None
        return dict(r)
    rows = conn.execute("SELECT * FROM rider_changes WHERE rider_id = ? ORDER BY seq ASC", (rider_id,)).fetchall()
    if not rows:
        return None
    at_dt = parse_iso(at) if at else None
    as_of_dt = parse_iso(as_of) if as_of else None
    valid = []
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        if at_dt is not None:
            eff_dt = parse_iso(r["effective_from"])
            if eff_dt and eff_dt > at_dt:
                continue
        valid.append(r)
    if not valid:
        # 若早于最早 effective_from 但已注册，不命中或兜底
        return None
    best = max(valid, key=lambda c: (parse_iso(c["effective_from"]) or datetime.min, c["seq"]))
    return dict(best)
