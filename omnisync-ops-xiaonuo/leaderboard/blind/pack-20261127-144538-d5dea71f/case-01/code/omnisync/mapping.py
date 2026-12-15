# -*- coding: utf-8 -*-
"""商品同步范围映射重建与组合品关系刷新（mapping.py）。"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from gateway_sdk import GatewayClient

from .config import get_mapping_removal_threshold
from .db import Database

MAPPING_REMOVAL_ACK_KEY = "mapping-removal-spike"


def run_mapping_rebuild(db: Database, gw: GatewayClient, now_s: str) -> dict[str, Any]:
    rb_res = gw.riverb_export_tagged()
    sc_res = gw.swiftc_export_tagged()
    cx_res = gw.cloudx_export_catalog()

    rb_items = {str(it["barcode"]): it for it in (rb_res.get("items") or []) if it.get("barcode")}
    sc_items = {str(it["barcode"]): it for it in (sc_res.get("items") or []) if it.get("barcode")}
    cx_items = {str(it["barcode"]): it for it in (cx_res.get("items") or []) if it.get("barcode")}

    # 并集同步范围：百川标签 ∪ 捷通标签
    scope_barcodes = sorted(set(rb_items.keys()) | set(sc_items.keys()))
    scope_set = set(scope_barcodes)

    prev_raw = db.get_meta("mapping_prev_scope")
    prev_set: set[str] = set(json.loads(prev_raw)) if prev_raw else set()
    removed = sorted(prev_set - scope_set) if prev_raw is not None else []
    added = sorted(scope_set - prev_set) if prev_raw is not None else list(scope_barcodes)

    threshold = get_mapping_removal_threshold()

    with db.tx() as conn:
        conn.execute("UPDATE sku_mapping SET active = 0, updated_at = ?", (now_s,))
        for bc in scope_barcodes:
            rb = rb_items.get(bc)
            sc = sc_items.get(bc)
            cx = cx_items.get(bc)
            name = (
                (rb.get("name") if rb else None)
                or (sc.get("name") if sc else None)
                or (cx.get("name") if cx else None)
                or bc
            )
            conn.execute(
                """
                INSERT INTO sku_mapping (
                    barcode, name, riverb_sku_id, swiftc_sku_id, swiftc_spu_id, cloudx_sku_id,
                    is_combo_parent, riverb_tagged, swiftc_tagged, active, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(barcode) DO UPDATE SET
                    name = excluded.name,
                    riverb_sku_id = excluded.riverb_sku_id,
                    swiftc_sku_id = excluded.swiftc_sku_id,
                    swiftc_spu_id = excluded.swiftc_spu_id,
                    cloudx_sku_id = excluded.cloudx_sku_id,
                    is_combo_parent = excluded.is_combo_parent,
                    riverb_tagged = excluded.riverb_tagged,
                    swiftc_tagged = excluded.swiftc_tagged,
                    active = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    bc,
                    str(name),
                    str(rb["sku_id"]) if rb and rb.get("sku_id") else None,
                    str(sc["sku_id"]) if sc and sc.get("sku_id") else None,
                    str(sc["spu_id"]) if sc and sc.get("spu_id") else None,
                    str(cx["sku_id"]) if cx and cx.get("sku_id") else None,
                    int(bool(rb and rb.get("is_combo_parent"))),
                    int(rb is not None),
                    int(sc is not None),
                    now_s,
                ),
            )

        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('mapping_prev_scope', ?)",
            (json.dumps(scope_barcodes, ensure_ascii=False),),
        )

        # 每日映射移出保护告警
        if len(removed) > threshold:
            rev = hashlib.sha256(",".join(removed).encode("utf-8")).hexdigest()[:12]
            existing = conn.execute(
                "SELECT ack_revision, acked, acked_at FROM attention_alerts WHERE ack_key = ?",
                (MAPPING_REMOVAL_ACK_KEY,),
            ).fetchone()
            if existing and existing["ack_revision"] == rev:
                acked = int(existing["acked"])
                acked_at = existing["acked_at"]
            else:
                acked = 0
                acked_at = None
            conn.execute(
                """
                INSERT INTO attention_alerts (ack_key, ack_revision, severity, title, message, count, acked, acked_at, updated_at)
                VALUES (?, ?, 'high', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    acked = excluded.acked,
                    acked_at = excluded.acked_at,
                    updated_at = excluded.updated_at
                """,
                (
                    MAPPING_REMOVAL_ACK_KEY,
                    rev,
                    "同步范围单次移出商品过多",
                    f"本次映射重建移出 {len(removed)} 个商品（阈值 {threshold}），请核实是否误删标签",
                    len(removed),
                    acked,
                    acked_at,
                    now_s,
                ),
            )
        else:
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = ?", (MAPPING_REMOVAL_ACK_KEY,))

    stats = {
        "total": len(scope_barcodes),
        "riverbTagged": len(rb_items),
        "swiftcTagged": len(sc_items),
        "added": len(added),
        "removed": len(removed),
    }
    db.update_job_state("mapping_rebuild", "ok", now_s, f"映射重建完成：共 {len(scope_barcodes)} 个商品", stats)
    return {"status": "ok", "message": f"映射重建完成：共 {len(scope_barcodes)} 个商品", "stats": stats}


def run_combo_refresh(db: Database, gw: GatewayClient, now_s: str) -> dict[str, Any]:
    res = gw.riverb_export_combo_relations()
    rels = res.get("relations") or []
    with db.tx() as conn:
        conn.execute("DELETE FROM combo_relations")
        for r in rels:
            p_bc = str(r.get("parent_barcode") or "").strip()
            c_bc = str(r.get("child_barcode") or "").strip()
            if not p_bc or not c_bc:
                continue
            ratio = int(r.get("ratio") or 1)
            conn.execute(
                """
                INSERT OR REPLACE INTO combo_relations (parent_barcode, child_barcode, parent_sku, child_sku, ratio)
                VALUES (?, ?, ?, ?, ?)
                """,
                (p_bc, c_bc, r.get("parent_sku"), r.get("child_sku"), ratio),
            )
            # 确保组合父在 sku_mapping 里标记 is_combo_parent=1（若存在）
            conn.execute("UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode = ?", (p_bc,))
    stats = {"relations": len(rels)}
    db.update_job_state("combo_refresh", "ok", now_s, f"组合关系刷新完成：共 {len(rels)} 条", stats)
    return {"status": "ok", "message": f"组合关系刷新完成：共 {len(rels)} 条", "stats": stats}
