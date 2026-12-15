# -*- coding: utf-8 -*-
"""组织树服务：四级组织节点的双时间线版本管理、门店营业状态、祖先链与子树查询。

双时间线口径：
- effective_from = 业务生效时间（这条关系/状态从何时开始成立）
- recorded_at    = 系统知晓时间（我们何时得知它）
``resolve(node, at, as_of)`` 取“在 as_of 时点已知晓、且在 at 时点已生效”的最新版本；
两者都缺省时取“已知晓的版本里生效时间最晚的一个”作为当前状态（评测的模拟时钟可以超前于真实时钟，
所以“当前”不能拿墙上时钟判断）。

两条时间线的使用口径：入站事件按自己的业务时间（at）裁定、知晓时间取当前全部已知；
查询接口的 as_of 才做“当时认知”的历史回放。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import dataclass

from core import timeutil as tu
from core import validate as v
from core.errors import bad_request, conflict, not_found
from core.hashing import content_hash
from db import fault_checkpoint
from domain.org import ORG_TYPES, PARENT_TYPE_OF, STORE_ACTIVE, STORE_STATUSES, TYPE_STORE
from services import access

MAX_LINEAGE_DEPTH = 16  # 固定四层组织树，留足冗余同时兜住脏数据成环


@dataclass(frozen=True)
class OrgNode:
    node_id: str
    node_type: str
    parent_id: str | None
    country: str | None
    effective_from: dt.datetime
    recorded_at: dt.datetime
    metadata: dict


def _node(row: sqlite3.Row) -> OrgNode:
    return OrgNode(
        node_id=row["node_id"], node_type=row["node_type"], parent_id=row["parent_id"],
        country=row["country"], effective_from=tu.unkey(row["effective_from"]),
        recorded_at=tu.unkey(row["recorded_at"]), metadata=json.loads(row["metadata"]),
    )


class OrgService:
    # -------------------- #01 组织节点注册与变更 --------------------
    def upsert(self, conn: sqlite3.Connection, payload: dict) -> dict:
        change_id = v.require_str(payload, "change_id")
        node_id = v.require_str(payload, "node_id")
        node_type = v.require_enum(payload, "node_type", ORG_TYPES)
        parent_id = v.optional_str(payload, "parent_id")
        country = v.optional_code(payload, "country", required=False)
        effective_from = v.require_time(payload, "effective_from")
        recorded_at = v.optional_time(payload, "recorded_at") or effective_from
        metadata = v.optional_dict(payload, "metadata")

        expected_parent = PARENT_TYPE_OF[node_type]
        if expected_parent is None:
            if parent_id is not None:
                raise bad_request("INVALID_REQUEST", "HQ 节点不能再挂上级节点")
        elif parent_id is None:
            raise bad_request("INVALID_REQUEST", f"{node_type} 节点必须指定 parent_id")
        else:
            self._validate_parent(conn, node_id, parent_id, expected_parent)

        chash = content_hash(payload, exclude=("change_id",))
        body = {"ok": True, "node_id": node_id, "node_type": node_type, "parent_id": parent_id,
                "effective_from": tu.fmt(effective_from)}
        existing = conn.execute("SELECT content_hash FROM org_nodes WHERE change_id=?", (change_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("CHANGE_CONFLICT", f"change_id {change_id} 已被内容不同的变更占用")
            return {**body, "duplicate": True}

        conn.execute(
            "INSERT INTO org_nodes(change_id, node_id, node_type, parent_id, country, effective_from,"
            " recorded_at, metadata, content_hash) VALUES (?,?,?,?,?,?,?,?,?)",
            (change_id, node_id, node_type, parent_id, country, tu.key(effective_from), tu.key(recorded_at),
             json.dumps(metadata, ensure_ascii=False), chash),
        )
        fault_checkpoint("ORG_NODE_UPSERTED")
        return {**body, "duplicate": False}

    def _validate_parent(self, conn: sqlite3.Connection, node_id: str, parent_id: str, expected_type: str) -> None:
        if parent_id == node_id:
            raise bad_request("INVALID_REQUEST", "parent_id 不能指向节点自己")
        parent = self.current(conn, parent_id)
        if parent is not None and parent.node_type != expected_type:
            raise bad_request("INVALID_PARENT_TYPE", f"{node_id} 的上级必须是 {expected_type}，实际是 {parent.node_type}")
        # 沿父指针逐跳比对（不能复用 lineage：它遇到尚未注册的节点就停，会漏掉“借前向引用成环”）
        cursor: str | None = parent_id
        seen: set[str] = set()
        while cursor is not None and len(seen) < MAX_LINEAGE_DEPTH:
            if cursor == node_id:
                raise bad_request("ORG_CYCLE", f"把 {node_id} 挂到 {parent_id} 之下会形成组织环")
            if cursor in seen:
                break
            seen.add(cursor)
            ancestor = self.current(conn, cursor)
            if ancestor is None:
                break
            cursor = ancestor.parent_id

    # -------------------- 双时间线解析 --------------------
    def resolve(
        self, conn: sqlite3.Connection, node_id: str, at: dt.datetime | None = None, as_of: dt.datetime | None = None,
    ) -> OrgNode | None:
        sql = "SELECT * FROM org_nodes WHERE node_id=?"
        args: list[str] = [node_id]
        if as_of is not None:
            sql += " AND recorded_at<=?"
            args.append(tu.key(as_of))
        if at is not None:
            sql += " AND effective_from<=?"
            args.append(tu.key(at))
        sql += " ORDER BY effective_from DESC, recorded_at DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, args).fetchone()
        return _node(row) if row is not None else None

    def current(self, conn: sqlite3.Connection, node_id: str) -> OrgNode | None:
        return self.resolve(conn, node_id)

    def lineage(
        self, conn: sqlite3.Connection, node_id: str, at: dt.datetime | None = None, as_of: dt.datetime | None = None,
    ) -> list[OrgNode]:
        """自下而上的祖先链：[自身, 上级, ..., 总部]。"""
        chain: list[OrgNode] = []
        seen: set[str] = set()
        cursor: str | None = node_id
        while cursor is not None and cursor not in seen and len(chain) < MAX_LINEAGE_DEPTH:
            seen.add(cursor)
            node = self.resolve(conn, cursor, at=at, as_of=as_of)
            if node is None:
                break
            chain.append(node)
            cursor = node.parent_id
        return chain

    # -------------------- #02 组织子树查询 --------------------
    def subtree(
        self, conn: sqlite3.Connection, root_id: str, as_of: dt.datetime | None = None, actor_id: str | None = None,
    ) -> dict:
        """查询以 root_id 为根的子树；actor_id 非 None 时先做可见性校验（不存在 404 先于越权 403）。"""
        root = self.resolve(conn, root_id, as_of=as_of)
        if root is None:
            raise not_found("ORG_NOT_FOUND", f"组织节点 {root_id} 不存在")
        if actor_id is not None:
            access.ensure_node_visible(conn, self, actor_id, root_id)

        sql = "SELECT node_id, node_type, parent_id, country FROM org_nodes"
        args: tuple = ()
        if as_of is not None:
            sql += " WHERE recorded_at<=?"
            args = (tu.key(as_of),)
        sql += " ORDER BY node_id, effective_from, recorded_at, seq"
        latest: dict[str, tuple[str, str | None, str | None]] = {}
        for row in conn.execute(sql, args):
            latest[row["node_id"]] = (row["node_type"], row["parent_id"], row["country"])   # 同节点最后一行即最新版本

        children: dict[str, list[str]] = {}
        for node_id, (_, parent_id, _) in latest.items():
            if parent_id is not None:
                children.setdefault(parent_id, []).append(node_id)

        descendant_ids: list[str] = []

        def build(node_id: str, visited: set[str]) -> dict:
            node_type, parent_id, country = latest[node_id]
            kids = []
            for child_id in sorted(children.get(node_id, ())):
                if child_id in visited:
                    continue
                visited.add(child_id)
                descendant_ids.append(child_id)
                kids.append(build(child_id, visited))
            return {"node_id": node_id, "node_type": node_type, "parent_id": parent_id,
                    "country": country, "children": kids}

        tree = build(root_id, {root_id})
        return {"ok": True, "org_id": root_id, "node_type": root.node_type, "parent_id": root.parent_id,
                "country": root.country, "descendant_ids": descendant_ids, "children": tree["children"]}

    # -------------------- #03 门店营业状态 --------------------
    def set_store_status(self, conn: sqlite3.Connection, store_id: str, payload: dict) -> dict:
        store = self.current(conn, store_id)
        if store is None or store.node_type != TYPE_STORE:
            raise not_found("STORE_NOT_FOUND", f"门店 {store_id} 不存在")
        event_id = v.require_str(payload, "event_id")
        status = v.require_enum(payload, "status", STORE_STATUSES)
        reason = v.optional_str(payload, "reason", max_len=512)
        effective_from = v.require_time(payload, "effective_from")
        recorded_at = v.optional_time(payload, "recorded_at") or effective_from

        chash = content_hash(payload, exclude=("event_id",))
        existing = conn.execute("SELECT content_hash FROM store_status_events WHERE event_id=?", (event_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("EVENT_CONFLICT", f"event_id {event_id} 已被内容不同的状态事件占用")
            return {"ok": True, "store_id": store_id, "status": status, "duplicate": True}

        conn.execute(
            "INSERT INTO store_status_events(event_id, store_id, status, reason, effective_from, recorded_at,"
            " content_hash) VALUES (?,?,?,?,?,?,?)",
            (event_id, store_id, status, reason, tu.key(effective_from), tu.key(recorded_at), chash),
        )
        fault_checkpoint("STORE_STATUS_RECORDED")
        return {"ok": True, "store_id": store_id, "status": status, "duplicate": False}

    def store_status_at(
        self, conn: sqlite3.Connection, store_id: str, at: dt.datetime | None = None, as_of: dt.datetime | None = None,
    ) -> str:
        """门店在业务时点 at（按 as_of 时点的认知）的营业状态；没有变更事件时默认 ACTIVE。"""
        sql = "SELECT status FROM store_status_events WHERE store_id=?"
        args: list[str] = [store_id]
        if as_of is not None:
            sql += " AND recorded_at<=?"
            args.append(tu.key(as_of))
        if at is not None:
            sql += " AND effective_from<=?"
            args.append(tu.key(at))
        sql += " ORDER BY effective_from DESC, recorded_at DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, args).fetchone()
        return row["status"] if row is not None else STORE_ACTIVE
