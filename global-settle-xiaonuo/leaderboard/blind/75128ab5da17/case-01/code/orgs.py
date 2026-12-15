# -*- coding: utf-8 -*-
"""四级组织树管理、门店营业状态、骑手档案与 RBAC 权限校验。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import check_stage_fault, get_actor_id
from money import ZERO, quantize_amount
from time_utils import now_utc_iso, to_utc_key

VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}
VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


class OrgService:
    def upsert_org(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        change_id = str(payload.get("change_id") or "").strip()
        node_id = str(payload.get("node_id") or "").strip()
        node_type = str(payload.get("node_type") or "").strip().upper()
        parent_id = payload.get("parent_id")
        if parent_id is not None:
            parent_id = str(parent_id).strip() or None
        country = str(payload.get("country") or "GLOBAL").strip().upper()
        effective_from = str(payload.get("effective_from") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()
        metadata = payload.get("metadata") or {}

        if not change_id or not node_id or node_type not in VALID_NODE_TYPES:
            return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}

        try:
            eff_utc = to_utc_key(effective_from)
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT node_id, node_type, parent_id, effective_from FROM org_versions WHERE change_id = ?",
            (change_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "node_id": existing["node_id"],
                "node_type": existing["node_type"],
                "parent_id": existing["parent_id"],
                "effective_from": existing["effective_from"],
            }

        conn.execute(
            """
            INSERT INTO org_versions(
                change_id, node_id, node_type, parent_id, country,
                effective_from, effective_from_utc, recorded_at, recorded_at_utc, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                change_id,
                node_id,
                node_type,
                parent_id,
                country,
                effective_from,
                eff_utc,
                recorded_at,
                rec_utc,
                json.dumps(metadata, ensure_ascii=False),
            ),
        )
        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": effective_from,
        }

    def load_org_snapshot(
        self,
        conn: sqlite3.Connection,
        at_utc: str | None = None,
        as_of_utc: str | None = None,
    ) -> dict[str, dict]:
        """构建指定业务时点与知识时点的组织节点快照（node_id -> latest row）。"""
        clauses: list[str] = []
        params: list[str] = []
        if at_utc is not None:
            clauses.append("effective_from_utc <= ?")
            params.append(at_utc)
        if as_of_utc is not None:
            clauses.append("recorded_at_utc <= ?")
            params.append(as_of_utc)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"""
            SELECT node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json
            FROM org_versions
            {where_sql}
            ORDER BY effective_from_utc ASC, recorded_at_utc ASC, seq ASC
            """,
            params,
        ).fetchall()

        nodes: dict[str, dict] = {}
        for row in rows:
            nodes[row["node_id"]] = {
                "node_id": row["node_id"],
                "node_type": row["node_type"],
                "parent_id": row["parent_id"],
                "country": row["country"],
                "effective_from": row["effective_from"],
                "recorded_at": row["recorded_at"],
                "metadata": json.loads(row["metadata_json"]),
            }
        return nodes

    @staticmethod
    def build_children_map(nodes: dict[str, dict]) -> dict[str | None, list[dict]]:
        children_map: dict[str | None, list[dict]] = {}
        for node in nodes.values():
            children_map.setdefault(node["parent_id"], []).append(node)
        for lst in children_map.values():
            lst.sort(key=lambda item: item["node_id"])
        return children_map

    @classmethod
    def collect_descendants(cls, children_map: dict[str | None, list[dict]], root_id: str) -> set[str]:
        descendants: set[str] = set()
        stack = [c["node_id"] for c in children_map.get(root_id, [])]
        while stack:
            nid = stack.pop()
            if nid in descendants:
                continue
            descendants.add(nid)
            for child in children_map.get(nid, []):
                stack.append(child["node_id"])
        return descendants

    def is_actor_authorized_for_node(
        self,
        nodes: dict[str, dict],
        actor_id: str,
        target_id: str,
    ) -> bool:
        if actor_id == "HQ":
            return True
        actor_node = nodes.get(actor_id)
        if actor_node and actor_node["node_type"] == "HQ":
            return True
        if actor_id == target_id:
            return True
        if actor_id not in nodes:
            return False
        children_map = self.build_children_map(nodes)
        return target_id in self.collect_descendants(children_map, actor_id)

    def get_org_tree(self, conn: sqlite3.Connection, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        nodes = self.load_org_snapshot(conn, as_of_utc=as_of_utc)
        target = nodes.get(org_id)
        if not target:
            return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

        actor_id = get_actor_id()
        if not self.is_actor_authorized_for_node(nodes, actor_id, org_id):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        children_map = self.build_children_map(nodes)
        descendant_ids: list[str] = []

        def build_subtree(nid: str) -> list[dict]:
            result = []
            for child in children_map.get(nid, []):
                cid = child["node_id"]
                descendant_ids.append(cid)
                result.append(
                    {
                        "node_id": cid,
                        "node_type": child["node_type"],
                        "parent_id": child["parent_id"],
                        "country": child["country"],
                        "children": build_subtree(cid),
                    }
                )
            return result

        children_tree = build_subtree(org_id)
        return 200, {
            "ok": True,
            "org_id": org_id,
            "node_type": target["node_type"],
            "descendant_ids": descendant_ids,
            "children": children_tree,
        }

    def update_store_status(
        self, conn: sqlite3.Connection, store_id: str, payload: dict
    ) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        status = str(payload.get("status") or "").strip().upper()
        reason = payload.get("reason")
        effective_from = str(payload.get("effective_from") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not event_id or not store_id or status not in VALID_STORE_STATUSES:
            return 400, {"ok": False, "error": "INVALID_STORE_STATUS_PAYLOAD"}

        try:
            eff_utc = to_utc_key(effective_from)
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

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
                effective_from, effective_from_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (event_id, store_id, status, reason, effective_from, eff_utc, recorded_at, rec_utc),
        )
        return 200, {"ok": True, "store_id": store_id, "status": status}

    def get_store_status(self, conn: sqlite3.Connection, store_id: str, at_utc: str) -> str:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_from_utc <= ?
            ORDER BY effective_from_utc DESC, recorded_at_utc DESC, seq DESC
            LIMIT 1
            """,
            (store_id, at_utc),
        ).fetchone()
        return row["status"] if row else "ACTIVE"

    def upsert_rider(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        rider_id = str(payload.get("rider_id") or "").strip()
        agent_id = str(payload.get("agent_id") or "").strip()
        country = str(payload.get("country") or "GLOBAL").strip().upper()
        tier = str(payload.get("tier") or "STANDARD").strip().upper()
        effective_from = str(payload.get("effective_from") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not rider_id or not agent_id or tier not in VALID_RIDER_TIERS:
            return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}

        try:
            eff_utc = to_utc_key(effective_from)
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        conn.execute(
            """
            INSERT INTO rider_versions(
                rider_id, agent_id, country, tier,
                effective_from, effective_from_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rider_id, agent_id, country, tier, effective_from, eff_utc, recorded_at, rec_utc),
        )
        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}

    def get_rider_info(
        self, conn: sqlite3.Connection, rider_id: str | None, at_utc: str | None = None
    ) -> tuple[str, str | None, str | None]:
        """返回 (tier, agent_id, country)，未注册骑手兜底 STANDARD。"""
        if not rider_id:
            return "STANDARD", None, None
        if at_utc is not None:
            row = conn.execute(
                """
                SELECT tier, agent_id, country FROM rider_versions
                WHERE rider_id = ? AND effective_from_utc <= ?
                ORDER BY effective_from_utc DESC, recorded_at_utc DESC, seq DESC
                LIMIT 1
                """,
                (rider_id, at_utc),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT tier, agent_id, country FROM rider_versions
                WHERE rider_id = ?
                ORDER BY effective_from_utc DESC, recorded_at_utc DESC, seq DESC
                LIMIT 1
                """,
                (rider_id,),
            ).fetchone()
        if not row:
            return "STANDARD", None, None
        return row["tier"], row["agent_id"], row["country"]

    def resolve_store_ancestors(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        at_utc: str | None = None,
        as_of_utc: str | None = None,
    ) -> tuple[str | None, str | None]:
        """根据门店沿组织树上溯解析 (merchant_id, agent_id)。"""
        nodes = self.load_org_snapshot(conn, at_utc=at_utc, as_of_utc=as_of_utc)
        cur = nodes.get(store_id)
        if not cur and at_utc is not None:
            # 若业务时间早于组织注册生效时间，兜底读取最早可用树结构
            nodes = self.load_org_snapshot(conn, as_of_utc=as_of_utc)
            cur = nodes.get(store_id)

        merchant_id: str | None = None
        agent_id: str | None = None
        visited: set[str] = set()
        while cur and cur["node_id"] not in visited:
            visited.add(cur["node_id"])
            ntype = cur["node_type"]
            if ntype == "MERCHANT" and merchant_id is None:
                merchant_id = cur["node_id"]
            elif ntype == "AGENT" and agent_id is None:
                agent_id = cur["node_id"]
            pid = cur["parent_id"]
            cur = nodes.get(pid) if pid else None
        return merchant_id, agent_id

    def authorize_entity_access(self, conn: sqlite3.Connection, entity_id: str) -> bool:
        actor_id = get_actor_id()
        if actor_id == "HQ" or actor_id == entity_id:
            return True
        nodes = self.load_org_snapshot(conn)
        actor_node = nodes.get(actor_id)
        if actor_node and actor_node["node_type"] == "HQ":
            return True
        if actor_id not in nodes:
            return False
        children_map = self.build_children_map(nodes)
        descendants = self.collect_descendants(children_map, actor_id)
        if entity_id in descendants:
            return True
        # 检查实体是否为受管辖的骑手
        _, rider_agent_id, _ = self.get_rider_info(conn, entity_id)
        if rider_agent_id and (rider_agent_id == actor_id or rider_agent_id in descendants):
            return True
        return False

    def authorize_order_access(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        merchant_at_occ: str | None,
        agent_at_occ: str | None,
        rider_id: str | None,
    ) -> bool:
        actor_id = get_actor_id()
        if actor_id == "HQ":
            return True
        if actor_id in {store_id, merchant_at_occ, agent_at_occ, rider_id}:
            return True
        nodes = self.load_org_snapshot(conn)
        actor_node = nodes.get(actor_id)
        if actor_node and actor_node["node_type"] == "HQ":
            return True
        if actor_id not in nodes:
            return False
        children_map = self.build_children_map(nodes)
        descendants = self.collect_descendants(children_map, actor_id)
        if store_id in descendants:
            return True
        if merchant_at_occ and merchant_at_occ in descendants:
            return True
        if agent_at_occ and agent_at_occ in descendants:
            return True
        if rider_id:
            _, r_agent, _ = self.get_rider_info(conn, rider_id)
            if r_agent and (r_agent == actor_id or r_agent in descendants):
                return True
        return False

    def resolve_liability_parties(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        orig_merchant_id: str | None,
        orig_agent_id: str | None,
        event_at_utc: str,
    ) -> tuple[str | None, str | None]:
        """根据门店过户交割模式解析事后退款/争议责任归属主体。"""
        row = conn.execute(
            """
            SELECT transfer_mode, new_merchant_id, new_agent_id
            FROM store_transfers
            WHERE store_id = ? AND effective_from_utc <= ?
            ORDER BY effective_from_utc DESC, seq DESC
            LIMIT 1
            """,
            (store_id, event_at_utc),
        ).fetchone()
        if row and row["transfer_mode"] == "ASSUME_LIABILITIES":
            return row["new_merchant_id"], row["new_agent_id"]
        return orig_merchant_id, orig_agent_id

    def resolve_annual_store_owner(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        orig_merchant_id: str | None,
        orig_agent_id: str | None,
        as_of_utc: str,
    ) -> tuple[str | None, str | None]:
        """年末追溯重算归属：若门店发生 ASSUME_LIABILITIES 过户则全年订单整体并入新商家。"""
        row = conn.execute(
            """
            SELECT transfer_mode, new_merchant_id, new_agent_id
            FROM store_transfers
            WHERE store_id = ? AND recorded_at_utc <= ?
            ORDER BY effective_from_utc DESC, seq DESC
            LIMIT 1
            """,
            (store_id, as_of_utc),
        ).fetchone()
        if row and row["transfer_mode"] == "ASSUME_LIABILITIES":
            return row["new_merchant_id"], row["new_agent_id"]
        return orig_merchant_id, orig_agent_id

    def transfer_store(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        payload: dict,
        ledger,
        rules,
    ) -> tuple[int, dict]:
        transfer_id = str(payload.get("transfer_id") or "").strip()
        new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
        transfer_mode = str(payload.get("transfer_mode") or "").strip().upper()
        effective_from = str(payload.get("effective_from") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not transfer_id or not store_id or not new_merchant_id or transfer_mode not in VALID_TRANSFER_MODES:
            return 400, {"ok": False, "error": "INVALID_TRANSFER_PAYLOAD"}

        try:
            eff_utc = to_utc_key(effective_from)
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT * FROM store_transfers WHERE transfer_id = ?",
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

        nodes = self.load_org_snapshot(conn)
        store_node = nodes.get(store_id)
        new_m_node = nodes.get(new_merchant_id)
        if not store_node or not new_m_node:
            return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

        old_merchant_id, old_agent_id = self.resolve_store_ancestors(conn, store_id, at_utc=eff_utc)
        new_agent_id = new_m_node.get("parent_id")
        country = store_node.get("country") or new_m_node.get("country") or "GLOBAL"

        # 更新组织树版本归属（自 effective_from 起归入新商家）
        conn.execute(
            """
            INSERT INTO org_versions(
                change_id, node_id, node_type, parent_id, country,
                effective_from, effective_from_utc, recorded_at, recorded_at_utc, metadata_json
            ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"TRF_{transfer_id}",
                store_id,
                new_merchant_id,
                country,
                effective_from,
                eff_utc,
                recorded_at,
                rec_utc,
                json.dumps({"transfer_id": transfer_id, "transfer_mode": transfer_mode}),
            ),
        )

        conn.execute(
            """
            INSERT INTO store_transfers(
                transfer_id, store_id, old_merchant_id, old_agent_id,
                new_merchant_id, new_agent_id, transfer_mode,
                effective_from, effective_from_utc, recorded_at, recorded_at_utc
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
                effective_from,
                eff_utc,
                recorded_at,
                rec_utc,
            ),
        )

        if transfer_mode == "ASSUME_LIABILITIES":
            # 将该门店名下尚处于 PENDING 的历史在途订单担保款划转至 new_merchant_id 承接
            pending_orders = conn.execute(
                """
                SELECT order_id, settlement_currency, merchant_id_at_occ, occurred_at
                FROM orders
                WHERE store_id = ?
                  AND funds_stage = 'PENDING'
                  AND status IN ('COMPLETED', 'CANCELLED')
                  AND ordered_at_utc < ?
                ORDER BY occurred_at_utc ASC, order_id ASC
                """,
                (store_id, eff_utc),
            ).fetchall()

            for ord_row in pending_orders:
                oid = ord_row["order_id"]
                ccy = ord_row["settlement_currency"]
                decimals = rules.get_currency_decimals(conn, ccy)
                holder = ord_row["merchant_id_at_occ"]
                if not holder or holder == new_merchant_id:
                    continue

                mv_rows = conn.execute(
                    """
                    SELECT pending_delta FROM account_movements
                    WHERE ref_type = 'ORDER' AND ref_id = ? AND entity_id = ? AND currency = ?
                    """,
                    (oid, holder, ccy),
                ).fetchall()
                rem_pending = quantize_amount(sum((Decimal(r["pending_delta"]) for r in mv_rows), ZERO), decimals)
                if rem_pending != ZERO:
                    check_stage_fault("FAIL_MID_SETTLEMENT")
                    ledger.post_movement(
                        conn,
                        entity_id=holder,
                        currency=ccy,
                        decimals=decimals,
                        movement_type="TRANSFER_OUT",
                        pending_delta=-rem_pending,
                        ref_type="ORDER",
                        ref_id=oid,
                        occurred_at=effective_from,
                        recorded_at=recorded_at,
                    )
                    ledger.post_movement(
                        conn,
                        entity_id=new_merchant_id,
                        currency=ccy,
                        decimals=decimals,
                        movement_type="TRANSFER_IN",
                        pending_delta=rem_pending,
                        ref_type="ORDER",
                        ref_id=oid,
                        occurred_at=effective_from,
                        recorded_at=recorded_at,
                    )

        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": store_id,
            "new_merchant_id": new_merchant_id,
            "transfer_mode": transfer_mode,
        }
