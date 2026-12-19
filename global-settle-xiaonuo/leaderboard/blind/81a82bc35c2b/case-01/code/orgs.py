# -*- coding: utf-8 -*-
"""Organization tree, bitemporal attribution, store status, rider registry, and ACL."""
from __future__ import annotations

from money import json_dumps, normalize_iso
from typing import Any


def get_org_snapshot(conn, as_of: str | None = None) -> dict[str, dict[str, Any]]:
    """Return latest org node state per node_id respecting optional as_of."""
    norm_as_of = normalize_iso(as_of) if as_of else None
    if norm_as_of:
        rows = conn.execute(
            """
            SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json, seq
            FROM org_changes
            WHERE effective_from <= ? AND recorded_at <= ?
            ORDER BY effective_from ASC, recorded_at ASC, seq ASC
            """,
            (norm_as_of, norm_as_of),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json, seq
            FROM org_changes
            ORDER BY effective_from ASC, recorded_at ASC, seq ASC
            """
        ).fetchall()
    snap: dict[str, dict[str, Any]] = {}
    for r in rows:
        snap[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "effective_from": r["effective_from"],
            "recorded_at": r["recorded_at"],
            "metadata_json": r["metadata_json"],
        }
    return snap


def get_org_node(conn, node_id: str, at: str | None = None, as_of: str | None = None) -> dict[str, Any] | None:
    norm_at = normalize_iso(at) if at else None
    norm_as_of = normalize_iso(as_of) if as_of else None
    clauses = ["node_id = ?"]
    params: list[Any] = [node_id]
    if norm_at:
        clauses.append("effective_from <= ?")
        params.append(norm_at)
    if norm_as_of:
        clauses.append("recorded_at <= ?")
        params.append(norm_as_of)
    where = " AND ".join(clauses)
    row = conn.execute(
        f"""
        SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json
        FROM org_changes
        WHERE {where}
        ORDER BY effective_from DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def is_descendant_or_self(snap: dict[str, dict[str, Any]], actor_id: str, target_id: str) -> bool:
    if actor_id == "HQ":
        return True
    if actor_id == target_id:
        return True
    cur = target_id
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        node = snap.get(cur)
        if node is None:
            break
        parent = node.get("parent_id")
        if parent == actor_id:
            return True
        cur = parent or ""
    return False


def is_authorized_for_entity(
    conn, actor_id: str, entity_id: str, as_of: str | None = None
) -> bool:
    actor = (actor_id or "HQ").strip() or "HQ"
    if actor == "HQ":
        return True
    if actor == entity_id:
        return True
    if entity_id in ("PLATFORM", "TAX"):
        return False
    snap = get_org_snapshot(conn, as_of=as_of)
    if is_descendant_or_self(snap, actor, entity_id):
        return True
    # Rider belongs to an agent
    rider = get_rider_info(conn, entity_id, as_of=as_of)
    if rider is not None and rider.get("agent_id"):
        if is_descendant_or_self(snap, actor, rider["agent_id"]):
            return True
    return False


def get_store_attribution(
    conn, store_id: str, at: str | None = None, as_of: str | None = None
) -> tuple[str | None, str | None]:
    """Return (merchant_id, agent_id) for a store."""
    store = get_org_node(conn, store_id, at=at, as_of=as_of)
    if store is None and (at or as_of):
        store = get_org_node(conn, store_id)
    if store is None:
        return None, None
    merchant_id = None
    agent_id = None
    if store["node_type"] == "MERCHANT":
        merchant_id = store["node_id"]
        agent_id = store["parent_id"]
    elif store["node_type"] == "STORE":
        merchant_id = store["parent_id"]
        if merchant_id:
            merch = get_org_node(conn, merchant_id, at=at, as_of=as_of)
            if merch is None and (at or as_of):
                merch = get_org_node(conn, merchant_id)
            if merch is not None:
                agent_id = merch["parent_id"]
    return merchant_id, agent_id


def get_store_status(conn, store_id: str, at: str | None = None, as_of: str | None = None) -> str:
    norm_at = normalize_iso(at) if at else None
    norm_as_of = normalize_iso(as_of) if as_of else None
    clauses = ["store_id = ?"]
    params: list[Any] = [store_id]
    if norm_at:
        clauses.append("effective_from <= ?")
        params.append(norm_at)
    if norm_as_of:
        clauses.append("recorded_at <= ?")
        params.append(norm_as_of)
    where = " AND ".join(clauses)
    row = conn.execute(
        f"""
        SELECT status FROM store_status_events
        WHERE {where}
        ORDER BY effective_from DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return "ACTIVE"
    return str(row["status"])


def get_rider_info(conn, rider_id: str | None, at: str | None = None, as_of: str | None = None) -> dict[str, Any] | None:
    if not rider_id:
        return None
    norm_at = normalize_iso(at) if at else None
    norm_as_of = normalize_iso(as_of) if as_of else None
    clauses = ["rider_id = ?"]
    params: list[Any] = [rider_id]
    if norm_at:
        clauses.append("effective_from <= ?")
        params.append(norm_at)
    if norm_as_of:
        clauses.append("recorded_at <= ?")
        params.append(norm_as_of)
    where = " AND ".join(clauses)
    row = conn.execute(
        f"""
        SELECT rider_id, agent_id, country, tier, effective_from, recorded_at
        FROM rider_events
        WHERE {where}
        ORDER BY effective_from DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def upsert_org(conn, payload: dict) -> tuple[int, dict]:
    change_id = str(payload.get("change_id") or "").strip()
    node_id = str(payload.get("node_id") or "").strip()
    node_type = str(payload.get("node_type") or "").strip().upper()
    if not node_id or node_type not in ("HQ", "AGENT", "MERCHANT", "STORE"):
        return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}
    if not change_id:
        change_id = f"ORG_{node_id}_{payload.get('effective_from', '')}"
    parent_id = payload.get("parent_id")
    country = payload.get("country")
    eff = normalize_iso(payload.get("effective_from")) or "2020-01-01T00:00:00Z"
    rec = normalize_iso(payload.get("recorded_at")) or eff
    meta = json_dumps(payload.get("metadata") or {})

    existing = conn.execute(
        "SELECT node_id, node_type, parent_id, effective_from FROM org_changes WHERE change_id = ?",
        (change_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "node_id": existing["node_id"],
            "node_type": existing["node_type"],
            "parent_id": existing["parent_id"],
            "effective_from": existing["effective_from"],
            "duplicate": True,
        }

    conn.execute(
        """
        INSERT INTO org_changes(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (change_id, node_id, node_type, parent_id, country, eff, rec, meta),
    )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": eff,
    }


def get_org_tree(conn, org_id: str, query: dict[str, str], actor_id: str) -> tuple[int, dict]:
    as_of = query.get("as_of")
    snap = get_org_snapshot(conn, as_of=as_of)
    root = snap.get(org_id)
    if root is None:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
    if not is_descendant_or_self(snap, actor_id, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    children_map: dict[str, list[dict[str, Any]]] = {}
    for node in snap.values():
        pid = node.get("parent_id")
        if pid is not None:
            children_map.setdefault(pid, []).append(node)
    for lst in children_map.values():
        lst.sort(key=lambda x: x["node_id"])

    descendants: list[str] = []

    def build(nid: str) -> list[dict[str, Any]]:
        out = []
        for child in children_map.get(nid, []):
            cid = child["node_id"]
            descendants.append(cid)
            out.append({
                "node_id": cid,
                "node_type": child["node_type"],
                "parent_id": child["parent_id"],
                "country": child["country"],
                "children": build(cid),
            })
        return out

    tree_children = build(org_id)
    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": root["node_type"],
        "descendant_ids": descendants,
        "children": tree_children,
    }


def update_store_status(conn, store_id: str, payload: dict) -> tuple[int, dict]:
    status = str(payload.get("status") or "").strip().upper()
    if status not in ("ACTIVE", "PAUSED", "CLOSED"):
        return 400, {"ok": False, "error": "INVALID_STORE_STATUS"}
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        event_id = f"ST_{store_id}_{status}_{payload.get('effective_from', '')}"
    reason = str(payload.get("reason") or "")
    eff = normalize_iso(payload.get("effective_from")) or "2020-01-01T00:00:00Z"
    rec = normalize_iso(payload.get("recorded_at")) or eff

    existing = conn.execute(
        "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "store_id": existing["store_id"],
            "status": existing["status"],
            "duplicate": True,
        }

    conn.execute(
        """
        INSERT INTO store_status_events(event_id, store_id, status, reason, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, eff, rec),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def upsert_rider(conn, payload: dict) -> tuple[int, dict]:
    rider_id = str(payload.get("rider_id") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    tier = str(payload.get("tier") or "STANDARD").strip().upper()
    if not rider_id or not agent_id or tier not in ("STANDARD", "GOLD", "NEWBIE"):
        return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}
    country = payload.get("country")
    eff = normalize_iso(payload.get("effective_from")) or "2020-01-01T00:00:00Z"
    rec = normalize_iso(payload.get("recorded_at")) or eff

    conn.execute(
        """
        INSERT INTO rider_events(rider_id, agent_id, country, tier, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (rider_id, agent_id, country, tier, eff, rec),
    )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
