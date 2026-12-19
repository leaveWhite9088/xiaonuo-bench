# -*- coding: utf-8 -*-
"""Mapping rebuild (union scope + removal spike alert) and combo parent-child relations refresh."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import RuntimeSettings
from omnisync.db import OmniSyncDB


MAPPING_REMOVAL_ACK_KEY = "mapping-removal-spike"


def load_sku_mapping(db: OmniSyncDB) -> dict[str, dict[str, Any]]:
    with db.read() as conn:
        rows = conn.execute("SELECT * FROM sku_mapping ORDER BY barcode ASC").fetchall()
    return {
        str(r["barcode"]): {
            "barcode": str(r["barcode"]),
            "name": str(r["name"] or ""),
            "cloudx_sku_id": r["cloudx_sku_id"],
            "riverb_sku_id": r["riverb_sku_id"],
            "swiftc_sku_id": r["swiftc_sku_id"],
            "swiftc_spu_id": r["swiftc_spu_id"],
            "riverb_tagged": bool(r["riverb_tagged"]),
            "swiftc_tagged": bool(r["swiftc_tagged"]),
            "is_combo_parent": bool(r["is_combo_parent"]),
        }
        for r in rows
    }


def load_combo_relations(db: OmniSyncDB) -> dict[str, list[dict[str, Any]]]:
    """Return mapping parent_barcode -> list of {parent_sku, child_barcode, child_sku, ratio}."""
    with db.read() as conn:
        rows = conn.execute(
            "SELECT * FROM combo_relations ORDER BY parent_barcode ASC, child_barcode ASC"
        ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        pb = str(r["parent_barcode"])
        out.setdefault(pb, []).append(
            {
                "parent_barcode": pb,
                "parent_sku": r["parent_sku"],
                "child_barcode": str(r["child_barcode"]),
                "child_sku": r["child_sku"],
                "ratio": int(r["ratio"]),
            }
        )
    return out


def get_sku_scope_summary(db: OmniSyncDB) -> dict[str, int]:
    with db.read() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN riverb_tagged = 1 THEN 1 ELSE 0 END) AS riverb_tagged,
                SUM(CASE WHEN swiftc_tagged = 1 THEN 1 ELSE 0 END) AS swiftc_tagged,
                SUM(CASE WHEN cloudx_sku_id IS NOT NULL AND riverb_sku_id IS NOT NULL AND swiftc_sku_id IS NOT NULL THEN 1 ELSE 0 END) AS all_three
              FROM sku_mapping
            """
        ).fetchone()
    if row is None:
        return {"total": 0, "riverbTagged": 0, "swiftcTagged": 0, "allThree": 0}
    return {
        "total": int(row["total"] or 0),
        "riverbTagged": int(row["riverb_tagged"] or 0),
        "swiftcTagged": int(row["swiftc_tagged"] or 0),
        "allThree": int(row["all_three"] or 0),
    }


def run_mapping_rebuild(
    db: OmniSyncDB,
    gw: GatewayClient,
    settings: RuntimeSettings,
    now_iso: str,
) -> dict[str, Any]:
    rb_resp = gw.riverb_export_tagged()
    sc_resp = gw.swiftc_export_tagged()
    cx_resp = gw.cloudx_export_catalog()

    rb_map: dict[str, dict[str, Any]] = {}
    for item in rb_resp.get("items") or []:
        bc = str(item.get("barcode") or "").strip()
        if bc:
            rb_map[bc] = item

    sc_map: dict[str, dict[str, Any]] = {}
    for item in sc_resp.get("items") or []:
        bc = str(item.get("barcode") or "").strip()
        if bc:
            sc_map[bc] = item

    cx_map: dict[str, dict[str, Any]] = {}
    for item in cx_resp.get("items") or []:
        bc = str(item.get("barcode") or "").strip()
        if bc:
            cx_map[bc] = item

    union_barcodes = sorted(set(rb_map.keys()) | set(sc_map.keys()))
    union_set = set(union_barcodes)

    with db.transaction() as conn:
        prev_barcodes = {
            str(r["barcode"])
            for r in conn.execute("SELECT barcode FROM sku_mapping").fetchall()
        }
        combo_parents = {
            str(r["parent_barcode"])
            for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        }

        conn.execute("DELETE FROM sku_mapping")
        rows_to_insert = []
        for bc in union_barcodes:
            rb = rb_map.get(bc)
            sc = sc_map.get(bc)
            cx = cx_map.get(bc)
            name = (
                (rb.get("name") if rb else None)
                or (sc.get("name") if sc else None)
                or (cx.get("name") if cx else None)
                or ""
            )
            is_combo = bool(rb and rb.get("is_combo_parent")) or (bc in combo_parents)
            rows_to_insert.append(
                (
                    bc,
                    str(name),
                    str(cx["sku_id"]) if cx and cx.get("sku_id") else None,
                    str(rb["sku_id"]) if rb and rb.get("sku_id") else None,
                    str(sc["sku_id"]) if sc and sc.get("sku_id") else None,
                    str(sc["spu_id"]) if sc and sc.get("spu_id") else None,
                    1 if rb is not None else 0,
                    1 if sc is not None else 0,
                    1 if is_combo else 0,
                    now_iso,
                )
            )

        conn.executemany(
            """
            INSERT INTO sku_mapping(
                barcode, name, cloudx_sku_id, riverb_sku_id, swiftc_sku_id, swiftc_spu_id,
                riverb_tagged, swiftc_tagged, is_combo_parent, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )

    added = sorted(union_set - prev_barcodes) if prev_barcodes else union_barcodes
    removed = sorted(prev_barcodes - union_set) if prev_barcodes else []

    if len(removed) > settings.mapping_removal_threshold:
        fingerprint = hashlib.sha256(
            json.dumps(removed, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:12]
        db.upsert_attention(
            ack_key=MAPPING_REMOVAL_ACK_KEY,
            ack_revision=fingerprint,
            severity="high",
            title="映射范围移出异常激增",
            message=f"本次映射重建移出 {len(removed)} 个商品（超过阈值 {settings.mapping_removal_threshold}）",
            count=len(removed),
            details={"removed_barcodes": removed},
            now_iso=now_iso,
        )
    else:
        db.clear_attention(MAPPING_REMOVAL_ACK_KEY)

    scope = get_sku_scope_summary(db)
    return {
        "status": "ok",
        "message": f"mapping rebuilt: total={scope['total']}, added={len(added)}, removed={len(removed)}",
        "stats": {
            "total": scope["total"],
            "riverbTagged": scope["riverbTagged"],
            "swiftcTagged": scope["swiftcTagged"],
            "allThree": scope["allThree"],
            "added": len(added),
            "removed": len(removed),
            "removed_alert": len(removed) > settings.mapping_removal_threshold,
        },
    }


def run_combo_refresh(
    db: OmniSyncDB,
    gw: GatewayClient,
    now_iso: str,
) -> dict[str, Any]:
    resp = gw.riverb_export_combo_relations()
    relations = resp.get("relations") or []
    clean: dict[tuple[str, str], tuple[str, str | None, str, str | None, int, str]] = {}
    parent_barcodes: set[str] = set()

    for rel in relations:
        pb = str(rel.get("parent_barcode") or "").strip()
        cb = str(rel.get("child_barcode") or "").strip()
        try:
            ratio = int(rel.get("ratio") or 0)
        except (TypeError, ValueError):
            ratio = 0
        if not pb or not cb or ratio <= 0:
            continue
        psku = str(rel["parent_sku"]).strip() if rel.get("parent_sku") else None
        csku = str(rel["child_sku"]).strip() if rel.get("child_sku") else None
        clean[(pb, cb)] = (pb, psku, cb, csku, ratio, now_iso)
        parent_barcodes.add(pb)

    with db.transaction() as conn:
        conn.execute("DELETE FROM combo_relations")
        conn.executemany(
            """
            INSERT INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            list(clean.values()),
        )
        if parent_barcodes:
            placeholders = ",".join("?" for _ in parent_barcodes)
            conn.execute(
                f"UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode IN ({placeholders})",
                sorted(parent_barcodes),
            )

    return {
        "status": "ok",
        "message": f"combo relations refreshed: parents={len(parent_barcodes)}, links={len(clean)}",
        "stats": {
            "parents": len(parent_barcodes),
            "relations": len(clean),
        },
    }
