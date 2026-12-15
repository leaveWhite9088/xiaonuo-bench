# -*- coding: utf-8 -*-
"""四级组织树、双时间线归属解析、RBAC 越权拦截、门店状态与骑手分档服务。"""
from __future__ import annotations

import json
from typing import Any

from core.utils import BizError, parse_iso_ts
from db import TrackedConnection

VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
EXPECTED_PARENT_TYPE = {
    "AGENT": "HQ",
    "MERCHANT": "AGENT",
    "STORE": "MERCHANT",
}
VALID_STORE_STATUS = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}


def upsert_org(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    change_id = str(payload.get("change_id") or "").strip()
    node_id = str(payload.get("node_id") or "").strip()
    node_type = str(payload.get("node_type") or "").strip().upper()
    raw_parent = payload.get("parent_id")
    parent_id = str(raw_parent).strip() if raw_parent is not None and str(raw_parent).strip() else None
    country = str(payload.get("country") or "GLOBAL").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}

    if not change_id or not node_id:
        raise BizError(400, "INVALID_ORG", "change_id 与 node_id 不能为空")
    if node_type not in VALID_NODE_TYPES:
        raise BizError(400, "INVALID_NODE_TYPE", f"非法组织类型: {node_type}")
    if node_type == "HQ":
        parent_id = None
    else:
        if not parent_id or parent_id == node_id:
            raise BizError(400, "INVALID_PARENT", f"{node_type} 节点必须指定合法上级 parent_id")

    eff_ts = parse_iso_ts(effective_from, "effective_from")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT node_id, node_type, parent_id, effective_from FROM org_changes WHERE change_id = ?",
        (change_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "node_id": existing["node_id"],
            "node_type": existing["node_type"],
            "parent_id": existing["parent_id"],
            "effective_from": existing["effective_from"],
        }

    # 若父节点已注册，校验层级合法性并防环
    if parent_id is not None:
        parent_row = conn.execute(
            "SELECT node_type FROM org_changes WHERE node_id = ? ORDER BY effective_from_ts DESC, recorded_at_ts DESC, seq DESC LIMIT 1",
            (parent_id,),
        ).fetchone()
        if parent_row is not None:
            expected_ptype = EXPECTED_PARENT_TYPE[node_type]
            if parent_row["node_type"] != expected_ptype:
                raise BizError(
                    400,
                    "INVALID_HIERARCHY",
                    f"{node_type} 的父节点必须为 {expected_ptype}，实际为 {parent_row['node_type']}",
                )

    resp = {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from,
    }
    conn.execute(
        """
        INSERT INTO org_changes (
            change_id, node_id, node_type, parent_id, country,
            effective_from, effective_from_ts, recorded_at, recorded_at_ts, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            change_id,
            node_id,
            node_type,
            parent_id,
            country,
            effective_from,
            eff_ts,
            recorded_at,
            rec_ts,
            json.dumps(metadata, ensure_ascii=False),
        ),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('ORG_UPSERT', ?, ?, ?, ?)
        """,
        (change_id, node_id, json.dumps(resp, ensure_ascii=False), rec_ts),
    )
    return 200, resp


def resolve_org_snapshot(
    conn: TrackedConnection,
    valid_at_ts: int | None = None,
    as_of_ts: int | None = None,
) -> dict[str, dict[str, Any]]:
    """按有效时间与系统知晓时间解析全量组织树快照（单次索引扫描）。"""
    clauses: list[str] = []
    params: list[Any] = []
    if valid_at_ts is not None:
        clauses.append("effective_from_ts <= ?")
        params.append(valid_at_ts)
    if as_of_ts is not None:
        clauses.append("recorded_at_ts <= ?")
        params.append(as_of_ts)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT node_id, node_type, parent_id, country, effective_from, recorded_at
        FROM org_changes
        {where_sql}
        ORDER BY node_id ASC, effective_from_ts DESC, recorded_at_ts DESC, seq DESC
        """,
        tuple(params),
    ).fetchall()

    snapshot: dict[str, dict[str, Any]] = {}
    for r in rows:
        nid = r["node_id"]
        if nid not in snapshot:
            snapshot[nid] = {
                "node_id": nid,
                "node_type": r["node_type"],
                "parent_id": r["parent_id"],
                "country": r["country"],
                "effective_from": r["effective_from"],
                "recorded_at": r["recorded_at"],
            }
    return snapshot


def get_hq_id(orgs: dict[str, dict[str, Any]]) -> str:
    if "HQ" in orgs and orgs["HQ"]["node_type"] == "HQ":
        return "HQ"
    for nid, info in orgs.items():
        if info["node_type"] == "HQ":
            return nid
    return "HQ"


def can_actor_view_org(orgs: dict[str, dict[str, Any]], actor_id: str, target_org_id: str) -> bool:
    """严格上级向下级包含鉴权：HQ 或自身或上级返回 True，同级/下级/跨分支一律 False。"""
    if not actor_id:
        return True
    if actor_id == "HQ" and "HQ" not in orgs:
        return True
    if actor_id == target_org_id:
        return target_org_id in orgs or actor_id == "HQ"

    visited: set[str] = set()
    cur: str | None = target_org_id
    while cur and cur not in visited:
        visited.add(cur)
        if cur == actor_id:
            return True
        node = orgs.get(cur)
        if node is None:
            break
        cur = node["parent_id"]
        if cur == actor_id:
            return True
    return False


def get_org_tree(
    conn: TrackedConnection,
    actor_id: str,
    org_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of, "as_of") if as_of else None
    orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)

    if org_id not in orgs:
        raise BizError(404, "ORG_NOT_FOUND", f"未找到组织节点: {org_id}")

    if not can_actor_view_org(orgs, actor_id, org_id):
        raise BizError(403, "FORBIDDEN", "无权限查看目标组织子树")

    children_map: dict[str, list[dict[str, Any]]] = {}
    for nid, info in orgs.items():
        pid = info["parent_id"]
        if pid is not None:
            children_map.setdefault(pid, []).append(info)
    for pid in children_map:
        children_map[pid].sort(key=lambda x: x["node_id"])

    descendant_ids: list[str] = []

    def _build_node(nid: str, path_guard: set[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for child in children_map.get(nid, []):
            cid = child["node_id"]
            if cid in path_guard:
                continue
            descendant_ids.append(cid)
            sub_children = _build_node(cid, path_guard | {cid})
            out.append({
                "node_id": cid,
                "node_type": child["node_type"],
                "parent_id": child["parent_id"],
                "country": child["country"],
                "children": sub_children,
            })
        return out

    root = orgs[org_id]
    tree_children = _build_node(org_id, {org_id})
    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": root["node_type"],
        "descendant_ids": descendant_ids,
        "children": tree_children,
    }


def resolve_store_lineage(
    orgs: dict[str, dict[str, Any]],
    store_id: str,
) -> tuple[str, str, str]:
    """解析门店对应的 (merchant_id, agent_id, hq_id)。"""
    store = orgs.get(store_id)
    if store is None or store["node_type"] != "STORE":
        raise BizError(404, "STORE_NOT_FOUND", f"门店不存在或类型非法: {store_id}")
    merch_id = store["parent_id"]
    merch = orgs.get(merch_id) if merch_id else None
    if merch is None or merch["node_type"] != "MERCHANT":
        raise BizError(400, "BROKEN_ORG_LINEAGE", f"门店 {store_id} 缺少合法所属商家")
    agent_id = merch["parent_id"]
    agent = orgs.get(agent_id) if agent_id else None
    if agent is None or agent["node_type"] != "AGENT":
        raise BizError(400, "BROKEN_ORG_LINEAGE", f"商家 {merch_id} 缺少合法所属区域代理")
    hq_id = agent["parent_id"] or get_hq_id(orgs)
    return merch_id, agent_id, hq_id


def update_store_status(
    conn: TrackedConnection,
    store_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not event_id or not store_id:
        raise BizError(400, "INVALID_STORE_EVENT", "event_id 与 store_id 不能为空")
    if status not in VALID_STORE_STATUS:
        raise BizError(400, "INVALID_STORE_STATUS", f"非法门店状态: {status}")

    eff_ts = parse_iso_ts(effective_from, "effective_from")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}

    store_row = conn.execute(
        "SELECT node_type FROM org_changes WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
        (store_id,),
    ).fetchone()
    if store_row is None or store_row["node_type"] != "STORE":
        raise BizError(404, "STORE_NOT_FOUND", f"门店未注册: {store_id}")

    resp = {"ok": True, "store_id": store_id, "status": status}
    conn.execute(
        """
        INSERT INTO store_status_events (
            event_id, store_id, status, reason, effective_from, effective_from_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, effective_from, eff_ts, recorded_at, rec_ts),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('STORE_STATUS', ?, ?, ?, ?)
        """,
        (event_id, store_id, json.dumps(resp, ensure_ascii=False), rec_ts),
    )
    return 200, resp


def get_store_status_at(
    conn: TrackedConnection,
    store_id: str,
    valid_at_ts: int,
    as_of_ts: int | None = None,
) -> str:
    if as_of_ts is not None:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_from_ts <= ? AND recorded_at_ts <= ?
            ORDER BY effective_from_ts DESC, recorded_at_ts DESC, seq DESC
            LIMIT 1
            """,
            (store_id, valid_at_ts, as_of_ts),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_from_ts <= ?
            ORDER BY effective_from_ts DESC, recorded_at_ts DESC, seq DESC
            LIMIT 1
            """,
            (store_id, valid_at_ts),
        ).fetchone()
    return str(row["status"]) if row is not None else "ACTIVE"


def upsert_rider(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rider_id = str(payload.get("rider_id") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    tier = str(payload.get("tier") or "").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not rider_id or not agent_id or not country:
        raise BizError(400, "INVALID_RIDER", "rider_id, agent_id, country 不能为空")
    if tier not in VALID_RIDER_TIERS:
        raise BizError(400, "INVALID_RIDER_TIER", f"非法骑手等级: {tier}")

    eff_ts = parse_iso_ts(effective_from, "effective_from")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    dup = conn.execute(
        """
        SELECT seq FROM rider_versions
        WHERE rider_id = ? AND agent_id = ? AND country = ? AND tier = ?
          AND effective_from_ts = ? AND recorded_at_ts = ?
        LIMIT 1
        """,
        (rider_id, agent_id, country, tier, eff_ts, rec_ts),
    ).fetchone()
    resp = {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
    if dup is not None:
        return 200, resp

    conn.execute(
        """
        INSERT INTO rider_versions (
            rider_id, agent_id, country, tier, effective_from, effective_from_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (rider_id, agent_id, country, tier, effective_from, eff_ts, recorded_at, rec_ts),
    )
    dedup_key = str(payload.get("event_id") or payload.get("change_id") or f"{rider_id}:{eff_ts}:{rec_ts}")
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('RIDER_UPSERT', ?, ?, ?, ?)
        """,
        (dedup_key, rider_id, json.dumps(resp, ensure_ascii=False), rec_ts),
    )
    return 200, resp


def resolve_rider_at(
    conn: TrackedConnection,
    rider_id: str | None,
    fallback_agent_id: str,
    valid_at_ts: int | None = None,
    as_of_ts: int | None = None,
) -> tuple[str, str]:
    """返回 (tier, agent_id)；未注册骑手按契约 #04 兜底为 STANDARD。"""
    if not rider_id:
        return "STANDARD", fallback_agent_id

    clauses = ["rider_id = ?"]
    params: list[Any] = [rider_id]
    if valid_at_ts is not None:
        clauses.append("effective_from_ts <= ?")
        params.append(valid_at_ts)
    if as_of_ts is not None:
        clauses.append("recorded_at_ts <= ?")
        params.append(as_of_ts)

    row = conn.execute(
        f"""
        SELECT tier, agent_id FROM rider_versions
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from_ts DESC, recorded_at_ts DESC, seq DESC
        LIMIT 1
        """,
        tuple(params),
    ).fetchone()
    if row is None:
        return "STANDARD", fallback_agent_id
    return str(row["tier"]), str(row["agent_id"])


def can_actor_view_entity_account(
    conn: TrackedConnection,
    actor_id: str,
    entity_id: str,
    as_of_ts: int | None = None,
) -> bool:
    """校验 actor_id 是否有权查看目标实体（HQ/代理/商家/门店/骑手）资金账户。"""
    if not actor_id or actor_id == "HQ":
        return True
    if actor_id == entity_id:
        return True

    orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
    actor_node = orgs.get(actor_id)
    if actor_node is not None and actor_node["node_type"] == "HQ":
        return True

    if entity_id in orgs or entity_id in ("HQ", "PLATFORM"):
        target_org = "HQ" if entity_id == "PLATFORM" else entity_id
        return can_actor_view_org(orgs, actor_id, target_org)

    # 目标可能是骑手：其所属代理及上级有权查看
    clauses = ["rider_id = ?"]
    params: list[Any] = [entity_id]
    if as_of_ts is not None:
        clauses.append("effective_from_ts <= ?")
        clauses.append("recorded_at_ts <= ?")
        params.extend([as_of_ts, as_of_ts])
    rider_row = conn.execute(
        f"""
        SELECT agent_id FROM rider_versions
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from_ts DESC, recorded_at_ts DESC, seq DESC
        LIMIT 1
        """,
        tuple(params),
    ).fetchone()
    if rider_row is not None:
        return can_actor_view_org(orgs, actor_id, str(rider_row["agent_id"]))

    return False
