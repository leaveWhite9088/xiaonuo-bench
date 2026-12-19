# -*- coding: utf-8 -*-
"""Store group topology management, invariant enforcement, and shared-warehouse deduplication."""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Any

from omnisync.config import VALID_PLATFORMS
from omnisync.db import OmniSyncDB


class TopologyError(ValueError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


@dataclass(frozen=True)
class ActiveTarget:
    platform: str
    target_code: str
    store_code: str
    warehouse_code: str | None
    is_base: bool


def _row_to_store(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "store_code": str(row["store_code"]),
        "platform": str(row["platform"]),
        "store_name": str(row["store_name"]),
        "warehouse_code": row["warehouse_code"],
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": str(row["added_at"]),
    }


def list_stores(db: OmniSyncDB) -> list[dict[str, Any]]:
    with db.read() as conn:
        rows = conn.execute(
            "SELECT * FROM store_groups ORDER BY added_at ASC, store_code ASC"
        ).fetchall()
    return [_row_to_store(r) for r in rows]


def create_store(db: OmniSyncDB, payload: dict[str, Any], now_iso: str) -> dict[str, Any]:
    store_code = str(payload.get("store_code") or "").strip()
    platform = str(payload.get("platform") or "").strip().lower()
    store_name = str(payload.get("store_name") or "").strip()
    raw_wh = payload.get("warehouse_code")
    warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None
    is_base = bool(payload.get("is_base", False))
    excluded = bool(payload.get("excluded", False))
    raw_added = payload.get("added_at")
    added_at = str(raw_added).strip() if raw_added is not None and str(raw_added).strip() else now_iso

    if not store_code:
        raise TopologyError(400, "store_code is required")
    if platform not in VALID_PLATFORMS:
        raise TopologyError(400, f"invalid platform: {platform}")
    if not store_name:
        raise TopologyError(400, "store_name is required")
    if is_base and platform != "riverb":
        raise TopologyError(400, "only riverb store can be set as is_base=true")

    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT 1 FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
        if existing is not None:
            raise TopologyError(409, f"store_code '{store_code}' already exists")

        if is_base:
            other_base = conn.execute(
                "SELECT store_code FROM store_groups WHERE is_base = 1 LIMIT 1"
            ).fetchone()
            if other_base is not None:
                raise TopologyError(
                    400,
                    f"base store already exists ({other_base['store_code']}); unset it first",
                )

        conn.execute(
            """
            INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                store_code,
                platform,
                store_name,
                warehouse_code,
                1 if is_base else 0,
                1 if excluded else 0,
                added_at,
            ),
        )
        row = conn.execute(
            "SELECT * FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
        assert row is not None
        return _row_to_store(row)


def patch_store(db: OmniSyncDB, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
        if row is None:
            raise TopologyError(404, f"store_code '{store_code}' not found")

        existing = _row_to_store(row)

        if "added_at" in payload:
            req_added = payload["added_at"]
            if req_added is None or str(req_added) != existing["added_at"]:
                raise TopologyError(400, "added_at is a read-only billing field and cannot be modified")

        store_name = existing["store_name"]
        if "store_name" in payload:
            store_name = str(payload["store_name"] or "").strip()
            if not store_name:
                raise TopologyError(400, "store_name cannot be empty")

        warehouse_code = existing["warehouse_code"]
        if "warehouse_code" in payload:
            raw_wh = payload["warehouse_code"]
            warehouse_code = str(raw_wh).strip() if raw_wh is not None and str(raw_wh).strip() else None

        is_base = existing["is_base"]
        if "is_base" in payload:
            is_base = bool(payload["is_base"])
            if is_base:
                if existing["platform"] != "riverb":
                    raise TopologyError(400, "only riverb store can be set as is_base=true")
                other_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ? LIMIT 1",
                    (store_code,),
                ).fetchone()
                if other_base is not None:
                    raise TopologyError(
                        400,
                        f"base store already exists ({other_base['store_code']}); unset it first",
                    )

        excluded = existing["excluded"]
        if "excluded" in payload:
            excluded = bool(payload["excluded"])

        conn.execute(
            """
            UPDATE store_groups
               SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
             WHERE store_code = ?
            """,
            (
                store_name,
                warehouse_code,
                1 if is_base else 0,
                1 if excluded else 0,
                store_code,
            ),
        )
        updated = conn.execute(
            "SELECT * FROM store_groups WHERE store_code = ?",
            (store_code,),
        ).fetchone()
        assert updated is not None
        return _row_to_store(updated)


def get_active_targets(db: OmniSyncDB) -> dict[str, list[ActiveTarget]]:
    """Return active non-excluded targets per platform with riverb shared-warehouse deduplication."""
    stores = list_stores(db)
    result: dict[str, list[ActiveTarget]] = {"cloudx": [], "riverb": [], "swiftc": []}
    seen_targets: dict[str, dict[str, ActiveTarget]] = {"cloudx": {}, "riverb": {}, "swiftc": {}}

    for s in stores:
        if s["excluded"]:
            continue
        plat = s["platform"]
        if plat == "riverb":
            target_code = s["warehouse_code"] or s["store_code"]
        else:
            target_code = s["store_code"]

        prev = seen_targets[plat].get(target_code)
        if prev is None:
            tgt = ActiveTarget(
                platform=plat,
                target_code=target_code,
                store_code=s["store_code"],
                warehouse_code=s["warehouse_code"],
                is_base=s["is_base"],
            )
            seen_targets[plat][target_code] = tgt
            result[plat].append(tgt)
        elif s["is_base"] and not prev.is_base:
            # Prefer the base store as representative if sharing the same warehouse code
            tgt = ActiveTarget(
                platform=plat,
                target_code=target_code,
                store_code=s["store_code"],
                warehouse_code=s["warehouse_code"],
                is_base=True,
            )
            seen_targets[plat][target_code] = tgt
            idx = result[plat].index(prev)
            result[plat][idx] = tgt

    return result


def get_base_target(db: OmniSyncDB) -> ActiveTarget | None:
    targets = get_active_targets(db)
    for t in targets["riverb"]:
        if t.is_base:
            return t
    return None
