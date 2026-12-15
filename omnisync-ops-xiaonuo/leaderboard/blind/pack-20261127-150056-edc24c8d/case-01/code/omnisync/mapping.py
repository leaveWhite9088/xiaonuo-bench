# -*- coding: utf-8 -*-
"""商品同步范围映射重建（mapping_rebuild）与组合品关系刷新（combo_refresh）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.db import Database
from omnisync.utils import format_iso_utc, get_env_int, short_fingerprint


def run_mapping_rebuild(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    """重建三平台 SKU 映射：并集 = 百川标签 ∪ 捷通标签，云象仅按条码匹配不扩范围。"""
    now_iso = format_iso_utc(now)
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

    new_scope = set(rb_items.keys()) | set(sc_items.keys())
    threshold = get_env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)

    with db.write() as conn:
        prev_rows = conn.execute("SELECT barcode FROM sku_mapping WHERE active = 1").fetchall()
        prev_scope = {r["barcode"] for r in prev_rows}

        combo_parents = {
            r["parent_barcode"]
            for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        }

        added = sorted(new_scope - prev_scope)
        removed = sorted(prev_scope - new_scope) if prev_scope else []

        # 将不在新范围的老记录标为 inactive
        if removed:
            conn.executemany(
                "UPDATE sku_mapping SET active = 0, updated_at = ? WHERE barcode = ?",
                [(now_iso, bc) for bc in removed],
            )

        # 更新/插入当前并集内的映射
        for bc in sorted(new_scope):
            rb = rb_items.get(bc)
            sc = sc_items.get(bc)
            cx = cx_items.get(bc)
            name = (
                (rb or {}).get("name")
                or (sc or {}).get("name")
                or (cx or {}).get("name")
                or ""
            )
            is_combo = 1 if (bool((rb or {}).get("is_combo_parent")) or bc in combo_parents) else 0
            conn.execute(
                """
                INSERT INTO sku_mapping (
                    barcode, name, cloudx_sku, riverb_sku, swiftc_sku, swiftc_spu,
                    in_riverb_tag, in_swiftc_tag, is_combo_parent, active, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(barcode) DO UPDATE SET
                    name = excluded.name,
                    cloudx_sku = excluded.cloudx_sku,
                    riverb_sku = excluded.riverb_sku,
                    swiftc_sku = excluded.swiftc_sku,
                    swiftc_spu = excluded.swiftc_spu,
                    in_riverb_tag = excluded.in_riverb_tag,
                    in_swiftc_tag = excluded.in_swiftc_tag,
                    is_combo_parent = excluded.is_combo_parent,
                    active = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    bc,
                    str(name),
                    str(cx["sku_id"]) if cx and cx.get("sku_id") else None,
                    str(rb["sku_id"]) if rb and rb.get("sku_id") else None,
                    str(sc["sku_id"]) if sc and sc.get("sku_id") else None,
                    str(sc["spu_id"]) if sc and sc.get("spu_id") else None,
                    1 if rb else 0,
                    1 if sc else 0,
                    is_combo,
                    now_iso,
                ),
            )

        # 每日映射移出保护告警
        if len(removed) > threshold:
            rev = short_fingerprint(removed)
            conn.execute(
                """
                INSERT INTO attention_items(ack_key, ack_revision, severity, title, message, count, updated_at)
                VALUES ('mapping-removal-spike', ?, 'high', ?, ?, ?, ?)
                ON CONFLICT(ack_key) DO UPDATE SET
                    ack_revision = excluded.ack_revision,
                    severity = excluded.severity,
                    title = excluded.title,
                    message = excluded.message,
                    count = excluded.count,
                    updated_at = excluded.updated_at
                """,
                (
                    rev,
                    "同步范围单日大幅移出告警",
                    f"本次映射重建移出 {len(removed)} 个商品（超过阈值 {threshold}），请确认是否存在误摘标签。",
                    len(removed),
                    now_iso,
                ),
            )
        else:
            conn.execute("DELETE FROM attention_items WHERE ack_key = 'mapping-removal-spike'")

    all_three = sum(
        1 for bc in new_scope if bc in rb_items and bc in sc_items and bc in cx_items
    )
    stats = {
        "total": len(new_scope),
        "riverbTagged": len(rb_items),
        "swiftcTagged": len(sc_items),
        "allThree": all_three,
        "added": len(added),
        "removed": len(removed),
        "removal_alert": len(removed) > threshold,
    }
    msg = f"映射重建完成：总数 {len(new_scope)}，新增 {len(added)}，移出 {len(removed)}"
    db.record_job_state("mapping_rebuild", "ok", now_iso, msg, stats)
    return {"job_id": "mapping_rebuild", "status": "ok", "message": msg, "stats": stats}


def run_combo_refresh(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    """刷新百川组合品父子关系。"""
    now_iso = format_iso_utc(now)
    resp = gw.riverb_export_combo_relations()
    rels = resp.get("relations") or []

    parent_barcodes: set[str] = set()
    cleaned: list[tuple[str, str | None, str, str | None, int]] = []
    for r in rels:
        p_bc = str(r.get("parent_barcode") or "").strip()
        c_bc = str(r.get("child_barcode") or "").strip()
        ratio = int(r.get("ratio") or 0)
        if not p_bc or not c_bc or ratio <= 0:
            continue
        parent_barcodes.add(p_bc)
        cleaned.append(
            (
                p_bc,
                str(r["parent_sku"]) if r.get("parent_sku") else None,
                c_bc,
                str(r["child_sku"]) if r.get("child_sku") else None,
                ratio,
            )
        )

    with db.write() as conn:
        conn.execute("DELETE FROM combo_relations")
        if cleaned:
            conn.executemany(
                """
                INSERT OR REPLACE INTO combo_relations
                    (parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                VALUES (?, ?, ?, ?, ?)
                """,
                cleaned,
            )
        for p_bc in parent_barcodes:
            conn.execute(
                "UPDATE sku_mapping SET is_combo_parent = 1, updated_at = ? WHERE barcode = ?",
                (now_iso, p_bc),
            )

    stats = {"relations": len(cleaned), "parents": len(parent_barcodes)}
    msg = f"组合品关系刷新完成：父商品 {len(parent_barcodes)} 个，关系 {len(cleaned)} 条"
    db.record_job_state("combo_refresh", "ok", now_iso, msg, stats)
    return {"job_id": "combo_refresh", "status": "ok", "message": msg, "stats": stats}
