# -*- coding: utf-8 -*-
"""商品同步范围映射重建、组合品拆解关系与移出暴增告警（omnisync/mapping.py）。"""
from __future__ import annotations

from datetime import datetime
import hashlib
import os
from typing import Any

from .clock import format_iso_utc
from .db import Database
from .topology import ValidationError

ALERT_KEY_MAPPING_SPIKE = "mapping-removal-spike"


class MappingManager:
    """负责三平台并集映射重建、组合装父子比例同步与每日移出暴增告警。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def rebuild_mapping(self, gw: Any, now_dt: datetime) -> dict[str, Any]:
        """执行 mapping_rebuild：百川标签 ∪ 捷通标签并集范围，云象仅条码匹配不扩圈。"""
        rb_resp = gw.riverb_export_tagged()
        sc_resp = gw.swiftc_export_tagged()
        cx_resp = gw.cloudx_export_catalog()

        rb_items = rb_resp.get("items") or []
        sc_items = sc_resp.get("items") or []
        cx_items = cx_resp.get("items") or []

        rb_by_bc: dict[str, dict[str, Any]] = {}
        for it in rb_items:
            bc = str(it.get("barcode") or "").strip()
            sku = str(it.get("sku_id") or "").strip()
            if bc and sku:
                rb_by_bc[bc] = {
                    "sku_id": sku,
                    "name": str(it.get("name") or "").strip(),
                    "is_combo_parent": bool(it.get("is_combo_parent", False)),
                }

        sc_by_bc: dict[str, dict[str, Any]] = {}
        for it in sc_items:
            bc = str(it.get("barcode") or "").strip()
            sku = str(it.get("sku_id") or "").strip()
            if bc and sku:
                sc_by_bc[bc] = {
                    "sku_id": sku,
                    "spu_id": str(it.get("spu_id") or "").strip() or None,
                    "name": str(it.get("name") or "").strip(),
                }

        cx_by_bc: dict[str, dict[str, Any]] = {}
        for it in cx_items:
            bc = str(it.get("barcode") or "").strip()
            sku = str(it.get("sku_id") or "").strip()
            if bc and sku:
                cx_by_bc[bc] = {
                    "sku_id": sku,
                    "name": str(it.get("name") or "").strip(),
                }

        # 并集范围铁律：仅 riverb ∪ swiftc
        new_scope = sorted(set(rb_by_bc.keys()) | set(sc_by_bc.keys()))
        new_scope_set = set(new_scope)
        now_iso = format_iso_utc(now_dt)
        threshold = int(os.environ.get("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", "20"))

        with self.db.write_tx() as conn:
            prev_rows = conn.execute("SELECT barcode FROM sku_mapping;").fetchall()
            prev_scope_set = {str(r["barcode"]) for r in prev_rows}

            combo_parent_rows = conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations;").fetchall()
            known_combo_parents = {str(r["parent_barcode"]) for r in combo_parent_rows}

            removed_barcodes = sorted(prev_scope_set - new_scope_set)
            added_barcodes = sorted(new_scope_set - prev_scope_set)

            # 无损增量同步 sku_mapping：删已移出、UPSERT 当前并集
            if removed_barcodes:
                conn.executemany(
                    "DELETE FROM sku_mapping WHERE barcode = ?;",
                    [(bc,) for bc in removed_barcodes],
                )

            upsert_rows: list[tuple[Any, ...]] = []
            all_three_count = 0
            for bc in new_scope:
                rb = rb_by_bc.get(bc)
                sc = sc_by_bc.get(bc)
                cx = cx_by_bc.get(bc)
                name = (rb and rb["name"]) or (sc and sc["name"]) or (cx and cx["name"]) or bc
                rb_sku = rb["sku_id"] if rb else None
                sc_sku = sc["sku_id"] if sc else None
                sc_spu = sc["spu_id"] if sc else None
                cx_sku = cx["sku_id"] if cx else None
                is_combo = 1 if ((rb and rb["is_combo_parent"]) or (bc in known_combo_parents)) else 0
                if rb_sku and sc_sku and cx_sku:
                    all_three_count += 1
                upsert_rows.append((bc, name, rb_sku, sc_sku, sc_spu, cx_sku, is_combo, now_iso))

            if upsert_rows:
                conn.executemany(
                    """
                    INSERT INTO sku_mapping(
                        barcode, name, riverb_sku_id, swiftc_sku_id, swiftc_spu_id, cloudx_sku_id, is_combo_parent, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(barcode) DO UPDATE SET
                        name = excluded.name,
                        riverb_sku_id = excluded.riverb_sku_id,
                        swiftc_sku_id = excluded.swiftc_sku_id,
                        swiftc_spu_id = excluded.swiftc_spu_id,
                        cloudx_sku_id = excluded.cloudx_sku_id,
                        is_combo_parent = excluded.is_combo_parent,
                        updated_at = excluded.updated_at;
                    """,
                    upsert_rows,
                )

            # 移出商品数超阈值告警维护
            removed_count = len(removed_barcodes)
            spike_triggered = removed_count > threshold
            ack_rev: str | None = None
            if spike_triggered:
                ack_rev = hashlib.sha256("\n".join(removed_barcodes).encode("utf-8")).hexdigest()[:12]
                sample = ", ".join(removed_barcodes[:5])
                title = "商品映射单次移出数量异常激增"
                msg = (
                    f"本次映射重建移出 {removed_count} 个商品（超过阈值 {threshold}），"
                    f"示例条码：{sample}"
                )
                conn.execute(
                    """
                    INSERT INTO alerts(ack_key, ack_revision, severity, title, message, count, active, updated_at)
                    VALUES (?, ?, 'high', ?, ?, ?, 1, ?)
                    ON CONFLICT(ack_key) DO UPDATE SET
                        ack_revision = excluded.ack_revision,
                        severity = excluded.severity,
                        title = excluded.title,
                        message = excluded.message,
                        count = excluded.count,
                        active = 1,
                        updated_at = excluded.updated_at;
                    """,
                    (ALERT_KEY_MAPPING_SPIKE, ack_rev, title, msg, removed_count, now_iso),
                )
            else:
                conn.execute(
                    "UPDATE alerts SET active = 0, updated_at = ? WHERE ack_key = ?;",
                    (now_iso, ALERT_KEY_MAPPING_SPIKE),
                )

        return {
            "total": len(new_scope),
            "riverbTagged": len(rb_by_bc),
            "swiftcTagged": len(sc_by_bc),
            "allThree": all_three_count,
            "added": len(added_barcodes),
            "removed": len(removed_barcodes),
            "spikeAlert": spike_triggered,
            "ackRevision": ack_rev,
        }

    def refresh_combos(self, gw: Any, now_dt: datetime) -> dict[str, Any]:
        """执行 combo_refresh：刷新百川组合父子比例关系，并标记父商品禁直写。"""
        resp = gw.riverb_export_combo_relations()
        relations = resp.get("relations") or []
        now_iso = format_iso_utc(now_dt)

        merged: dict[tuple[str, str], tuple[str, str, str, str, int]] = {}
        parent_barcodes: set[str] = set()
        for rel in relations:
            p_bc = str(rel.get("parent_barcode") or "").strip()
            p_sku = str(rel.get("parent_sku") or "").strip()
            c_bc = str(rel.get("child_barcode") or "").strip()
            c_sku = str(rel.get("child_sku") or "").strip()
            ratio = int(rel.get("ratio") or 0)
            if not p_bc or not c_bc or ratio <= 0:
                continue
            parent_barcodes.add(p_bc)
            key = (p_bc, c_bc)
            if key in merged:
                prev = merged[key]
                merged[key] = (p_bc, p_sku or prev[1], c_bc, c_sku or prev[3], prev[4] + ratio)
            else:
                merged[key] = (p_bc, p_sku, c_bc, c_sku, ratio)

        with self.db.write_tx() as conn:
            conn.execute("DELETE FROM combo_relations;")
            if merged:
                conn.executemany(
                    "INSERT INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio) "
                    "VALUES (?, ?, ?, ?, ?);",
                    list(merged.values()),
                )
            if parent_barcodes:
                conn.executemany(
                    "UPDATE sku_mapping SET is_combo_parent = 1, updated_at = ? WHERE barcode = ?;",
                    [(now_iso, bc) for bc in sorted(parent_barcodes)],
                )

        return {
            "relations": len(merged),
            "parents": len(parent_barcodes),
        }

    def get_sku_map(self) -> dict[str, dict[str, Any]]:
        with self.db.read_conn() as conn:
            rows = conn.execute("SELECT * FROM sku_mapping;").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            out[str(r["barcode"])] = {
                "barcode": str(r["barcode"]),
                "name": str(r["name"]),
                "riverb_sku_id": r["riverb_sku_id"] or None,
                "swiftc_sku_id": r["swiftc_sku_id"] or None,
                "swiftc_spu_id": r["swiftc_spu_id"] or None,
                "cloudx_sku_id": r["cloudx_sku_id"] or None,
                "is_combo_parent": bool(r["is_combo_parent"]),
            }
        return out

    def get_combo_maps(self) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        """返回 (by_parent_barcode, by_parent_sku) 组合拆解表。"""
        with self.db.read_conn() as conn:
            rows = conn.execute("SELECT * FROM combo_relations ORDER BY parent_barcode ASC, child_barcode ASC;").fetchall()
        by_bc: dict[str, list[dict[str, Any]]] = {}
        by_sku: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            entry = {
                "parent_barcode": str(r["parent_barcode"]),
                "parent_sku": str(r["parent_sku"]),
                "child_barcode": str(r["child_barcode"]),
                "child_sku": str(r["child_sku"]),
                "ratio": int(r["ratio"]),
            }
            by_bc.setdefault(entry["parent_barcode"], []).append(entry)
            if entry["parent_sku"]:
                by_sku.setdefault(entry["parent_sku"], []).append(entry)
        return by_bc, by_sku

    def get_sku_scope_stats(self) -> dict[str, int]:
        with self.db.read_conn() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN riverb_sku_id IS NOT NULL AND riverb_sku_id != '' THEN 1 ELSE 0 END) AS riverb_tagged,
                    SUM(CASE WHEN swiftc_sku_id IS NOT NULL AND swiftc_sku_id != '' THEN 1 ELSE 0 END) AS swiftc_tagged,
                    SUM(
                        CASE WHEN riverb_sku_id IS NOT NULL AND riverb_sku_id != ''
                              AND swiftc_sku_id IS NOT NULL AND swiftc_sku_id != ''
                              AND cloudx_sku_id IS NOT NULL AND cloudx_sku_id != ''
                        THEN 1 ELSE 0 END
                    ) AS all_three
                FROM sku_mapping;
                """
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "riverbTagged": int(row["riverb_tagged"] or 0),
            "swiftcTagged": int(row["swiftc_tagged"] or 0),
            "allThree": int(row["all_three"] or 0),
        }

    def get_attention_list(self) -> list[dict[str, Any]]:
        with self.db.read_conn() as conn:
            alerts = conn.execute(
                "SELECT ack_key, ack_revision, severity, title, message, count "
                "FROM alerts WHERE active = 1 ORDER BY updated_at DESC, ack_key ASC;"
            ).fetchall()
            acks = conn.execute("SELECT ack_key, ack_revision FROM attention_acks;").fetchall()
        acked_pairs = {(str(r["ack_key"]), str(r["ack_revision"])) for r in acks}
        result: list[dict[str, Any]] = []
        for a in alerts:
            key = str(a["ack_key"])
            rev = str(a["ack_revision"])
            result.append(
                {
                    "ackKey": key,
                    "ackRevision": rev,
                    "severity": str(a["severity"]),
                    "title": str(a["title"]),
                    "message": str(a["message"]),
                    "count": int(a["count"]),
                    "acked": (key, rev) in acked_pairs,
                }
            )
        return result

    def ack_attention(self, payload: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("Ack payload must be a JSON object", 400)
        ack_key = str(payload.get("ackKey") or "").strip()
        ack_rev = str(payload.get("ackRevision") or "").strip()
        if not ack_key or not ack_rev:
            raise ValidationError("ackKey and ackRevision are required", 400)
        now_iso = format_iso_utc(now_dt)
        with self.db.write_tx() as conn:
            conn.execute(
                "INSERT INTO attention_acks(ack_key, ack_revision, acked_at) VALUES (?, ?, ?) "
                "ON CONFLICT(ack_key, ack_revision) DO UPDATE SET acked_at = excluded.acked_at;",
                (ack_key, ack_rev, now_iso),
            )
        return {"ok": True, "ackKey": ack_key, "ackRevision": ack_rev, "acked": True}
