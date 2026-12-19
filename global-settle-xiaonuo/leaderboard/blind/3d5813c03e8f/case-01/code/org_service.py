# -*- coding: utf-8 -*-
"""组织架构、权限校验、门店状态与骑手档案服务。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3

from db import get_actor_id


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _latest_org_rows(
    conn: sqlite3.Connection,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json, id "
        "FROM orgs ORDER BY effective_from ASC, recorded_at ASC, id ASC"
    ).fetchall()
    at_dt = parse_iso(at)
    as_of_dt = parse_iso(as_of)
    latest: dict[str, dict] = {}
    for r in rows:
        eff_dt = parse_iso(r["effective_from"])
        rec_dt = parse_iso(r["recorded_at"])
        if at_dt and eff_dt and eff_dt > at_dt:
            continue
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        latest[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "effective_from": r["effective_from"],
            "recorded_at": r["recorded_at"],
            "metadata": json.loads(r["metadata_json"] or "{}"),
        }
    return latest


def is_ancestor_or_self(
    conn: sqlite3.Connection,
    actor_id: str,
    target_id: str,
    as_of: str | None = None,
) -> bool:
    if not actor_id or actor_id == "HQ":
        return True
    if actor_id == target_id:
        return True
    nodes = _latest_org_rows(conn, as_of=as_of)
    cur = nodes.get(target_id)
    visited = set()
    while cur:
        pid = cur.get("parent_id")
        if not pid or pid in visited:
            break
        if pid == actor_id:
            return True
        visited.add(pid)
        cur = nodes.get(pid)
    return False


def get_store_chain(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> tuple[str | None, str | None]:
    """返回门店在指定时间点归属的 (merchant_id, agent_id)。"""
    nodes = _latest_org_rows(conn, at=at, as_of=as_of)
    merchant_id = None
    agent_id = None
    cur = nodes.get(store_id)
    visited = set()
    while cur:
        if cur["node_type"] == "MERCHANT" and merchant_id is None:
            merchant_id = cur["node_id"]
        elif cur["node_type"] == "AGENT" and agent_id is None:
            agent_id = cur["node_id"]
        pid = cur.get("parent_id")
        if not pid or pid in visited:
            break
        visited.add(pid)
        cur = nodes.get(pid)
    return merchant_id, agent_id


def upsert_org(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    change_id = payload.get("change_id")
    node_id = payload["node_id"]
    node_type = payload["node_type"]
    parent_id = payload.get("parent_id")
    country = payload.get("country")
    effective_from = payload["effective_from"]
    recorded_at = payload.get("recorded_at") or effective_from
    metadata_json = json.dumps(payload.get("metadata") or {}, ensure_ascii=False)

    if change_id:
        existing = conn.execute(
            "SELECT node_id, node_type, parent_id, effective_from FROM orgs WHERE change_id = ?",
            (change_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "node_id": existing["node_id"],
                "node_type": existing["node_type"],
                "parent_id": existing["parent_id"],
                "effective_from": existing["effective_from"],
            }

    conn.execute(
        """
        INSERT INTO orgs (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json),
    )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from,
    }


def get_org_tree(conn: sqlite3.Connection, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    nodes = _latest_org_rows(conn, as_of=as_of)
    root = nodes.get(org_id)
    if not root:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

    actor_id = get_actor_id()
    if not is_ancestor_or_self(conn, actor_id, org_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    children_map: dict[str, list[dict]] = {}
    for n in nodes.values():
        pid = n.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(n)

    descendants: list[str] = []

    def build_children(nid: str) -> list[dict]:
        res = []
        for ch in sorted(children_map.get(nid, []), key=lambda x: x["node_id"]):
            descendants.append(ch["node_id"])
            res.append(
                {
                    "node_id": ch["node_id"],
                    "node_type": ch["node_type"],
                    "parent_id": ch["parent_id"],
                    "country": ch["country"],
                    "children": build_children(ch["node_id"]),
                }
            )
        return res

    tree_children = build_children(org_id)
    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": root["node_type"],
        "descendant_ids": descendants,
        "children": tree_children,
    }


def update_store_status(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    event_id = payload.get("event_id")
    status = payload["status"]
    reason = payload.get("reason")
    effective_from = payload["effective_from"]
    recorded_at = payload.get("recorded_at") or effective_from

    if event_id:
        existing = conn.execute(
            "SELECT store_id, status FROM store_statuses WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing:
            return 200, {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}

    conn.execute(
        """
        INSERT INTO store_statuses (event_id, store_id, status, reason, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, effective_from, recorded_at),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def get_store_status(conn: sqlite3.Connection, store_id: str, at: str | None = None) -> str:
    rows = conn.execute(
        "SELECT status, effective_from, recorded_at, id FROM store_statuses WHERE store_id = ? "
        "ORDER BY effective_from ASC, recorded_at ASC, id ASC",
        (store_id,),
    ).fetchall()
    at_dt = parse_iso(at)
    status = "ACTIVE"
    for r in rows:
        eff_dt = parse_iso(r["effective_from"])
        if at_dt and eff_dt and eff_dt > at_dt:
            continue
        status = r["status"]
    return status


def upsert_rider(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    rider_id = payload["rider_id"]
    agent_id = payload["agent_id"]
    country = payload["country"]
    tier = payload.get("tier") or "STANDARD"
    effective_from = payload["effective_from"]
    recorded_at = payload.get("recorded_at") or effective_from

    conn.execute(
        """
        INSERT INTO riders (rider_id, agent_id, country, tier, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (rider_id, agent_id, country, tier, effective_from, recorded_at),
    )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def get_rider_info(conn: sqlite3.Connection, rider_id: str | None, at: str | None = None) -> dict:
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "tier": "STANDARD"}
    rows = conn.execute(
        "SELECT rider_id, agent_id, country, tier, effective_from, recorded_at, id FROM riders "
        "WHERE rider_id = ? ORDER BY effective_from ASC, recorded_at ASC, id ASC",
        (rider_id,),
    ).fetchall()
    at_dt = parse_iso(at)
    info = {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD"}
    for r in rows:
        eff_dt = parse_iso(r["effective_from"])
        if at_dt and eff_dt and eff_dt > at_dt:
            continue
        info = {"rider_id": r["rider_id"], "agent_id": r["agent_id"], "tier": r["tier"]}
    return info
