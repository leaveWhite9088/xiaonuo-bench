# -*- coding: utf-8 -*-
"""组织架构树（四层模型）、双时间线归属解析、门店营业状态、骑手档案及 RBAC 鉴权服务。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from db import check_any_stage_fault
from errors import ApiError
from utils import iso_epoch_ms, normalize_iso

VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
EXPECTED_PARENT_TYPE = {
    "HQ": None,
    "AGENT": "HQ",
    "MERCHANT": "AGENT",
    "STORE": "MERCHANT",
}
VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}


def _refresh_materialized_org_node(conn: sqlite3.Connection, node_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT node_id, node_type, parent_id, country, effective_from, effective_ms,
               recorded_at, recorded_ms, metadata_json
        FROM org_changes
        WHERE node_id = ?
        ORDER BY effective_ms DESC, recorded_ms DESC, seq DESC
        LIMIT 1
        """,
        (node_id,),
    ).fetchone()
    conn.execute(
        """
        INSERT INTO org_nodes (
            node_id, node_type, parent_id, country, effective_from, effective_ms,
            recorded_at, recorded_ms, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(node_id) DO UPDATE SET
            node_type = excluded.node_type,
            parent_id = excluded.parent_id,
            country = excluded.country,
            effective_from = excluded.effective_from,
            effective_ms = excluded.effective_ms,
            recorded_at = excluded.recorded_at,
            recorded_ms = excluded.recorded_ms,
            metadata_json = excluded.metadata_json
        """,
        (
            row["node_id"],
            row["node_type"],
            row["parent_id"],
            row["country"],
            row["effective_from"],
            row["effective_ms"],
            row["recorded_at"],
            row["recorded_ms"],
            row["metadata_json"],
        ),
    )
    return dict(row)


def upsert_org(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    change_id = str(payload.get("change_id") or "").strip()
    node_id = str(payload.get("node_id") or "").strip()
    node_type = str(payload.get("node_type") or "").strip().upper()
    parent_id = payload.get("parent_id")
    parent_id = str(parent_id).strip() if parent_id is not None and str(parent_id).strip() else None
    country = str(payload.get("country") or "").strip().upper()

    if not change_id or not node_id or not country:
        raise ApiError(400, "INVALID_PAYLOAD", "change_id、node_id、country 不能为空")
    if node_type not in VALID_NODE_TYPES:
        raise ApiError(400, "INVALID_NODE_TYPE", f"非法组织节点类型: {node_type}")

    if node_type == "HQ":
        if parent_id is not None:
            raise ApiError(400, "INVALID_PARENT", "HQ 节点不能设置 parent_id")
    else:
        if parent_id is None:
            raise ApiError(400, "INVALID_PARENT", f"{node_type} 节点必须指定 parent_id")
        if parent_id == node_id:
            raise ApiError(400, "INVALID_PARENT", "节点不能将自身设为上级")

    existing = conn.execute(
        "SELECT node_id, node_type, parent_id, effective_from FROM org_changes WHERE change_id = ?",
        (change_id,),
    ).fetchone()
    if existing is not None:
        return {
            "ok": True,
            "node_id": existing["node_id"],
            "node_type": existing["node_type"],
            "parent_id": existing["parent_id"],
            "effective_from": existing["effective_from"],
            "duplicate": True,
        }

    if parent_id is not None:
        parent_row = conn.execute(
            "SELECT node_type FROM org_nodes WHERE node_id = ?",
            (parent_id,),
        ).fetchone()
        expected_ptype = EXPECTED_PARENT_TYPE[node_type]
        if parent_row is not None and parent_row["node_type"] != expected_ptype:
            raise ApiError(
                400,
                "INVALID_HIERARCHY",
                f"{node_type} 的父节点必须为 {expected_ptype}，实际为 {parent_row['node_type']}",
            )

    eff_raw = payload.get("effective_from") or payload.get("recorded_at") or "1970-01-01T00:00:00Z"
    rec_raw = payload.get("recorded_at") or eff_raw
    eff_iso = normalize_iso(eff_raw, "effective_from")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    eff_ms = iso_epoch_ms(eff_iso, "effective_from")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    meta_json = json.dumps(payload.get("metadata") or {}, ensure_ascii=False)

    conn.execute(
        """
        INSERT INTO org_changes (
            change_id, node_id, node_type, parent_id, country,
            effective_from, effective_ms, recorded_at, recorded_ms, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (change_id, node_id, node_type, parent_id, country, eff_iso, eff_ms, rec_iso, rec_ms, meta_json),
    )
    _refresh_materialized_org_node(conn, node_id)
    check_any_stage_fault("ORG_UPSERT")

    return {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": eff_raw if isinstance(eff_raw, str) else eff_iso,
    }


def build_org_snapshot(
    conn: sqlite3.Connection,
    at_ms: int | None = None,
    as_of_ms: int | None = None,
) -> dict[str, dict[str, Any]]:
    if at_ms is None and as_of_ms is None:
        rows = conn.execute(
            "SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json FROM org_nodes"
        ).fetchall()
        return {r["node_id"]: dict(r) for r in rows}

    clauses = []
    params: list[Any] = []
    if at_ms is not None:
        clauses.append("effective_ms <= ?")
        params.append(at_ms)
    if as_of_ms is not None:
        clauses.append("recorded_ms <= ?")
        params.append(as_of_ms)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"""
        SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json
        FROM org_changes
        {where_sql}
        ORDER BY effective_ms DESC, recorded_ms DESC, seq DESC
        """,
        tuple(params),
    ).fetchall()
    snapshot: dict[str, dict[str, Any]] = {}
    for r in rows:
        nid = r["node_id"]
        if nid not in snapshot:
            snapshot[nid] = dict(r)
    return snapshot


def get_ancestors_chain(node_id: str, nodes: dict[str, dict[str, Any]]) -> list[str]:
    """返回从自身向上到根节点的 ID 列表 [node_id, parent_id, ..., root_id]，自动防环。"""
    chain: list[str] = []
    visited: set[str] = set()
    cur: str | None = node_id
    while cur and cur in nodes and cur not in visited:
        visited.add(cur)
        chain.append(cur)
        cur = nodes[cur]["parent_id"]
    return chain


def is_actor_hq(actor_id: str, nodes: dict[str, dict[str, Any]]) -> bool:
    if actor_id == "HQ":
        if "HQ" not in nodes or nodes["HQ"]["node_type"] == "HQ":
            return True
    if actor_id in nodes and nodes[actor_id]["node_type"] == "HQ":
        return True
    return False


def assert_org_access(actor_id: str, target_org_id: str, nodes: dict[str, dict[str, Any]]) -> None:
    if is_actor_hq(actor_id, nodes):
        if actor_id in nodes and target_org_id in nodes:
            chain = get_ancestors_chain(target_org_id, nodes)
            if actor_id in chain or actor_id == "HQ":
                return
        else:
            return
    if actor_id not in nodes:
        raise ApiError(403, "FORBIDDEN", f"无权限访问组织节点: {target_org_id}")
    chain = get_ancestors_chain(target_org_id, nodes)
    if actor_id not in chain:
        raise ApiError(403, "FORBIDDEN", f"越权访问组织节点: {target_org_id}")


def get_org_tree(
    conn: sqlite3.Connection,
    org_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    as_of_raw = query.get("as_of")
    at_raw = query.get("at")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None
    at_ms = iso_epoch_ms(at_raw, "at") if at_raw else as_of_ms

    nodes = build_org_snapshot(conn, at_ms=at_ms, as_of_ms=as_of_ms)
    if org_id not in nodes:
        raise ApiError(404, "ORG_NOT_FOUND", f"组织节点不存在: {org_id}")

    assert_org_access(actor_id, org_id, nodes)

    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for nd in nodes.values():
        pid = nd["parent_id"]
        if pid is not None:
            children_by_parent.setdefault(pid, []).append(nd)
    for pid in children_by_parent:
        children_by_parent[pid].sort(key=lambda x: x["node_id"])

    descendant_ids: list[str] = []

    def _build_subtree(curr_id: str, visited: set[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for child in children_by_parent.get(curr_id, []):
            cid = child["node_id"]
            if cid in visited:
                continue
            descendant_ids.append(cid)
            sub_children = _build_subtree(cid, visited | {cid})
            out.append(
                {
                    "node_id": cid,
                    "node_type": child["node_type"],
                    "parent_id": child["parent_id"],
                    "country": child["country"],
                    "children": sub_children,
                }
            )
        return out

    tree_children = _build_subtree(org_id, {org_id})
    root = nodes[org_id]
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
    at_ms: int | None = None,
    as_of_ms: int | None = None,
) -> tuple[str, str, str]:
    """解析门店在指定双时间点的 (country, merchant_id, agent_id)。"""
    nodes = build_org_snapshot(conn, at_ms=at_ms, as_of_ms=as_of_ms)
    if (store_id not in nodes) and as_of_ms is None and at_ms is not None:
        # 若业务发生时间早于初始建档时间且非历史快照查询，回退使用最新已注册组织快照检查门店是否存在
        nodes = build_org_snapshot(conn, at_ms=None, as_of_ms=None)
    if store_id not in nodes or nodes[store_id]["node_type"] != "STORE":
        raise ApiError(404, "STORE_NOT_FOUND", f"门店不存在或类型错误: {store_id}")
    store = nodes[store_id]
    merch_id = store["parent_id"]
    if not merch_id or merch_id not in nodes or nodes[merch_id]["node_type"] != "MERCHANT":
        raise ApiError(400, "INVALID_STORE_LINEAGE", f"门店缺少有效上级商家: {store_id}")
    agent_id = nodes[merch_id]["parent_id"]
    if not agent_id or agent_id not in nodes or nodes[agent_id]["node_type"] != "AGENT":
        raise ApiError(400, "INVALID_STORE_LINEAGE", f"商家缺少有效上级代理: {merch_id}")
    return store["country"], merch_id, agent_id


def update_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    event_id = str(payload.get("event_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    if not event_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 不能为空")
    if status not in VALID_STORE_STATUSES:
        raise ApiError(400, "INVALID_STATUS", f"非法门店营业状态: {status}")

    store_row = conn.execute(
        "SELECT node_type FROM org_nodes WHERE node_id = ?",
        (store_id,),
    ).fetchone()
    if store_row is None:
        raise ApiError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
    if store_row["node_type"] != "STORE":
        raise ApiError(400, "NOT_A_STORE", f"节点并非门店: {store_id}")

    dup = conn.execute(
        "SELECT status FROM store_status_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if dup is not None:
        return {"ok": True, "store_id": store_id, "status": dup["status"], "duplicate": True}

    eff_raw = payload.get("effective_from") or payload.get("recorded_at") or "1970-01-01T00:00:00Z"
    rec_raw = payload.get("recorded_at") or eff_raw
    eff_iso = normalize_iso(eff_raw, "effective_from")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    eff_ms = iso_epoch_ms(eff_iso, "effective_from")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    conn.execute(
        """
        INSERT INTO store_status_events (
            event_id, store_id, status, reason, effective_from, effective_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, eff_iso, eff_ms, rec_iso, rec_ms),
    )
    check_any_stage_fault("STORE_STATUS")
    return {"ok": True, "store_id": store_id, "status": status}


def get_store_status_at(
    conn: sqlite3.Connection,
    store_id: str,
    at_ms: int,
    as_of_ms: int | None = None,
) -> str:
    if as_of_ms is None:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_ms <= ?
            ORDER BY effective_ms DESC, recorded_ms DESC, seq DESC
            LIMIT 1
            """,
            (store_id, at_ms),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_ms <= ? AND recorded_ms <= ?
            ORDER BY effective_ms DESC, recorded_ms DESC, seq DESC
            LIMIT 1
            """,
            (store_id, at_ms, as_of_ms),
        ).fetchone()
    return row["status"] if row is not None else "ACTIVE"


def upsert_rider(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    rider_id = str(payload.get("rider_id") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    tier = str(payload.get("tier") or "").strip().upper()

    if not rider_id or not agent_id or not country:
        raise ApiError(400, "INVALID_PAYLOAD", "rider_id、agent_id、country 不能为空")
    if tier not in VALID_RIDER_TIERS:
        raise ApiError(400, "INVALID_RIDER_TIER", f"非法骑手档位: {tier}")

    eff_raw = payload.get("effective_from") or payload.get("recorded_at") or "1970-01-01T00:00:00Z"
    rec_raw = payload.get("recorded_at") or eff_raw
    eff_iso = normalize_iso(eff_raw, "effective_from")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    eff_ms = iso_epoch_ms(eff_iso, "effective_from")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    conn.execute(
        """
        INSERT INTO rider_changes (
            rider_id, agent_id, country, tier, effective_from, effective_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (rider_id, agent_id, country, tier, eff_iso, eff_ms, rec_iso, rec_ms),
    )

    latest = conn.execute(
        """
        SELECT rider_id, agent_id, country, tier, effective_from, effective_ms, recorded_at, recorded_ms
        FROM rider_changes
        WHERE rider_id = ?
        ORDER BY effective_ms DESC, recorded_ms DESC, seq DESC
        LIMIT 1
        """,
        (rider_id,),
    ).fetchone()
    conn.execute(
        """
        INSERT INTO riders (
            rider_id, agent_id, country, tier, effective_from, effective_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(rider_id) DO UPDATE SET
            agent_id = excluded.agent_id,
            country = excluded.country,
            tier = excluded.tier,
            effective_from = excluded.effective_from,
            effective_ms = excluded.effective_ms,
            recorded_at = excluded.recorded_at,
            recorded_ms = excluded.recorded_ms
        """,
        (
            latest["rider_id"],
            latest["agent_id"],
            latest["country"],
            latest["tier"],
            latest["effective_from"],
            latest["effective_ms"],
            latest["recorded_at"],
            latest["recorded_ms"],
        ),
    )
    check_any_stage_fault("RIDER_UPSERT")
    return {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def resolve_rider_at(
    conn: sqlite3.Connection,
    rider_id: str | None,
    at_ms: int | None = None,
    as_of_ms: int | None = None,
) -> dict[str, Any]:
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "tier": "STANDARD"}
    clauses = ["rider_id = ?"]
    params: list[Any] = [rider_id]
    if at_ms is not None:
        clauses.append("effective_ms <= ?")
        params.append(at_ms)
    if as_of_ms is not None:
        clauses.append("recorded_ms <= ?")
        params.append(as_of_ms)
    row = conn.execute(
        f"""
        SELECT rider_id, agent_id, country, tier
        FROM rider_changes
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_ms DESC, recorded_ms DESC, seq DESC
        LIMIT 1
        """,
        tuple(params),
    ).fetchone()
    if row is None:
        return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD"}
    return dict(row)


def assert_entity_balance_access(
    conn: sqlite3.Connection,
    actor_id: str,
    entity_id: str,
    as_of_ms: int | None = None,
) -> None:
    nodes = build_org_snapshot(conn, at_ms=as_of_ms, as_of_ms=as_of_ms)
    if is_actor_hq(actor_id, nodes):
        return
    if actor_id == entity_id:
        return
    if entity_id in nodes:
        assert_org_access(actor_id, entity_id, nodes)
        return
    # 检查是否为骑手账户（上级 AGENT 或 HQ 可查）
    rider = resolve_rider_at(conn, entity_id, at_ms=as_of_ms, as_of_ms=as_of_ms)
    rider_agent = rider.get("agent_id")
    if rider_agent and actor_id in nodes:
        assert_org_access(actor_id, rider_agent, nodes)
        return
    raise ApiError(403, "FORBIDDEN", f"越权查询账户余额: {entity_id}")


def assert_order_access(
    conn: sqlite3.Connection,
    actor_id: str,
    store_id: str,
    merchant_id_occ: str,
    agent_id_occ: str,
    as_of_ms: int | None = None,
) -> tuple[str, str]:
    """校验订单查询权限，并返回当前（或 as_of 时刻）门店所属的 (current_merchant_id, current_agent_id)。"""
    nodes = build_org_snapshot(conn, at_ms=as_of_ms, as_of_ms=as_of_ms)
    curr_merch = merchant_id_occ
    curr_agent = agent_id_occ
    if store_id in nodes:
        m_id = nodes[store_id].get("parent_id")
        if m_id and m_id in nodes:
            curr_merch = m_id
            a_id = nodes[m_id].get("parent_id")
            if a_id and a_id in nodes:
                curr_agent = a_id

    if is_actor_hq(actor_id, nodes):
        return curr_merch, curr_agent

    allowed_ids = {store_id, curr_merch, curr_agent, merchant_id_occ, agent_id_occ}
    if store_id in nodes:
        allowed_ids.update(get_ancestors_chain(store_id, nodes))

    if actor_id in allowed_ids and actor_id in nodes:
        return curr_merch, curr_agent

    raise ApiError(403, "FORBIDDEN", "越权查询订单账本")
