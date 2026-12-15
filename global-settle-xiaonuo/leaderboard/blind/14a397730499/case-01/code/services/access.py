# -*- coding: utf-8 -*-
"""可见性（访问控制）：上级能看下级及自身；同级互看、下级查上级、跨分支一律 403。

- 缺省身份为 HQ（契约规定未传 X-Actor-Id 视为 HQ）；任何“当前类型为 HQ”的节点同样拥有全局可见性。
- 祖先链按组织树的当前版本判断（权限看的是现在的汇报关系，而不是历史归属）。
- 骑手属于区域代理名下：骑手可看自己，其代理及代理的上级可看该骑手。
"""
from __future__ import annotations

import sqlite3

from core.errors import ApiError, forbidden
from domain.org import HQ_ID, TYPE_HQ
from services.order_repo import load_order


def is_hq(conn: sqlite3.Connection, orgs, actor_id: str) -> bool:
    if actor_id == HQ_ID:
        return True
    node = orgs.current(conn, actor_id)
    return node is not None and node.node_type == TYPE_HQ


def ensure_node_visible(conn: sqlite3.Connection, orgs, actor_id: str, node_id: str) -> None:
    """actor 必须是 node 自己或它的上级。"""
    if actor_id == node_id or is_hq(conn, orgs, actor_id):
        return
    for ancestor in orgs.lineage(conn, node_id):
        if ancestor.node_id == actor_id:
            return
    raise forbidden(f"{actor_id} 无权查看 {node_id}")


def ensure_entity_visible(conn: sqlite3.Connection, orgs, riders, actor_id: str, entity_id: str) -> None:
    """账户查询的主体既可能是组织节点，也可能是骑手。"""
    if actor_id == entity_id or is_hq(conn, orgs, actor_id):
        return
    if orgs.current(conn, entity_id) is not None:
        ensure_node_visible(conn, orgs, actor_id, entity_id)
        return
    rider = riders.current(conn, entity_id)
    if rider is not None and rider.agent_id is not None:
        if any(node.node_id == actor_id for node in orgs.lineage(conn, rider.agent_id)):
            return
    raise forbidden(f"{actor_id} 无权查看 {entity_id}")


def ensure_order_visible(conn: sqlite3.Connection, orgs, actor_id: str, order: sqlite3.Row) -> None:
    """订单对 HQ、门店归属链上的上级以及实际配送骑手可见。"""
    if is_hq(conn, orgs, actor_id):
        return
    if order["rider_id"] is not None and order["rider_id"] == actor_id:
        return
    ensure_node_visible(conn, orgs, actor_id, order["store_id"])


def ensure_dispute_visible(conn: sqlite3.Connection, orgs, riders, actor_id: str, dispute: sqlite3.Row) -> None:
    """争议对 HQ、涉案商家的上级链以及涉案订单的可见方开放。"""
    if is_hq(conn, orgs, actor_id):
        return
    try:
        ensure_entity_visible(conn, orgs, riders, actor_id, dispute["merchant_id"])
        return
    except ApiError:
        pass
    order = load_order(conn, dispute["order_id"])
    if order is None:
        raise forbidden(f"{actor_id} 无权查看争议 {dispute['dispute_id']}")
    ensure_order_visible(conn, orgs, actor_id, order)
