# -*- coding: utf-8 -*-
"""商品同步范围映射重建（mapping_rebuild）、组合品拆解（combo_refresh）与移出告警（omnisync/mapping.py）。"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any

from .db import Database, utc_now_iso
from .topology import ValidationError

MAPPING_REMOVAL_ACK_KEY = "mapping-removal-spike"


def _removal_threshold() -> int:
    try:
        return int(os.environ.get("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", "20"))
    except Exception:
        return 20


def compute_ack_revision(items: list[str]) -> str:
    joined = ",".join(sorted(items))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


def run_mapping_rebuild(db: Database, gw: Any, now_iso: str | None = None) -> dict[str, Any]:
    ts = now_iso or utc_now_iso()
    rb_resp = gw.riverb_export_tagged()
    sc_resp = gw.swiftc_export_tagged()
    cx_resp = gw.cloudx_export_catalog()

    rb_items = {str(it["barcode"]).strip(): it for it in (rb_resp.get("items") or []) if it.get("barcode")}
    sc_items = {str(it["barcode"]).strip(): it for it in (sc_resp.get("items") or []) if it.get("barcode")}
    cx_items = {str(it["barcode"]).strip(): it for it in (cx_resp.get("items") or []) if it.get("barcode")}

    # 并集范围铁律：百川标签商品 ∪ 捷通标签商品（云象仅做条码匹配，不主动扩大范围）
    curr_barcodes = sorted(set(rb_items.keys()) | set(sc_items.keys()))
    curr_set = set(curr_barcodes)

    with db.read() as conn:
        prev_rows = conn.execute("SELECT barcode FROM sku_mapping").fetchall()
        prev_set = {str(r["barcode"]) for r in prev_rows}
        combo_parents = {
            str(r["parent_barcode"])
            for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations").fetchall()
        }

    raw_ref = db.get_meta("mapping_ref_barcodes", None)
    if raw_ref:
        try:
            ref_set = set(json.loads(raw_ref))
        except Exception:
            ref_set = set(prev_set)
    else:
        ref_set = set(prev_set)

    threshold = _removal_threshold()
    added_barcodes = sorted(curr_set - prev_set)
    # 对比基准集合，确保在告警存续期间若移出集合进一步变化可生成新指纹重现，恢复后自动撤销
    base_for_removal = ref_set if ref_set else prev_set
    removed_barcodes = sorted(base_for_removal - curr_set)
    removed_count = len(removed_barcodes)

    with db.transaction() as conn:
        conn.execute("DELETE FROM sku_mapping")
        for bc in curr_barcodes:
            rb = rb_items.get(bc)
            sc = sc_items.get(bc)
            cx = cx_items.get(bc)
            name = (
                (rb.get("name") if rb else None)
                or (sc.get("name") if sc else None)
                or (cx.get("name") if cx else None)
                or bc
            )
            is_combo = bool((rb and rb.get("is_combo_parent")) or (bc in combo_parents))
            conn.execute(
                """
                INSERT INTO sku_mapping (
                    barcode, name, cloudx_sku_id, riverb_sku_id, swiftc_sku_id, swiftc_spu_id, is_combo_parent, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bc,
                    str(name),
                    str(cx["sku_id"]) if cx and cx.get("sku_id") else None,
                    str(rb["sku_id"]) if rb and rb.get("sku_id") else None,
                    str(sc["sku_id"]) if sc and sc.get("sku_id") else None,
                    str(sc["spu_id"]) if sc and sc.get("spu_id") else None,
                    1 if is_combo else 0,
                    ts,
                ),
            )

        if removed_count > threshold:
            ack_rev = compute_ack_revision(removed_barcodes)
            conn.execute(
                """
                INSERT OR REPLACE INTO attention_alerts (
                    ack_key, ack_revision, severity, title, message, count, updated_at
                )
                VALUES (?, ?, 'high', ?, ?, ?, ?)
                """,
                (
                    MAPPING_REMOVAL_ACK_KEY,
                    ack_rev,
                    "同步范围商品大批量移出告警",
                    f"单轮映射重建移出 {removed_count} 个商品（阈值 {threshold}），请核查上游标签。",
                    removed_count,
                    ts,
                ),
            )
            new_ref = sorted(base_for_removal | curr_set)
            conn.execute(
                "INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('mapping_ref_barcodes', ?)",
                (json.dumps(new_ref, ensure_ascii=False),),
            )
        else:
            conn.execute("DELETE FROM attention_alerts WHERE ack_key = ?", (MAPPING_REMOVAL_ACK_KEY,))
            conn.execute(
                "INSERT OR REPLACE INTO meta_kv (k, v) VALUES ('mapping_ref_barcodes', ?)",
                (json.dumps(curr_barcodes, ensure_ascii=False),),
            )

        conn.execute(
            "UPDATE jobs SET last_status = 'ok', last_run_at = ?, last_message = 'ok' WHERE job_id = 'mapping_rebuild'",
            (ts,),
        )

    scope = get_sku_scope_summary(db)
    return {
        "total": scope["total"],
        "riverbTagged": scope["riverbTagged"],
        "swiftcTagged": scope["swiftcTagged"],
        "allThree": scope["allThree"],
        "added": len(added_barcodes),
        "removed": removed_count,
        "alertTriggered": removed_count > threshold,
    }


def run_combo_refresh(db: Database, gw: Any, now_iso: str | None = None) -> dict[str, Any]:
    ts = now_iso or utc_now_iso()
    resp = gw.riverb_export_combo_relations()
    relations = resp.get("relations") or []

    parent_barcodes: set[str] = set()
    valid_rows: list[tuple[str, str, str, str, int]] = []
    for rel in relations:
        p_bc = str(rel.get("parent_barcode") or "").strip()
        c_bc = str(rel.get("child_barcode") or "").strip()
        if not p_bc or not c_bc:
            continue
        p_sku = str(rel.get("parent_sku") or "").strip()
        c_sku = str(rel.get("child_sku") or "").strip()
        ratio = int(rel.get("ratio") or 1)
        parent_barcodes.add(p_bc)
        valid_rows.append((p_bc, p_sku, c_bc, c_sku, ratio))

    with db.transaction() as conn:
        conn.execute("DELETE FROM combo_relations")
        for p_bc, p_sku, c_bc, c_sku, ratio in valid_rows:
            conn.execute(
                """
                INSERT OR REPLACE INTO combo_relations (parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                VALUES (?, ?, ?, ?, ?)
                """,
                (p_bc, p_sku, c_bc, c_sku, ratio),
            )
        for p_bc in parent_barcodes:
            conn.execute(
                "UPDATE sku_mapping SET is_combo_parent = 1, updated_at = ? WHERE barcode = ?",
                (ts, p_bc),
            )

    return {
        "relationsCount": len(valid_rows),
        "parentCount": len(parent_barcodes),
    }


def get_sku_scope_summary(db: Database) -> dict[str, int]:
    with db.read() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN riverb_sku_id IS NOT NULL AND riverb_sku_id != '' THEN 1 ELSE 0 END) AS rb_cnt,
                SUM(CASE WHEN swiftc_sku_id IS NOT NULL AND swiftc_sku_id != '' THEN 1 ELSE 0 END) AS sc_cnt,
                SUM(CASE WHEN riverb_sku_id IS NOT NULL AND riverb_sku_id != ''
                          AND swiftc_sku_id IS NOT NULL AND swiftc_sku_id != ''
                          AND cloudx_sku_id IS NOT NULL AND cloudx_sku_id != '' THEN 1 ELSE 0 END) AS all_cnt
            FROM sku_mapping
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "riverbTagged": int(row["rb_cnt"] or 0),
            "swiftcTagged": int(row["sc_cnt"] or 0),
            "allThree": int(row["all_cnt"] or 0),
        }


def get_attention_list(db: Database) -> list[dict[str, Any]]:
    with db.read() as conn:
        alerts = conn.execute(
            """
            SELECT a.ack_key, a.ack_revision, a.severity, a.title, a.message, a.count,
                   CASE WHEN k.ack_key IS NOT NULL THEN 1 ELSE 0 END AS acked
            FROM attention_alerts a
            LEFT JOIN attention_acks k
              ON a.ack_key = k.ack_key AND a.ack_revision = k.ack_revision
            ORDER BY a.ack_key ASC
            """
        ).fetchall()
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
            for r in alerts
        ]


def ack_attention(db: Database, payload: dict[str, Any], now_iso: str | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须为 JSON 对象", 400)
    ack_key = str(payload.get("ackKey") or "").strip()
    ack_rev = str(payload.get("ackRevision") or "").strip()
    if not ack_key or not ack_rev:
        raise ValidationError("ackKey 与 ackRevision 不能为空", 400)
    ts = now_iso or utc_now_iso()
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO attention_acks (ack_key, ack_revision, acked_at)
            VALUES (?, ?, ?)
            """,
            (ack_key, ack_rev, ts),
        )
    return {"ackKey": ack_key, "ackRevision": ack_rev, "acked": True}
