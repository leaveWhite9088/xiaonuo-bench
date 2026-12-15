# -*- coding: utf-8 -*-
"""Mapping rebuild and combo relations refresh jobs."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from gateway_sdk import GatewayClient

from ..config import format_iso, mapping_removal_threshold, short_fingerprint
from ..db import Database


def run_mapping_rebuild(db: Database, gw: GatewayClient, now_dt: datetime) -> dict[str, Any]:
    now_iso = format_iso(now_dt)

    rb_resp = gw.riverb_export_tagged()
    sc_resp = gw.swiftc_export_tagged()
    cx_resp = gw.cloudx_export_catalog()

    rb_items: dict[str, dict[str, Any]] = {}
    for it in rb_resp.get("items") or []:
        bc = str(it.get("barcode") or "").strip()
        if bc:
            rb_items[bc] = it

    sc_items: dict[str, dict[str, Any]] = {}
    for it in sc_resp.get("items") or []:
        bc = str(it.get("barcode") or "").strip()
        if bc:
            sc_items[bc] = it

    cx_items: dict[str, dict[str, Any]] = {}
    for it in cx_resp.get("items") or []:
        bc = str(it.get("barcode") or "").strip()
        if bc:
            cx_items[bc] = it

    # Union of RiverB tagged and SwiftC tagged; CloudX only enriches existing union barcodes.
    union_barcodes = sorted(set(rb_items.keys()) | set(sc_items.keys()))
    new_set = set(union_barcodes)

    with db.transaction() as conn:
        old_rows = conn.execute("SELECT barcode FROM sku_mapping").fetchall()
        old_set = {str(r["barcode"]) for r in old_rows}

        combo_parent_rows = conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        combo_parents = {str(r["parent_barcode"]) for r in combo_parent_rows}

        added = sorted(new_set - old_set) if old_set else sorted(new_set)
        removed = sorted(old_set - new_set) if old_set else []

        conn.execute("DELETE FROM sku_mapping")
        insert_rows = []
        all_three = 0
        rb_tagged = 0
        sc_tagged = 0
        for bc in union_barcodes:
            rb = rb_items.get(bc)
            sc = sc_items.get(bc)
            cx = cx_items.get(bc)
            name = (
                (rb.get("name") if rb else None)
                or (sc.get("name") if sc else None)
                or (cx.get("name") if cx else None)
                or ""
            )
            rb_sku = str(rb["sku_id"]) if rb and rb.get("sku_id") else None
            sc_sku = str(sc["sku_id"]) if sc and sc.get("sku_id") else None
            sc_spu = str(sc["spu_id"]) if sc and sc.get("spu_id") else None
            cx_sku = str(cx["sku_id"]) if cx and cx.get("sku_id") else None
            is_combo = 1 if ((rb and bool(rb.get("is_combo_parent"))) or bc in combo_parents) else 0
            in_rb = 1 if rb is not None else 0
            in_sc = 1 if sc is not None else 0
            if in_rb:
                rb_tagged += 1
            if in_sc:
                sc_tagged += 1
            if rb_sku and sc_sku and cx_sku:
                all_three += 1
            insert_rows.append((bc, str(name), rb_sku, sc_sku, sc_spu, cx_sku, is_combo, in_rb, in_sc, now_iso))

        conn.executemany(
            """
            INSERT INTO sku_mapping(
                barcode, name, riverb_sku_id, swiftc_sku_id, swiftc_spu_id,
                cloudx_sku_id, is_combo_parent, in_riverb_tagged, in_swiftc_tagged, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            insert_rows,
        )

        threshold = mapping_removal_threshold()
        if len(removed) > threshold:
            rev = short_fingerprint(removed, 12)
            conn.execute(
                """
                INSERT OR REPLACE INTO attention_alerts(
                    ack_key, ack_revision, severity, title, message, count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "mapping-removal-spike",
                    rev,
                    "high",
                    "映射范围移出商品激增",
                    f"本次映射重建移出 {len(removed)} 个商品（超过阈值 {threshold}），请确认平台标签是否异常。",
                    len(removed),
                    now_iso,
                ),
            )
        else:
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = 'mapping-removal-spike'")

    stats = {
        "total": len(union_barcodes),
        "riverbTagged": rb_tagged,
        "swiftcTagged": sc_tagged,
        "allThree": all_three,
        "added": len(added),
        "removed": len(removed),
    }
    return {
        "status": "ok",
        "message": f"mapped {len(union_barcodes)} skus (+{len(added)} / -{len(removed)})",
        "stats": stats,
    }


def run_combo_refresh(db: Database, gw: GatewayClient, now_dt: datetime) -> dict[str, Any]:
    now_iso = format_iso(now_dt)
    resp = gw.riverb_export_combo_relations()
    relations = resp.get("relations") or []

    clean_rows = []
    parent_set: set[str] = set()
    for rel in relations:
        p_bc = str(rel.get("parent_barcode") or "").strip()
        c_bc = str(rel.get("child_barcode") or "").strip()
        if not p_bc or not c_bc:
            continue
        ratio = int(rel.get("ratio") or 1)
        if ratio <= 0:
            continue
        p_sku = str(rel.get("parent_sku") or "").strip()
        c_sku = str(rel.get("child_sku") or "").strip()
        parent_set.add(p_bc)
        clean_rows.append((p_bc, p_sku, c_bc, c_sku, ratio, now_iso))

    with db.transaction() as conn:
        conn.execute("DELETE FROM combo_relations")
        conn.executemany(
            """
            INSERT OR REPLACE INTO combo_relations(
                parent_barcode, parent_sku, child_barcode, child_sku, ratio, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            clean_rows,
        )
        if parent_set:
            conn.executemany(
                "UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode = ?",
                [(p,) for p in sorted(parent_set)],
            )

    stats = {
        "relation_count": len(clean_rows),
        "parent_count": len(parent_set),
    }
    return {
        "status": "ok",
        "message": f"refreshed {len(clean_rows)} combo relations ({len(parent_set)} parents)",
        "stats": stats,
    }
