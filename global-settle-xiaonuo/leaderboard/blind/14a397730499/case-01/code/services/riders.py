# -*- coding: utf-8 -*-
"""骑手档案服务：骑手分档（普通 / 新人 / 金牌）的双时间线版本管理。"""
from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass

from core import timeutil as tu
from core import validate as v
from core.errors import conflict
from core.hashing import content_hash
from db import fault_checkpoint

RIDER_STANDARD, RIDER_NEWBIE, RIDER_GOLD = "STANDARD", "NEWBIE", "GOLD"
RIDER_TIERS = (RIDER_STANDARD, RIDER_NEWBIE, RIDER_GOLD)
DEFAULT_TIER = RIDER_STANDARD     # 未单独注册的骑手按 STANDARD 兜底


@dataclass(frozen=True)
class RiderProfile:
    rider_id: str
    agent_id: str | None
    country: str | None
    tier: str
    effective_from: dt.datetime
    recorded_at: dt.datetime


def _profile(row: sqlite3.Row) -> RiderProfile:
    return RiderProfile(
        rider_id=row["rider_id"], agent_id=row["agent_id"], country=row["country"], tier=row["tier"],
        effective_from=tu.unkey(row["effective_from"]), recorded_at=tu.unkey(row["recorded_at"]),
    )


class RiderService:
    # -------------------- #04 骑手档案注册与更新 --------------------
    def upsert(self, conn: sqlite3.Connection, payload: dict) -> dict:
        rider_id = v.require_str(payload, "rider_id")
        agent_id = v.optional_str(payload, "agent_id")
        country = v.optional_code(payload, "country", required=False)
        tier = v.require_enum(payload, "tier", RIDER_TIERS)
        effective_from = v.require_time(payload, "effective_from")
        recorded_at = v.optional_time(payload, "recorded_at") or effective_from

        chash = content_hash(payload, exclude=("recorded_at",))
        same_moment = conn.execute(
            "SELECT content_hash FROM rider_profiles WHERE rider_id=? AND effective_from=? AND recorded_at=?",
            (rider_id, tu.key(effective_from), tu.key(recorded_at)),
        ).fetchone()
        body = {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
        if same_moment is not None:
            if same_moment["content_hash"] != chash:
                raise conflict("RIDER_CONFLICT", f"骑手 {rider_id} 在同一生效时点存在内容不同的版本")
            return {**body, "duplicate": True}

        conn.execute(
            "INSERT INTO rider_profiles(rider_id, agent_id, country, tier, effective_from, recorded_at, content_hash)"
            " VALUES (?,?,?,?,?,?,?)",
            (rider_id, agent_id, country, tier, tu.key(effective_from), tu.key(recorded_at), chash),
        )
        fault_checkpoint("RIDER_PROFILE_UPSERTED")
        return {**body, "duplicate": False}

    # -------------------- 双时间线解析 --------------------
    def resolve(
        self, conn: sqlite3.Connection, rider_id: str, at: dt.datetime | None = None, as_of: dt.datetime | None = None,
    ) -> RiderProfile | None:
        sql = "SELECT * FROM rider_profiles WHERE rider_id=?"
        args: list[str] = [rider_id]
        if as_of is not None:
            sql += " AND recorded_at<=?"
            args.append(tu.key(as_of))
        if at is not None:
            sql += " AND effective_from<=?"
            args.append(tu.key(at))
        sql += " ORDER BY effective_from DESC, recorded_at DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, args).fetchone()
        return _profile(row) if row is not None else None

    def current(self, conn: sqlite3.Connection, rider_id: str) -> RiderProfile | None:
        return self.resolve(conn, rider_id)

    def tier_at(
        self, conn: sqlite3.Connection, rider_id: str | None, at: dt.datetime | None = None,
        as_of: dt.datetime | None = None,
    ) -> str:
        """骑手在 at 时点（按 as_of 时点的认知）的档位；未注册骑手兜底 STANDARD。"""
        if not rider_id:
            return DEFAULT_TIER
        profile = self.resolve(conn, rider_id, at=at, as_of=as_of)
        return profile.tier if profile is not None else DEFAULT_TIER

    def to_json(self, profile: RiderProfile | None) -> dict | None:
        if profile is None:
            return None
        return {"rider_id": profile.rider_id, "agent_id": profile.agent_id, "country": profile.country, "tier": profile.tier}
