# -*- coding: utf-8 -*-
"""Store topology management, shared-warehouse deduplication, and base-store invariants."""
from __future__ import annotations

from typing import Any

from omnisync.config import KNOWN_PLATFORMS, ensure_utc_iso
from omnisync.db import Database


class TopologyError(ValueError):
    """Base error for store topology operations."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _row_to_store(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "store_code": str(row["store_code"]),
        "platform": str(row["platform"]),
        "store_name": str(row["store_name"]),
        "warehouse_code": row["warehouse_code"] if row["warehouse_code"] else None,
        "is_base": bool(row["is_base"]),
        "excluded": bool(row["excluded"]),
        "added_at": str(row["added_at"]),
    }


def _norm_wh(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


class TopologyManager:
    """Manages store_groups and resolves deduplicated active platform targets."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list_stores(self) -> list[dict[str, Any]]:
        rows = self.db.query_all("SELECT * FROM store_groups ORDER BY added_at ASC, store_code ASC")
        return [_row_to_store(r) for r in rows]

    def create_store(self, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
        store_code = str(payload.get("store_code") or "").strip()
        platform = str(payload.get("platform") or "").strip().lower()
        store_name = str(payload.get("store_name") or "").strip()
        warehouse_code = _norm_wh(payload.get("warehouse_code"))
        is_base = bool(payload.get("is_base", False))
        excluded = bool(payload.get("excluded", False))
        added_at = str(payload.get("added_at") or "").strip() or (now_iso or ensure_utc_iso())

        if not store_code:
            raise TopologyError(400, "store_code is required")
        if platform not in KNOWN_PLATFORMS:
            raise TopologyError(400, f"invalid platform: {platform}")
        if not store_name:
            raise TopologyError(400, "store_name is required")
        if is_base and platform != "riverb":
            raise TopologyError(400, "only riverb platform store can be set as is_base=true")

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT store_code FROM store_groups WHERE store_code = ?",
                (store_code,),
            ).fetchone()
            if existing is not None:
                raise TopologyError(409, f"store_code already exists: {store_code}")
            if is_base:
                other_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1"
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
        return _row_to_store(dict(row))

    def update_store(self, store_code: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM store_groups WHERE store_code = ?",
                (store_code,),
            ).fetchone()
            if row is None:
                raise TopologyError(404, f"store not found: {store_code}")
            cur = dict(row)

            # added_at is strictly read-only billing evidence
            if "added_at" in payload and payload["added_at"] != cur["added_at"]:
                raise TopologyError(400, "added_at is read-only and cannot be modified")

            store_name = (
                str(payload["store_name"]).strip()
                if "store_name" in payload
                else str(cur["store_name"])
            )
            if not store_name:
                raise TopologyError(400, "store_name cannot be empty")

            warehouse_code = (
                _norm_wh(payload["warehouse_code"])
                if "warehouse_code" in payload
                else cur["warehouse_code"]
            )
            is_base = bool(payload["is_base"]) if "is_base" in payload else bool(cur["is_base"])
            excluded = bool(payload["excluded"]) if "excluded" in payload else bool(cur["excluded"])

            if is_base and str(cur["platform"]) != "riverb":
                raise TopologyError(400, "only riverb platform store can be set as is_base=true")
            if is_base:
                other_base = conn.execute(
                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                    (store_code,),
                ).fetchone()
                if other_base is not None:
                    raise TopologyError(
                        400,
                        f"base store already exists ({other_base['store_code']}); unset it first",
                    )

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
        return _row_to_store(dict(updated))

    def get_active_targets(self) -> list[dict[str, Any]]:
        """Return deduplicated active targets (excluded=0, deduplicated by platform + target_code)."""
        rows = self.db.query_all(
            "SELECT * FROM store_groups WHERE excluded = 0 ORDER BY is_base DESC, added_at ASC, store_code ASC"
        )
        seen: set[tuple[str, str]] = set()
        targets: list[dict[str, Any]] = []
        for r in rows:
            platform = str(r["platform"])
            wh = _norm_wh(r["warehouse_code"])
            sc = str(r["store_code"])
            target_code = wh if wh else sc
            key = (platform, target_code)
            if key in seen:
                continue
            seen.add(key)
            targets.append(
                {
                    "platform": platform,
                    "target_code": target_code,
                    "store_code": sc,
                    "warehouse_code": wh if wh else (sc if platform == "riverb" else None),
                    "is_base": bool(r["is_base"]),
                }
            )
        return targets

    def get_base_target(self) -> dict[str, Any]:
        rows = self.db.query_all("SELECT * FROM store_groups WHERE is_base = 1")
        if not rows:
            raise TopologyError(400, "no base store configured (is_base=true)")
        if len(rows) > 1:
            raise TopologyError(400, "multiple base stores configured")
        r = rows[0]
        if r["platform"] != "riverb":
            raise TopologyError(400, "base store must be on riverb platform")
        if r["excluded"]:
            raise TopologyError(400, "base store is excluded")
        wh = _norm_wh(r["warehouse_code"])
        sc = str(r["store_code"])
        return {
            "platform": "riverb",
            "target_code": wh if wh else sc,
            "store_code": sc,
            "warehouse_code": wh if wh else sc,
        }
