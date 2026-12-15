# -*- coding: utf-8 -*-
"""门店拓扑管理、共享仓去重、排除隔离与灰度白名单配置（omnisync/topology.py）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .clock import format_iso_utc
from .db import Database

VALID_PLATFORMS = ("cloudx", "riverb", "swiftc")
VALID_BROADCAST_MODES = ("strict", "legacy")


class ValidationError(Exception):
    """请求校验或业务规则冲突异常。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ActiveTarget:
    """去重且排除 403 门店后的活跃读写目标（百川按共享仓去重）。"""

    platform: str
    target_code: str
    store_code: str
    warehouse_code: str | None
    is_base: bool


def _row_to_store_dict(row: Any) -> dict[str, Any]:
    return {
        "store_code": str(row["store_code"]),
        "platform": str(row["platform"]),
        "store_name": str(row["store_name"]),
        "warehouse_code": row["warehouse_code"] if row["warehouse_code"] else None,
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": str(row["added_at"]),
    }


def _normalize_bool(val: Any, field_name: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    raise ValidationError(f"Field '{field_name}' must be a boolean", 400)


class TopologyManager:
    """负责系统配置、门店同步组拓扑不变量及写白名单读写。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    # --- 全局运行配置 ---
    def get_config(self) -> dict[str, Any]:
        with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT key, value FROM system_config WHERE key IN ('broadcast_mode', 'dry_run');"
            ).fetchall()
            kv = {str(r["key"]): str(r["value"]) for r in rows}
        mode = kv.get("broadcast_mode", "strict")
        if mode not in VALID_BROADCAST_MODES:
            mode = "strict"
        dry_run = kv.get("dry_run", "0") == "1"
        return {"broadcast_mode": mode, "dry_run": dry_run}

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("Config payload must be a JSON object", 400)
        new_mode: str | None = None
        new_dry_run: bool | None = None
        if "broadcast_mode" in payload:
            m = payload["broadcast_mode"]
            if not isinstance(m, str) or m not in VALID_BROADCAST_MODES:
                raise ValidationError(f"Invalid broadcast_mode: {m!r}; expected strict or legacy", 400)
            new_mode = m
        if "dry_run" in payload:
            new_dry_run = _normalize_bool(payload["dry_run"], "dry_run")

        with self.db.write_tx() as conn:
            if new_mode is not None:
                conn.execute(
                    "INSERT INTO system_config(key, value) VALUES ('broadcast_mode', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                    (new_mode,),
                )
            if new_dry_run is not None:
                conn.execute(
                    "INSERT INTO system_config(key, value) VALUES ('dry_run', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                    ("1" if new_dry_run else "0",),
                )
        return self.get_config()

    # --- 门店同步组 ---
    def list_stores(self) -> list[dict[str, Any]]:
        with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at "
                "FROM store_groups ORDER BY added_at ASC, store_code ASC;"
            ).fetchall()
        return [_row_to_store_dict(r) for r in rows]

    def create_store(self, payload: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("Store payload must be a JSON object", 400)
        store_code = str(payload.get("store_code") or "").strip()
        if not store_code:
            raise ValidationError("store_code is required", 400)
        platform = str(payload.get("platform") or "").strip().lower()
        if platform not in VALID_PLATFORMS:
            raise ValidationError(f"Invalid platform: {platform!r}", 400)
        store_name = str(payload.get("store_name") or "").strip()
        if not store_name:
            raise ValidationError("store_name is required", 400)

        raw_wh = payload.get("warehouse_code")
        warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None

        is_base = _normalize_bool(payload.get("is_base", False), "is_base")
        excluded = _normalize_bool(payload.get("excluded", False), "excluded")

        if is_base and platform != "riverb":
            raise ValidationError("Only riverb stores can be configured as base store (is_base=true)", 400)

        raw_added = payload.get("added_at")
        added_at = str(raw_added).strip() if raw_added is not None and str(raw_added).strip() else format_iso_utc(now_dt)

        with self.db.write_tx() as conn:
            dup = conn.execute("SELECT 1 FROM store_groups WHERE store_code = ?;", (store_code,)).fetchone()
            if dup is not None:
                raise ValidationError(f"store_code '{store_code}' already exists", 409)

            if is_base:
                existing_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 LIMIT 1;"
                ).fetchone()
                if existing_base is not None:
                    raise ValidationError(
                        f"Base store already exists ({existing_base['store_code']}); unset existing base store first",
                        400,
                    )

            conn.execute(
                "INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?);",
                (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
            )
            row = conn.execute("SELECT * FROM store_groups WHERE store_code = ?;", (store_code,)).fetchone()
        return _row_to_store_dict(row)

    def patch_store(self, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("Patch payload must be a JSON object", 400)
        code = str(store_code or "").strip()
        if not code:
            raise ValidationError("store_code is required", 400)

        with self.db.write_tx() as conn:
            existing = conn.execute("SELECT * FROM store_groups WHERE store_code = ?;", (code,)).fetchone()
            if existing is None:
                raise ValidationError(f"Store '{code}' not found", 404)

            # 硬约束：added_at 为计费依据，尝试修改为不同值必须返回 400 拒绝且绝不落库修改
            if "added_at" in payload and payload["added_at"] != existing["added_at"]:
                raise ValidationError("added_at is immutable and cannot be modified", 400)

            if "platform" in payload and str(payload["platform"]).strip().lower() != str(existing["platform"]):
                raise ValidationError("platform of an existing store cannot be modified", 400)

            store_name = str(existing["store_name"])
            if "store_name" in payload:
                sn = str(payload["store_name"] or "").strip()
                if not sn:
                    raise ValidationError("store_name cannot be empty", 400)
                store_name = sn

            warehouse_code = existing["warehouse_code"] if existing["warehouse_code"] else None
            if "warehouse_code" in payload:
                raw_wh = payload["warehouse_code"]
                warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None

            is_base = bool(existing["is_base"])
            if "is_base" in payload:
                is_base = _normalize_bool(payload["is_base"], "is_base")

            excluded = bool(existing["excluded"])
            if "excluded" in payload:
                excluded = _normalize_bool(payload["excluded"], "excluded")

            if is_base and str(existing["platform"]) != "riverb":
                raise ValidationError("Only riverb stores can be configured as base store (is_base=true)", 400)

            if is_base:
                other_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ? LIMIT 1;",
                    (code,),
                ).fetchone()
                if other_base is not None:
                    raise ValidationError(
                        f"Another base store already exists ({other_base['store_code']}); unset it first",
                        400,
                    )

            conn.execute(
                "UPDATE store_groups SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ? "
                "WHERE store_code = ?;",
                (store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, code),
            )
            updated = conn.execute("SELECT * FROM store_groups WHERE store_code = ?;", (code,)).fetchone()
        return _row_to_store_dict(updated)

    def get_active_targets(self) -> list[ActiveTarget]:
        """返回剔除 excluded=True 且完成百川共享仓去重后的全部活跃读写目标。"""
        stores = [s for s in self.list_stores() if not s["excluded"]]
        targets: list[ActiveTarget] = []
        riverb_grouped: dict[str, list[dict[str, Any]]] = {}

        for s in sorted(stores, key=lambda x: x["store_code"]):
            if s["platform"] == "riverb":
                t_code = s["warehouse_code"] or s["store_code"]
                riverb_grouped.setdefault(t_code, []).append(s)
            else:
                targets.append(
                    ActiveTarget(
                        platform=s["platform"],
                        target_code=s["store_code"],
                        store_code=s["store_code"],
                        warehouse_code=None,
                        is_base=False,
                    )
                )

        for t_code in sorted(riverb_grouped.keys()):
            group = riverb_grouped[t_code]
            # 若同共享仓下含基准店则优先以基准店代表，否则取排序首个活跃门店
            rep = next((g for g in group if g["is_base"]), group[0])
            has_base = any(g["is_base"] for g in group)
            targets.append(
                ActiveTarget(
                    platform="riverb",
                    target_code=t_code,
                    store_code=rep["store_code"],
                    warehouse_code=t_code,
                    is_base=has_base,
                )
            )
        return targets

    def get_base_target(self) -> ActiveTarget | None:
        """获取唯一活跃百川基准店对应的读写目标。"""
        for s in self.list_stores():
            if s["platform"] == "riverb" and s["is_base"] and not s["excluded"]:
                t_code = s["warehouse_code"] or s["store_code"]
                return ActiveTarget(
                    platform="riverb",
                    target_code=t_code,
                    store_code=s["store_code"],
                    warehouse_code=t_code,
                    is_base=True,
                )
        return None

    # --- 写白名单 ---
    def get_allowlist(self) -> dict[str, Any]:
        with self.db.read_conn() as conn:
            b_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            meta_rows = conn.execute(
                "SELECT key, value FROM system_config WHERE key IN ('allowlist_updated_at', 'allowlist_operator');"
            ).fetchall()
        barcodes = [str(r["barcode"]) for r in b_rows]
        meta = {str(r["key"]): str(r["value"]) for r in meta_rows}
        return {
            "barcodes": barcodes,
            "count": len(barcodes),
            "updated_at": meta.get("allowlist_updated_at") or None,
            "operator": meta.get("allowlist_operator") or None,
        }

    def get_allowlist_set(self) -> set[str]:
        with self.db.read_conn() as conn:
            rows = conn.execute("SELECT barcode FROM write_allowlist;").fetchall()
        return {str(r["barcode"]) for r in rows}

    def set_allowlist(self, payload: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("Allowlist payload must be a JSON object", 400)
        raw_barcodes = payload.get("barcodes")
        if not isinstance(raw_barcodes, list):
            raise ValidationError("barcodes must be a list of strings", 400)
        barcodes = sorted({str(b).strip() for b in raw_barcodes if b is not None and str(b).strip()})
        operator = str(payload.get("operator") or "manual").strip() or "manual"
        now_iso = format_iso_utc(now_dt)

        with self.db.write_tx() as conn:
            conn.execute("DELETE FROM write_allowlist;")
            if barcodes:
                conn.executemany(
                    "INSERT INTO write_allowlist(barcode, added_at) VALUES (?, ?);",
                    [(bc, now_iso) for bc in barcodes],
                )
            conn.execute(
                "INSERT INTO system_config(key, value) VALUES ('allowlist_updated_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                (now_iso,),
            )
            conn.execute(
                "INSERT INTO system_config(key, value) VALUES ('allowlist_operator', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                (operator,),
            )
        return self.get_allowlist()
