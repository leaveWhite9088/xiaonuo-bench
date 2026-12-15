# -*- coding: utf-8 -*-
"""配置域：门店同步组（拓扑）、写白名单、运行时配置。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import util

PLATFORMS = ("cloudx", "riverb", "swiftc")


class ValidationError(Exception):
    """业务校验失败（HTTP 400/409）。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------------------
# 运行时配置
# --------------------------------------------------------------------------
DEFAULT_CONFIG = {"broadcast_mode": "strict", "dry_run": False}


def get_config(conn: sqlite3.Connection) -> dict[str, Any]:
    values = dict(DEFAULT_CONFIG)
    for row in conn.execute("SELECT key, value FROM app_config").fetchall():
        values[row["key"]] = row["value"]
    mode = str(values.get("broadcast_mode") or "strict")
    if mode not in ("strict", "legacy"):
        mode = "strict"
    dry = values.get("dry_run")
    dry_run = str(dry).lower() in ("1", "true", "yes") if isinstance(dry, str) else bool(dry)
    return {"broadcast_mode": mode, "dry_run": dry_run}


def update_config(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须是 JSON 对象")
    if "broadcast_mode" in payload:
        mode = payload.get("broadcast_mode")
        if mode not in ("strict", "legacy"):
            raise ValidationError("broadcast_mode 只能是 strict 或 legacy")
        conn.execute(
            "INSERT INTO app_config(key, value) VALUES('broadcast_mode', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(mode),),
        )
    if "dry_run" in payload:
        dry = payload.get("dry_run")
        if not isinstance(dry, bool):
            raise ValidationError("dry_run 必须是布尔值")
        conn.execute(
            "INSERT INTO app_config(key, value) VALUES('dry_run', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("1" if dry else "0",),
        )
    return get_config(conn)


# --------------------------------------------------------------------------
# 门店同步组
# --------------------------------------------------------------------------
def _row_to_store(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "store_code": row["store_code"],
        "platform": row["platform"],
        "store_name": row["store_name"],
        "warehouse_code": row["warehouse_code"],
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": row["added_at"],
    }


def list_stores(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM store_groups ORDER BY platform, store_code"
    ).fetchall()
    return [_row_to_store(r) for r in rows]


def get_store(conn: sqlite3.Connection, store_code: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM store_groups WHERE store_code = ?", (store_code,)
    ).fetchone()
    return _row_to_store(row) if row else None


def _validate_base_uniqueness(
    conn: sqlite3.Connection, is_base: bool, platform: str, exclude_code: str | None = None
) -> None:
    if not is_base:
        return
    if platform != "riverb":
        raise ValidationError("只有百川（riverb）平台门店允许设为基准店")
    rows = conn.execute(
        "SELECT store_code, platform FROM store_groups WHERE is_base = 1"
    ).fetchall()
    for row in rows:
        if exclude_code and row["store_code"] == exclude_code:
            continue
        if row["platform"] != "riverb":
            raise ValidationError("已存在基准店，必须先取消原基准店")
        raise ValidationError("已存在基准店，必须先取消原基准店")


def create_store(conn: sqlite3.Connection, payload: dict[str, Any], now: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须是 JSON 对象")
    store_code = str(payload.get("store_code") or "").strip()
    if not store_code:
        raise ValidationError("store_code 不能为空")
    platform = str(payload.get("platform") or "").strip()
    if platform not in PLATFORMS:
        raise ValidationError("platform 只能是 cloudx / riverb / swiftc")
    store_name = str(payload.get("store_name") or store_code)
    warehouse_code = payload.get("warehouse_code")
    warehouse_code = str(warehouse_code).strip() if warehouse_code not in (None, "") else None
    is_base = bool(payload.get("is_base"))
    excluded = bool(payload.get("excluded"))
    added_at = payload.get("added_at")
    added_at = str(added_at) if added_at else now

    exists = conn.execute(
        "SELECT 1 FROM store_groups WHERE store_code = ?", (store_code,)
    ).fetchone()
    if exists:
        raise ValidationError(f"store_code 已存在：{store_code}", status=409)
    _validate_base_uniqueness(conn, is_base, platform)
    conn.execute(
        "INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
    )
    return get_store(conn, store_code) or {}


def patch_store(conn: sqlite3.Connection, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须是 JSON 对象")
    current = get_store(conn, store_code)
    if current is None:
        raise ValidationError(f"门店不存在：{store_code}", status=404)
    if "added_at" in payload:
        incoming = payload.get("added_at")
        if incoming is not None and str(incoming) != current["added_at"]:
            raise ValidationError("added_at 为计费只读字段，禁止修改")
    fields: dict[str, Any] = {}
    if "store_name" in payload:
        fields["store_name"] = str(payload.get("store_name") or "")
    if "warehouse_code" in payload:
        wh = payload.get("warehouse_code")
        fields["warehouse_code"] = str(wh).strip() if wh not in (None, "") else None
    if "excluded" in payload:
        fields["excluded"] = 1 if payload.get("excluded") else 0
    if "is_base" in payload:
        want_base = bool(payload.get("is_base"))
        platform = current["platform"]
        if want_base:
            _validate_base_uniqueness(conn, True, platform, exclude_code=store_code)
            fields["is_base"] = 1
        else:
            fields["is_base"] = 0
    if not fields:
        return current
    assignments = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE store_groups SET {assignments} WHERE store_code = ?",
        (*fields.values(), store_code),
    )
    return get_store(conn, store_code) or {}


# --------------------------------------------------------------------------
# 写白名单
# --------------------------------------------------------------------------
def get_allowlist(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT barcode FROM write_allowlist ORDER BY barcode"
    ).fetchall()
    barcodes = [r["barcode"] for r in rows]
    meta = conn.execute("SELECT updated_at, operator FROM allowlist_meta WHERE id = 1").fetchone()
    return {
        "barcodes": barcodes,
        "count": len(barcodes),
        "updated_at": meta["updated_at"] if meta else None,
        "operator": meta["operator"] if meta else None,
    }


def set_allowlist(conn: sqlite3.Connection, payload: dict[str, Any], now: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须是 JSON 对象")
    raw = payload.get("barcodes")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValidationError("barcodes 必须是数组")
    barcodes = sorted({str(b).strip() for b in raw if str(b).strip()})
    operator = payload.get("operator")
    operator = str(operator) if operator not in (None, "") else None
    conn.execute("DELETE FROM write_allowlist")
    conn.executemany(
        "INSERT INTO write_allowlist(barcode, operator, updated_at) VALUES(?,?,?)",
        [(b, operator, now) for b in barcodes],
    )
    conn.execute(
        "INSERT INTO allowlist_meta(id, updated_at, operator) VALUES(1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at, operator = excluded.operator",
        (now, operator),
    )
    return get_allowlist(conn)


def allowed_barcodes(conn: sqlite3.Connection) -> set[str]:
    return {r["barcode"] for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()}


# --------------------------------------------------------------------------
# 活跃目标（拓扑派生）
# --------------------------------------------------------------------------
def active_targets(conn: sqlite3.Connection, platform: str) -> list[dict[str, Any]]:
    """返回该平台的活跃写入目标。

    - ``excluded`` 门店彻底摘除（403 门店），绝不发起任何平台读写；
    - 百川共享仓去重：以写入目标码（有 warehouse_code 用之，否则用 store_code）为键，
      同一共享仓只轮询一次、只写一次。
    """
    rows = conn.execute(
        "SELECT * FROM store_groups WHERE platform = ? AND excluded = 0 ORDER BY store_code",
        (platform,),
    ).fetchall()
    targets: dict[str, dict[str, Any]] = {}
    for row in rows:
        warehouse = row["warehouse_code"]
        code = warehouse or row["store_code"]
        if platform == "riverb":
            target = {
                "target_code": code,
                "store_code": row["store_code"],
                "warehouse_code": warehouse,
                "is_base": bool(row["is_base"]),
            }
            prev = targets.get(code)
            if prev is None or row["store_code"] < prev["store_code"]:
                targets[code] = target
        else:
            targets[code] = {
                "target_code": code,
                "store_code": row["store_code"],
                "warehouse_code": warehouse,
                "is_base": False,
            }
    return list(targets.values())


def base_store(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM store_groups WHERE is_base = 1 AND platform = 'riverb' AND excluded = 0"
    ).fetchone()
    return _row_to_store(row) if row else None


def base_target_code(store: dict[str, Any] | None) -> str | None:
    if not store:
        return None
    return store.get("warehouse_code") or store.get("store_code")
