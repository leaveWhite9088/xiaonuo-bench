# -*- coding: utf-8 -*-
"""组织架构 / 门店状态 / 骑手档案：双时间线（生效时间 effective_from + 系统知晓时间 recorded_at）与层级鉴权。"""
from __future__ import annotations

from money import ApiError, jdump, jload, parse_ts, require_str

NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
PARENT_TYPE = {"HQ": None, "AGENT": "HQ", "MERCHANT": "AGENT", "STORE": "MERCHANT"}
STORE_STATUSES = ("ACTIVE", "PAUSED", "CLOSED")
RIDER_TIERS = ("STANDARD", "GOLD", "NEWBIE")
PLATFORM_ENTITIES = ("PLATFORM", "HQ")


def node_version(conn, node_id: str, eff_cut: str | None = None, rec_cut: str | None = None):
    sql = "SELECT * FROM org_versions WHERE node_id=?"
    args: list = [node_id]
    if eff_cut:
        sql += " AND effective_from<=?"
        args.append(eff_cut)
    if rec_cut:
        sql += " AND recorded_at<=?"
        args.append(rec_cut)
    sql += " ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1"
    return conn.execute(sql, args).fetchone()


def ancestors(conn, node_id: str, eff_cut: str | None = None, rec_cut: str | None = None) -> list[str]:
    """自下而上的祖先 id 列表（不含自身）。"""
    out: list[str] = []
    cur = node_id
    for _ in range(8):
        v = node_version(conn, cur, eff_cut, rec_cut)
        if v is None or not v["parent_id"] or v["parent_id"] in out:
            break
        out.append(v["parent_id"])
        cur = v["parent_id"]
    return out


def is_super(actor: str) -> bool:
    return actor in ("HQ", "PLATFORM")


def can_view_node(conn, actor: str, node_id: str, eff_cut=None, rec_cut=None) -> bool:
    """上级可看下级及自身；同级、下级看上级、跨分支一律拒绝。"""
    if is_super(actor) or actor == node_id:
        return True
    av = node_version(conn, actor)
    if av is not None and av["node_type"] == "HQ":
        return True
    return actor in ancestors(conn, node_id, eff_cut, rec_cut)


def rider_version(conn, rider_id: str, eff_cut: str | None = None):
    sql = "SELECT * FROM rider_versions WHERE rider_id=?"
    args: list = [rider_id]
    if eff_cut:
        sql += " AND effective_from<=?"
        args.append(eff_cut)
    sql += " ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1"
    return conn.execute(sql, args).fetchone()


def can_view_rider(conn, actor: str, rider_id: str) -> bool:
    if is_super(actor) or actor == rider_id:
        return True
    rv = rider_version(conn, rider_id)
    if rv is None:
        return False
    agent = rv["agent_id"]
    return bool(agent) and can_view_node(conn, actor, agent)


def store_status_at(conn, store_id: str, at: str) -> str:
    row = conn.execute(
        "SELECT status FROM store_status_events WHERE store_id=? AND effective_from<=? "
        "ORDER BY effective_from DESC, recorded_at DESC LIMIT 1", (store_id, at)).fetchone()
    return row["status"] if row else "ACTIVE"


def resolve_attribution(conn, store_id: str, at: str | None) -> tuple[str | None, str | None]:
    """返回 (merchant_id, agent_id)：按事发时刻（生效时间线）追溯归属。"""
    sv = node_version(conn, store_id, at)
    if sv is None:
        sv = node_version(conn, store_id)
    if sv is None:
        return None, None
    merchant = sv["parent_id"]
    agent = None
    if merchant:
        mv = node_version(conn, merchant, at) or node_version(conn, merchant)
        agent = mv["parent_id"] if mv else None
    return merchant, agent


# ------------------------------------------------------------------ 写接口
def upsert_org(db, payload: dict) -> tuple[int, dict]:
    change_id = require_str(payload, "change_id")
    node_id = require_str(payload, "node_id")
    node_type = payload.get("node_type")
    if node_type not in NODE_TYPES:
        raise ApiError(400, "INVALID_NODE_TYPE", "node_type 非法")
    parent_id = payload.get("parent_id")
    if parent_id is not None and (not isinstance(parent_id, str) or not parent_id.strip()):
        parent_id = None
    if node_type == "HQ" and parent_id is not None:
        raise ApiError(400, "INVALID_PARENT", "HQ 不允许有上级")
    if node_type != "HQ" and parent_id is None:
        raise ApiError(400, "INVALID_PARENT", f"{node_type} 必须指定 parent_id")
    if parent_id == node_id:
        raise ApiError(400, "INVALID_PARENT", "不能以自身为上级")
    eff = parse_ts(payload.get("effective_from"), "effective_from")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or eff
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    with db.transaction() as conn:
        if parent_id is not None:
            pv = node_version(conn, parent_id)
            if pv is not None and pv["node_type"] != PARENT_TYPE[node_type]:
                raise ApiError(400, "INVALID_PARENT", f"{node_type} 的上级必须是 {PARENT_TYPE[node_type]}")
        existing = node_version(conn, node_id)
        if existing is not None and existing["node_type"] != node_type:
            raise ApiError(409, "NODE_TYPE_CONFLICT", "已有节点不允许变更层级类型")
        if conn.execute("SELECT 1 FROM org_versions WHERE change_id=?", (change_id,)).fetchone() is None:
            conn.execute(
                "INSERT INTO org_versions(change_id,node_id,node_type,parent_id,country,effective_from,recorded_at,metadata)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (change_id, node_id, node_type, parent_id, payload.get("country"), eff, rec, jdump(meta)))
    return 200, {"ok": True, "node_id": node_id, "node_type": node_type,
                 "parent_id": parent_id, "effective_from": eff}


def update_store_status(db, store_id: str, payload: dict) -> tuple[int, dict]:
    event_id = require_str(payload, "event_id")
    status = payload.get("status")
    if status not in STORE_STATUSES:
        raise ApiError(400, "INVALID_STATUS", "status 非法")
    eff = parse_ts(payload.get("effective_from"), "effective_from")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or eff
    with db.transaction() as conn:
        sv = node_version(conn, store_id)
        if sv is None or sv["node_type"] != "STORE":
            raise ApiError(404, "STORE_NOT_FOUND", store_id)
        if conn.execute("SELECT 1 FROM store_status_events WHERE event_id=?", (event_id,)).fetchone() is None:
            conn.execute(
                "INSERT INTO store_status_events(event_id,store_id,status,reason,effective_from,recorded_at)"
                " VALUES (?,?,?,?,?,?)", (event_id, store_id, status, payload.get("reason"), eff, rec))
    return 200, {"ok": True, "store_id": store_id, "status": status}


def upsert_rider(db, payload: dict) -> tuple[int, dict]:
    rider_id = require_str(payload, "rider_id")
    agent_id = payload.get("agent_id")
    tier = payload.get("tier", "STANDARD")
    if tier not in RIDER_TIERS:
        raise ApiError(400, "INVALID_TIER", "tier 非法")
    eff = parse_ts(payload.get("effective_from"), "effective_from")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or eff
    with db.transaction() as conn:
        dup = conn.execute(
            "SELECT 1 FROM rider_versions WHERE rider_id=? AND effective_from=? AND recorded_at=? AND tier=? AND agent_id IS ?",
            (rider_id, eff, rec, tier, agent_id)).fetchone()
        if dup is None:
            conn.execute(
                "INSERT INTO rider_versions(rider_id,agent_id,country,tier,effective_from,recorded_at) VALUES (?,?,?,?,?,?)",
                (rider_id, agent_id, payload.get("country"), tier, eff, rec))
    return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}


# ------------------------------------------------------------------ 读接口
def get_org_tree(db, actor: str, org_id: str, query: dict) -> tuple[int, dict]:
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        root = node_version(conn, org_id, as_of, as_of)
        if root is None:
            raise ApiError(404, "ORG_NOT_FOUND", org_id)
        if not can_view_node(conn, actor, org_id, as_of, as_of):
            raise ApiError(403, "FORBIDDEN")
        latest: dict[str, dict] = {}
        sql = "SELECT * FROM org_versions"
        args: list = []
        conds = []
        if as_of:
            conds += ["effective_from<=?", "recorded_at<=?"]
            args += [as_of, as_of]
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY effective_from ASC, recorded_at ASC, id ASC"
        for r in conn.execute(sql, args).fetchall():
            latest[r["node_id"]] = r
        kids: dict[str, list] = {}
        for nid, r in latest.items():
            if r["parent_id"]:
                kids.setdefault(r["parent_id"], []).append(r)
        descendants: list[str] = []

        def build(nid: str, depth: int = 0) -> list[dict]:
            out = []
            for c in sorted(kids.get(nid, []), key=lambda x: x["node_id"]):
                if depth > 8:
                    break
                descendants.append(c["node_id"])
                out.append({"node_id": c["node_id"], "node_type": c["node_type"],
                            "parent_id": c["parent_id"], "country": c["country"],
                            "children": build(c["node_id"], depth + 1)})
            return out

        children = build(org_id)
        return 200, {"ok": True, "org_id": org_id, "node_type": root["node_type"],
                     "descendant_ids": sorted(descendants), "children": children}
    finally:
        conn.close()
