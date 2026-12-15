# -*- coding: utf-8 -*-
"""组织架构、门店状态、骑手档案与数据可见性（ACL）。

可见性规则：上级可看下级及自身；同级互看、下级查上级、跨分支一律 403。
骑手挂在区域代理名下，视为代理的子级叶子实体。
"""
from __future__ import annotations

import json
import sqlite3

from db import get_actor_id
from timeutil import parse_ts

_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}
PLATFORM_ENTITY = "PLATFORM"


class ForbiddenError(Exception):
    pass


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    def __init__(self, message: str, payload: dict | None = None) -> None:
        super().__init__(message)
        self.payload = payload or {}


# ---------------------------------------------------------------- 组织节点

def upsert_org(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    change_id = payload.get("change_id")
    node_id = payload.get("node_id")
    node_type = (payload.get("node_type") or "").upper()
    if not change_id or not node_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "change_id/node_id 必填"}
    if node_type not in _NODE_TYPES:
        return 400, {"ok": False, "error": "INVALID_NODE_TYPE", "node_type": node_type}
    parent_id = payload.get("parent_id")
    effective_from = payload.get("effective_from") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or effective_from
    if not effective_from or not recorded_at:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "effective_from/recorded_at 必填"}

    existing = conn.execute(
        "SELECT * FROM org_changes WHERE change_id = ?", (change_id,)
    ).fetchone()
    if existing is None:
        conn.execute(
            """INSERT INTO org_changes
               (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                change_id, node_id, node_type, parent_id, payload.get("country"),
                effective_from, recorded_at, json.dumps(payload.get("metadata") or {}),
            ),
        )
    else:
        node_id = existing["node_id"]
        node_type = existing["node_type"]
        parent_id = existing["parent_id"]
        effective_from = existing["effective_from"]
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from,
    }


def _latest_change(row_iter) -> sqlite3.Row | None:
    """取系统最新知晓的版本（rowid 最大即最后到达）。"""
    rows = list(row_iter)
    if not rows:
        return None
    return max(rows, key=lambda r: r["rid"])


def current_org(conn: sqlite3.Connection, node_id: str, as_of: str | None = None) -> sqlite3.Row | None:
    if as_of:
        rows = conn.execute(
            "SELECT rowid AS rid, * FROM org_changes WHERE node_id = ? AND recorded_at <= ?",
            (node_id, as_of),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT rowid AS rid, * FROM org_changes WHERE node_id = ?", (node_id,)
        ).fetchall()
    return _latest_change(rows)


def org_at(conn: sqlite3.Connection, node_id: str, business_time: str | None) -> sqlite3.Row | None:
    """业务发生时点生效的版本：effective_from <= t 中最大者（并列取最后到达）。"""
    rows = conn.execute(
        "SELECT rowid AS rid, * FROM org_changes WHERE node_id = ?", (node_id,)
    ).fetchall()
    if not rows:
        return None
    if business_time:
        bt = parse_ts(business_time)
        eligible = [r for r in rows if parse_ts(r["effective_from"]) <= bt]
        if eligible:
            return max(eligible, key=lambda r: (parse_ts(r["effective_from"]), r["rid"]))
    return _latest_change(rows)


def ancestors_of(conn: sqlite3.Connection, node_id: str, as_of: str | None = None) -> set[str]:
    """沿父链向上的全部祖先节点 id（不含自身），防环截断。"""
    seen: set[str] = set()
    current = node_id
    for _ in range(16):
        row = current_org(conn, current, as_of)
        if row is None or not row["parent_id"]:
            break
        parent = row["parent_id"]
        if parent in seen or parent == current:
            break
        seen.add(parent)
        current = parent
    return seen


def descendant_ids(conn: sqlite3.Connection, org_id: str, as_of: str | None = None) -> dict[str, sqlite3.Row]:
    """以 org_id 为根的子树全部后代（当前最新版本视图）。"""
    if as_of:
        rows = conn.execute(
            "SELECT rowid AS rid, * FROM org_changes WHERE recorded_at <= ?", (as_of,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT rowid AS rid, * FROM org_changes").fetchall()
    latest: dict[str, sqlite3.Row] = {}
    for r in rows:
        nid = r["node_id"]
        if nid not in latest or r["rid"] > latest[nid]["rid"]:
            latest[nid] = r
    result: dict[str, sqlite3.Row] = {}
    frontier = [org_id]
    while frontier:
        parent = frontier.pop()
        for nid, row in latest.items():
            if row["parent_id"] == parent and nid not in result and nid != org_id:
                result[nid] = row
                frontier.append(nid)
    return result


def get_org_tree(conn: sqlite3.Connection, org_id: str, query: dict) -> tuple[int, dict]:
    as_of = query.get("as_of") or None
    actor = get_actor_id()
    node = current_org(conn, org_id, as_of)
    if node is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "org_id": org_id}
    if not can_view_node(conn, actor, org_id, as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    subs = descendant_ids(conn, org_id, as_of)

    def build(nid: str) -> dict:
        row = node if nid == org_id else subs[nid]
        children = [build(cid) for cid, crow in sorted(subs.items()) if crow["parent_id"] == nid]
        return {
            "node_id": nid,
            "node_type": row["node_type"],
            "parent_id": row["parent_id"],
            "country": row["country"],
            "children": children,
        }

    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": node["node_type"],
        "descendant_ids": sorted(subs.keys()),
        "children": build(org_id)["children"],
    }


# ---------------------------------------------------------------- 门店状态

def update_store_status(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    event_id = payload.get("event_id")
    status = (payload.get("status") or "").upper()
    if status not in _STORE_STATUSES:
        return 400, {"ok": False, "error": "INVALID_STATUS", "status": status}
    if not event_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "event_id 必填"}
    if current_org(conn, store_id) is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "store_id": store_id}

    existing = conn.execute(
        "SELECT * FROM store_status_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "store_id": store_id, "status": existing["status"], "duplicate": True}

    effective_from = payload.get("effective_from") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or effective_from
    conn.execute(
        """INSERT INTO store_status_events (event_id, store_id, status, reason, effective_from, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (event_id, store_id, status, payload.get("reason"), effective_from, recorded_at),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def current_store_status(conn: sqlite3.Connection, store_id: str) -> str:
    row = conn.execute(
        "SELECT status FROM store_status_events WHERE store_id = ? ORDER BY rowid DESC LIMIT 1",
        (store_id,),
    ).fetchone()
    return row["status"] if row else "ACTIVE"


# ---------------------------------------------------------------- 骑手档案

def upsert_rider(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    rider_id = payload.get("rider_id")
    tier = (payload.get("tier") or "STANDARD").upper()
    if not rider_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "rider_id 必填"}
    if tier not in _RIDER_TIERS:
        return 400, {"ok": False, "error": "INVALID_TIER", "tier": tier}
    effective_from = payload.get("effective_from") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or effective_from
    conn.execute(
        """INSERT INTO rider_profiles (rider_id, agent_id, country, tier, effective_from, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (rider_id, payload.get("agent_id"), payload.get("country"), tier, effective_from, recorded_at),
    )
    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "agent_id": payload.get("agent_id"),
        "tier": tier,
    }


def current_rider(conn: sqlite3.Connection, rider_id: str | None) -> sqlite3.Row | None:
    if not rider_id:
        return None
    return conn.execute(
        "SELECT * FROM rider_profiles WHERE rider_id = ? ORDER BY rowid DESC LIMIT 1",
        (rider_id,),
    ).fetchone()


def rider_tier(conn: sqlite3.Connection, rider_id: str | None) -> str:
    row = current_rider(conn, rider_id)
    return row["tier"] if row else "STANDARD"


# ---------------------------------------------------------------- 可见性 ACL

def _actor_is_hq(conn: sqlite3.Connection, actor: str) -> bool:
    if actor == "HQ":
        return True
    node = current_org(conn, actor)
    return bool(node is not None and node["node_type"] == "HQ")


def can_view_node(conn: sqlite3.Connection, actor: str, target_id: str, as_of: str | None = None) -> bool:
    if not actor:
        actor = "HQ"
    if _actor_is_hq(conn, actor):
        return True
    if actor == target_id:
        return True
    rider = current_rider(conn, actor)
    if rider is not None:
        # 骑手是叶子实体，只能看自己
        return False
    return actor in ancestors_of(conn, target_id, as_of)


def can_view_account(conn: sqlite3.Connection, actor: str, entity_id: str) -> bool:
    if entity_id == PLATFORM_ENTITY:
        return _actor_is_hq(conn, actor)
    rider = current_rider(conn, entity_id)
    if rider is not None:
        if actor == entity_id:
            return True
        agent_id = rider["agent_id"]
        if not agent_id:
            return _actor_is_hq(conn, actor)
        return can_view_node(conn, actor, agent_id)
    return can_view_node(conn, actor, entity_id)


def can_view_order(conn: sqlite3.Connection, actor: str, order: sqlite3.Row) -> bool:
    if _actor_is_hq(conn, actor):
        return True
    if actor in {order["store_id"], order["rider_id"], order["merchant_id"], order["agent_id"]}:
        return True
    merchant_id = order["merchant_id"]
    if merchant_id and actor in ancestors_of(conn, merchant_id):
        return True
    if merchant_id and current_org(conn, merchant_id) is not None:
        store_ancestors = ancestors_of(conn, order["store_id"])
        if actor in store_ancestors:
            return True
    return False
