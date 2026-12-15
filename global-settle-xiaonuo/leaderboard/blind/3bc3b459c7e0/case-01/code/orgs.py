# -*- coding: utf-8 -*-
"""组织树、门店状态与骑手档案（带生效时间历史版本）。"""
from __future__ import annotations

from common import ApiError, dumps, loads, now_iso, parse_time
from db import DatabaseManager

NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
RIDER_TIERS = {"STANDARD", "NEWBIE", "GOLD"}

_PARENT_TYPE = {"HQ": None, "AGENT": "HQ", "MERCHANT": "AGENT", "STORE": "MERCHANT"}


class OrgService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # ------------------------------------------------------------------ 写入
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        node_id = str(payload.get("node_id") or "").strip()
        node_type = str(payload.get("node_type") or "").strip().upper()
        parent_id = payload.get("parent_id")
        if parent_id is not None:
            parent_id = str(parent_id).strip() or None
        change_id = str(payload.get("change_id") or "").strip()
        if not node_id or not change_id:
            raise ApiError(400, "INVALID_ARGUMENT", "change_id/node_id 必填")
        if node_type not in NODE_TYPES:
            raise ApiError(400, "INVALID_NODE_TYPE", f"非法 node_type: {node_type}")
        if node_type == "HQ" and parent_id:
            raise ApiError(400, "INVALID_PARENT", "HQ 不能有父节点")
        if node_type != "HQ" and not parent_id:
            raise ApiError(400, "INVALID_PARENT", f"{node_type} 必须指定 parent_id")

        effective_from = str(payload.get("effective_from") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())
        country = payload.get("country")
        metadata = dumps(payload.get("metadata") or {})

        with self.db.transaction() as conn:
            dup = conn.execute(
                "SELECT * FROM org_changes WHERE change_id=?", (change_id,)
            ).fetchone()
            if dup is not None:
                return 200, {
                    "ok": True,
                    "node_id": dup["node_id"],
                    "node_type": dup["node_type"],
                    "parent_id": dup["parent_id"],
                    "effective_from": dup["effective_from"],
                }

            if parent_id:
                parent_rows = self._version_map(conn)
                parent = parent_rows.get(parent_id)
                if parent is None:
                    raise ApiError(400, "PARENT_NOT_FOUND", f"父节点不存在: {parent_id}")
                expected = _PARENT_TYPE[node_type]
                if parent["node_type"] != expected:
                    raise ApiError(400, "INVALID_PARENT", f"{node_type} 的父节点必须是 {expected}")

            # 同一节点同一生效时刻重复推送视为幂等更新
            prev = conn.execute(
                "SELECT * FROM org_changes WHERE node_id=? AND effective_from=? AND parent_id IS ? "
                "AND node_type=? ORDER BY id DESC LIMIT 1",
                (node_id, effective_from, parent_id, node_type),
            ).fetchone()
            if prev is None:
                conn.execute(
                    "INSERT INTO org_changes(change_id, node_id, node_type, parent_id, country, "
                    "effective_from, recorded_at, metadata) VALUES(?,?,?,?,?,?,?,?)",
                    (change_id, node_id, node_type, parent_id, country, effective_from,
                     recorded_at, metadata),
                )
        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": effective_from,
        }

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        status = str(payload.get("status") or "").strip().upper()
        if not event_id:
            raise ApiError(400, "INVALID_ARGUMENT", "event_id 必填")
        if status not in STORE_STATUSES:
            raise ApiError(400, "INVALID_STATUS", f"非法门店状态: {status}")
        effective_from = str(payload.get("effective_from") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())

        with self.db.transaction() as conn:
            nodes = self._version_map(conn)
            store = nodes.get(store_id)
            if store is None:
                raise ApiError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
            if store["node_type"] != "STORE":
                raise ApiError(400, "NOT_A_STORE", f"{store_id} 不是门店")
            dup = conn.execute(
                "SELECT * FROM store_status_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if dup is not None:
                return 200, {"ok": True, "store_id": dup["store_id"], "status": dup["status"]}
            conn.execute(
                "INSERT INTO store_status_events(event_id, store_id, status, reason, "
                "effective_from, recorded_at) VALUES(?,?,?,?,?,?)",
                (event_id, store_id, status, payload.get("reason"), effective_from, recorded_at),
            )
        return 200, {"ok": True, "store_id": store_id, "status": status}

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        rider_id = str(payload.get("rider_id") or "").strip()
        agent_id = str(payload.get("agent_id") or "").strip()
        tier = str(payload.get("tier") or "STANDARD").strip().upper()
        if not rider_id or not agent_id:
            raise ApiError(400, "INVALID_ARGUMENT", "rider_id/agent_id 必填")
        if tier not in RIDER_TIERS:
            raise ApiError(400, "INVALID_TIER", f"非法骑手档位: {tier}")
        effective_from = str(payload.get("effective_from") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())
        country = payload.get("country")

        with self.db.transaction() as conn:
            nodes = self._version_map(conn)
            agent = nodes.get(agent_id)
            if agent is None or agent["node_type"] != "AGENT":
                raise ApiError(400, "AGENT_NOT_FOUND", f"区域代理不存在: {agent_id}")
            last = conn.execute(
                "SELECT * FROM riders WHERE rider_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
                (rider_id,),
            ).fetchone()
            if last is not None and last["agent_id"] == agent_id and last["tier"] == tier \
                    and last["effective_from"] == effective_from:
                return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
            conn.execute(
                "INSERT INTO riders(rider_id, agent_id, country, tier, effective_from, recorded_at) "
                "VALUES(?,?,?,?,?,?)",
                (rider_id, agent_id, country, tier, effective_from, recorded_at),
            )
        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}

    # ------------------------------------------------------------------ 查询
    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            nodes = self._version_map(conn, as_of=as_of)
            target = nodes.get(org_id)
            if target is None:
                raise ApiError(404, "ORG_NOT_FOUND", f"组织节点不存在: {org_id}")
            actor = self._actor()
            if not self._can_view(actor, org_id, nodes):
                raise ApiError(403, "FORBIDDEN")

            children_map: dict[str, list[dict]] = {}
            for nid, row in nodes.items():
                pid = row["parent_id"]
                if pid:
                    children_map.setdefault(pid, []).append(row)

            def build(nid: str) -> list[dict]:
                out = []
                for child in sorted(children_map.get(nid, []), key=lambda r: r["node_id"]):
                    out.append({
                        "node_id": child["node_id"],
                        "node_type": child["node_type"],
                        "parent_id": child["parent_id"],
                        "country": child["country"],
                        "children": build(child["node_id"]),
                    })
                return out

            descendants: list[str] = []

            def collect(nid: str) -> None:
                for child in sorted(children_map.get(nid, []), key=lambda r: r["node_id"]):
                    descendants.append(child["node_id"])
                    collect(child["node_id"])

            collect(org_id)
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": target["node_type"],
                "descendant_ids": descendants,
                "children": build(org_id),
            }

    # ------------------------------------------------------------------ 内部工具
    def _actor(self) -> str:
        from db import get_actor_id
        return get_actor_id()

    def _version_map(self, conn, as_of: str | None = None) -> dict[str, dict]:
        """返回每个节点在 as_of 业务时点的最新版本快照。"""
        if as_of:
            rows = conn.execute(
                "SELECT * FROM org_changes WHERE effective_from <= ? ORDER BY effective_from, id",
                (as_of,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM org_changes ORDER BY effective_from, id"
            ).fetchall()
        latest: dict[str, dict] = {}
        for row in rows:
            latest[row["node_id"]] = dict(row)
        return latest

    def _can_view(self, actor: str, target: str, nodes: dict[str, dict]) -> bool:
        if actor == target:
            return True
        actor_row = nodes.get(actor)
        if actor_row is None:
            # 缺省/未注册的 HQ 视为根组织超级管理员
            return actor == "HQ"
        cur = nodes.get(target)
        seen: set[str] = set()
        while cur is not None and cur["node_id"] not in seen:
            seen.add(cur["node_id"])
            if cur["parent_id"] == actor:
                return True
            cur = nodes.get(cur["parent_id"]) if cur["parent_id"] else None
        return False

    def can_view_node(self, actor: str, target: str) -> bool:
        with self.db.transaction(immediate=False) as conn:
            nodes = self._version_map(conn)
            return self._can_view(actor, target, nodes)

    def store_status_at(self, conn, store_id: str, at: str) -> str:
        row = conn.execute(
            "SELECT status FROM store_status_events WHERE store_id=? AND effective_from <= ? "
            "ORDER BY effective_from DESC, id DESC LIMIT 1",
            (store_id, at),
        ).fetchone()
        return row["status"] if row else "ACTIVE"

    def get_node(self, conn, node_id: str) -> dict | None:
        return self._version_map(conn).get(node_id)

    def ancestors_of(self, conn, node_id: str) -> list[dict]:
        """返回从自身到根的节点链。"""
        nodes = self._version_map(conn)
        chain: list[dict] = []
        cur = nodes.get(node_id)
        seen: set[str] = set()
        while cur is not None and cur["node_id"] not in seen:
            seen.add(cur["node_id"])
            chain.append(cur)
            cur = nodes.get(cur["parent_id"]) if cur["parent_id"] else None
        return chain

    def merchant_agent_of_store(self, conn, store_id: str) -> tuple[str | None, str | None]:
        chain = self.ancestors_of(conn, store_id)
        merchant = next((n["node_id"] for n in chain if n["node_type"] == "MERCHANT"), None)
        agent = next((n["node_id"] for n in chain if n["node_type"] == "AGENT"), None)
        return merchant, agent

    def merchant_agent_of_store_at(self, conn, store_id: str, at: str) -> tuple[str | None, str | None]:
        """按业务发生时点的组织版本定位商家/代理归属。"""
        nodes = self._version_map(conn, as_of=at)
        chain: list[dict] = []
        cur = nodes.get(store_id)
        seen: set[str] = set()
        while cur is not None and cur["node_id"] not in seen:
            seen.add(cur["node_id"])
            chain.append(cur)
            cur = nodes.get(cur["parent_id"]) if cur["parent_id"] else None
        merchant = next((n["node_id"] for n in chain if n["node_type"] == "MERCHANT"), None)
        agent = next((n["node_id"] for n in chain if n["node_type"] == "AGENT"), None)
        return merchant, agent

    def rider_info_at(self, conn, rider_id: str, at: str) -> dict:
        row = conn.execute(
            "SELECT * FROM riders WHERE rider_id=? AND effective_from <= ? "
            "ORDER BY effective_from DESC, id DESC LIMIT 1",
            (rider_id, at),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM riders WHERE rider_id=? ORDER BY effective_from ASC, id ASC LIMIT 1",
                (rider_id,),
            ).fetchone()
        if row is None:
            return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD"}
        return dict(row)

    def can_view_entity(self, actor: str, entity_id: str) -> bool:
        """账户/订单实体的可见性：本人、祖先节点、骑手所属代理链。"""
        if actor == entity_id:
            return True
        with self.db.transaction(immediate=False) as conn:
            return self.can_view_entity_conn(conn, actor, entity_id)

    def can_view_entity_conn(self, conn, actor: str, entity_id: str) -> bool:
        """同一事务连接内的权限判断，避免嵌套 BEGIN IMMEDIATE 造成锁等待。"""
        if actor == entity_id:
            return True
        nodes = self._version_map(conn)
        if entity_id in nodes:
            return self._can_view(actor, entity_id, nodes)
        rider = conn.execute(
            "SELECT agent_id FROM riders WHERE rider_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if rider is not None and rider["agent_id"]:
            return self._can_view(actor, rider["agent_id"], nodes)
        return actor == "HQ"
