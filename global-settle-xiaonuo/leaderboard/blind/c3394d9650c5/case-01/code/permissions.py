# -*- coding: utf-8 -*-
"""可见性（信任域）判定：上级看下属与自身、同级互看、下级查上级或跨分支一律拦截。

骑手不是组织树节点，判定时把它挂在其所属区域代理（``agent_id``）名下，
于是「代理看名下骑手」与「代理之间互不可见」都自然成立。
"""
from __future__ import annotations


def _chain(nodes: dict, target: str, extra_parent: str | None = None) -> list[str]:
    """自底向上的祖先链（含自身）；用于判定 actor 是否为 target 的上级。"""
    chain: list[str] = []
    seen: set[str] = set()
    current = target
    first = True
    while current and current not in seen:
        seen.add(current)
        chain.append(current)
        row = nodes.get(current)
        if row is not None:
            current = row.get("parent_id")
        elif first and extra_parent:
            current = extra_parent
        else:
            current = None
        first = False
    return chain


def can_view(nodes: dict, actor: str | None, target: str, extra_parent: str | None = None) -> bool:
    """actor 能否读取 target 的数据。"""
    actor = (actor or "HQ").strip() or "HQ"
    if actor == "HQ" or actor == target:
        return True
    if actor in _chain(nodes, target, extra_parent):
        return True  # 上级看下属
    actor_row = nodes.get(actor)
    target_row = nodes.get(target)
    target_parent = target_row.get("parent_id") if target_row is not None else extra_parent
    if actor_row is not None and target_parent and actor_row.get("parent_id") == target_parent:
        return True  # 同级互看（同一父节点下的兄弟节点）
    return False
