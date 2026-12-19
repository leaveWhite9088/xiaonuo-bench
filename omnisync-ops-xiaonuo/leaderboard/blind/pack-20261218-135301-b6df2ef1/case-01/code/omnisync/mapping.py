# -*- coding: utf-8 -*-
"""Job: mapping_rebuild（并集范围 + 三平台 SKU 映射）与 combo_refresh（组合品关系）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .db import all_rows, one, tx
from .store import clear_attention, scope_set, upsert_attention
from .util import fingerprint, fmt_iso

ACK_KEY_MAPPING_REMOVAL = "mapping-removal-spike"


def _index_by_barcode(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for item in items or []:
        barcode = str(item.get("barcode") or "").strip()
        if not barcode:
            continue
        out.setdefault(barcode, item)
    return out


def rebuild_mapping(eng, now: datetime) -> dict[str, Any]:
    """并集范围 = 百川标签商品 ∪ 捷通标签商品；云象仅按条码匹配（不扩范围）。"""
    conn = eng.conn()
    gw = eng.gw
    catalog = gw.cloudx_export_catalog()
    riverb = gw.riverb_export_tagged()
    swiftc = gw.swiftc_export_tagged()

    cx = _index_by_barcode(list(catalog.get("items") or []))
    rb = _index_by_barcode(list(riverb.get("items") or []))
    sc = _index_by_barcode(list(swiftc.get("items") or []))
    combo_parents = {
        str(item.get("barcode")).strip()
        for item in (riverb.get("items") or [])
        if item.get("is_combo_parent")
    }

    scope = set(rb) | set(sc)
    previous = scope_set(conn)
    added = sorted(scope - previous)
    removed = sorted(previous - scope)
    stamp = fmt_iso(now)

    with tx(conn):
        conn.execute("DELETE FROM sku_mapping")
        for barcode in sorted(scope):
            r_item = rb.get(barcode) or {}
            s_item = sc.get(barcode) or {}
            c_item = cx.get(barcode) or {}
            conn.execute(
                "INSERT INTO sku_mapping (barcode, name, cloudx_sku, riverb_sku, swiftc_sku, swiftc_spu, "
                "in_cloudx, in_riverb, in_swiftc, is_combo_parent, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    barcode,
                    str(r_item.get("name") or s_item.get("name") or c_item.get("name") or ""),
                    c_item.get("sku_id"),
                    r_item.get("sku_id"),
                    s_item.get("sku_id"),
                    s_item.get("spu_id"),
                    1 if barcode in cx else 0,
                    1 if barcode in rb else 0,
                    1 if barcode in sc else 0,
                    1 if barcode in combo_parents else 0,
                    stamp,
                ),
            )
        conn.execute("DELETE FROM sync_scope")
        for barcode in sorted(scope):
            conn.execute(
                "INSERT INTO sync_scope (barcode, first_seen, last_seen) VALUES (?, ?, ?)",
                (barcode, stamp, stamp),
            )
        conn.execute(
            "INSERT INTO scope_revision (added_count, removed_count, added_list, removed_list, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                len(added),
                len(removed),
                ",".join(added[:200]),
                ",".join(removed[:200]),
                stamp,
            ),
        )
    # 组合关系随映射一起刷新（父商品标记也需要同步更新）
    combo_stats = refresh_combos(eng, now, keep_scope=True)

    threshold = eng.settings.mapping_removal_threshold
    if len(removed) > threshold:
        revision = fingerprint("mapping-removal", len(removed), ",".join(removed))
        upsert_attention(
            conn,
            ACK_KEY_MAPPING_REMOVAL,
            revision,
            "high",
            "同步范围移出异常",
            f"本次 mapping_rebuild 移出 {len(removed)} 个商品（阈值 {threshold}），请人工确认是否为批量下架或标签配置事故。",
            len(removed),
            {"removed": removed[:200], "added": added[:200]},
            now,
        )
    elif not removed:
        clear_attention(conn, ACK_KEY_MAPPING_REMOVAL)

    return {
        "scopeTotal": len(scope),
        "added": len(added),
        "removed": len(removed),
        "riverbTagged": len(rb),
        "swiftcTagged": len(sc),
        "cloudxCatalog": len(cx),
        "comboRelations": combo_stats.get("relations", 0),
    }


def refresh_combos(eng, now: datetime, keep_scope: bool = True) -> dict[str, Any]:
    """组合品父子关系刷新（父商品只做展开，严禁直写任何平台）。"""
    conn = eng.conn()
    relations = list((eng.gw.riverb_export_combo_relations() or {}).get("relations") or [])
    stamp = fmt_iso(now)
    parents = set()
    with tx(conn):
        conn.execute("DELETE FROM combo_relations")
        for rel in relations:
            parent = str(rel.get("parent_barcode") or "").strip()
            child = str(rel.get("child_barcode") or "").strip()
            if not parent or not child:
                continue
            try:
                ratio = int(rel.get("ratio") or 1)
            except (TypeError, ValueError):
                ratio = 1
            parents.add(parent)
            conn.execute(
                "INSERT OR REPLACE INTO combo_relations (parent_barcode, child_barcode, ratio, parent_sku, child_sku, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (parent, child, ratio, rel.get("parent_sku"), rel.get("child_sku"), stamp),
            )
        conn.execute("UPDATE sku_mapping SET is_combo_parent = 0")
        for parent in parents:
            conn.execute("UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode = ?", (parent,))
    children = {str(r["child_barcode"]) for r in all_rows(conn, "SELECT DISTINCT child_barcode FROM combo_relations")}
    return {"relations": len(relations), "parents": len(parents), "children": len(children)}


__all__ = ["rebuild_mapping", "refresh_combos", "ACK_KEY_MAPPING_REMOVAL"]
