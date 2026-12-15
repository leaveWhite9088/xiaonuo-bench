# -*- coding: utf-8 -*-
"""商品映射域：同步范围（并集）、三平台 SKU 映射、组合品父子关系。

同步范围铁律：``百川中转仓标签商品 ∪ 捷通中转仓标签商品``（并集，非交集）；
云象无标签体系，仅通过全量目录导出做条码匹配（只作接收/同步方）。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import util
from .db import tx


# --------------------------------------------------------------------------
# 读取
# --------------------------------------------------------------------------
def load_mapping(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM sku_mapping").fetchall():
        out[(row["barcode"], row["platform"])] = {
            "barcode": row["barcode"],
            "platform": row["platform"],
            "sku_id": row["sku_id"],
            "spu_id": row["spu_id"],
            "name": row["name"],
            "is_combo_parent": bool(row["is_combo_parent"]),
        }
    return out


def mapping_by_barcode(conn: sqlite3.Connection) -> dict[str, dict[str, dict[str, Any]]]:
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for (barcode, platform), row in load_mapping(conn).items():
        out.setdefault(barcode, {})[platform] = row
    return out


def combo_relations(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute("SELECT * FROM combo_relations ORDER BY parent_barcode, child_barcode").fetchall():
        out.setdefault(row["parent_barcode"], []).append(
            {
                "parent_barcode": row["parent_barcode"],
                "parent_sku": row["parent_sku"],
                "child_barcode": row["child_barcode"],
                "child_sku": row["child_sku"],
                "ratio": float(row["ratio"] if row["ratio"] is not None else 1.0),
            }
        )
    return out


def scope_barcodes(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT barcode FROM sku_mapping WHERE platform IN ('riverb','swiftc')"
    ).fetchall()
    return sorted(r["barcode"] for r in rows)


def current_scope_snapshot(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM scope_snapshot WHERE id = 1").fetchone()
    if not row:
        return None
    try:
        barcodes = json.loads(row["barcodes"])
    except (TypeError, ValueError):
        barcodes = []
    return {
        "revision": row["revision"],
        "total": row["total"],
        "barcodes": barcodes if isinstance(barcodes, list) else [],
        "created_at": row["created_at"],
    }


# --------------------------------------------------------------------------
# mapping_rebuild
# --------------------------------------------------------------------------
def rebuild_mapping(conn: sqlite3.Connection, gw: Any, now: str) -> dict[str, Any]:
    riverb_items = (gw.riverb_export_tagged() or {}).get("items") or []
    swiftc_items = (gw.swiftc_export_tagged() or {}).get("items") or []
    cloudx_items = (gw.cloudx_export_catalog() or {}).get("items") or []
    relations = (gw.riverb_export_combo_relations() or {}).get("relations") or []

    riverb_by_barcode: dict[str, dict[str, Any]] = {}
    for item in riverb_items:
        barcode = str(item.get("barcode") or "").strip()
        if not barcode:
            continue
        riverb_by_barcode[barcode] = {
            "sku_id": item.get("sku_id"),
            "name": item.get("name"),
            "is_combo_parent": bool(item.get("is_combo_parent")),
        }

    swiftc_by_barcode: dict[str, dict[str, Any]] = {}
    for item in swiftc_items:
        barcode = str(item.get("barcode") or "").strip()
        if not barcode:
            continue
        swiftc_by_barcode[barcode] = {
            "sku_id": item.get("sku_id"),
            "spu_id": item.get("spu_id"),
            "name": item.get("name"),
            "is_combo_parent": False,
        }

    cloudx_by_barcode: dict[str, dict[str, Any]] = {}
    for item in cloudx_items:
        barcode = str(item.get("barcode") or "").strip()
        if not barcode:
            continue
        cloudx_by_barcode[barcode] = {
            "sku_id": item.get("sku_id"),
            "name": item.get("name"),
            "is_combo_parent": False,
        }

    scope = sorted(set(riverb_by_barcode) | set(swiftc_by_barcode))
    all_three = sorted(
        b for b in scope if b in cloudx_by_barcode
    )

    prev = current_scope_snapshot(conn)
    prev_set = set(prev["barcodes"]) if prev else set()
    added = sorted(set(scope) - prev_set)
    removed = sorted(prev_set - set(scope))

    with tx(conn):
        conn.execute("DELETE FROM sku_mapping")
        rows: list[tuple] = []
        for barcode, meta in riverb_by_barcode.items():
            rows.append((barcode, "riverb", meta["sku_id"], None, meta["name"], 1 if meta["is_combo_parent"] else 0, now))
        for barcode, meta in swiftc_by_barcode.items():
            rows.append((barcode, "swiftc", meta["sku_id"], meta["spu_id"], meta["name"], 0, now))
        for barcode, meta in cloudx_by_barcode.items():
            rows.append((barcode, "cloudx", meta["sku_id"], None, meta["name"], 0, now))
        conn.executemany(
            "INSERT INTO sku_mapping(barcode, platform, sku_id, spu_id, name, is_combo_parent, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            rows,
        )
        _write_combo_relations(conn, relations, now)
        revision = util.fingerprint(scope)
        conn.execute(
            "INSERT INTO scope_snapshot(id, revision, total, barcodes, created_at) VALUES(1,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET revision = excluded.revision, total = excluded.total, "
            "barcodes = excluded.barcodes, created_at = excluded.created_at",
            (revision, len(scope), json.dumps(scope, ensure_ascii=False), now),
        )

    _refresh_removal_alert(conn, removed, added, now)

    return {
        "scope_total": len(scope),
        "riverb_tagged": len(riverb_by_barcode),
        "swiftc_tagged": len(swiftc_by_barcode),
        "cloudx_catalog": len(cloudx_by_barcode),
        "all_three": len(all_three),
        "added": len(added),
        "removed": len(removed),
        "removed_barcodes": removed[:50],
        "revision": revision,
        "combo_parents": sum(1 for m in riverb_by_barcode.values() if m["is_combo_parent"]),
    }


def _write_combo_relations(conn: sqlite3.Connection, relations: list[dict[str, Any]], now: str) -> None:
    conn.execute("DELETE FROM combo_relations")
    rows = []
    for rel in relations or []:
        parent = str(rel.get("parent_barcode") or "").strip()
        child = str(rel.get("child_barcode") or "").strip()
        if not parent or not child:
            continue
        ratio = rel.get("ratio")
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            ratio = 1.0
        rows.append((parent, rel.get("parent_sku"), child, rel.get("child_sku"), ratio))
    conn.executemany(
        "INSERT OR REPLACE INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio) "
        "VALUES(?,?,?,?,?)",
        rows,
    )
    # 组合父标记同步到映射表
    for parent in {r[0] for r in rows}:
        conn.execute("UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode = ? AND platform = 'riverb'", (parent,))


def refresh_combos(conn: sqlite3.Connection, gw: Any, now: str) -> dict[str, Any]:
    """combo_refresh：只刷新组合品父子关系与父标记。"""
    relations = (gw.riverb_export_combo_relations() or {}).get("relations") or []
    with tx(conn):
        _write_combo_relations(conn, relations, now)
    parents = sorted({str(r.get("parent_barcode")) for r in relations if r.get("parent_barcode")})
    return {
        "relations": len(relations),
        "parents": len(parents),
        "parent_barcodes": parents[:50],
    }


def _refresh_removal_alert(
    conn: sqlite3.Connection, removed: list[str], added: list[str], now: str
) -> None:
    """每日映射移出保护告警：单次移出超阈值时生成高优告警，指纹随集合变化自动更迭。"""
    threshold = util.env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)
    key = "mapping-removal-spike"
    row = conn.execute("SELECT * FROM attention WHERE ack_key = ?", (key,)).fetchone()
    if len(removed) <= threshold:
        # 集合清零 → 自动撤销告警（运维忽略记录随新指纹作废）
        if row is not None:
            with tx(conn):
                conn.execute("DELETE FROM attention WHERE ack_key = ?", (key,))
        return
    revision = util.fingerprint(removed)
    if row is not None and row["ack_revision"] == revision:
        # 指纹未变：保留原 acked 状态，仅刷新计数
        with tx(conn):
            conn.execute(
                "UPDATE attention SET count = ?, message = ?, updated_at = ? WHERE ack_key = ?",
                (len(removed), _removal_message(removed, added, threshold), now, key),
            )
        return
    with tx(conn):
        conn.execute(
            "INSERT INTO attention(ack_key, ack_revision, severity, title, message, count, acked, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,0,?,?) ON CONFLICT(ack_key) DO UPDATE SET "
            "ack_revision = excluded.ack_revision, severity = excluded.severity, title = excluded.title, "
            "message = excluded.message, count = excluded.count, acked = 0, updated_at = excluded.updated_at",
            (
                key,
                revision,
                "high",
                "同步范围商品被移出",
                _removal_message(removed, added, threshold),
                len(removed),
                now,
                now,
            ),
        )


def _removal_message(removed: list[str], added: list[str], threshold: int) -> str:
    preview = ", ".join(removed[:5])
    more = "" if len(removed) <= 5 else f" 等 {len(removed)} 个"
    return (
        f"本次同步范围重建移出 {len(removed)} 个商品（阈值 {threshold}），新增 {len(added)} 个；"
        f"移出清单：{preview}{more}。请确认是否误操作导致商品下架或标签丢失。"
    )


def sku_scope_stats(conn: sqlite3.Connection) -> dict[str, int]:
    riverb = conn.execute(
        "SELECT COUNT(DISTINCT barcode) c FROM sku_mapping WHERE platform = 'riverb'"
    ).fetchone()["c"]
    swiftc = conn.execute(
        "SELECT COUNT(DISTINCT barcode) c FROM sku_mapping WHERE platform = 'swiftc'"
    ).fetchone()["c"]
    cloudx = conn.execute(
        "SELECT COUNT(DISTINCT barcode) c FROM sku_mapping WHERE platform = 'cloudx'"
    ).fetchone()["c"]
    all_three = conn.execute(
        "SELECT COUNT(*) c FROM ("
        " SELECT barcode FROM sku_mapping WHERE platform IN ('riverb','swiftc')"
        " GROUP BY barcode HAVING COUNT(DISTINCT platform) = 2"
        " AND (SELECT COUNT(DISTINCT platform) FROM sku_mapping m2 WHERE m2.barcode = sku_mapping.barcode AND m2.platform = 'cloudx') = 1"
        ")"
    ).fetchone()["c"]
    total = conn.execute(
        "SELECT COUNT(DISTINCT barcode) c FROM sku_mapping WHERE platform IN ('riverb','swiftc')"
    ).fetchone()["c"]
    return {
        "total": int(total or 0),
        "riverbTagged": int(riverb or 0),
        "swiftcTagged": int(swiftc or 0),
        "cloudxCatalog": int(cloudx or 0),
        "allThree": int(all_three or 0),
    }
