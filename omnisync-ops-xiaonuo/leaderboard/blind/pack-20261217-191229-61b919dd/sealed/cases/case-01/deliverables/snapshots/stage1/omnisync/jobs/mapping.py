# -*- coding: utf-8 -*-
"""映射重建（mapping_rebuild）与组合品刷新（combo_refresh）。"""
from __future__ import annotations

from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import mapping_removal_threshold, now_utc_iso, stable_fingerprint
from omnisync.db import Database


def run_mapping_rebuild(db: Database, gw: GatewayClient, mock_now: str | None = None) -> dict[str, Any]:
    now_iso = now_utc_iso(mock_now)

    rb_res = gw.riverb_export_tagged()
    sc_res = gw.swiftc_export_tagged()
    cx_res = gw.cloudx_export_catalog()

    rb_items = rb_res.get("items") or []
    sc_items = sc_res.get("items") or []
    cx_items = cx_res.get("items") or []

    cx_by_bc: dict[str, dict[str, Any]] = {}
    for item in cx_items:
        bc = str(item.get("barcode") or "").strip()
        if bc:
            cx_by_bc[bc] = item

    merged: dict[str, dict[str, Any]] = {}
    for item in rb_items:
        bc = str(item.get("barcode") or "").strip()
        if not bc:
            continue
        merged[bc] = {
            "barcode": bc,
            "name": str(item.get("name") or ""),
            "riverb_sku": str(item.get("sku_id") or "") or None,
            "riverb_tagged": 1,
            "is_combo_parent": 1 if item.get("is_combo_parent") else 0,
            "swiftc_sku": None,
            "swiftc_spu": None,
            "swiftc_tagged": 0,
            "cloudx_sku": None,
        }

    for item in sc_items:
        bc = str(item.get("barcode") or "").strip()
        if not bc:
            continue
        rec = merged.get(bc)
        if rec is None:
            rec = {
                "barcode": bc,
                "name": str(item.get("name") or ""),
                "riverb_sku": None,
                "riverb_tagged": 0,
                "is_combo_parent": 0,
                "swiftc_sku": None,
                "swiftc_spu": None,
                "swiftc_tagged": 0,
                "cloudx_sku": None,
            }
            merged[bc] = rec
        rec["swiftc_sku"] = str(item.get("sku_id") or "") or None
        rec["swiftc_spu"] = str(item.get("spu_id") or "") or None
        rec["swiftc_tagged"] = 1
        if not rec["name"]:
            rec["name"] = str(item.get("name") or "")

    for bc, rec in merged.items():
        cx_item = cx_by_bc.get(bc)
        if cx_item:
            rec["cloudx_sku"] = str(cx_item.get("sku_id") or "") or None

    old_rows = db.query_all("SELECT barcode FROM sku_mapping")
    old_barcodes = {r["barcode"] for r in old_rows}
    new_barcodes = set(merged.keys())

    added = sorted(new_barcodes - old_barcodes)
    removed = sorted(old_barcodes - new_barcodes)

    with db.transaction() as conn:
        conn.execute("DELETE FROM sku_mapping")
        for bc in sorted(merged.keys()):
            r = merged[bc]
            conn.execute(
                """
                INSERT INTO sku_mapping(
                    barcode, name, riverb_sku, riverb_tagged, is_combo_parent,
                    swiftc_sku, swiftc_spu, swiftc_tagged, cloudx_sku, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["barcode"],
                    r["name"],
                    r["riverb_sku"],
                    r["riverb_tagged"],
                    r["is_combo_parent"],
                    r["swiftc_sku"],
                    r["swiftc_spu"],
                    r["swiftc_tagged"],
                    r["cloudx_sku"],
                    now_iso,
                ),
            )

    threshold = mapping_removal_threshold()
    if len(removed) > threshold:
        rev = stable_fingerprint(removed)
        db.set_attention(
            "mapping-removal-spike",
            active=True,
            ack_revision=rev,
            severity="high",
            title="映射移出数量异常激增",
            message=f"本次映射重建移出 {len(removed)} 个商品（阈值 {threshold}），请核查上游标签配置。",
            count=len(removed),
            updated_at=now_iso,
        )
    else:
        db.set_attention("mapping-removal-spike", active=False, updated_at=now_iso)

    stats = {
        "total": len(merged),
        "added": len(added),
        "removed": len(removed),
        "riverb_tagged": sum(1 for r in merged.values() if r["riverb_tagged"]),
        "swiftc_tagged": sum(1 for r in merged.values() if r["swiftc_tagged"]),
        "all_three": sum(1 for r in merged.values() if r["riverb_sku"] and r["swiftc_sku"] and r["cloudx_sku"]),
    }
    msg = f"mapping_rebuild 完成：总计 {stats['total']}，新增 {stats['added']}，移出 {stats['removed']}"
    db.update_job_state("mapping_rebuild", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
    return {"job_id": "mapping_rebuild", "status": "ok", "message": msg, "stats": stats}


def run_combo_refresh(db: Database, gw: GatewayClient, mock_now: str | None = None) -> dict[str, Any]:
    now_iso = now_utc_iso(mock_now)
    res = gw.riverb_export_combo_relations()
    relations = res.get("relations") or []

    valid_rels: list[dict[str, Any]] = []
    parent_barcodes: set[str] = set()
    for rel in relations:
        p_bc = str(rel.get("parent_barcode") or "").strip()
        c_bc = str(rel.get("child_barcode") or "").strip()
        ratio = int(rel.get("ratio") or 0)
        if not p_bc or not c_bc or ratio <= 0:
            continue
        parent_barcodes.add(p_bc)
        valid_rels.append(
            {
                "parent_barcode": p_bc,
                "parent_sku": str(rel.get("parent_sku") or "") or None,
                "child_barcode": c_bc,
                "child_sku": str(rel.get("child_sku") or "") or None,
                "ratio": ratio,
            }
        )

    with db.transaction() as conn:
        conn.execute("DELETE FROM combo_relations")
        for r in valid_rels:
            conn.execute(
                """
                INSERT INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                VALUES (?, ?, ?, ?, ?)
                """,
                (r["parent_barcode"], r["parent_sku"], r["child_barcode"], r["child_sku"], r["ratio"]),
            )
        if parent_barcodes:
            for p_bc in parent_barcodes:
                conn.execute("UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode = ?", (p_bc,))

    stats = {"relations": len(valid_rels), "parents": len(parent_barcodes)}
    msg = f"combo_refresh 完成：加载 {len(valid_rels)} 条组合关系，涉及 {len(parent_barcodes)} 个组合父品"
    db.update_job_state("combo_refresh", last_status="ok", last_run_at=now_iso, last_message=msg, stats=stats)
    return {"job_id": "combo_refresh", "status": "ok", "message": msg, "stats": stats}
