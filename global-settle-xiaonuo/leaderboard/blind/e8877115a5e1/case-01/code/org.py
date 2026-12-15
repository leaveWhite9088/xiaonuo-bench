# -*- coding: utf-8 -*-
"""组织树、门店营业状态与骑手档案仓储（双时间线：effective_from / recorded_at）。

所有"当前值"解析都遵循同一条规则：在满足
  effective_from <= 业务时点  且  recorded_at <= 知晓时点
的记录里，取 (effective_from, recorded_at, id) 最大的一条。
单参数 as_of 查询时同时充当两个时点。
"""
from __future__ import annotations

import json
from typing import Any

from errors import bad_request

NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
STORE_STATUSES = ("ACTIVE", "PAUSED", "CLOSED")
RIDER_TIERS = ("STANDARD", "GOLD", "NEWBIE")
DEFAULT_STORE_STATUS = "ACTIVE"
DEFAULT_RIDER_TIER = "STANDARD"
_MAX_DEPTH = 24


def _latest(conn, table: str, key_col: str, key: str,
            effective_at: str | None, knowledge_at: str | None):
    sql = f"SELECT * FROM {table} WHERE {key_col} = ?"
    params: list[Any] = [key]
    if effective_at:
        sql += " AND effective_from <= ?"
        params.append(effective_at)
    if knowledge_at:
        sql += " AND recorded_at <= ?"
        params.append(knowledge_at)
    sql += " ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


# ---------------------------------------------------------------- 组织节点
def upsert_node(conn, payload: dict) -> dict:
    node_id = (payload.get("node_id") or "").strip()
    if not node_id:
        raise bad_request("node_id 缺失")
    node_type = (payload.get("node_type") or "").strip().upper()
    if node_type not in NODE_TYPES:
        raise bad_request(f"node_type 非法: {node_type!r}")
    parent_id = payload.get("parent_id")
    parent_id = parent_id.strip() if isinstance(parent_id, str) and parent_id.strip() else None
    conn.execute(
        """INSERT OR REPLACE INTO org_nodes
           (node_id, node_type, parent_id, country, effective_from, recorded_at, metadata, change_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            node_id,
            node_type,
            parent_id,
            (payload.get("country") or "").upper() or None,
            payload["_effective_from"],
            payload["_recorded_at"],
            json.dumps(payload.get("metadata") or {}, ensure_ascii=False),
            payload.get("change_id"),
        ),
    )
    return {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": payload["_effective_from"],
    }


def resolve_node(conn, node_id: str, effective_at: str | None = None, knowledge_at: str | None = None):
    return _latest(conn, "org_nodes", "node_id", node_id, effective_at, knowledge_at)


def parent_chain(conn, node_id: str, effective_at: str | None = None,
                 knowledge_at: str | None = None) -> list[str] | None:
    """返回 [自身, 上级, ..., 根]；起点节点不存在时返回 None。"""
    chain: list[str] = []
    seen: set[str] = set()
    cur: str | None = node_id
    while cur and cur not in seen and len(chain) < _MAX_DEPTH:
        row = resolve_node(conn, cur, effective_at, knowledge_at)
        if row is None:
            break
        chain.append(row["node_id"])
        seen.add(cur)
        cur = row["parent_id"]
    return chain or None


def visible_nodes(conn, as_of: str | None = None) -> dict[str, Any]:
    """返回 as_of 时点可见的组织节点快照（node_id -> row）。"""
    sql = "SELECT * FROM org_nodes"
    params: list[Any] = []
    if as_of:
        sql += " WHERE effective_from <= ? AND recorded_at <= ?"
        params.extend([as_of, as_of])
    sql += " ORDER BY effective_from ASC, recorded_at ASC, id ASC"
    latest: dict[str, Any] = {}
    for row in conn.execute(sql, params).fetchall():
        latest[row["node_id"]] = row
    return latest


def build_tree(conn, org_id: str, as_of: str | None = None) -> dict | None:
    nodes = visible_nodes(conn, as_of)
    root = nodes.get(org_id)
    if root is None:
        return None
    children_map: dict[str, list[Any]] = {}
    for row in nodes.values():
        pid = row["parent_id"]
        if pid and pid in nodes:
            children_map.setdefault(pid, []).append(row)

    descendants: list[str] = []
    visited: set[str] = {org_id}

    def walk(node_id: str) -> list[dict]:
        kids = sorted(children_map.get(node_id, []), key=lambda r: r["node_id"])
        out = []
        for kid in kids:
            kid_id = kid["node_id"]
            if kid_id in visited:
                continue
            visited.add(kid_id)
            descendants.append(kid_id)
            out.append({
                "node_id": kid_id,
                "node_type": kid["node_type"],
                "parent_id": kid["parent_id"],
                "country": kid["country"],
                "children": walk(kid_id),
            })
        return out

    children = walk(org_id)
    return {
        "ok": True,
        "org_id": org_id,
        "node_type": root["node_type"],
        "descendant_ids": descendants,
        "children": children,
    }


# ---------------------------------------------------------------- 门店状态
def record_store_status(conn, store_id: str, payload: dict) -> dict:
    status = (payload.get("status") or "").strip().upper()
    if status not in STORE_STATUSES:
        raise bad_request(f"status 非法: {status!r}")
    event_id = payload.get("event_id")
    if event_id:
        dup = conn.execute(
            "SELECT status FROM store_status_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if dup is not None:
            return {"ok": True, "store_id": store_id, "status": status}
    conn.execute(
        """INSERT INTO store_status_events
           (store_id, event_id, status, reason, effective_from, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            store_id,
            event_id,
            status,
            payload.get("reason"),
            payload["_effective_from"],
            payload["_recorded_at"],
        ),
    )
    return {"ok": True, "store_id": store_id, "status": status}


def resolve_store_status(conn, store_id: str, effective_at: str | None = None,
                         knowledge_at: str | None = None) -> str:
    row = _latest(conn, "store_status_events", "store_id", store_id, effective_at, knowledge_at)
    return row["status"] if row is not None else DEFAULT_STORE_STATUS


# ---------------------------------------------------------------- 骑手档案
def upsert_rider(conn, payload: dict) -> dict:
    rider_id = (payload.get("rider_id") or "").strip()
    if not rider_id:
        raise bad_request("rider_id 缺失")
    tier = (payload.get("tier") or DEFAULT_RIDER_TIER).strip().upper()
    if tier not in RIDER_TIERS:
        raise bad_request(f"tier 非法: {tier!r}")
    agent_id = payload.get("agent_id")
    agent_id = agent_id.strip() if isinstance(agent_id, str) and agent_id.strip() else None
    conn.execute(
        """INSERT OR REPLACE INTO riders (rider_id, agent_id, country, tier, effective_from, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            rider_id,
            agent_id,
            (payload.get("country") or "").upper() or None,
            tier,
            payload["_effective_from"],
            payload["_recorded_at"],
        ),
    )
    return {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def resolve_rider(conn, rider_id: str, effective_at: str | None = None,
                  knowledge_at: str | None = None):
    return _latest(conn, "riders", "rider_id", rider_id, effective_at, knowledge_at)


def rider_tier(conn, rider_id: str | None, effective_at: str | None = None,
               knowledge_at: str | None = None) -> str:
    if not rider_id:
        return DEFAULT_RIDER_TIER
    row = resolve_rider(conn, rider_id, effective_at, knowledge_at)
    return row["tier"] if row is not None else DEFAULT_RIDER_TIER


# ---------------------------------------------------------------- 可见性
def visibility_chain(conn, entity_id: str, as_of: str | None = None) -> set[str] | None:
    """有权查看 entity_id 的身份集合：自身 + 全部上级；骑手按其所属代理继续向上。

    实体既不是组织节点也不是骑手时返回 None（调用方据此判定 404）。
    """
    chain = parent_chain(conn, entity_id, as_of, as_of)
    if chain:
        return set(chain)
    rider = resolve_rider(conn, entity_id, as_of, as_of)
    if rider is None:
        return None
    allowed = {entity_id}
    if rider["agent_id"]:
        agent_chain = parent_chain(conn, rider["agent_id"], as_of, as_of)
        if agent_chain:
            allowed.update(agent_chain)
    return allowed
