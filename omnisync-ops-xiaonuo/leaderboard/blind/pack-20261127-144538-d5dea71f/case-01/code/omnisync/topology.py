# -*- coding: utf-8 -*-
"""门店同步组拓扑管理（topology.py）。"""
from __future__ import annotations

from typing import Any

from .db import Database

VALID_PLATFORMS = ("cloudx", "riverb", "swiftc")


class TopologyError(ValueError):
    """门店拓扑校验错误。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def target_code_for_store(store: dict[str, Any]) -> str:
    wh = store.get("warehouse_code")
    if wh and str(wh).strip():
        return str(wh).strip()
    return str(store["store_code"]).strip()


def _format_store_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "store_code": row["store_code"],
        "platform": row["platform"],
        "store_name": row["store_name"],
        "warehouse_code": row["warehouse_code"],
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": row["added_at"],
    }


def list_stores(db: Database) -> list[dict[str, Any]]:
    rows = db.query_all(
        "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups ORDER BY added_at ASC, store_code ASC"
    )
    return [_format_store_row(r) for r in rows]


def create_store(db: Database, payload: dict[str, Any], now_s: str) -> dict[str, Any]:
    store_code = str(payload.get("store_code") or "").strip()
    platform = str(payload.get("platform") or "").strip().lower()
    store_name = str(payload.get("store_name") or "").strip()
    wh_raw = payload.get("warehouse_code")
    warehouse_code = str(wh_raw).strip() if wh_raw is not None and str(wh_raw).strip() else None
    is_base = bool(payload.get("is_base", False))
    excluded = bool(payload.get("excluded", False))
    added_at = str(payload.get("added_at") or "").strip() or now_s

    if not store_code:
        raise TopologyError(400, "store_code 不能为空")
    if platform not in VALID_PLATFORMS:
        raise TopologyError(400, f"无效 platform: {platform}")
    if not store_name:
        raise TopologyError(400, "store_name 不能为空")
    if is_base and platform != "riverb":
        raise TopologyError(400, "只有 riverb 平台门店允许设为基准店")

    with db.tx() as conn:
        exists = conn.execute("SELECT 1 FROM store_groups WHERE store_code = ?", (store_code,)).fetchone()
        if exists:
            raise TopologyError(409, f"store_code 已存在: {store_code}")
        if is_base:
            base_row = conn.execute("SELECT store_code FROM store_groups WHERE is_base = 1").fetchone()
            if base_row:
                raise TopologyError(400, f"已存在基准店 {base_row['store_code']}，请先取消原基准店")
        conn.execute(
            """
            INSERT INTO store_groups (store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (store_code, platform, store_name, warehouse_code, int(is_base), int(excluded), added_at),
        )
        row = conn.execute(
            "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
    return _format_store_row(dict(row))


def patch_store(db: Database, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    with db.tx() as conn:
        cur = conn.execute(
            "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
        if not cur:
            raise TopologyError(404, f"门店不存在: {store_code}")
        cur_d = dict(cur)

        if "added_at" in payload and payload["added_at"] is not None:
            if str(payload["added_at"]).strip() != cur_d["added_at"]:
                raise TopologyError(400, "added_at 为计费只读字段，严禁修改")

        new_name = str(payload["store_name"]).strip() if "store_name" in payload and payload["store_name"] is not None else cur_d["store_name"]
        if not new_name:
            raise TopologyError(400, "store_name 不能为空")

        if "warehouse_code" in payload:
            wh_raw = payload["warehouse_code"]
            new_wh = str(wh_raw).strip() if wh_raw is not None and str(wh_raw).strip() else None
        else:
            new_wh = cur_d["warehouse_code"]

        new_is_base = bool(payload["is_base"]) if "is_base" in payload else bool(cur_d["is_base"])
        new_excluded = bool(payload["excluded"]) if "excluded" in payload else bool(cur_d["excluded"])

        if new_is_base and cur_d["platform"] != "riverb":
            raise TopologyError(400, "只有 riverb 平台门店允许设为基准店")
        if new_is_base:
            other_base = conn.execute(
                "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                (store_code,),
            ).fetchone()
            if other_base:
                raise TopologyError(400, f"已存在基准店 {other_base['store_code']}，请先取消原基准店")

        conn.execute(
            """
            UPDATE store_groups
            SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
            WHERE store_code = ?
            """,
            (new_name, new_wh, int(new_is_base), int(new_excluded), store_code),
        )
        row = conn.execute(
            "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
    return _format_store_row(dict(row))


def get_active_targets(db: Database, platform: str | None = None) -> list[dict[str, Any]]:
    """返回排除 excluded=1 并按 (platform, target_code) 去重后的活跃目标列表。"""
    sql = "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE excluded = 0"
    params: tuple[Any, ...] = ()
    if platform:
        sql += " AND platform = ?"
        params = (platform,)
    sql += " ORDER BY is_base DESC, added_at ASC, store_code ASC"
    rows = db.query_all(sql, params)
    seen: set[tuple[str, str]] = set()
    targets: list[dict[str, Any]] = []
    for r in rows:
        tcode = target_code_for_store(r)
        key = (r["platform"], tcode)
        if key in seen:
            continue
        seen.add(key)
        targets.append(
            {
                "platform": r["platform"],
                "target_code": tcode,
                "store_code": r["store_code"],
                "warehouse_code": r["warehouse_code"],
                "is_base": bool(r["is_base"]),
            }
        )
    return targets


def get_base_store(db: Database) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE is_base = 1 AND excluded = 0 LIMIT 1"
    )
    if not row:
        return None
    d = _format_store_row(row)
    d["target_code"] = target_code_for_store(d)
    return d
