# -*- coding: utf-8 -*-
"""组织架构、门店营业状态、骑手档案与层级权限控制（RBAC）服务模块。"""
from __future__ import annotations

import json
import sqlite3

from db import DatabaseManager, get_actor_id
from money import (
    ForbiddenError,
    NotFoundError,
    ValidationError,
    canonical_ts,
    now_iso,
)

VALID_NODE_TYPES = frozenset({"HQ", "AGENT", "MERCHANT", "STORE"})
VALID_STORE_STATUSES = frozenset({"ACTIVE", "PAUSED", "CLOSED"})
VALID_RIDER_TIERS = frozenset({"STANDARD", "GOLD", "NEWBIE"})
VALID_TRANSFER_MODES = frozenset({"CLEAN_CUTOFF", "ASSUME_LIABILITIES"})


class OrgService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # -------------------- 写接口 --------------------

    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        node_id = (payload.get("node_id") or "").strip()
        node_type = (payload.get("node_type") or "").strip().upper()
        parent_id = payload.get("parent_id")
        if parent_id is not None:
            parent_id = str(parent_id).strip() or None
        if not node_id:
            raise ValidationError("node_id is required")
        if node_type not in VALID_NODE_TYPES:
            raise ValidationError(f"Invalid node_type: {node_type}")
        if parent_id == node_id:
            raise ValidationError("Node cannot be its own parent")

        eff_raw = payload.get("effective_from") or now_iso()
        rec_raw = payload.get("recorded_at") or eff_raw
        eff_ts = canonical_ts(eff_raw, "effective_from")
        rec_ts = canonical_ts(rec_raw, "recorded_at")
        change_id = (payload.get("change_id") or f"CHG_{node_id}_{eff_ts}_{rec_ts}").strip()
        country = payload.get("country")
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT node_id, node_type, parent_id, effective_from_raw FROM org_changes WHERE change_id = ?",
                (change_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "node_id": existing["node_id"],
                    "node_type": existing["node_type"],
                    "parent_id": existing["parent_id"],
                    "effective_from": existing["effective_from_raw"],
                }

            conn.execute(
                """
                INSERT INTO org_changes(
                    change_id, node_id, node_type, parent_id, country,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    change_id,
                    node_id,
                    node_type,
                    parent_id,
                    country,
                    eff_ts,
                    eff_raw,
                    rec_ts,
                    rec_raw,
                    json.dumps(metadata, ensure_ascii=False),
                ),
            )

        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": eff_raw,
        }

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        store_id = (store_id or "").strip()
        status = (payload.get("status") or "").strip().upper()
        if not store_id:
            raise ValidationError("store_id is required")
        if status not in VALID_STORE_STATUSES:
            raise ValidationError(f"Invalid store status: {status}")

        eff_raw = payload.get("effective_from") or now_iso()
        rec_raw = payload.get("recorded_at") or eff_raw
        eff_ts = canonical_ts(eff_raw, "effective_from")
        rec_ts = canonical_ts(rec_raw, "recorded_at")
        event_id = (payload.get("event_id") or f"ST_{store_id}_{eff_ts}_{rec_ts}").strip()
        reason = str(payload.get("reason") or "")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing:
                return 200, {"ok": True, "store_id": existing["store_id"], "status": existing["status"]}

            conn.execute(
                """
                INSERT INTO store_status_events(
                    event_id, store_id, status, reason,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, store_id, status, reason, eff_ts, eff_raw, rec_ts, rec_raw),
            )

        return 200, {"ok": True, "store_id": store_id, "status": status}

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        rider_id = (payload.get("rider_id") or "").strip()
        agent_id = (payload.get("agent_id") or "").strip()
        country = (payload.get("country") or "").strip()
        tier = (payload.get("tier") or "STANDARD").strip().upper()
        if not rider_id or not agent_id:
            raise ValidationError("rider_id and agent_id are required")
        if tier not in VALID_RIDER_TIERS:
            raise ValidationError(f"Invalid rider tier: {tier}")

        eff_raw = payload.get("effective_from") or now_iso()
        rec_raw = payload.get("recorded_at") or eff_raw
        eff_ts = canonical_ts(eff_raw, "effective_from")
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute(
                """
                SELECT rider_id, agent_id, tier FROM rider_profiles
                WHERE rider_id = ? AND agent_id = ? AND country = ? AND tier = ?
                  AND effective_from = ? AND recorded_at = ?
                LIMIT 1
                """,
                (rider_id, agent_id, country, tier, eff_ts, rec_ts),
            ).fetchone()
            if not dup:
                conn.execute(
                    """
                    INSERT INTO rider_profiles(
                        rider_id, agent_id, country, tier,
                        effective_from, effective_from_raw, recorded_at, recorded_at_raw
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (rider_id, agent_id, country, tier, eff_ts, eff_raw, rec_ts, rec_raw),
                )

        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}

    # -------------------- 内部高效查询（零 N+1） --------------------

    def load_org_snapshot(
        self,
        conn: sqlite3.Connection,
        at_ts: str | None = None,
        as_of_ts: str | None = None,
    ) -> dict[str, dict]:
        """单条 SQL 窗口函数查询拉取整个组织树快照（避免 N+1 查询）。"""
        clauses: list[str] = []
        params: list[str] = []
        if at_ts is not None:
            clauses.append("effective_from <= ?")
            params.append(at_ts)
        if as_of_ts is not None:
            clauses.append("recorded_at <= ?")
            params.append(as_of_ts)
            if at_ts is None:
                clauses.append("effective_from <= ?")
                params.append(as_of_ts)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT node_id, node_type, parent_id, country, effective_from_raw, metadata_json
            FROM (
                SELECT
                    node_id, node_type, parent_id, country, effective_from_raw, metadata_json,
                    ROW_NUMBER() OVER (
                        PARTITION BY node_id
                        ORDER BY effective_from DESC, recorded_at DESC, id DESC
                    ) AS rn
                FROM org_changes
                {where_sql}
            )
            WHERE rn = 1
        """
        rows = conn.execute(sql, params).fetchall()
        return {
            r["node_id"]: {
                "node_id": r["node_id"],
                "node_type": r["node_type"],
                "parent_id": r["parent_id"],
                "country": r["country"],
                "effective_from": r["effective_from_raw"],
            }
            for r in rows
        }

    def resolve_store_ancestry(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        at_ts: str | None = None,
        as_of_ts: str | None = None,
        snapshot: dict[str, dict] | None = None,
    ) -> tuple[str | None, str | None]:
        """返回门店在指定时间点对应的 (merchant_id, agent_id)。"""
        nodes = snapshot if snapshot is not None else self.load_org_snapshot(conn, at_ts=at_ts, as_of_ts=as_of_ts)
        merchant_id: str | None = None
        agent_id: str | None = None
        curr_id: str | None = store_id
        visited: set[str] = set()
        while curr_id and curr_id not in visited:
            visited.add(curr_id)
            node = nodes.get(curr_id)
            if not node:
                break
            ntype = node["node_type"]
            if ntype == "MERCHANT" and merchant_id is None:
                merchant_id = curr_id
            elif ntype == "AGENT" and agent_id is None:
                agent_id = curr_id
            curr_id = node["parent_id"]
        return merchant_id, agent_id

    def get_store_status_at(self, conn: sqlite3.Connection, store_id: str, at_ts: str) -> str:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_from <= ?
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (store_id, at_ts),
        ).fetchone()
        return row["status"] if row else "ACTIVE"

    def get_rider_profile_at(
        self,
        conn: sqlite3.Connection,
        rider_id: str | None,
        at_ts: str | None = None,
        as_of_ts: str | None = None,
    ) -> dict:
        if not rider_id:
            return {"rider_id": None, "agent_id": None, "tier": "STANDARD"}
        clauses = ["rider_id = ?"]
        params: list[str] = [rider_id]
        if at_ts is not None:
            clauses.append("effective_from <= ?")
            params.append(at_ts)
        if as_of_ts is not None:
            clauses.append("recorded_at <= ?")
            params.append(as_of_ts)
        row = conn.execute(
            f"""
            SELECT rider_id, agent_id, country, tier FROM rider_profiles
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if not row:
            return {"rider_id": rider_id, "agent_id": None, "tier": "STANDARD"}
        return {
            "rider_id": row["rider_id"],
            "agent_id": row["agent_id"],
            "country": row["country"],
            "tier": row["tier"],
        }

    # -------------------- RBAC 权限校验 --------------------

    @staticmethod
    def _is_hq_actor(actor_id: str, nodes: dict[str, dict]) -> bool:
        if actor_id == "HQ":
            return True
        node = nodes.get(actor_id)
        return bool(node and node["node_type"] == "HQ")

    @staticmethod
    def _collect_descendants(root_id: str, nodes: dict[str, dict]) -> tuple[list[str], list[dict]]:
        children_map: dict[str | None, list[dict]] = {}
        for n in nodes.values():
            children_map.setdefault(n["parent_id"], []).append(n)
        for ch_list in children_map.values():
            ch_list.sort(key=lambda x: x["node_id"])

        descendants: list[str] = []

        def build(pid: str, seen: set[str]) -> list[dict]:
            result = []
            for ch in children_map.get(pid, []):
                cid = ch["node_id"]
                if cid in seen:
                    continue
                descendants.append(cid)
                sub = build(cid, seen | {cid})
                result.append(
                    {
                        "node_id": cid,
                        "node_type": ch["node_type"],
                        "parent_id": ch["parent_id"],
                        "country": ch["country"],
                        "children": sub,
                    }
                )
            return result

        tree_children = build(root_id, {root_id})
        return descendants, tree_children

    @staticmethod
    def _is_ancestor_or_self(actor_id: str, target_id: str, nodes: dict[str, dict]) -> bool:
        if actor_id == target_id:
            return True
        curr = target_id
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            node = nodes.get(curr)
            if not node:
                return False
            parent = node["parent_id"]
            if parent == actor_id:
                return True
            curr = parent
        return False

    def check_entity_access(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        as_of_ts: str | None = None,
        snapshot: dict[str, dict] | None = None,
    ) -> None:
        """校验 X-Actor-Id 是否有权查询 entity_id（上级可看下级及自身，否则 403）。"""
        actor_id = get_actor_id()
        if actor_id == "HQ" or actor_id == entity_id:
            return
        nodes = snapshot if snapshot is not None else self.load_org_snapshot(conn, as_of_ts=as_of_ts)
        if self._is_hq_actor(actor_id, nodes):
            return
        if entity_id in nodes and self._is_ancestor_or_self(actor_id, entity_id, nodes):
            return
        # 检查目标是否为骑手（其直属代理或更上级可访问）
        rider = self.get_rider_profile_at(conn, entity_id, as_of_ts=as_of_ts)
        if rider.get("agent_id") and self._is_ancestor_or_self(actor_id, rider["agent_id"], nodes):
            return
        raise ForbiddenError(f"Actor {actor_id} cannot access entity {entity_id}")

    def check_order_access(
        self,
        conn: sqlite3.Connection,
        *,
        store_id: str,
        rider_id: str | None,
        merchant_id_at_occ: str | None,
        agent_id_at_occ: str | None,
        as_of_ts: str | None = None,
        snapshot: dict[str, dict] | None = None,
    ) -> None:
        """校验 X-Actor-Id 是否有权查询订单。"""
        actor_id = get_actor_id()
        if actor_id == "HQ":
            return
        if rider_id and actor_id == rider_id:
            return
        if actor_id in {store_id, merchant_id_at_occ, agent_id_at_occ}:
            return
        nodes = snapshot if snapshot is not None else self.load_org_snapshot(conn, as_of_ts=as_of_ts)
        if self._is_hq_actor(actor_id, nodes):
            return
        for anchor in (store_id, merchant_id_at_occ, agent_id_at_occ):
            if anchor and anchor in nodes and self._is_ancestor_or_self(actor_id, anchor, nodes):
                return
        raise ForbiddenError(f"Actor {actor_id} cannot access order of store {store_id}")

    # -------------------- 读接口 --------------------

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None
        actor_id = get_actor_id()

        with self.db.read_connection() as conn:
            nodes = self.load_org_snapshot(conn, as_of_ts=as_of_ts)
            target = nodes.get(org_id)
            if target is None:
                raise NotFoundError(f"Org node not found: {org_id}")
            if not self._is_hq_actor(actor_id, nodes) and not self._is_ancestor_or_self(actor_id, org_id, nodes):
                raise ForbiddenError(f"Actor {actor_id} cannot view org tree {org_id}")

            descendants, children = self._collect_descendants(org_id, nodes)
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": target["node_type"],
                "descendant_ids": descendants,
                "children": children,
            }

    # -------------------- #31 门店双模式并购过户与承债归属解析 --------------------

    def resolve_liability_owner(
        self,
        conn: sqlite3.Connection,
        *,
        store_id: str | None,
        orig_merchant_id: str | None,
        orig_agent_id: str | None,
        order_ordered_at: str | None,
        event_occurred_at: str | None,
        as_of_ts: str | None = None,
    ) -> tuple[str | None, str | None]:
        """按门店过户历史解析某历史订单在后续事件时刻的责任归属 (merchant_id, agent_id)。

        - ASSUME_LIABILITIES：承接过户生效前的历史在途单与后续售后/争议/年终返点责任；
        - CLEAN_CUTOFF：净资产切割，过户前历史订单责任永留原商家，后续再转手亦不再转移。
        """
        if not store_id or not order_ordered_at or not event_occurred_at:
            return orig_merchant_id, orig_agent_id
        clauses = ["store_id = ?", "effective_from > ?", "effective_from <= ?"]
        params: list[str] = [store_id, order_ordered_at, event_occurred_at]
        if as_of_ts is not None:
            clauses.append("recorded_at <= ?")
            params.append(as_of_ts)
        rows = conn.execute(
            f"""
            SELECT transfer_mode, new_merchant_id, new_agent_id
            FROM store_transfers
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_from ASC, id ASC
            """,
            params,
        ).fetchall()
        merch = orig_merchant_id
        agent = orig_agent_id
        for r in rows:
            if r["transfer_mode"] == "ASSUME_LIABILITIES":
                merch = r["new_merchant_id"]
                agent = r["new_agent_id"]
            else:
                # CLEAN_CUTOFF 彻底切割历史老单责任
                break
        return merch, agent

    def transfer_store(self, store_id: str, payload: dict, ledger_service) -> tuple[int, dict]:
        from ledger_service import PoolMovement, order_pending_merchant_owner, read_order_pending_splits
        from money import ZERO

        store_id = (store_id or "").strip()
        transfer_id = (payload.get("transfer_id") or "").strip()
        new_merchant_id = (payload.get("new_merchant_id") or "").strip()
        transfer_mode = (payload.get("transfer_mode") or "").strip().upper()
        if not store_id or not transfer_id or not new_merchant_id:
            raise ValidationError("store_id, transfer_id, new_merchant_id are required")
        if transfer_mode not in VALID_TRANSFER_MODES:
            raise ValidationError(f"Invalid transfer_mode: {transfer_mode}")

        eff_raw = payload.get("effective_from") or now_iso()
        eff_ts = canonical_ts(eff_raw, "effective_from")
        rec_raw = payload.get("recorded_at") or eff_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT transfer_id, store_id, new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?",
                (transfer_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "transfer_id": existing["transfer_id"],
                    "store_id": existing["store_id"],
                    "new_merchant_id": existing["new_merchant_id"],
                    "transfer_mode": existing["transfer_mode"],
                }

            snap = self.load_org_snapshot(conn, at_ts=eff_ts)
            store_node = snap.get(store_id)
            if store_node is None:
                # 兼容过户时刻早于部分变更记录时的兜底
                snap = self.load_org_snapshot(conn)
                store_node = snap.get(store_id)
            if store_node is None:
                raise NotFoundError(f"Store not found: {store_id}")

            new_merch_node = snap.get(new_merchant_id)
            if new_merch_node is None:
                snap_latest = self.load_org_snapshot(conn)
                new_merch_node = snap_latest.get(new_merchant_id)
            if new_merch_node is None:
                raise NotFoundError(f"New merchant not found: {new_merchant_id}")

            old_merchant_id, old_agent_id = self.resolve_store_ancestry(conn, store_id, snapshot=snap)
            new_agent_id = new_merch_node["parent_id"]
            country = store_node["country"] or new_merch_node["country"]

            # 1) 写入组织树双时间线变更，自 effective_from 起切换门店父节点至 new_merchant_id
            conn.execute(
                """
                INSERT INTO org_changes(
                    change_id, node_id, node_type, parent_id, country,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw, metadata_json
                ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"TRF_{transfer_id}",
                    store_id,
                    new_merchant_id,
                    country,
                    eff_ts,
                    eff_raw,
                    rec_ts,
                    rec_raw,
                    json.dumps({"transfer_id": transfer_id, "transfer_mode": transfer_mode}, ensure_ascii=False),
                ),
            )

            # 2) 记录过户交割模式
            conn.execute(
                """
                INSERT INTO store_transfers(
                    transfer_id, store_id, old_merchant_id, old_agent_id,
                    new_merchant_id, new_agent_id, transfer_mode,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transfer_id,
                    store_id,
                    old_merchant_id,
                    old_agent_id,
                    new_merchant_id,
                    new_agent_id,
                    transfer_mode,
                    eff_ts,
                    eff_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

            # 3) 若为 ASSUME_LIABILITIES（承债收购）：将门店名下尚未释放的 PENDING 担保款划转给新商家
            if transfer_mode == "ASSUME_LIABILITIES":
                pending_orders = conn.execute(
                    """
                    SELECT order_id, settlement_currency, merchant_id_at_occurrence,
                           pending_owner_merchant_id, splits_json, pending_splits_json
                    FROM orders
                    WHERE store_id = ? AND funds_stage = 'PENDING'
                      AND status IN ('COMPLETED', 'CANCELLED')
                    ORDER BY settled_at ASC, order_id ASC
                    """,
                    (store_id,),
                ).fetchall()

                movements: list[PoolMovement] = []
                transfer_order_ids: list[str] = []
                for o in pending_orders:
                    cur_owner = order_pending_merchant_owner(o)
                    if not cur_owner or cur_owner == new_merchant_id:
                        continue
                    ccy = o["settlement_currency"]
                    pend = read_order_pending_splits(o)
                    m_amt = pend["merchant_net"]
                    transfer_order_ids.append(o["order_id"])
                    if m_amt != ZERO and ccy:
                        ref_id = f"{transfer_id}:{o['order_id']}"
                        movements.append(
                            PoolMovement(cur_owner, ccy, "PENDING", -m_amt, "STORE_TRANSFER_OUT", ref_id, eff_ts, rec_ts)
                        )
                        movements.append(
                            PoolMovement(new_merchant_id, ccy, "PENDING", m_amt, "STORE_TRANSFER_IN", ref_id, eff_ts, rec_ts)
                        )

                if transfer_order_ids:
                    ph = ",".join("?" for _ in transfer_order_ids)
                    conn.execute(
                        f"UPDATE orders SET pending_owner_merchant_id = ? WHERE order_id IN ({ph})",
                        [new_merchant_id] + transfer_order_ids,
                    )
                if movements:
                    ledger_service.apply_movements_batch(conn, movements)

        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": store_id,
            "new_merchant_id": new_merchant_id,
            "transfer_mode": transfer_mode,
        }
