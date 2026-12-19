# -*- coding: utf-8 -*-
"""组织架构数据访问与「上级看下级、同级互看、下级/跨分支拦截」的权限裁定。

权限模型（数据域隔离）：
- 自身：允许；
- 上级（actor 是目标节点的祖先，含 HQ）：允许；
- 同级（同父兄弟）：允许（业务上需要横向对账）；
- 下级查上级、跨分支：一律 403。
"""
from __future__ import annotations

import json
import sqlite3

from timeutil import to_iso

NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
_LEVEL = {"HQ": 0, "AGENT": 1, "MERCHANT": 2, "STORE": 3}


class PermissionError_(Exception):
    """越权访问（对应 HTTP 403）。"""


def _as_of_value(as_of: str | None) -> str:
    return as_of or "9999-12-31T23:59:59Z"


def fetch_node(conn: sqlite3.Connection, node_id: str, as_of: str | None = None) -> sqlite3.Row | None:
    """取某节点在 as_of 业务时间点的最新生效版本。"""
    return conn.execute(
        "SELECT * FROM org_nodes WHERE node_id = ? AND effective_from <= ? "
        "ORDER BY effective_from DESC, recorded_at DESC LIMIT 1",
        (node_id, _as_of_value(as_of)),
    ).fetchone()


def all_nodes(conn: sqlite3.Connection, as_of: str | None = None) -> dict[str, sqlite3.Row]:
    """取 as_of 时点整棵组织树（每节点取最新生效版本）。"""
    rows = conn.execute(
        "SELECT * FROM org_nodes WHERE effective_from <= ? ORDER BY effective_from ASC",
        (_as_of_value(as_of),),
    ).fetchall()
    out: dict[str, sqlite3.Row] = {}
    for row in rows:
        out[str(row["node_id"])] = row  # 后出现的生效版本覆盖前者
    return out


def lineage(conn: sqlite3.Connection, node_id: str, as_of: str | None = None) -> list[str]:
    """自 node_id 向上直到根的节点链（含自身）。"""
    chain: list[str] = []
    seen: set[str] = set()
    current: str | None = node_id
    while current and current not in seen:
        row = fetch_node(conn, current, as_of)
        if row is None:
            break
        seen.add(current)
        chain.append(current)
        current = row["parent_id"]
    return chain


def descendants(conn: sqlite3.Connection, node_id: str, as_of: str | None = None) -> list[str]:
    nodes = all_nodes(conn, as_of)
    children: dict[str, list[str]] = {}
    for nid, row in nodes.items():
        children.setdefault(str(row["parent_id"] or ""), []).append(nid)
    out: list[str] = []
    stack = [node_id]
    seen = {node_id}
    while stack:
        cur = stack.pop()
        for child in children.get(cur, []):
            if child in seen:
                continue
            seen.add(child)
            out.append(child)
            stack.append(child)
    return out


def build_subtree(conn: sqlite3.Connection, node_id: str, as_of: str | None = None) -> list[dict]:
    nodes = all_nodes(conn, as_of)
    children: dict[str, list[str]] = {}
    for nid, row in nodes.items():
        children.setdefault(str(row["parent_id"] or ""), []).append(nid)
    for bucket in children.values():
        bucket.sort()

    def walk(nid: str, depth: int) -> list[dict]:
        if depth > 16:  # 防御脏数据造成的环
            return []
        return [
            {
                "node_id": child,
                "node_type": str(nodes[child]["node_type"]),
                "parent_id": nodes[child]["parent_id"],
                "country": nodes[child]["country"],
                "children": walk(child, depth + 1),
            }
            for child in children.get(nid, [])
        ]

    return walk(node_id, 0)


def entity_owner_node(conn: sqlite3.Connection, entity_id: str, as_of: str | None = None) -> str | None:
    """把任意实体（门店/商家/代理/骑手）映射为其所属组织节点，用于账户权限判定。"""
    row = fetch_node(conn, entity_id, as_of)
    if row is not None:
        return entity_id
    rider = conn.execute(
        "SELECT agent_id FROM riders WHERE rider_id = ? ORDER BY effective_from DESC LIMIT 1",
        (entity_id,),
    ).fetchone()
    if rider is not None:
        return str(rider["agent_id"])
    return None


def can_view(conn: sqlite3.Connection, actor: str | None, owner_node: str | None, as_of: str | None = None) -> bool:
    """裁定 actor 是否有权查看 owner_node 的数据域。"""
    if not actor:
        actor = "HQ"
    if owner_node is None:
        # 无主实体（如平台自营账户）：仅 HQ 可看
        return _is_hq(conn, actor, as_of)
    actor_node = entity_owner_node(conn, actor, as_of) or actor
    if actor_node == owner_node:
        return True
    actor_row = fetch_node(conn, actor_node, as_of)
    if actor_row is not None and str(actor_row["node_type"]) == "HQ":
        return True
    # 上级看下级：actor 出现在 owner 的祖先链上
    if actor_node in lineage(conn, owner_node, as_of)[1:]:
        return True
    # 同级互看
    actor_lineage = lineage(conn, actor_node, as_of)
    owner_lineage = lineage(conn, owner_node, as_of)
    if len(actor_lineage) >= 2 and len(owner_lineage) >= 2 and actor_lineage[1] == owner_lineage[1]:
        return True
    return False


def _is_hq(conn: sqlite3.Connection, actor: str, as_of: str | None = None) -> bool:
    if actor == "HQ":
        return True
    row = fetch_node(conn, actor, as_of)
    return row is not None and str(row["node_type"]) == "HQ"


def can_view_strict(
    conn: sqlite3.Connection, actor: str | None, owner_node: str | None, as_of: str | None = None
) -> bool:
    """严格上下级隔离（仅祖先或自身可见），用于财务报表类接口。"""
    if not actor:
        actor = "HQ"
    if owner_node is None:
        return _is_hq(conn, actor, as_of)
    actor_node = entity_owner_node(conn, actor, as_of) or actor
    if actor_node == owner_node:
        return True
    if _is_hq(conn, actor_node, as_of):
        return True
    return actor_node in lineage(conn, owner_node, as_of)[1:]


def require_view(conn: sqlite3.Connection, actor: str | None, owner_node: str | None, as_of: str | None = None) -> None:
    if not can_view(conn, actor, owner_node, as_of):
        raise PermissionError_("FORBIDDEN")


def org_tree_response(conn: sqlite3.Connection, org_id: str, actor: str | None, as_of: str | None) -> tuple[int, dict]:
    node = fetch_node(conn, org_id, as_of)
    if node is None:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND", "org_id": org_id}
    if not can_view(conn, actor, org_id, as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": str(node["node_type"]),
        "descendant_ids": descendants(conn, org_id, as_of),
        "children": build_subtree(conn, org_id, as_of),
    }


def upsert_node(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    node_id = payload.get("node_id")
    node_type = payload.get("node_type")
    if not node_id or node_type not in NODE_TYPES:
        return 400, {"ok": False, "error": "INVALID_ORG_NODE"}
    parent_id = payload.get("parent_id")
    if node_type != "HQ" and not parent_id:
        return 400, {"ok": False, "error": "PARENT_REQUIRED"}
    if parent_id:
        parent = fetch_node(conn, parent_id)
        if parent is None:
            return 404, {"ok": False, "error": "PARENT_NOT_FOUND", "parent_id": parent_id}
        if _LEVEL.get(str(parent["node_type"]), 9) >= _LEVEL.get(node_type, 9):
            return 400, {"ok": False, "error": "INVALID_ORG_HIERARCHY"}
    effective_from = payload.get("effective_from") or payload.get("recorded_at")
    if not effective_from:
        return 400, {"ok": False, "error": "EFFECTIVE_FROM_REQUIRED"}
    recorded_at = payload.get("recorded_at") or effective_from
    metadata = payload.get("metadata") or {}
    conn.execute(
        "INSERT INTO org_nodes(node_id, node_type, parent_id, country, metadata_json, change_id, "
        "effective_from, recorded_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(node_id, effective_from) DO UPDATE SET "
        "node_type=excluded.node_type, parent_id=excluded.parent_id, country=excluded.country, "
        "metadata_json=excluded.metadata_json, change_id=excluded.change_id, "
        "recorded_at=excluded.recorded_at",
        (
            node_id,
            node_type,
            parent_id,
            payload.get("country"),
            json.dumps(metadata, ensure_ascii=False),
            payload.get("change_id"),
            effective_from,
            recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from,
    }


def store_status_at(conn: sqlite3.Connection, store_id: str, at: str | None) -> str:
    row = conn.execute(
        "SELECT status FROM store_status_events WHERE store_id = ? AND effective_from <= ? "
        "ORDER BY effective_from DESC, seq DESC LIMIT 1",
        (store_id, _as_of_value(at)),
    ).fetchone()
    return str(row["status"]) if row else "ACTIVE"


def update_store_status(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    status = payload.get("status")
    if status not in ("ACTIVE", "PAUSED", "CLOSED"):
        return 400, {"ok": False, "error": "INVALID_STATUS"}
    if fetch_node(conn, store_id) is None:
        return 404, {"ok": False, "error": "STORE_NOT_FOUND", "store_id": store_id}
    effective_from = payload.get("effective_from") or payload.get("recorded_at")
    if not effective_from:
        return 400, {"ok": False, "error": "EFFECTIVE_FROM_REQUIRED"}
    conn.execute(
        "INSERT INTO store_status_events(store_id, event_id, status, reason, effective_from, recorded_at) "
        "VALUES(?,?,?,?,?,?)",
        (
            store_id,
            payload.get("event_id"),
            status,
            payload.get("reason"),
            effective_from,
            payload.get("recorded_at") or effective_from,
        ),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def rider_profile_at(conn: sqlite3.Connection, rider_id: str | None, at: str | None) -> dict:
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "tier": "STANDARD", "country": None}
    row = conn.execute(
        "SELECT * FROM riders WHERE rider_id = ? AND effective_from <= ? "
        "ORDER BY effective_from DESC LIMIT 1",
        (rider_id, _as_of_value(at)),
    ).fetchone()
    if row is None:
        return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD", "country": None}
    return {
        "rider_id": rider_id,
        "agent_id": str(row["agent_id"]),
        "tier": str(row["tier"]),
        "country": row["country"],
    }


def upsert_rider(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    rider_id = payload.get("rider_id")
    agent_id = payload.get("agent_id")
    tier = payload.get("tier") or "STANDARD"
    if not rider_id or not agent_id:
        return 400, {"ok": False, "error": "INVALID_RIDER"}
    if tier not in ("STANDARD", "GOLD", "NEWBIE"):
        return 400, {"ok": False, "error": "INVALID_TIER"}
    if fetch_node(conn, agent_id) is None:
        return 404, {"ok": False, "error": "AGENT_NOT_FOUND", "agent_id": agent_id}
    effective_from = payload.get("effective_from") or payload.get("recorded_at")
    if not effective_from:
        return 400, {"ok": False, "error": "EFFECTIVE_FROM_REQUIRED"}
    conn.execute(
        "INSERT INTO riders(rider_id, agent_id, country, tier, effective_from, recorded_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(rider_id, effective_from) DO UPDATE SET "
        "agent_id=excluded.agent_id, country=excluded.country, tier=excluded.tier, "
        "recorded_at=excluded.recorded_at",
        (
            rider_id,
            agent_id,
            payload.get("country"),
            tier,
            effective_from,
            payload.get("recorded_at") or effective_from,
        ),
    )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
