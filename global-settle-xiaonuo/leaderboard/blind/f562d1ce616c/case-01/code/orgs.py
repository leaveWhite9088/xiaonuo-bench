# -*- coding: utf-8 -*-
"""组织架构、门店营业状态、骑手档案及基于组织树的权限控制模块。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from db import get_actor_id
from money import parse_ts, ts_le


VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}


def resolve_org_snapshot(
    conn: sqlite3.Connection,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, dict[str, Any]]:
    """构建指定时间点 (at, as_of) 的组织节点最新状态映射表 {node_id: row_dict}。"""
    rows = conn.execute(
        "SELECT id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json "
        "FROM org_versions ORDER BY id ASC"
    ).fetchall()

    best: dict[str, tuple[tuple[Any, Any, int], dict[str, Any]]] = {}
    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        if at is not None and not ts_le(r["effective_from"], at):
            continue
        eff_dt = parse_ts(r["effective_from"])
        rec_dt = parse_ts(r["recorded_at"])
        key = (eff_dt, rec_dt, r["id"])
        nid = r["node_id"]
        if nid not in best or key > best[nid][0]:
            best[nid] = (
                key,
                {
                    "node_id": nid,
                    "node_type": r["node_type"],
                    "parent_id": r["parent_id"],
                    "country": r["country"],
                    "effective_from": r["effective_from"],
                    "recorded_at": r["recorded_at"],
                    "metadata": json.loads(r["metadata_json"] or "{}"),
                },
            )
    return {nid: val for nid, (_, val) in best.items()}


def get_descendant_ids(snapshot: dict[str, dict[str, Any]], root_id: str) -> list[str]:
    """返回 root_id 的全部后代节点 ID 列表（不含 root_id 自身）。"""
    children_map: dict[str, list[str]] = {}
    for nid, info in snapshot.items():
        pid = info["parent_id"]
        if pid is not None:
            children_map.setdefault(pid, []).append(nid)

    result: list[str] = []
    stack = list(reversed(sorted(children_map.get(root_id, []))))
    visited = {root_id}
    while stack:
        curr = stack.pop()
        if curr in visited:
            continue
        visited.add(curr)
        result.append(curr)
        for ch in reversed(sorted(children_map.get(curr, []))):
            if ch not in visited:
                stack.append(ch)
    return result


def is_ancestor_or_self(snapshot: dict[str, dict[str, Any]], actor_id: str, target_id: str) -> bool:
    """判断 actor_id 是否为 target_id 自身或其上级祖先。"""
    if actor_id == "HQ" or actor_id == target_id:
        return True
    curr = target_id
    visited = set()
    while curr and curr not in visited:
        visited.add(curr)
        node = snapshot.get(curr)
        if node is None:
            return False
        pid = node["parent_id"]
        if pid == actor_id:
            return True
        curr = pid
    return False


def resolve_store_lineage(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> tuple[str | None, str | None]:
    """向上追溯门店在指定时间点所属的 (merchant_id, agent_id)。"""
    snapshot = resolve_org_snapshot(conn, at=at, as_of=as_of)
    merchant_id: str | None = None
    agent_id: str | None = None
    curr: str | None = store_id
    visited = set()
    while curr and curr not in visited:
        visited.add(curr)
        node = snapshot.get(curr)
        if node is None:
            break
        ntype = node["node_type"]
        if ntype == "MERCHANT" and merchant_id is None:
            merchant_id = node["node_id"]
        elif ntype == "AGENT" and agent_id is None:
            agent_id = node["node_id"]
        curr = node["parent_id"]
    return merchant_id, agent_id


def resolve_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> str:
    """获取门店在指定时间点的营业状态，缺省为 ACTIVE。"""
    rows = conn.execute(
        "SELECT id, status, effective_from, recorded_at FROM store_status_events WHERE store_id = ? ORDER BY id ASC",
        (store_id,),
    ).fetchall()
    best_key = None
    best_status = "ACTIVE"
    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        if at is not None and not ts_le(r["effective_from"], at):
            continue
        key = (parse_ts(r["effective_from"]), parse_ts(r["recorded_at"]), r["id"])
        if best_key is None or key > best_key:
            best_key = key
            best_status = r["status"]
    return best_status


def resolve_rider(
    conn: sqlite3.Connection,
    rider_id: str | None,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, Any]:
    """获取骑手档案（未注册骑手按 STANDARD 兜底）。"""
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "tier": "STANDARD"}
    rows = conn.execute(
        "SELECT id, rider_id, agent_id, country, tier, effective_from, recorded_at "
        "FROM rider_versions WHERE rider_id = ? ORDER BY id ASC",
        (rider_id,),
    ).fetchall()
    best_key = None
    best_row = None
    for r in rows:
        if as_of is not None and not ts_le(r["recorded_at"], as_of):
            continue
        if at is not None and not ts_le(r["effective_from"], at):
            continue
        key = (parse_ts(r["effective_from"]), parse_ts(r["recorded_at"]), r["id"])
        if best_key is None or key > best_key:
            best_key = key
            best_row = r
    if best_row is None:
        return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD"}
    return {
        "rider_id": best_row["rider_id"],
        "agent_id": best_row["agent_id"],
        "country": best_row["country"],
        "tier": best_row["tier"],
    }


def can_actor_view_entity(
    conn: sqlite3.Connection,
    actor_id: str,
    entity_id: str,
    as_of: str | None = None,
) -> bool:
    """检查 actor_id 是否有权查看 entity_id 的账户或节点信息。"""
    if actor_id == "HQ" or actor_id == entity_id:
        return True
    snapshot = resolve_org_snapshot(conn, as_of=as_of)
    if entity_id in snapshot:
        return is_ancestor_or_self(snapshot, actor_id, entity_id)
    # 可能是骑手 ID：骑手所属区域代理及其上级（HQ）可看
    rider = resolve_rider(conn, entity_id, as_of=as_of)
    if rider.get("agent_id"):
        return is_ancestor_or_self(snapshot, actor_id, rider["agent_id"])
    return False


def upsert_org(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    change_id = str(payload.get("change_id") or "").strip()
    node_id = str(payload.get("node_id") or "").strip()
    node_type = str(payload.get("node_type") or "").strip().upper()
    parent_id = payload.get("parent_id")
    if parent_id is not None:
        parent_id = str(parent_id).strip() or None
    country = str(payload.get("country") or "").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()
    metadata = payload.get("metadata") or {}

    if not change_id or not node_id or node_type not in VALID_NODE_TYPES or not effective_from:
        return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}

    existing = conn.execute(
        "SELECT node_id, node_type, parent_id, effective_from FROM org_versions WHERE change_id = ?",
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
        "INSERT INTO org_versions (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, json.dumps(metadata, ensure_ascii=False)),
    )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from,
    }


def get_org_tree(conn: sqlite3.Connection, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    snapshot = resolve_org_snapshot(conn, as_of=as_of)
    node = snapshot.get(org_id)
    if node is None:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

    actor_id = get_actor_id()
    if not is_ancestor_or_self(snapshot, actor_id, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    children_map: dict[str, list[dict[str, Any]]] = {}
    for info in snapshot.values():
        pid = info["parent_id"]
        if pid is not None:
            children_map.setdefault(pid, []).append(info)

    def _build_children(pid: str, visited: set[str]) -> list[dict[str, Any]]:
        items = sorted(children_map.get(pid, []), key=lambda x: x["node_id"])
        out = []
        for item in items:
            cid = item["node_id"]
            if cid in visited:
                continue
            visited.add(cid)
            out.append({
                "node_id": cid,
                "node_type": item["node_type"],
                "parent_id": item["parent_id"],
                "country": item["country"],
                "children": _build_children(cid, visited),
            })
        return out

    descendant_ids = get_descendant_ids(snapshot, org_id)
    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": node["node_type"],
        "descendant_ids": descendant_ids,
        "children": _build_children(org_id, {org_id}),
    }


def update_store_status(conn: sqlite3.Connection, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not event_id or status not in VALID_STORE_STATUSES or not effective_from:
        return 400, {"ok": False, "error": "INVALID_STORE_STATUS_PAYLOAD"}

    existing = conn.execute(
        "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if existing:
        return 200, {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}

    conn.execute(
        "INSERT INTO store_status_events (event_id, store_id, status, reason, effective_from, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (event_id, store_id, status, reason, effective_from, recorded_at),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def upsert_rider(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rider_id = str(payload.get("rider_id") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    tier = str(payload.get("tier") or "STANDARD").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not rider_id or not agent_id or tier not in VALID_RIDER_TIERS or not effective_from:
        return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}

    conn.execute(
        "INSERT INTO rider_versions (rider_id, agent_id, country, tier, effective_from, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (rider_id, agent_id, country, tier, effective_from, recorded_at),
    )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#31 门店所有权双模式并购过户（CLEAN_CUTOFF / ASSUME_LIABILITIES）。"""
    transfer_id = str(payload.get("transfer_id") or "").strip()
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    transfer_mode = str(payload.get("transfer_mode") or "").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not transfer_id or not new_merchant_id or transfer_mode not in {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"} or not effective_from:
        return 400, {"ok": False, "error": "INVALID_TRANSFER_PAYLOAD"}

    existing = conn.execute(
        "SELECT store_id, new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
        }

    snapshot = resolve_org_snapshot(conn, at=effective_from)
    store_node = snapshot.get(store_id)
    new_merch_node = snapshot.get(new_merchant_id)
    if store_node is None or new_merch_node is None:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

    old_merchant_id, old_agent_id = resolve_store_lineage(conn, store_id, at=effective_from)
    new_agent_id = new_merch_node["parent_id"]
    country = store_node["country"]

    conn.execute(
        """
        INSERT INTO store_transfers (
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (transfer_id, store_id, old_merchant_id, old_agent_id, new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at),
    )

    # 同步写入组织树新版本，使后续新订单与树查询归属 new_merchant_id
    conn.execute(
        "INSERT OR IGNORE INTO org_versions (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json) "
        "VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?)",
        (f"TRF_{transfer_id}", store_id, new_merchant_id, country, effective_from, recorded_at, json.dumps(store_node.get("metadata") or {})),
    )

    if transfer_mode == "ASSUME_LIABILITIES":
        conn.execute(
            """
            UPDATE orders
            SET merchant_id_liability = ?, agent_id_liability = ?
            WHERE store_id = ? AND funds_stage = 'PENDING' AND ordered_at < ?
            """,
            (new_merchant_id, new_agent_id, store_id, effective_from),
        )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": transfer_mode,
    }


def resolve_liability_owner(
    conn: sqlite3.Connection,
    store_id: str,
    occ_merchant_id: str | None,
    occ_agent_id: str | None,
    event_occurred_at: str,
) -> tuple[str | None, str | None]:
    """根据门店过户模式（CLEAN_CUTOFF / ASSUME_LIABILITIES）确定过户后历史订单退款/争议的责任主体。"""
    trf = conn.execute(
        "SELECT new_merchant_id, new_agent_id, transfer_mode FROM store_transfers "
        "WHERE store_id = ? AND effective_from <= ? ORDER BY effective_from DESC LIMIT 1",
        (store_id, event_occurred_at),
    ).fetchone()
    if trf and trf["transfer_mode"] == "ASSUME_LIABILITIES":
        return trf["new_merchant_id"], trf["new_agent_id"]
    return occ_merchant_id, occ_agent_id
