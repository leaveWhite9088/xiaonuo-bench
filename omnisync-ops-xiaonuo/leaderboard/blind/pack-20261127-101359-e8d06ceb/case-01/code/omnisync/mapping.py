# -*- coding: utf-8 -*-
"""Mapping rebuild (union scope + removal spike alert) and combo parent-child refresh."""
from __future__ import annotations

import hashlib
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import ensure_utc_iso, get_mapping_removal_threshold
from omnisync.db import Database


class MappingService:
    """Builds three-platform SKU mappings and combo parent->child expansion rules."""

    ATTENTION_KEY = "mapping-removal-spike"

    def __init__(self, db: Database, gateway: GatewayClient) -> None:
        self.db = db
        self.gateway = gateway

    def rebuild(self, now_iso: str | None = None) -> dict[str, Any]:
        ts = now_iso or ensure_utc_iso()
        rb_resp = self.gateway.riverb_export_tagged()
        sc_resp = self.gateway.swiftc_export_tagged()
        cx_resp = self.gateway.cloudx_export_catalog()

        rb_items = rb_resp.get("items") or []
        sc_items = sc_resp.get("items") or []
        cx_items = cx_resp.get("items") or []

        rb_by_bc: dict[str, dict[str, Any]] = {}
        for it in rb_items:
            bc = str(it.get("barcode") or "").strip()
            if bc:
                rb_by_bc[bc] = it

        sc_by_bc: dict[str, dict[str, Any]] = {}
        for it in sc_items:
            bc = str(it.get("barcode") or "").strip()
            if bc:
                sc_by_bc[bc] = it

        cx_by_bc: dict[str, dict[str, Any]] = {}
        for it in cx_items:
            bc = str(it.get("barcode") or "").strip()
            if bc:
                cx_by_bc[bc] = it

        # Union of riverb tagged and swiftc tagged ONLY (cloudx never expands scope)
        union_barcodes = sorted(set(rb_by_bc.keys()) | set(sc_by_bc.keys()))

        threshold = get_mapping_removal_threshold()
        with self.db.transaction() as conn:
            prev_rows = conn.execute("SELECT barcode FROM sku_mapping").fetchall()
            prev_scope = {str(r["barcode"]) for r in prev_rows}
            curr_scope = set(union_barcodes)

            added = sorted(curr_scope - prev_scope)
            removed = sorted(prev_scope - curr_scope)

            # Preserve existing combo parent flags from combo_relations
            combo_parent_bcs = {
                str(r["parent_barcode"])
                for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
            }

            conn.execute("DELETE FROM sku_mapping")
            for bc in union_barcodes:
                rb = rb_by_bc.get(bc)
                sc = sc_by_bc.get(bc)
                cx = cx_by_bc.get(bc)
                name = str(
                    (rb or {}).get("name")
                    or (sc or {}).get("name")
                    or (cx or {}).get("name")
                    or ""
                )
                rb_sku = str((rb or {}).get("sku_id") or "")
                rb_tagged = 1 if rb is not None else 0
                is_parent = 1 if (bool((rb or {}).get("is_combo_parent")) or bc in combo_parent_bcs) else 0
                sc_sku = str((sc or {}).get("sku_id") or "")
                sc_spu = str((sc or {}).get("spu_id") or "")
                sc_tagged = 1 if sc is not None else 0
                cx_sku = str((cx or {}).get("sku_id") or "")

                conn.execute(
                    """
                    INSERT INTO sku_mapping(
                        barcode, name, riverb_sku, riverb_tagged, is_combo_parent,
                        swiftc_sku, swiftc_spu, swiftc_tagged, cloudx_sku, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (bc, name, rb_sku, rb_tagged, is_parent, sc_sku, sc_spu, sc_tagged, cx_sku, ts),
                )

            if len(removed) > threshold:
                rev = hashlib.sha256("|".join(removed).encode("utf-8")).hexdigest()[:12]
                conn.execute(
                    """
                    INSERT INTO attention_state(
                        ack_key, ack_revision, severity, title, message, count, active, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(ack_key) DO UPDATE SET
                        ack_revision = excluded.ack_revision,
                        severity = excluded.severity,
                        title = excluded.title,
                        message = excluded.message,
                        count = excluded.count,
                        active = 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        self.ATTENTION_KEY,
                        rev,
                        "high",
                        "每日同步商品移出数量异常激增",
                        f"本次映射重建移出 {len(removed)} 个商品（阈值 {threshold}）",
                        len(removed),
                        ts,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE attention_state SET active = 0, count = ?, updated_at = ? WHERE ack_key = ?",
                    (len(removed), ts, self.ATTENTION_KEY),
                )

        scope = self.get_sku_scope()
        return {
            "total": scope["total"],
            "riverb_tagged": scope["riverbTagged"],
            "swiftc_tagged": scope["swiftcTagged"],
            "all_three": scope["allThree"],
            "added_count": len(added),
            "removed_count": len(removed),
            "removal_alert": len(removed) > threshold,
        }

    def refresh_combos(self, now_iso: str | None = None) -> dict[str, Any]:
        ts = now_iso or ensure_utc_iso()
        resp = self.gateway.riverb_export_combo_relations()
        relations = resp.get("relations") or []

        cleaned: list[tuple[str, str, str, str, int]] = []
        parent_bcs: set[str] = set()
        for rel in relations:
            p_bc = str(rel.get("parent_barcode") or "").strip()
            p_sku = str(rel.get("parent_sku") or "").strip()
            c_bc = str(rel.get("child_barcode") or "").strip()
            c_sku = str(rel.get("child_sku") or "").strip()
            ratio = int(rel.get("ratio") or 1)
            if p_bc and c_bc and ratio > 0:
                cleaned.append((p_bc, p_sku, c_bc, c_sku, ratio))
                parent_bcs.add(p_bc)

        with self.db.transaction() as conn:
            conn.execute("DELETE FROM combo_relations")
            for p_bc, p_sku, c_bc, c_sku, ratio in cleaned:
                conn.execute(
                    """
                    INSERT INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(parent_barcode, child_barcode) DO UPDATE SET
                        parent_sku = excluded.parent_sku,
                        child_sku = excluded.child_sku,
                        ratio = excluded.ratio,
                        updated_at = excluded.updated_at
                    """,
                    (p_bc, p_sku, c_bc, c_sku, ratio, ts),
                )
            for p_bc in parent_bcs:
                conn.execute(
                    "UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode = ?",
                    (p_bc,),
                )

        return {"relations_count": len(cleaned), "parent_count": len(parent_bcs)}

    def get_sku_scope(self) -> dict[str, int]:
        row = self.db.query_one(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN riverb_tagged = 1 THEN 1 ELSE 0 END) AS riverb_tagged,
                SUM(CASE WHEN swiftc_tagged = 1 THEN 1 ELSE 0 END) AS swiftc_tagged,
                SUM(CASE WHEN riverb_sku != '' AND swiftc_sku != '' AND cloudx_sku != '' THEN 1 ELSE 0 END) AS all_three
            FROM sku_mapping
            """
        ) or {}
        return {
            "total": int(row.get("total") or 0),
            "riverbTagged": int(row.get("riverb_tagged") or 0),
            "swiftcTagged": int(row.get("swiftc_tagged") or 0),
            "allThree": int(row.get("all_three") or 0),
        }

    def get_all_mappings(self) -> dict[str, dict[str, Any]]:
        rows = self.db.query_all("SELECT * FROM sku_mapping")
        return {str(r["barcode"]): r for r in rows}

    def get_combo_map(self) -> dict[str, list[dict[str, Any]]]:
        rows = self.db.query_all("SELECT * FROM combo_relations ORDER BY parent_barcode, child_barcode")
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(str(r["parent_barcode"]), []).append(r)
        return out

    def get_effective_scope(self) -> set[str]:
        """Return barcodes in effective sync scope (non-combo-parent with >=1 platform mapping)."""
        rows = self.db.query_all(
            """
            SELECT barcode FROM sku_mapping
            WHERE is_combo_parent = 0
              AND (riverb_sku != '' OR swiftc_sku != '' OR cloudx_sku != '')
              AND barcode NOT IN (SELECT DISTINCT parent_barcode FROM combo_relations)
            """
        )
        return {str(r["barcode"]) for r in rows}

    def set_attention(
        self,
        ack_key: str,
        *,
        signature: str,
        severity: str,
        title: str,
        message: str,
        count: int,
        now_iso: str,
    ) -> None:
        rev = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO attention_state(
                    ack_key, ack_revision, severity, title, message, count, active, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    active = 1,
                    updated_at = excluded.updated_at
                """,
                (ack_key, rev, severity, title, message, int(count), now_iso),
            )

    def clear_attention(self, ack_key: str, now_iso: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE attention_state SET active = 0, updated_at = ? WHERE ack_key = ?",
                (now_iso, ack_key),
            )

    def get_attention_list(self) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            """
            SELECT a.*, CASE WHEN k.ack_revision IS NOT NULL THEN 1 ELSE 0 END AS acked
            FROM attention_state a
            LEFT JOIN attention_acks k
                ON a.ack_key = k.ack_key AND a.ack_revision = k.ack_revision
            WHERE a.active = 1
            ORDER BY a.updated_at DESC
            """
        )
        return [
            {
                "ackKey": str(r["ack_key"]),
                "ackRevision": str(r["ack_revision"]),
                "severity": str(r["severity"]),
                "title": str(r["title"]),
                "message": str(r["message"]),
                "count": int(r["count"]),
                "acked": bool(r["acked"]),
            }
            for r in rows
        ]

    def ack_attention(self, ack_key: str, ack_revision: str, now_iso: str) -> dict[str, Any]:
        key = str(ack_key or "").strip()
        rev = str(ack_revision or "").strip()
        if not key or not rev:
            raise ValueError("ackKey and ackRevision are required")
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO attention_acks(ack_key, ack_revision, acked_at) VALUES (?, ?, ?)
                ON CONFLICT(ack_key, ack_revision) DO UPDATE SET acked_at = excluded.acked_at
                """,
                (key, rev, now_iso),
            )
        return {"ackKey": key, "ackRevision": rev, "acked": True}
