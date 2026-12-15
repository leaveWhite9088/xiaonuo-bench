# -*- coding: utf-8 -*-
"""组织架构（四级树）、门店营业状态、骑手分档与"信任域"权限计算。

四层固定结构：HQ -> AGENT -> MERCHANT -> STORE。

权限规则（信任域隔离的核心）：
* **上级可看下级及自身**：HQ 能看全部，代理能看本代理下的商家与门店，
  商家能看自己的门店；
* **同级互看一律拦截**；
* **下级查上级一律拦截**（门店不能查代理/商家，商家不能查代理）；
* **跨分支一律拦截**。

因此一次查询是否放行，等价于"目标节点是否落在访问者的可见子树内"。
"""
from __future__ import annotations

import json
import sqlite3

import timeutil

HQ_ID = "HQ"
PLATFORM_ID = "PLATFORM"

NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
NODE_TYPE_SET = frozenset(NODE_TYPES)
RIDER_TIERS = ("STANDARD", "NEWBIE", "GOLD")
RIDER_TIER_SET = frozenset(RIDER_TIERS)
STORE_STATUSES = ("ACTIVE", "PAUSED", "CLOSED")
STORE_STATUS_SET = frozenset(STORE_STATUSES)


class DomainError(Exception):
    """组织域相关业务错误，携带 HTTP 状态码与错误码。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


# --------------------------------------------------------------- 工具 ------
def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()
    return int(row[0]) + 1


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# ------------------------------------------------------------ 组织节点 ------
def upsert_org(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#01 组织节点注册与变更（按 effective_from / recorded_at 双时间线留痕）。"""
    node_id = str(payload.get("node_id") or "").strip()
    if not node_id:
        raise DomainError(400, "INVALID_REQUEST", "node_id 不能为空")
    node_type = str(payload.get("node_type") or "").strip().upper()
    if node_type not in NODE_TYPE_SET:
        raise DomainError(400, "INVALID_REQUEST", f"node_type 非法: {node_type}")
    parent_id = payload.get("parent_id")
    parent_id = str(parent_id).strip() if parent_id is not None and str(parent_id).strip() else None
    if node_type != "HQ" and not parent_id:
        raise DomainError(400, "INVALID_REQUEST", "非总部节点必须提供 parent_id")
    if node_type == "HQ":
        parent_id = None
    country = payload.get("country")
    country = str(country).strip().upper() if country is not None else None
    effective_from = payload.get("effective_from") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    effective_ts = timeutil.sort_key(effective_from, "effective_from")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")
    metadata = payload.get("metadata") or {}
    change_id = str(payload.get("change_id") or "").strip() or f"CHG_{node_id}_{effective_ts}"

    conn.execute(
        "INSERT INTO org_versions(change_id, node_id, node_type, parent_id, country,"
        " effective_from, effective_ts, recorded_at, recorded_ts, metadata, seq)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(change_id) DO UPDATE SET node_type=excluded.node_type,"
        " parent_id=excluded.parent_id, country=excluded.country,"
        " effective_from=excluded.effective_from, effective_ts=excluded.effective_ts,"
        " recorded_at=excluded.recorded_at, recorded_ts=excluded.recorded_ts,"
        " metadata=excluded.metadata",
        (
            change_id,
            node_id,
            node_type,
            parent_id,
            country,
            timeutil.display(effective_from),
            effective_ts,
            timeutil.display(recorded_at),
            recorded_ts,
            _json(metadata),
            _next_seq(conn, "org_versions"),
        ),
    )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": timeutil.display(effective_from),
    }


def _node_rows(conn: sqlite3.Connection, at_ts: str, as_of_ts: str) -> list[sqlite3.Row]:
    """取在给定点（生效时间 as-of、系统知晓时间 as-of）可见的全部组织版本。"""
    return conn.execute(
        "SELECT node_id, node_type, parent_id, country, effective_ts, recorded_ts, metadata, seq"
        " FROM org_versions WHERE effective_ts <= ? AND recorded_ts <= ?"
        " ORDER BY node_id, effective_ts, recorded_ts, seq",
        (at_ts, as_of_ts),
    ).fetchall()


def _pick_current(rows: list[sqlite3.Row]) -> dict[str, dict]:
    """同一 node 的多个版本中取 (effective_ts, recorded_ts) 最大的那条。"""
    current: dict[str, dict] = {}
    for row in rows:
        node_id = row["node_id"]
        prev = current.get(node_id)
        key = (row["effective_ts"], row["recorded_ts"], row["seq"])
        if prev is None or key > prev["_key"]:
            current[node_id] = {
                "node_id": node_id,
                "node_type": row["node_type"],
                "parent_id": row["parent_id"],
                "country": row["country"],
                "effective_ts": row["effective_ts"],
                "metadata": row["metadata"],
                "_key": key,
            }
    return current


def snapshot(conn: sqlite3.Connection, at_ts: str | None = None, as_of_ts: str | None = None):
    """取某一时间切面的组织快照（节点字典 + 父子索引）。"""
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    rows = _node_rows(conn, at, as_of)
    return _pick_current(rows)


def current_node(conn: sqlite3.Connection, node_id: str, at_ts: str | None = None, as_of_ts: str | None = None):
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    row = conn.execute(
        "SELECT node_id, node_type, parent_id, country, effective_ts, recorded_ts, metadata, seq"
        " FROM org_versions WHERE node_id=? AND effective_ts <= ? AND recorded_ts <= ?"
        " ORDER BY effective_ts DESC, recorded_ts DESC, seq DESC LIMIT 1",
        (node_id, at, as_of),
    ).fetchone()
    if row is None:
        return None
    return {
        "node_id": row["node_id"],
        "node_type": row["node_type"],
        "parent_id": row["parent_id"],
        "country": row["country"],
        "effective_ts": row["effective_ts"],
        "metadata": row["metadata"],
    }


def children_of(conn: sqlite3.Connection, node_id: str, at_ts: str, as_of_ts: str) -> list[dict]:
    rows = conn.execute(
        "SELECT node_id, node_type, parent_id, country, effective_ts, recorded_ts, metadata, seq"
        " FROM org_versions WHERE parent_id=? AND effective_ts <= ? AND recorded_ts <= ?"
        " ORDER BY node_id, effective_ts, recorded_ts, seq",
        (node_id, at_ts, as_of_ts),
    ).fetchall()
    picked = _pick_current(rows)
    return sorted(picked.values(), key=lambda item: item["node_id"])


def descendant_ids(conn: sqlite3.Connection, node_id: str, at_ts: str | None = None, as_of_ts: str | None = None) -> list[str]:
    """广度优先收集全部后代节点 id（用于可见域判定）。"""
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    result: list[str] = []
    frontier = [node_id]
    seen = {node_id}
    while frontier:
        current = frontier.pop(0)
        for child in children_of(conn, current, at, as_of):
            if child["node_id"] in seen:
                continue
            seen.add(child["node_id"])
            result.append(child["node_id"])
            frontier.append(child["node_id"])
    return result


def ancestor_chain(conn: sqlite3.Connection, node_id: str) -> list[str]:
    """自下而上返回 [自身, 父, 祖父, ...]，防止组织环导致死循环。"""
    chain: list[str] = []
    seen: set[str] = set()
    cursor: str | None = node_id
    while cursor and cursor not in seen:
        seen.add(cursor)
        chain.append(cursor)
        node = current_node(conn, cursor)
        cursor = node["parent_id"] if node else None
    return chain


def store_chain(conn: sqlite3.Connection, store_id: str, at_ts: str | None = None) -> tuple[str | None, str | None]:
    """返回门店所属的 (merchant_id, agent_id)；不构成门店则返回 (None, None)。

    并购过户生效后，门店的组织树归属切换至新商家（及其上级代理）。
    """
    node = current_node(conn, store_id)
    if node is None or node["node_type"] != "STORE":
        return None, None
    from transfers import active_transfer  # 延迟导入，避免循环依赖

    transfer = active_transfer(conn, store_id, at_ts)
    if transfer is not None:
        new_merchant_id = transfer["new_merchant_id"]
        new_merchant = current_node(conn, new_merchant_id)
        agent_id = new_merchant["parent_id"] if new_merchant else None
        return new_merchant_id, agent_id
    merchant_id = node["parent_id"]
    merchant = current_node(conn, merchant_id) if merchant_id else None
    if merchant is None or merchant["node_type"] != "MERCHANT":
        return merchant_id, None
    agent_id = merchant["parent_id"]
    agent = current_node(conn, agent_id) if agent_id else None
    if agent is None or agent["node_type"] != "AGENT":
        return merchant_id, None
    return merchant_id, agent_id


def org_tree(conn: sqlite3.Connection, org_id: str, query: dict) -> tuple[int, dict]:
    """#02 组织子树查询（含权限校验）。"""
    actor = str(query.get("__actor__") or HQ_ID)
    as_of = query.get("as_of")
    at_ts = timeutil.sort_key(as_of, "as_of") if as_of else timeutil.now_sort()
    as_of_ts = at_ts if as_of else timeutil.now_sort()

    node = current_node(conn, org_id, at_ts, as_of_ts)
    if node is None:
        raise DomainError(404, "ORG_NOT_FOUND", f"组织节点不存在: {org_id}")

    if actor != HQ_ID:
        visible = set(visible_nodes(conn, actor, at_ts, as_of_ts))
        if org_id not in visible:
            raise DomainError(403, "FORBIDDEN", f"无权查看组织节点 {org_id}")

    def build(node_id: str) -> list[dict]:
        out = []
        for child in children_of(conn, node_id, at_ts, as_of_ts):
            out.append(
                {
                    "node_id": child["node_id"],
                    "node_type": child["node_type"],
                    "parent_id": child["parent_id"],
                    "country": child["country"],
                    "children": build(child["node_id"]),
                }
            )
        return out

    descendants = descendant_ids(conn, org_id, at_ts, as_of_ts)
    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": node["node_type"],
        "descendant_ids": descendants,
        "children": build(org_id),
    }


# ------------------------------------------------------------ 可见域 -------
def visible_nodes(conn: sqlite3.Connection, actor: str, at_ts: str | None = None, as_of_ts: str | None = None) -> set[str]:
    """访问者可���见的组织节点集合（自身 + 全部后代）。HQ 可见全库。"""
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    if actor == HQ_ID:
        return {row["node_id"] for row in _node_rows(conn, at, as_of)}
    node = current_node(conn, actor, at, as_of)
    if node is None:
        return set()
    return {actor} | set(descendant_ids(conn, actor, at, as_of))


def rider_record(conn: sqlite3.Connection, rider_id: str, at_ts: str | None = None, as_of_ts: str | None = None):
    """取骑手在指定时点的档案（分档 + 所属代理）。"""
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    row = conn.execute(
        "SELECT rider_id, agent_id, country, tier, effective_ts, recorded_ts FROM rider_versions"
        " WHERE rider_id=? AND effective_ts <= ? AND recorded_ts <= ?"
        " ORDER BY effective_ts DESC, recorded_ts DESC, seq DESC LIMIT 1",
        (rider_id, at, as_of),
    ).fetchone()
    if row is None:
        return None
    return {
        "rider_id": row["rider_id"],
        "agent_id": row["agent_id"],
        "country": row["country"],
        "tier": row["tier"],
        "effective_ts": row["effective_ts"],
    }


def is_rider(conn: sqlite3.Connection, rider_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM rider_versions WHERE rider_id=? LIMIT 1", (rider_id,)).fetchone()
    return row is not None


def can_view_entity(conn: sqlite3.Connection, actor: str, entity_id: str) -> bool:
    """判断访问者是否有权查看某个资金主体（商家 / 代理 / 门店 / 骑手 / 平台）。"""
    if actor == HQ_ID:
        return True
    if entity_id == PLATFORM_ID:
        # 平台总盘只有总部可见
        return False
    visible = visible_nodes(conn, actor)
    if entity_id in visible:
        return True
    rider = rider_record(conn, entity_id)
    if rider is not None:
        if actor == entity_id:
            return True
        agent_id = rider.get("agent_id")
        if agent_id and agent_id in visible:
            return True
        # 骑手本人 / 其上级代理可见；骑手看不到商家
        return False
    # 非组织节点、非骑手：未知实体不可见
    return False


def can_view_order(conn: sqlite3.Connection, actor: str, order: dict) -> bool:
    """判断访问者是否有权查看某笔订单的账本解释。"""
    if actor == HQ_ID:
        return True
    visible = visible_nodes(conn, actor)
    if order.get("store_id") and order["store_id"] in visible:
        return True
    if order.get("merchant_id") and order["merchant_id"] in visible:
        return True
    if order.get("agent_id") and order["agent_id"] in visible:
        return True
    if order.get("rider_id") and order["rider_id"] == actor:
        return True
    rider = rider_record(conn, actor)
    if rider is not None and rider.get("agent_id") in visible:
        # 骑手可看本代理承接的订单（业务上用于核对配送收入）
        return True
    return False


# ------------------------------------------------------------ 门店状态 ------
def update_store_status(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    """#03 门店营业状态变更（同样按双时间线留痕，支持"未来生效"的排班）。"""
    status = str(payload.get("status") or "").strip().upper()
    if status not in STORE_STATUS_SET:
        raise DomainError(400, "INVALID_REQUEST", f"门店状态非法: {status}")
    node = current_node(conn, store_id)
    if node is None:
        raise DomainError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
    effective_from = payload.get("effective_from") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    event_id = str(payload.get("event_id") or "").strip() or f"ST_{store_id}_{timeutil.sort_key(effective_from)}"
    conn.execute(
        "INSERT INTO store_status_versions(event_id, store_id, status, reason, effective_from,"
        " effective_ts, recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(event_id) DO UPDATE SET status=excluded.status, reason=excluded.reason,"
        " effective_from=excluded.effective_from, effective_ts=excluded.effective_ts,"
        " recorded_at=excluded.recorded_at, recorded_ts=excluded.recorded_ts",
        (
            event_id,
            store_id,
            status,
            payload.get("reason"),
            timeutil.display(effective_from),
            timeutil.sort_key(effective_from, "effective_from"),
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            _next_seq(conn, "store_status_versions"),
        ),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def store_status_at(conn: sqlite3.Connection, store_id: str, at_ts: str | None = None, as_of_ts: str | None = None) -> str:
    """门店在某时点的营业状态；无记录时默认 ACTIVE。"""
    at = at_ts or timeutil.now_sort()
    as_of = as_of_ts or timeutil.now_sort()
    row = conn.execute(
        "SELECT status FROM store_status_versions"
        " WHERE store_id=? AND effective_ts <= ? AND recorded_ts <= ?"
        " ORDER BY effective_ts DESC, recorded_ts DESC, seq DESC LIMIT 1",
        (store_id, at, as_of),
    ).fetchone()
    return row["status"] if row else "ACTIVE"


# -------------------------------------------------------------- 骑手 --------
def upsert_rider(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#04 骑手档案注册与更新（分档留痕，支持同一骑手改档）。"""
    rider_id = str(payload.get("rider_id") or "").strip()
    if not rider_id:
        raise DomainError(400, "INVALID_REQUEST", "rider_id 不能为空")
    tier = str(payload.get("tier") or "STANDARD").strip().upper()
    if tier not in RIDER_TIER_SET:
        raise DomainError(400, "INVALID_REQUEST", f"骑手分档非法: {tier}")
    agent_id = payload.get("agent_id")
    agent_id = str(agent_id).strip() if agent_id is not None and str(agent_id).strip() else None
    country = payload.get("country")
    country = str(country).strip().upper() if country is not None else None
    effective_from = payload.get("effective_from") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    change_id = str(payload.get("change_id") or "").strip() or f"RCHG_{rider_id}_{timeutil.sort_key(effective_from)}"
    conn.execute(
        "INSERT INTO rider_versions(change_id, rider_id, agent_id, country, tier, effective_from,"
        " effective_ts, recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(change_id) DO UPDATE SET agent_id=excluded.agent_id, country=excluded.country,"
        " tier=excluded.tier, effective_from=excluded.effective_from, effective_ts=excluded.effective_ts,"
        " recorded_at=excluded.recorded_at, recorded_ts=excluded.recorded_ts",
        (
            change_id,
            rider_id,
            agent_id,
            country,
            tier,
            timeutil.display(effective_from),
            timeutil.sort_key(effective_from, "effective_from"),
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            _next_seq(conn, "rider_versions"),
        ),
    )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
