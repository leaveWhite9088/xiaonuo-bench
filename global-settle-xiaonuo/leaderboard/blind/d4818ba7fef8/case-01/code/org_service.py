# -*- coding: utf-8 -*-
"""四级组织树（HQ -> AGENT -> MERCHANT -> STORE）、门店状态、骑手分档与 RBAC 权限服务。"""
from __future__ import annotations

from typing import Any

from db import DatabaseManager, get_actor_id
from money import MAX_TS_US, ValidationError, json_dumps, now_utc, parse_iso

VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}


def _fetch_all_org_snapshot(conn, *, at_us: int, as_of_us: int) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT node_id, node_type, parent_id, country, effective_from, effective_from_us,
               recorded_at, recorded_at_us, metadata_json
        FROM (
            SELECT node_id, node_type, parent_id, country, effective_from, effective_from_us,
                   recorded_at, recorded_at_us, metadata_json,
                   ROW_NUMBER() OVER (
                       PARTITION BY node_id
                       ORDER BY effective_from_us DESC, recorded_at_us DESC, seq DESC
                   ) AS rn
            FROM org_versions
            WHERE effective_from_us <= ? AND recorded_at_us <= ?
        )
        WHERE rn = 1
        """,
        (at_us, as_of_us),
    ).fetchall()
    return {str(r["node_id"]): dict(r) for r in rows}


def resolve_org_node(conn, node_id: str, *, at_us: int | None = None, as_of_us: int | None = None) -> dict[str, Any] | None:
    eff = MAX_TS_US if at_us is None else at_us
    rec = MAX_TS_US if as_of_us is None else as_of_us
    row = conn.execute(
        """
        SELECT node_id, node_type, parent_id, country, effective_from, effective_from_us,
               recorded_at, recorded_at_us, metadata_json
        FROM org_versions
        WHERE node_id = ? AND effective_from_us <= ? AND recorded_at_us <= ?
        ORDER BY effective_from_us DESC, recorded_at_us DESC, seq DESC
        LIMIT 1
        """,
        (node_id, eff, rec),
    ).fetchone()
    return dict(row) if row is not None else None


def resolve_lineage(
    conn,
    store_id: str,
    *,
    at_us: int | None = None,
    as_of_us: int | None = None,
) -> tuple[str | None, str | None, str | None]:
    """沿组织树向上追溯返回 (merchant_id, agent_id, hq_id)。"""
    merchant_id: str | None = None
    agent_id: str | None = None
    hq_id: str | None = None
    visited: set[str] = set()
    cur_id: str | None = store_id

    while cur_id and cur_id not in visited:
        visited.add(cur_id)
        node = resolve_org_node(conn, cur_id, at_us=at_us, as_of_us=as_of_us)
        if node is None:
            break
        ntype = node["node_type"]
        if ntype == "MERCHANT" and merchant_id is None:
            merchant_id = node["node_id"]
        elif ntype == "AGENT" and agent_id is None:
            agent_id = node["node_id"]
        elif ntype == "HQ" and hq_id is None:
            hq_id = node["node_id"]
        cur_id = node["parent_id"]

    return merchant_id, agent_id, hq_id


def resolve_rider(
    conn,
    rider_id: str | None,
    *,
    at_us: int | None = None,
    as_of_us: int | None = None,
) -> dict[str, Any]:
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "tier": "STANDARD", "country": None}
    eff = MAX_TS_US if at_us is None else at_us
    rec = MAX_TS_US if as_of_us is None else as_of_us
    row = conn.execute(
        """
        SELECT rider_id, agent_id, country, tier, effective_from, recorded_at
        FROM rider_versions
        WHERE rider_id = ? AND effective_from_us <= ? AND recorded_at_us <= ?
        ORDER BY effective_from_us DESC, recorded_at_us DESC, seq DESC
        LIMIT 1
        """,
        (rider_id, eff, rec),
    ).fetchone()
    if row is None:
        return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD", "country": None}
    return dict(row)


def is_hq_actor(conn, actor_id: str, *, as_of_us: int | None = None) -> bool:
    if actor_id == "HQ":
        return True
    node = resolve_org_node(conn, actor_id, at_us=as_of_us, as_of_us=as_of_us)
    return bool(node and node["node_type"] == "HQ")


def is_ancestor_or_self(
    conn,
    actor_id: str,
    target_id: str | None,
    *,
    at_us: int | None = None,
    as_of_us: int | None = None,
    nodes_map: dict[str, dict[str, Any]] | None = None,
) -> bool:
    if not target_id:
        return False
    if actor_id == target_id:
        return True
    visited: set[str] = set()
    cur: str | None = target_id
    while cur and cur not in visited:
        visited.add(cur)
        if cur == actor_id:
            return True
        if nodes_map is not None:
            node = nodes_map.get(cur)
        else:
            node = resolve_org_node(conn, cur, at_us=at_us, as_of_us=as_of_us)
        if node is None:
            return False
        cur = node["parent_id"]
    return False


def can_access_entity(conn, actor_id: str, target_id: str, *, as_of_us: int | None = None) -> bool:
    if is_hq_actor(conn, actor_id, as_of_us=as_of_us):
        return True
    if actor_id == target_id:
        return True
    if target_id in ("PLATFORM", "TAX"):
        return False
    if is_ancestor_or_self(conn, actor_id, target_id, at_us=as_of_us, as_of_us=as_of_us):
        return True
    rider = resolve_rider(conn, target_id, at_us=as_of_us, as_of_us=as_of_us)
    if rider.get("agent_id") and is_ancestor_or_self(
        conn, actor_id, rider["agent_id"], at_us=as_of_us, as_of_us=as_of_us
    ):
        return True
    return False


def get_store_status_at(conn, store_id: str, at_us: int, as_of_us: int | None = None) -> str:
    rec = MAX_TS_US if as_of_us is None else as_of_us
    row = conn.execute(
        """
        SELECT status
        FROM store_status_events
        WHERE store_id = ? AND effective_from_us <= ? AND recorded_at_us <= ?
        ORDER BY effective_from_us DESC, recorded_at_us DESC, seq DESC
        LIMIT 1
        """,
        (store_id, at_us, rec),
    ).fetchone()
    return str(row["status"]) if row is not None else "ACTIVE"


class OrgService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def upsert_org(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            change_id = str(payload.get("change_id") or "").strip()
            node_id = str(payload.get("node_id") or "").strip()
            node_type = str(payload.get("node_type") or "").strip().upper()
            parent_raw = payload.get("parent_id")
            parent_id = None if parent_raw is None or not str(parent_raw).strip() else str(parent_raw).strip()
            country = str(payload.get("country") or "").strip().upper()
            if not change_id or not node_id or not country:
                raise ValidationError("change_id, node_id, country 不能为空")
            if node_type not in VALID_NODE_TYPES:
                raise ValidationError(f"非法 node_type: {node_type}")
            if parent_id == node_id:
                raise ValidationError("parent_id 不能指向自身")
            eff_iso, eff_us = parse_iso(payload.get("effective_from"), "effective_from")
            rec_iso_raw = payload.get("recorded_at")
            if rec_iso_raw is None:
                rec_iso, rec_us = eff_iso, eff_us
            else:
                rec_iso, rec_us = parse_iso(rec_iso_raw, "recorded_at")
            metadata = payload.get("metadata")
            if metadata is None:
                metadata = {}
            if not isinstance(metadata, dict):
                raise ValidationError("metadata 必须为 JSON 对象")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT node_id, node_type, parent_id, effective_from FROM org_versions WHERE change_id=?",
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
            conn.execute(
                """
                INSERT INTO org_versions(
                    change_id, node_id, node_type, parent_id, country,
                    effective_from, effective_from_us, recorded_at, recorded_at_us, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    change_id,
                    node_id,
                    node_type,
                    parent_id,
                    country,
                    eff_iso,
                    eff_us,
                    rec_iso,
                    rec_us,
                    json_dumps(metadata),
                ),
            )

        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": eff_iso,
        }

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            as_of_iso, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        eff_us = MAX_TS_US if as_of_us is None else as_of_us
        rec_us = MAX_TS_US if as_of_us is None else as_of_us
        actor_id = get_actor_id()

        conn = self.db.connect()
        try:
            nodes_map = _fetch_all_org_snapshot(conn, at_us=eff_us, as_of_us=rec_us)
            actor_node = nodes_map.get(actor_id)
            actor_is_hq = actor_id == "HQ" or bool(actor_node and actor_node["node_type"] == "HQ")
            root = nodes_map.get(org_id)

            if not actor_is_hq:
                if root is None:
                    return 403, {"ok": False, "error": "FORBIDDEN"}
                if not is_ancestor_or_self(conn, actor_id, org_id, nodes_map=nodes_map):
                    return 403, {"ok": False, "error": "FORBIDDEN"}

            if root is None:
                return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

            children_index: dict[str, list[dict[str, Any]]] = {}
            for node in nodes_map.values():
                pid = node["parent_id"]
                if pid:
                    children_index.setdefault(pid, []).append(node)
            for lst in children_index.values():
                lst.sort(key=lambda item: item["node_id"])

            descendants: list[str] = []

            def build_children(nid: str, visited: set[str]) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for child in children_index.get(nid, []):
                    cid = child["node_id"]
                    if cid in visited:
                        continue
                    descendants.append(cid)
                    next_visited = visited | {cid}
                    out.append(
                        {
                            "node_id": cid,
                            "node_type": child["node_type"],
                            "parent_id": child["parent_id"],
                            "country": child["country"],
                            "children": build_children(cid, next_visited),
                        }
                    )
                return out

            children_tree = build_children(org_id, {org_id})
            descendants.sort()
            resp: dict[str, Any] = {
                "ok": True,
                "org_id": org_id,
                "node_type": root["node_type"],
                "descendant_ids": descendants,
                "children": children_tree,
            }
            if as_of_iso is not None:
                resp["as_of"] = as_of_iso
            return 200, resp
        finally:
            conn.close()

    def update_store_status(self, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            status = str(payload.get("status") or "").strip().upper()
            reason = str(payload.get("reason") or "")
            if not event_id:
                raise ValidationError("event_id 不能为空")
            if status not in VALID_STORE_STATUSES:
                raise ValidationError(f"非法门店状态: {status}")
            eff_iso, eff_us = parse_iso(payload.get("effective_from"), "effective_from")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = eff_iso, eff_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT store_id, status FROM store_status_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if existing is not None:
                return 200, {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}
            conn.execute(
                """
                INSERT INTO store_status_events(
                    event_id, store_id, status, reason,
                    effective_from, effective_from_us, recorded_at, recorded_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, store_id, status, reason, eff_iso, eff_us, rec_iso, rec_us),
            )
        return 200, {"ok": True, "store_id": store_id, "status": status}

    def upsert_rider(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            rider_id = str(payload.get("rider_id") or "").strip()
            agent_id = str(payload.get("agent_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            tier = str(payload.get("tier") or "STANDARD").strip().upper()
            if not rider_id or not agent_id or not country:
                raise ValidationError("rider_id, agent_id, country 不能为空")
            if tier not in VALID_RIDER_TIERS:
                raise ValidationError(f"非法骑手等级: {tier}")
            if payload.get("effective_from") is None:
                eff_iso, eff_us = now_utc()
            else:
                eff_iso, eff_us = parse_iso(payload.get("effective_from"), "effective_from")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = eff_iso, eff_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO rider_versions(
                    rider_id, agent_id, country, tier,
                    effective_from, effective_from_us, recorded_at, recorded_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rider_id, effective_from_us, recorded_at_us) DO UPDATE SET
                    agent_id=excluded.agent_id,
                    country=excluded.country,
                    tier=excluded.tier
                """,
                (rider_id, agent_id, country, tier, eff_iso, eff_us, rec_iso, rec_us),
            )
        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
