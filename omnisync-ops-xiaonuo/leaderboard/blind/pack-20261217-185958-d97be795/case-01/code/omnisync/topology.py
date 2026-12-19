# -*- coding: utf-8 -*-
"""门店拓扑与共享仓去重辅助（omnisync/topology.py）。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .db import Database


def normalize_wh(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def store_target_code(store: dict[str, Any]) -> str:
    """计算门店读写目标码：百川优先 warehouse_code，其余平台使用 store_code。"""
    if store["platform"] == "riverb":
        wh = normalize_wh(store.get("warehouse_code"))
        return wh if wh else str(store["store_code"])
    return str(store["store_code"])


@dataclass(frozen=True)
class TargetGroup:
    """去重后的活跃读写目标（共享仓仅占一个实例）。"""

    platform: str
    target_code: str
    store_code: str
    warehouse_code: str | None
    member_stores: tuple[str, ...]
    is_base: bool


def load_active_stores(db: Database) -> list[dict[str, Any]]:
    rows = db.query_all(
        "SELECT * FROM store_groups WHERE excluded = 0 ORDER BY platform ASC, store_code ASC"
    )
    return rows


def load_active_targets(db: Database) -> dict[str, list[TargetGroup]]:
    """返回各平台去重后的活跃目标集合（排除 excluded=1 门店，百川按目标仓去重）。"""
    by_platform: dict[str, dict[str, dict[str, Any]]] = {
        "cloudx": {},
        "riverb": {},
        "swiftc": {},
    }
    for s in load_active_stores(db):
        plat = s["platform"]
        tc = store_target_code(s)
        bucket = by_platform.setdefault(plat, {})
        if tc not in bucket:
            bucket[tc] = {
                "platform": plat,
                "target_code": tc,
                "store_code": s["store_code"],
                "warehouse_code": tc if plat == "riverb" else normalize_wh(s.get("warehouse_code")),
                "members": [s["store_code"]],
                "is_base": bool(s["is_base"]),
            }
        else:
            bucket[tc]["members"].append(s["store_code"])
            if s["is_base"]:
                bucket[tc]["is_base"] = True
                bucket[tc]["store_code"] = s["store_code"]

    result: dict[str, list[TargetGroup]] = {}
    for plat, mapping in by_platform.items():
        groups = [
            TargetGroup(
                platform=plat,
                target_code=info["target_code"],
                store_code=info["store_code"],
                warehouse_code=info["warehouse_code"],
                member_stores=tuple(info["members"]),
                is_base=info["is_base"],
            )
            for info in sorted(mapping.values(), key=lambda x: x["target_code"])
        ]
        result[plat] = groups
    return result


def find_active_base_store(db: Database) -> TargetGroup | None:
    targets = load_active_targets(db)
    for t in targets.get("riverb", []):
        if t.is_base:
            return t
    return None
