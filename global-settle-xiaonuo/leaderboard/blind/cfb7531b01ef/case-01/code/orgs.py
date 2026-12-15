# -*- coding: utf-8 -*-
"""组织架构（四级双时间线版本管理）、权限控制、门店状态、双模式并购过户与骑手档案模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from money import ZERO, norm_ts

VALID_NODE_TYPES = frozenset({"HQ", "AGENT", "MERCHANT", "STORE"})
VALID_STORE_STATUSES = frozenset({"ACTIVE", "PAUSED", "CLOSED"})
VALID_RIDER_TIERS = frozenset({"STANDARD", "GOLD", "NEWBIE"})
VALID_TRANSFER_MODES = frozenset({"CLEAN_CUTOFF", "ASSUME_LIABILITIES"})


def upsert_org(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    change_id = (payload.get("change_id") or "").strip()
    node_id = (payload.get("node_id") or "").strip()
    node_type = (payload.get("node_type") or "").strip().upper()
    parent_id = payload.get("parent_id")
    if parent_id is not None:
        parent_id = str(parent_id).strip() or None
    country = (payload.get("country") or "").strip().upper()
    if not change_id or not node_id or node_type not in VALID_NODE_TYPES or not country:
        return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}

    try:
        effective_from = norm_ts(payload.get("effective_from"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("effective_from"))
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    metadata = payload.get("metadata") or {}
    if not isinstance(metadata, dict):
        return 400, {"ok": False, "error": "INVALID_METADATA"}

    existing = conn.execute(
        "SELECT node_id, node_type, parent_id, effective_from FROM org_versions WHERE change_id = ?",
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
        INSERT INTO org_versions(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, json.dumps(metadata, ensure_ascii=False)),
    )
    return 200, {
        "ok": True,
        "node_id": node_id,
        "node_type": node_type,
        "parent_id": parent_id,
        "effective_from": effective_from,
    }


def load_org_snapshot(
    conn: sqlite3.Connection,
    *,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, dict[str, Any]]:
    """按双时间线条件构造组织节点快照（单次 SQL 查询）。"""
    clauses: list[str] = []
    params: list[Any] = []
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    if at is not None:
        clauses.append("effective_from <= ?")
        params.append(at)

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"""
        SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json
        FROM org_versions
        {where}
        ORDER BY effective_from ASC, recorded_at ASC, id ASC
        """,
        params,
    ).fetchall()

    snapshot: dict[str, dict[str, Any]] = {}
    for r in rows:
        snapshot[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "effective_from": r["effective_from"],
            "recorded_at": r["recorded_at"],
            "metadata": json.loads(r["metadata_json"] or "{}"),
        }
    return snapshot


def resolve_store_attribution(
    conn: sqlite3.Connection,
    store_id: str,
    *,
    at: str | None = None,
    as_of: str | None = None,
    snapshot: dict[str, dict[str, Any]] | None = None,
) -> tuple[str | None, str | None]:
    """沿组织树向上解析门店归属的 (merchant_id, agent_id)。"""
    snap = snapshot if snapshot is not None else load_org_snapshot(conn, at=at, as_of=as_of)
    if store_id not in snap and at is not None:
        snap = load_org_snapshot(conn, as_of=as_of)
    merchant_id: str | None = None
    agent_id: str | None = None
    visited: set[str] = set()
    cur_id: str | None = store_id
    while cur_id and cur_id not in visited:
        visited.add(cur_id)
        node = snap.get(cur_id)
        if node is None:
            break
        ntype = node["node_type"]
        if ntype == "MERCHANT" and merchant_id is None:
            merchant_id = cur_id
        elif ntype == "AGENT" and agent_id is None:
            agent_id = cur_id
        cur_id = node["parent_id"]
    return merchant_id, agent_id


def resolve_agent_for_merchant(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    *,
    at: str | None = None,
    as_of: str | None = None,
    snapshot: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    if not merchant_id:
        return None
    snap = snapshot if snapshot is not None else load_org_snapshot(conn, at=at, as_of=as_of)
    visited: set[str] = set()
    cur: str | None = merchant_id
    while cur and cur not in visited:
        visited.add(cur)
        node = snap.get(cur)
        if node is None:
            break
        if node["node_type"] == "AGENT":
            return cur
        cur = node["parent_id"]
    return None


def resolve_liability_owner(
    conn: sqlite3.Connection,
    *,
    store_id: str,
    order_occurred_at: str,
    merchant_at_occurrence: str | None,
    agent_at_occurrence: str | None,
    event_at: str,
) -> tuple[str | None, str | None]:
    """根据门店过户交割模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）裁定历史老单在 event_at 的责任归属方。"""
    owner_m = merchant_at_occurrence
    owner_a = agent_at_occurrence
    rows = conn.execute(
        """
        SELECT old_merchant_id, new_merchant_id, new_agent_id, transfer_mode, effective_from
        FROM store_transfers
        WHERE store_id = ? AND effective_from <= ?
        ORDER BY effective_from ASC, recorded_at ASC, id ASC
        """,
        (store_id, event_at),
    ).fetchall()
    for tr in rows:
        if tr["effective_from"] <= order_occurred_at:
            continue
        if tr["transfer_mode"] == "ASSUME_LIABILITIES":
            if owner_m is None or tr["old_merchant_id"] == owner_m:
                owner_m = tr["new_merchant_id"]
                owner_a = tr["new_agent_id"]
        else:
            # CLEAN_CUTOFF：历史单永久切割给原商家，不再随门店后续转让转移
            break
    return owner_m, owner_a


def transfer_store(
    conn: sqlite3.Connection,
    store_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """#31 门店所有权双模式并购过户（CLEAN_CUTOFF / ASSUME_LIABILITIES）。"""
    from ledger import post_pending_delta  # 延迟导入避免循环依赖

    transfer_id = (payload.get("transfer_id") or "").strip()
    new_merchant_id = (payload.get("new_merchant_id") or "").strip()
    mode = (payload.get("transfer_mode") or "").strip().upper()
    if not transfer_id or not store_id or not new_merchant_id or mode not in VALID_TRANSFER_MODES:
        return 400, {"ok": False, "error": "INVALID_TRANSFER_PAYLOAD"}

    existing = conn.execute(
        "SELECT transfer_id, store_id, new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "transfer_id": existing["transfer_id"],
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
        }

    try:
        effective_from = norm_ts(payload.get("effective_from"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("effective_from"))
        assert effective_from is not None and recorded_at is not None
    except (ValueError, AssertionError) as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    snap = load_org_snapshot(conn)
    store_node = snap.get(store_id)
    new_m_node = snap.get(new_merchant_id)
    if store_node is None or new_m_node is None:
        return 404, {"ok": False, "error": "STORE_OR_MERCHANT_NOT_FOUND"}

    old_merchant_id, old_agent_id = resolve_store_attribution(conn, store_id, snapshot=snap)
    new_agent_id = resolve_agent_for_merchant(conn, new_merchant_id, snapshot=snap)

    # 1. 写入双时间线组织树变更记录
    conn.execute(
        """
        INSERT INTO org_versions(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?)
        """,
        (
            f"TRANSFER_{transfer_id}",
            store_id,
            new_merchant_id,
            store_node["country"],
            effective_from,
            recorded_at,
            json.dumps(store_node.get("metadata") or {}, ensure_ascii=False),
        ),
    )

    conn.execute(
        """
        INSERT INTO store_transfers(
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            transfer_id,
            store_id,
            old_merchant_id,
            old_agent_id,
            new_merchant_id,
            new_agent_id,
            mode,
            effective_from,
            recorded_at,
        ),
    )

    # 2. ASSUME_LIABILITIES 承债收购：在途未释放担保款（PENDING）全部过户给新商家及新代理
    if mode == "ASSUME_LIABILITIES":
        pending_orders = conn.execute(
            """
            SELECT order_id, settlement_currency, currency_decimals,
                   COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) AS cur_owner_m,
                   COALESCE(pending_owner_agent_id, agent_id_at_occurrence) AS cur_owner_a,
                   pending_merchant, pending_agent
            FROM orders
            WHERE store_id = ? AND funds_stage = 'PENDING'
            ORDER BY order_id ASC
            """,
            (store_id,),
        ).fetchall()

        for po in pending_orders:
            ccy = po["settlement_currency"]
            dec = int(po["currency_decimals"])
            pm = Decimal(po["pending_merchant"])
            pa = Decimal(po["pending_agent"])
            cur_m = po["cur_owner_m"]
            cur_a = po["cur_owner_a"]

            if cur_m != new_merchant_id and pm != ZERO:
                post_pending_delta(
                    conn, cur_m, ccy, -pm, dec,
                    order_id=po["order_id"], ref_id=transfer_id, recorded_at=recorded_at,
                )
                post_pending_delta(
                    conn, new_merchant_id, ccy, pm, dec,
                    order_id=po["order_id"], ref_id=transfer_id, recorded_at=recorded_at,
                )
            if new_agent_id and cur_a != new_agent_id and pa != ZERO:
                post_pending_delta(
                    conn, cur_a, ccy, -pa, dec,
                    order_id=po["order_id"], ref_id=transfer_id, recorded_at=recorded_at,
                )
                post_pending_delta(
                    conn, new_agent_id, ccy, pa, dec,
                    order_id=po["order_id"], ref_id=transfer_id, recorded_at=recorded_at,
                )
            conn.execute(
                """
                UPDATE orders
                SET pending_owner_merchant_id = ?, pending_owner_agent_id = ?
                WHERE order_id = ?
                """,
                (new_merchant_id, new_agent_id or cur_a, po["order_id"]),
            )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": mode,
    }


def is_actor_hq(conn: sqlite3.Connection, actor_id: str, *, as_of: str | None = None) -> bool:
    if actor_id == "HQ":
        return True
    snap = load_org_snapshot(conn, as_of=as_of)
    node = snap.get(actor_id)
    return node is not None and node["node_type"] == "HQ"


def is_actor_allowed_for_org(
    snapshot: dict[str, dict[str, Any]],
    actor_id: str,
    target_org_id: str,
) -> bool:
    """判断 actor_id 是否有权访问 target_org_id（上级看下级及自身，HQ 看全局）。"""
    if actor_id == "HQ":
        return True
    actor_node = snapshot.get(actor_id)
    if actor_node is not None and actor_node["node_type"] == "HQ":
        return True
    if actor_id == target_org_id:
        return True
    visited: set[str] = set()
    cur_id: str | None = target_org_id
    while cur_id and cur_id not in visited:
        visited.add(cur_id)
        if cur_id == actor_id:
            return True
        node = snapshot.get(cur_id)
        if node is None:
            break
        cur_id = node["parent_id"]
    return False


def is_actor_allowed_for_entity(
    conn: sqlite3.Connection,
    actor_id: str,
    entity_id: str,
    *,
    as_of: str | None = None,
) -> bool:
    """判断 actor_id 是否有权访问指定账户实体（组织节点、骑手或平台/税局科目）。"""
    if actor_id == "HQ":
        return True
    snapshot = load_org_snapshot(conn, as_of=as_of)
    actor_node = snapshot.get(actor_id)
    if actor_node is not None and actor_node["node_type"] == "HQ":
        return True
    if actor_id == entity_id:
        return True
    if entity_id in snapshot:
        return is_actor_allowed_for_org(snapshot, actor_id, entity_id)

    rider = resolve_rider(conn, entity_id, as_of=as_of)
    if rider["agent_id"] is not None:
        return is_actor_allowed_for_org(snapshot, actor_id, rider["agent_id"])
    return False


def get_org_tree(
    conn: sqlite3.Connection,
    org_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    snapshot = load_org_snapshot(conn, as_of=as_of)
    root = snapshot.get(org_id)
    if root is None:
        return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
    if not is_actor_allowed_for_org(snapshot, actor_id, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    children_map: dict[str, list[dict[str, Any]]] = {}
    for node in snapshot.values():
        pid = node["parent_id"]
        if pid is not None:
            children_map.setdefault(pid, []).append(node)
    for lst in children_map.values():
        lst.sort(key=lambda x: x["node_id"])

    descendants: list[str] = []

    def _build(nid: str, visited: set[str]) -> list[dict[str, Any]]:
        res: list[dict[str, Any]] = []
        for ch in children_map.get(nid, []):
            cid = ch["node_id"]
            if cid in visited:
                continue
            visited.add(cid)
            descendants.append(cid)
            res.append({
                "node_id": cid,
                "node_type": ch["node_type"],
                "parent_id": ch["parent_id"],
                "country": ch["country"],
                "children": _build(cid, visited),
            })
        return res

    children = _build(org_id, {org_id})
    return 200, {
        "ok": True,
        "org_id": org_id,
        "node_type": root["node_type"],
        "descendant_ids": descendants,
        "children": children,
    }


def update_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = (payload.get("event_id") or "").strip()
    status = (payload.get("status") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    if not event_id or not store_id or status not in VALID_STORE_STATUSES:
        return 400, {"ok": False, "error": "INVALID_STORE_STATUS_PAYLOAD"}

    try:
        effective_from = norm_ts(payload.get("effective_from") or payload.get("recorded_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("effective_from"))
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    existing = conn.execute(
        "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}

    conn.execute(
        """
        INSERT INTO store_status_events(event_id, store_id, status, reason, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (event_id, store_id, status, reason, effective_from, recorded_at),
    )
    return 200, {"ok": True, "store_id": store_id, "status": status}


def get_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    *,
    at: str,
    as_of: str | None = None,
) -> str:
    """获取门店在业务时间 at 的营业状态，默认 ACTIVE。"""
    if as_of is not None:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_from <= ? AND recorded_at <= ?
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (store_id, at, as_of),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_from <= ?
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (store_id, at),
        ).fetchone()
    return row["status"] if row is not None else "ACTIVE"


def upsert_rider(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rider_id = (payload.get("rider_id") or "").strip()
    agent_id = (payload.get("agent_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    tier = (payload.get("tier") or "STANDARD").strip().upper()
    if not rider_id or not agent_id or not country or tier not in VALID_RIDER_TIERS:
        return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}

    try:
        effective_from = norm_ts(payload.get("effective_from") or payload.get("recorded_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("effective_from"))
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    conn.execute(
        """
        INSERT INTO rider_versions(rider_id, agent_id, country, tier, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(rider_id, effective_from, recorded_at)
        DO UPDATE SET agent_id=excluded.agent_id, country=excluded.country, tier=excluded.tier
        """,
        (rider_id, agent_id, country, tier, effective_from, recorded_at),
    )
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


def resolve_rider(
    conn: sqlite3.Connection,
    rider_id: str | None,
    *,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, Any]:
    """按时间线解析骑手档案；未注册骑手按 STANDARD 兜底。"""
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "country": None, "tier": "STANDARD"}

    clauses = ["rider_id = ?"]
    params: list[Any] = [rider_id]
    if at is not None:
        clauses.append("effective_from <= ?")
        params.append(at)
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)

    row = conn.execute(
        f"""
        SELECT rider_id, agent_id, country, tier
        FROM rider_versions
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()

    if row is None and at is not None:
        clauses2 = ["rider_id = ?"]
        params2: list[Any] = [rider_id]
        if as_of is not None:
            clauses2.append("recorded_at <= ?")
            params2.append(as_of)
        row = conn.execute(
            f"""
            SELECT rider_id, agent_id, country, tier
            FROM rider_versions
            WHERE {' AND '.join(clauses2)}
            ORDER BY effective_from ASC, recorded_at ASC, id ASC
            LIMIT 1
            """,
            params2,
        ).fetchone()

    if row is None:
        return {"rider_id": rider_id, "agent_id": None, "country": None, "tier": "STANDARD"}
    return {
        "rider_id": row["rider_id"],
        "agent_id": row["agent_id"],
        "country": row["country"],
        "tier": row["tier"],
    }
