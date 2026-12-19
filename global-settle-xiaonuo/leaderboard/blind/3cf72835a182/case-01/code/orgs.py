# -*- coding: utf-8 -*-
"""Organization hierarchy, store status, rider profiles, and RBAC."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from money import iso_le, parse_iso


def upsert_org(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    change_id = payload.get("change_id")
    node_id = payload.get("node_id")
    node_type = payload.get("node_type")
    parent_id = payload.get("parent_id")
    country = payload.get("country")
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from
    metadata = payload.get("metadata") or {}

    if not change_id or not node_id or node_type not in ("HQ", "AGENT", "MERCHANT", "STORE") or not effective_from:
        return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}

    conn.execute(
        """
        INSERT OR IGNORE INTO org_changes
            (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, json.dumps(metadata)),
    )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from,
    }


def get_org_snapshot(
    conn: sqlite3.Connection,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return latest effective org node state for each node_id."""
    rows = conn.execute(
        """
        SELECT change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json
        FROM org_changes
        ORDER BY effective_from ASC, recorded_at ASC, change_id ASC
        """
    ).fetchall()
    at_dt = parse_iso(at) if at else None
    as_of_dt = parse_iso(as_of) if as_of else None

    nodes: dict[str, dict[str, Any]] = {}
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        if at_dt is not None:
            eff_dt = parse_iso(r["effective_from"])
            if eff_dt is not None and eff_dt > at_dt:
                continue
        nodes[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "effective_from": r["effective_from"],
            "recorded_at": r["recorded_at"],
            "metadata": json.loads(r["metadata_json"] or "{}"),
        }
    return nodes


def _build_children_map(nodes: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    children_map: dict[str, list[str]] = {}
    for nid, info in nodes.items():
        pid = info.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(nid)
    for k in children_map:
        children_map[k].sort()
    return children_map


def get_descendant_ids(nodes: dict[str, dict[str, Any]], root_id: str) -> list[str]:
    children_map = _build_children_map(nodes)
    res: list[str] = []
    stack = list(reversed(children_map.get(root_id, [])))
    seen = {root_id}
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        res.append(cur)
        for ch in reversed(children_map.get(cur, [])):
            if ch not in seen:
                stack.append(ch)
    return res


def can_access_entity(
    conn: sqlite3.Connection,
    actor_id: str,
    target_id: str,
    as_of: str | None = None,
) -> bool:
    if not actor_id or actor_id == "HQ" or actor_id == target_id:
        return True
    nodes = get_org_snapshot(conn, as_of=as_of)
    if actor_id in nodes and nodes[actor_id]["node_type"] == "HQ":
        return True
    descendants = set(get_descendant_ids(nodes, actor_id))
    if target_id in descendants:
        return True
    # Check if target_id is a rider belonging to actor_id or one of actor_id's descendants
    rider = get_rider_profile(conn, target_id, at=None, as_of=as_of, fallback_default=False)
    if rider is not None:
        ag = rider["agent_id"]
        if ag == actor_id or ag in descendants:
            return True
    return False


def get_org_tree(
    conn: sqlite3.Connection,
    org_id: str,
    actor_id: str,
    as_of: str | None = None,
) -> tuple[int, dict[str, Any]]:
    nodes = get_org_snapshot(conn, as_of=as_of)
    if org_id not in nodes:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
    if not can_access_entity(conn, actor_id, org_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    children_map = _build_children_map(nodes)

    def _build_node(nid: str, visited: set[str]) -> dict[str, Any]:
        info = nodes[nid]
        ch_list = []
        for cid in children_map.get(nid, []):
            if cid not in visited:
                visited.add(cid)
                ch_list.append(_build_node(cid, visited))
        return {
            "node_id": info["node_id"],
            "node_type": info["node_type"],
            "parent_id": info["parent_id"],
            "country": info["country"],
            "children": ch_list,
        }

    descendants = get_descendant_ids(nodes, org_id)
    visited = {org_id}
    children = []
    for cid in children_map.get(org_id, []):
        if cid not in visited:
            visited.add(cid)
            children.append(_build_node(cid, visited))

    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": nodes[org_id]["node_type"],
        "descendant_ids": descendants,
        "children": children,
    }


def resolve_store_ancestry(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> tuple[str | None, str | None]:
    """Return (merchant_id, agent_id) for a store at a given point in time."""
    nodes = get_org_snapshot(conn, at=at, as_of=as_of)
    cur = nodes.get(store_id)
    merchant_id = None
    agent_id = None
    seen = set()
    while cur and cur["node_id"] not in seen:
        seen.add(cur["node_id"])
        if cur["node_type"] == "MERCHANT" and merchant_id is None:
            merchant_id = cur["node_id"]
        elif cur["node_type"] == "AGENT" and agent_id is None:
            agent_id = cur["node_id"]
        pid = cur.get("parent_id")
        cur = nodes.get(pid) if pid else None
    return merchant_id, agent_id


def update_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = payload.get("event_id")
    status = payload.get("status")
    reason = payload.get("reason") or ""
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from

    if not event_id or status not in ("ACTIVE", "PAUSED", "CLOSED") or not effective_from:
        return 400, {"ok": False, "error": "INVALID_STORE_STATUS"}

    conn.execute(
        """
        INSERT OR IGNORE INTO store_status_events
            (event_id, store_id, status, reason, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, effective_from, recorded_at),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def get_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> str:
    rows = conn.execute(
        """
        SELECT status, effective_from, recorded_at
        FROM store_status_events
        WHERE store_id = ?
        ORDER BY effective_from ASC, recorded_at ASC, event_id ASC
        """,
        (store_id,),
    ).fetchall()
    at_dt = parse_iso(at) if at else None
    as_of_dt = parse_iso(as_of) if as_of else None
    status = "ACTIVE"
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        if at_dt is not None:
            eff_dt = parse_iso(r["effective_from"])
            if eff_dt is not None and eff_dt > at_dt:
                continue
        status = r["status"]
    return status


def upsert_rider(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rider_id = payload.get("rider_id")
    agent_id = payload.get("agent_id")
    country = payload.get("country")
    tier = payload.get("tier")
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from

    if not rider_id or not agent_id or not country or tier not in ("STANDARD", "GOLD", "NEWBIE") or not effective_from:
        return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}

    conn.execute(
        """
        INSERT INTO rider_profiles
            (rider_id, agent_id, country, tier, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (rider_id, agent_id, country, tier, effective_from, recorded_at),
    )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def get_rider_profile(
    conn: sqlite3.Connection,
    rider_id: str | None,
    at: str | None = None,
    as_of: str | None = None,
    fallback_default: bool = True,
) -> dict[str, Any] | None:
    if not rider_id:
        return None
    rows = conn.execute(
        """
        SELECT rider_id, agent_id, country, tier, effective_from, recorded_at
        FROM rider_profiles
        WHERE rider_id = ?
        ORDER BY effective_from ASC, recorded_at ASC, id ASC
        """,
        (rider_id,),
    ).fetchall()
    at_dt = parse_iso(at) if at else None
    as_of_dt = parse_iso(as_of) if as_of else None
    res = None
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        if at_dt is not None:
            eff_dt = parse_iso(r["effective_from"])
            if eff_dt is not None and eff_dt > at_dt:
                continue
        res = {
            "rider_id": r["rider_id"],
            "agent_id": r["agent_id"],
            "country": r["country"],
            "tier": r["tier"],
        }
    if res is None and fallback_default:
        return {"rider_id": rider_id, "agent_id": None, "country": None, "tier": "STANDARD"}
    return res
