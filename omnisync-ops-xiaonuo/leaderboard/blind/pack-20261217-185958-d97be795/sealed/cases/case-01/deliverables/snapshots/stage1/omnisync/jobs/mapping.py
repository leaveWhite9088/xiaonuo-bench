# -*- coding: utf-8 -*-
"""映射重建（mapping_rebuild）与组合品关系刷新（combo_refresh）。"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Any

from gateway_sdk import GatewayClient, GatewayError

from ..config import Settings, fmt_ts, to_bool
from ..db import Database


def compute_removal_revision(removed_barcodes: list[str]) -> str:
    payload = json.dumps(sorted(set(removed_barcodes)), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def run_mapping_rebuild(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    """重建三平台条码映射：同步范围 = 百川标签商品 ∪ 捷通标签商品，云象仅匹配不扩范围。"""
    now_str = fmt_ts(now)
    settings = Settings.from_env()

    try:
        rb_res = gw.riverb_export_tagged()
        sc_res = gw.swiftc_export_tagged()
        cx_res = gw.cloudx_export_catalog()
    except GatewayError as e:
        return {
            "status": "failed",
            "message": f"映射导出网关失败: HTTP {e.status} {e.message}",
            "stats": {},
        }

    rb_items = rb_res.get("items") or []
    sc_items = sc_res.get("items") or []
    cx_items = cx_res.get("items") or []

    rb_map: dict[str, dict[str, Any]] = {}
    for item in rb_items:
        bc = str(item.get("barcode") or "").strip()
        sku = str(item.get("sku_id") or "").strip()
        if not bc or not sku:
            continue
        rb_map[bc] = {
            "sku_id": sku,
            "name": str(item.get("name") or ""),
            "is_combo_parent": to_bool(item.get("is_combo_parent"), False),
        }

    sc_map: dict[str, dict[str, Any]] = {}
    for item in sc_items:
        bc = str(item.get("barcode") or "").strip()
        sku = str(item.get("sku_id") or "").strip()
        if not bc or not sku:
            continue
        sc_map[bc] = {
            "sku_id": sku,
            "spu_id": str(item.get("spu_id") or ""),
            "name": str(item.get("name") or ""),
        }

    cx_map: dict[str, dict[str, Any]] = {}
    for item in cx_items:
        bc = str(item.get("barcode") or "").strip()
        sku = str(item.get("sku_id") or "").strip()
        if not bc or not sku:
            continue
        cx_map[bc] = {
            "sku_id": sku,
            "name": str(item.get("name") or ""),
        }

    # 并集范围铁律：仅百川标签 ∪ 捷通标签，云象不扩范围
    scope_barcodes = sorted(set(rb_map.keys()) | set(sc_map.keys()))
    scope_set = set(scope_barcodes)

    with db.tx(immediate=True) as conn:
        prev_raw = conn.execute(
            "SELECT value FROM meta WHERE key = 'last_mapping_barcodes_json'"
        ).fetchone()
        if prev_raw is not None:
            try:
                prev_set = set(json.loads(str(prev_raw[0])))
            except Exception:
                prev_set = set()
        else:
            existing_rows = conn.execute(
                "SELECT barcode FROM sku_mapping WHERE in_scope = 1"
            ).fetchall()
            prev_set = {str(r[0]) for r in existing_rows}

        combo_parents = {
            str(r[0])
            for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        }

        added = sorted(scope_set - prev_set)
        removed = sorted(prev_set - scope_set)

        conn.execute("UPDATE sku_mapping SET in_scope = 0, updated_at = ?", (now_str,))

        all_three = 0
        for bc in scope_barcodes:
            rb = rb_map.get(bc)
            sc = sc_map.get(bc)
            cx = cx_map.get(bc)
            name = (rb or sc or cx or {}).get("name") or ""
            is_combo = 1 if ((rb and rb["is_combo_parent"]) or bc in combo_parents) else 0
            if rb and sc and cx:
                all_three += 1
            conn.execute(
                "INSERT INTO sku_mapping("
                "barcode, name, cloudx_sku_id, riverb_sku_id, riverb_tagged, "
                "is_combo_parent, swiftc_sku_id, swiftc_spu_id, swiftc_tagged, in_scope, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(barcode) DO UPDATE SET "
                "name = excluded.name, "
                "cloudx_sku_id = excluded.cloudx_sku_id, "
                "riverb_sku_id = excluded.riverb_sku_id, "
                "riverb_tagged = excluded.riverb_tagged, "
                "is_combo_parent = excluded.is_combo_parent, "
                "swiftc_sku_id = excluded.swiftc_sku_id, "
                "swiftc_spu_id = excluded.swiftc_spu_id, "
                "swiftc_tagged = excluded.swiftc_tagged, "
                "in_scope = 1, "
                "updated_at = excluded.updated_at",
                (
                    bc,
                    name,
                    cx["sku_id"] if cx else None,
                    rb["sku_id"] if rb else None,
                    1 if rb else 0,
                    is_combo,
                    sc["sku_id"] if sc else None,
                    sc["spu_id"] if sc else None,
                    1 if sc else 0,
                    now_str,
                ),
            )

        rev = compute_removal_revision(removed)
        db.set_meta(conn, "last_mapping_barcodes_json", json.dumps(scope_barcodes, ensure_ascii=False))
        db.set_meta(
            conn,
            "mapping_removal_alert",
            json.dumps(
                {
                    "removed_count": len(removed),
                    "removed_barcodes": removed,
                    "revision": rev,
                    "threshold": settings.mapping_removal_threshold,
                    "updated_at": now_str,
                },
                ensure_ascii=False,
            ),
        )
        if len(removed) <= settings.mapping_removal_threshold:
            conn.execute("DELETE FROM attention_acks WHERE ack_key = 'mapping-removal-spike'")

        conn.execute(
            "INSERT INTO mapping_history(run_at, total_count, added_count, removed_count, removed_barcodes_json) "
            "VALUES(?, ?, ?, ?, ?)",
            (now_str, len(scope_barcodes), len(added), len(removed), json.dumps(removed, ensure_ascii=False)),
        )

    stats = {
        "total": len(scope_barcodes),
        "riverbTagged": len(rb_map),
        "swiftcTagged": len(sc_map),
        "cloudxCatalog": len(cx_map),
        "allThree": all_three,
        "added": len(added),
        "removed": len(removed),
        "removalAlert": len(removed) > settings.mapping_removal_threshold,
        "ackRevision": rev if len(removed) > settings.mapping_removal_threshold else "",
    }
    msg = (
        f"映射重建完成：总数 {len(scope_barcodes)}（百川 {len(rb_map)}，捷通 {len(sc_map)}，"
        f"三端齐全 {all_three}，新增 {len(added)}，移出 {len(removed)}）"
    )
    return {"status": "ok", "message": msg, "stats": stats}


def run_combo_refresh(db: Database, gw: GatewayClient, now: datetime) -> dict[str, Any]:
    """刷新百川组合品父子拆解关系，并同步标记 sku_mapping.is_combo_parent。"""
    now_str = fmt_ts(now)
    try:
        res = gw.riverb_export_combo_relations()
    except GatewayError as e:
        return {
            "status": "failed",
            "message": f"组合品关系拉取失败: HTTP {e.status} {e.message}",
            "stats": {},
        }

    relations = res.get("relations") or []
    cleaned: list[tuple[str, str, str, str, int]] = []
    parent_barcodes: set[str] = set()
    for rel in relations:
        pbc = str(rel.get("parent_barcode") or "").strip()
        psku = str(rel.get("parent_sku") or "").strip()
        cbc = str(rel.get("child_barcode") or "").strip()
        csku = str(rel.get("child_sku") or "").strip()
        try:
            ratio = int(rel.get("ratio") or 0)
        except (TypeError, ValueError):
            ratio = 0
        if not pbc or not cbc or ratio <= 0:
            continue
        cleaned.append((pbc, psku, cbc, csku, ratio))
        parent_barcodes.add(pbc)

    with db.tx(immediate=True) as conn:
        conn.execute("DELETE FROM combo_relations")
        for pbc, psku, cbc, csku, ratio in cleaned:
            conn.execute(
                "INSERT INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(parent_barcode, child_barcode) DO UPDATE SET "
                "parent_sku = excluded.parent_sku, child_sku = excluded.child_sku, "
                "ratio = excluded.ratio, updated_at = excluded.updated_at",
                (pbc, psku, cbc, csku, ratio, now_str),
            )
        for pbc in parent_barcodes:
            conn.execute(
                "UPDATE sku_mapping SET is_combo_parent = 1, updated_at = ? WHERE barcode = ?",
                (now_str, pbc),
            )

    stats = {"relationCount": len(cleaned), "parentCount": len(parent_barcodes)}
    return {
        "status": "ok",
        "message": f"组合品关系刷新完成：父商品 {len(parent_barcodes)} 个，拆解关系 {len(cleaned)} 条",
        "stats": stats,
    }
