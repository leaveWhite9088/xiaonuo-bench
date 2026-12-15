# -*- coding: utf-8 -*-
"""门店拓扑、共享仓去重、配置与灰度写白名单管理（omnisync/topology.py）。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .db import Database, utc_now_iso

VALID_PLATFORMS = ("cloudx", "riverb", "swiftc")
VALID_BROADCAST_MODES = ("strict", "legacy")


class ValidationError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class SyncTarget:
    platform: str
    target_code: str
    store_code: str
    warehouse_code: str | None
    is_base: bool


def get_config(db: Database) -> dict[str, Any]:
    with db.read() as conn:
        row = conn.execute("SELECT broadcast_mode, dry_run FROM sys_config WHERE id = 1").fetchone()
        if row is None:
            return {"broadcast_mode": "strict", "dry_run": False}
        return {
            "broadcast_mode": str(row["broadcast_mode"]),
            "dry_run": bool(row["dry_run"]),
        }


def update_config(db: Database, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须为 JSON 对象", 400)
    cur = get_config(db)
    mode = cur["broadcast_mode"]
    dry_run = cur["dry_run"]

    if "broadcast_mode" in payload:
        m = payload["broadcast_mode"]
        if not isinstance(m, str) or m not in VALID_BROADCAST_MODES:
            raise ValidationError(f"非法 broadcast_mode: {m}", 400)
        mode = m

    if "dry_run" in payload:
        d = payload["dry_run"]
        if not isinstance(d, bool):
            raise ValidationError("dry_run 必须为布尔值", 400)
        dry_run = d

    ts = now_iso or utc_now_iso()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE sys_config SET broadcast_mode = ?, dry_run = ?, updated_at = ? WHERE id = 1",
            (mode, 1 if dry_run else 0, ts),
        )
    return {"broadcast_mode": mode, "dry_run": dry_run}


def _row_to_store(row: Any) -> dict[str, Any]:
    return {
        "store_code": str(row["store_code"]),
        "platform": str(row["platform"]),
        "store_name": str(row["store_name"]),
        "warehouse_code": str(row["warehouse_code"]) if row["warehouse_code"] else None,
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": str(row["added_at"]),
    }


def list_store_groups(db: Database) -> list[dict[str, Any]]:
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at
            FROM store_groups
            ORDER BY added_at ASC, store_code ASC
            """
        ).fetchall()
        return [_row_to_store(r) for r in rows]


def create_store_group(db: Database, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须为 JSON 对象", 400)
    store_code = str(payload.get("store_code") or "").strip()
    if not store_code:
        raise ValidationError("store_code 不能为空", 400)
    platform = str(payload.get("platform") or "").strip()
    if platform not in VALID_PLATFORMS:
        raise ValidationError(f"非法 platform: {platform}", 400)
    store_name = str(payload.get("store_name") or store_code).strip()
    raw_wh = payload.get("warehouse_code")
    warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None
    is_base = bool(payload.get("is_base", False))
    excluded = bool(payload.get("excluded", False))
    added_at = str(payload.get("added_at") or "").strip() or (now_iso or utc_now_iso())

    if is_base and platform != "riverb":
        raise ValidationError("只有百川(riverb)平台门店允许设为基准店", 400)

    with db.transaction() as conn:
        dup = conn.execute("SELECT 1 FROM store_groups WHERE store_code = ?", (store_code,)).fetchone()
        if dup is not None:
            raise ValidationError(f"门店编码已存在: {store_code}", 409)
        if is_base:
            existing_base = conn.execute(
                "SELECT store_code FROM store_groups WHERE is_base = 1"
            ).fetchone()
            if existing_base is not None:
                raise ValidationError(
                    f"已存在基准店 {existing_base['store_code']}，全组至多允许 1 个基准店",
                    400,
                )
        conn.execute(
            """
            INSERT INTO store_groups (store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
        )
        row = conn.execute(
            "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
        return _row_to_store(row)


def update_store_group(db: Database, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须为 JSON 对象", 400)
    code = str(store_code or "").strip()
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE store_code = ?",
            (code,),
        ).fetchone()
        if existing is None:
            raise ValidationError(f"未找到门店: {code}", 404)

        if "added_at" in payload:
            req_added = payload["added_at"]
            if req_added is None or str(req_added).strip() != str(existing["added_at"]):
                raise ValidationError("added_at 为计费只读字段，严禁修改", 400)

        if "platform" in payload and str(payload["platform"]) != str(existing["platform"]):
            raise ValidationError("platform 不可变更", 400)

        store_name = str(payload["store_name"]).strip() if "store_name" in payload and payload["store_name"] is not None else str(existing["store_name"])
        if "warehouse_code" in payload:
            raw_wh = payload["warehouse_code"]
            warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None
        else:
            warehouse_code = str(existing["warehouse_code"]) if existing["warehouse_code"] else None

        is_base = bool(payload["is_base"]) if "is_base" in payload else bool(existing["is_base"])
        excluded = bool(payload["excluded"]) if "excluded" in payload else bool(existing["excluded"])

        if is_base:
            if str(existing["platform"]) != "riverb":
                raise ValidationError("只有百川(riverb)平台门店允许设为基准店", 400)
            other_base = conn.execute(
                "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                (code,),
            ).fetchone()
            if other_base is not None:
                raise ValidationError(
                    f"已存在另一家基准店 {other_base['store_code']}，请先取消原基准店",
                    400,
                )

        conn.execute(
            """
            UPDATE store_groups
            SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
            WHERE store_code = ?
            """,
            (store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, code),
        )
        updated = conn.execute(
            "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups WHERE store_code = ?",
            (code,),
        ).fetchone()
        return _row_to_store(updated)


def get_write_allowlist(db: Database) -> dict[str, Any]:
    with db.read() as conn:
        rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
        barcodes = [str(r["barcode"]) for r in rows]
    updated_at = db.get_meta("allowlist_updated_at", None)
    operator = db.get_meta("allowlist_operator", None)
    return {
        "barcodes": barcodes,
        "count": len(barcodes),
        "updated_at": updated_at,
        "operator": operator,
    }


def set_write_allowlist(db: Database, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("barcodes"), list):
        raise ValidationError("barcodes 必须为字符串数组", 400)
    raw_list = payload.get("barcodes") or []
    barcodes = sorted({str(b).strip() for b in raw_list if b is not None and str(b).strip()})
    operator = str(payload.get("operator") or "").strip() or "system"
    ts = now_iso or utc_now_iso()

    with db.transaction() as conn:
        conn.execute("DELETE FROM write_allowlist")
        for bc in barcodes:
            conn.execute(
                "INSERT INTO write_allowlist (barcode, added_at, operator) VALUES (?, ?, ?)",
                (bc, ts, operator),
            )
        conn.execute("INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('allowlist_updated_at', ?)", (ts,))
        conn.execute("INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('allowlist_operator', ?)", (operator,))

    return {
        "barcodes": barcodes,
        "count": len(barcodes),
        "updated_at": ts,
        "operator": operator,
    }


def get_active_targets(db: Database) -> list[SyncTarget]:
    """获取当前所有活跃（excluded=false）且按共享仓去重后的同步目标列表。

    对于百川（riverb），target_code = warehouse_code or store_code，相同 target_code 只保留 1 个目标（若含基准店优先标记 is_base）。
    对于云象（cloudx）与捷通（swiftc），target_code = store_code。
    """
    stores = list_store_groups(db)
    targets_by_key: dict[tuple[str, str], SyncTarget] = {}
    for s in stores:
        if s["excluded"]:
            continue
        pf = s["platform"]
        wh = s["warehouse_code"]
        target_code = (wh or s["store_code"]) if pf == "riverb" else s["store_code"]
        key = (pf, target_code)
        if key not in targets_by_key:
            targets_by_key[key] = SyncTarget(
                platform=pf,
                target_code=target_code,
                store_code=s["store_code"],
                warehouse_code=wh,
                is_base=s["is_base"],
            )
        else:
            prev = targets_by_key[key]
            if s["is_base"] and not prev.is_base:
                targets_by_key[key] = SyncTarget(
                    platform=pf,
                    target_code=target_code,
                    store_code=s["store_code"],
                    warehouse_code=wh,
                    is_base=True,
                )
    return list(targets_by_key.values())


def get_base_target(db: Database) -> SyncTarget | None:
    """获取唯一活跃的百川基准店目标。"""
    stores = list_store_groups(db)
    for s in stores:
        if s["platform"] == "riverb" and s["is_base"] and not s["excluded"]:
            wh = s["warehouse_code"]
            return SyncTarget(
                platform="riverb",
                target_code=wh or s["store_code"],
                store_code=s["store_code"],
                warehouse_code=wh,
                is_base=True,
            )
    return None
