# -*- coding: utf-8 -*-
"""组织域服务：四级组织树、门店营业状态、骑手档案与访问控制（祖先链裁定）。

权限模型（TASK.md §1）：上级可看下级及自身；同级互看、下级查上级、跨分支访问一律 403。
实现为"目标实体祖先链包含 actor 即放行"；HQ 恒为根祖先默认放行。
"""
from __future__ import annotations

import json

from db import DatabaseManager
from errors import ApiError, bad_request, forbidden, not_found
from timeutil import EPOCH, ts

NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
STORE_STATUSES = ("ACTIVE", "PAUSED", "CLOSED")
RIDER_TIERS = ("STANDARD", "NEWBIE", "GOLD")


def _s(payload: dict, key: str, *, required: bool = True, default=None):
    v = payload.get(key, default)
    if v is None:
        if required:
            raise bad_request("MISSING_FIELD", f"missing field: {key}")
        return None
    return str(v)


class OrgService:
    def __init__(self, dbm: DatabaseManager) -> None:
        self.dbm = dbm

    # ---------------- #01 组织节点注册与变更 ----------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        change_id = _s(payload, "change_id")
        node_id = _s(payload, "node_id")
        node_type = _s(payload, "node_type")
        parent_id = _s(payload, "parent_id", required=False)
        country = _s(payload, "country", required=False)
        effective_from = _s(payload, "effective_from", required=False)
        recorded_at = _s(payload, "recorded_at", required=False)
        metadata = payload.get("metadata") or {}
        if node_type not in NODE_TYPES:
            raise bad_request("INVALID_NODE_TYPE", f"node_type must be one of {NODE_TYPES}")
        if parent_id == node_id:
            raise bad_request("INVALID_PARENT", "parent_id cannot equal node_id")

        with self.dbm.transaction() as conn:
            dup = conn.execute(
                "SELECT 1 FROM org_node_events WHERE change_id = ?", (change_id,)
            ).fetchone()
            if dup is None:
                conn.execute(
                    """INSERT INTO org_node_events
                       (change_id, node_id, node_type, parent_id, country,
                        effective_from, recorded_at, metadata_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (change_id, node_id, node_type, parent_id, country,
                     effective_from, recorded_at, json.dumps(metadata, ensure_ascii=False)),
                )
        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": effective_from,
        }

    # ---------------- #02 组织子树查询 ----------------
    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.dbm.transaction(immediate=False) as conn:
            state = self.node_state(conn, org_id, as_of=as_of)
            if state is None:
                raise not_found("ORG_NOT_FOUND")
            self._ensure_actor_in_chain(conn, org_id, as_of=as_of)

            states = self._all_states(conn, as_of=as_of)
            children_map: dict[str, list[dict]] = {}
            for nid, st in states.items():
                if st["parent_id"]:
                    children_map.setdefault(st["parent_id"], []).append(st)

            def build(node: dict) -> dict:
                kids = sorted(children_map.get(node["node_id"], []), key=lambda x: x["node_id"])
                return {
                    "node_id": node["node_id"],
                    "node_type": node["node_type"],
                    "parent_id": node["parent_id"],
                    "country": node["country"],
                    "children": [build(k) for k in kids],
                }

            root = build(state)
            descendant_ids: list[str] = []

            def collect(node: dict) -> None:
                for child in node["children"]:
                    descendant_ids.append(child["node_id"])
                    collect(child)

            collect(root)
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": state["node_type"],
                "descendant_ids": descendant_ids,
                "children": root["children"],
            }

    # ---------------- #03 门店营业状态变更 ----------------
    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        event_id = _s(payload, "event_id")
        status = _s(payload, "status")
        reason = _s(payload, "reason", required=False)
        effective_from = _s(payload, "effective_from", required=False)
        recorded_at = _s(payload, "recorded_at", required=False)
        if status not in STORE_STATUSES:
            raise bad_request("INVALID_STATUS", f"status must be one of {STORE_STATUSES}")

        with self.dbm.transaction() as conn:
            state = self.node_state(conn, store_id)
            if state is None or state["node_type"] != "STORE":
                raise not_found("STORE_NOT_FOUND")
            exists = conn.execute(
                "SELECT status FROM store_status_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    """INSERT INTO store_status_events
                       (event_id, store_id, status, reason, effective_from, recorded_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (event_id, store_id, status, reason, effective_from, recorded_at),
                )
        return 200, {"ok": True, "store_id": store_id, "status": status}

    # ---------------- #04 骑手档案注册与更新 ----------------
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        rider_id = _s(payload, "rider_id")
        agent_id = _s(payload, "agent_id", required=False)
        country = _s(payload, "country", required=False)
        tier = _s(payload, "tier", required=False, default="STANDARD")
        effective_from = _s(payload, "effective_from", required=False)
        recorded_at = _s(payload, "recorded_at", required=False)
        if tier not in RIDER_TIERS:
            raise bad_request("INVALID_TIER", f"tier must be one of {RIDER_TIERS}")

        with self.dbm.transaction() as conn:
            conn.execute(
                """INSERT INTO rider_events
                   (rider_id, agent_id, country, tier, effective_from, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (rider_id, agent_id, country, tier, effective_from, recorded_at),
            )
        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}

    # ---------------- 查询辅助：节点状态 / 祖先链 / 权限 ----------------
    def node_state(self, conn, node_id: str, as_of: str | None = None, at: str | None = None) -> dict | None:
        """双时间线节点寻址：as_of 截断系统知晓（recorded_at），at 截断业务生效（effective_from）。"""
        rows = conn.execute(
            "SELECT * FROM org_node_events WHERE node_id = ? ORDER BY seq", (node_id,)
        ).fetchall()
        best: tuple | None = None
        for row in rows:
            if as_of and not ts(row["recorded_at"] or ""):
                continue
            if as_of and ts(row["recorded_at"]) > ts(as_of):
                continue
            if at and not ts(row["effective_from"] or ""):
                continue
            if at and ts(row["effective_from"]) > ts(at):
                continue
            key = (ts(row["effective_from"] or "") or EPOCH, row["seq"])
            if best is None or key > best[0]:
                best = (key, row)
        if best is None:
            return None
        row = best[1]
        return {
            "node_id": row["node_id"],
            "node_type": row["node_type"],
            "parent_id": row["parent_id"],
            "country": row["country"],
            "effective_from": row["effective_from"],
            "recorded_at": row["recorded_at"],
        }

    def _all_states(self, conn, as_of: str | None = None) -> dict[str, dict]:
        rows = conn.execute("SELECT * FROM org_node_events ORDER BY seq").fetchall()
        states: dict[str, dict] = {}
        for row in rows:
            if as_of:
                rat = ts(row["recorded_at"] or "")
                if rat is None or rat > ts(as_of):
                    continue
            nid = row["node_id"]
            cur = states.get(nid)
            key = (ts(row["effective_from"] or "") or EPOCH, row["seq"])
            if cur is None or key > cur[0]:
                states[nid] = (key, {
                    "node_id": nid,
                    "node_type": row["node_type"],
                    "parent_id": row["parent_id"],
                    "country": row["country"],
                })
        return {k: v[1] for k, v in states.items()}

    def ancestor_chain(self, conn, node_id: str, as_of: str | None = None, at: str | None = None) -> list[str]:
        """返回 [node 自身, 父, ..., 根]；环与断链安全终止。"""
        chain: list[str] = []
        seen: set[str] = set()
        cur = node_id
        while cur and cur not in seen:
            chain.append(cur)
            seen.add(cur)
            state = self.node_state(conn, cur, as_of=as_of, at=at)
            cur = state["parent_id"] if state else None
        return chain

    def _ensure_actor_in_chain(self, conn, node_id: str, as_of: str | None = None, at: str | None = None) -> None:
        from db import get_actor_id

        actor = get_actor_id()
        if actor == "HQ":
            return
        if actor not in self.ancestor_chain(conn, node_id, as_of=as_of, at=at):
            raise forbidden()

    # ---------------- 业务查询：门店状态 / 骑手档位 / 归属 ----------------
    def store_status_at(self, conn, store_id: str, at: str | None) -> str:
        rows = conn.execute(
            "SELECT * FROM store_status_events WHERE store_id = ? ORDER BY seq", (store_id,)
        ).fetchall()
        best: tuple | None = None
        for row in rows:
            eff = ts(row["effective_from"] or "")
            if at and eff and eff > ts(at):
                continue
            key = (eff or EPOCH, row["seq"])
            if best is None or key > best[0]:
                best = (key, row)
        return best[1]["status"] if best else "ACTIVE"

    def rider_state_at(self, conn, rider_id: str, at: str | None) -> dict | None:
        rows = conn.execute(
            "SELECT * FROM rider_events WHERE rider_id = ? ORDER BY seq", (rider_id,)
        ).fetchall()
        best: tuple | None = None
        for row in rows:
            eff = ts(row["effective_from"] or "")
            if at and eff and eff > ts(at):
                continue
            key = (eff or EPOCH, row["seq"])
            if best is None or key > best[0]:
                best = (key, row)
        if best is None:
            return None
        row = best[1]
        return {
            "rider_id": row["rider_id"],
            "agent_id": row["agent_id"],
            "country": row["country"],
            "tier": row["tier"],
        }

    def store_owners_at(self, conn, store_id: str, at: str | None) -> tuple[str | None, str | None]:
        """返回 (merchant_id, agent_id)：按业务时刻 at 沿组织树上溯。"""
        chain = self.ancestor_chain(conn, store_id, at=at)
        merchant = next((n for n in chain[1:] if self._type_of(conn, n) == "MERCHANT"), None)
        agent = next((n for n in chain[1:] if self._type_of(conn, n) == "AGENT"), None)
        return merchant, agent

    def _type_of(self, conn, node_id: str) -> str | None:
        state = self.node_state(conn, node_id)
        return state["node_type"] if state else None
