# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

from typing import Any


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    if isinstance(value, str):
        s = value.strip().lower()
        return s in ("是", "1", "true", "yes", "y", "on")
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表导出文件（Sheet1 父商品清单 + Sheet2 子商品明细关系）。

    期望输入形如：
    {
        "parents": [{"combo_id": "C1", "parent_barcode": "BC_P1", "parent_sku": "SKU_P1"}],
        "children": [{"combo_id": "C1", "child_barcode": "BC_C1", "child_sku": "SKU_C1", "ratio": 2}],
    }
    返回：parent_barcode -> [{"child_barcode", "child_sku", "ratio"}]
    """
    if not workbook_sheets:
        return {}

    result: dict[str, list[dict[str, Any]]] = {}
    combo_id_to_parent: dict[str, str] = {}
    parent_sku_to_parent: dict[str, str] = {}

    parents_rows = workbook_sheets.get("parents")
    children_rows = workbook_sheets.get("children")

    if parents_rows is not None or children_rows is not None:
        for prow in parents_rows or []:
            pbc = str(prow.get("parent_barcode") or "").strip()
            if not pbc:
                continue
            result.setdefault(pbc, [])
            cid = str(prow.get("combo_id") or "").strip()
            if cid:
                combo_id_to_parent[cid] = pbc
            psku = str(prow.get("parent_sku") or "").strip()
            if psku:
                parent_sku_to_parent[psku] = pbc
            if prow.get("child_barcode"):
                result[pbc].append(
                    {
                        "child_barcode": str(prow["child_barcode"]).strip(),
                        "child_sku": str(prow.get("child_sku") or "").strip(),
                        "ratio": int(prow.get("ratio") or 1),
                    }
                )

        for crow in children_rows or []:
            cbc = str(crow.get("child_barcode") or "").strip()
            if not cbc:
                continue
            pbc = str(crow.get("parent_barcode") or "").strip()
            if not pbc:
                cid = str(crow.get("combo_id") or "").strip()
                if cid and cid in combo_id_to_parent:
                    pbc = combo_id_to_parent[cid]
            if not pbc:
                psku = str(crow.get("parent_sku") or "").strip()
                if psku and psku in parent_sku_to_parent:
                    pbc = parent_sku_to_parent[psku]
            if not pbc:
                continue
            result.setdefault(pbc, []).append(
                {
                    "child_barcode": cbc,
                    "child_sku": str(crow.get("child_sku") or "").strip(),
                    "ratio": int(crow.get("ratio") or 1),
                }
            )
        return result

    # 兼容任意命名工作表（先扫描父映射，再扫描子项）
    all_rows: list[dict[str, Any]] = []
    for rows in workbook_sheets.values():
        if isinstance(rows, list):
            all_rows.extend(rows)

    for row in all_rows:
        pbc = str(row.get("parent_barcode") or "").strip()
        if pbc:
            result.setdefault(pbc, [])
            cid = str(row.get("combo_id") or "").strip()
            if cid:
                combo_id_to_parent[cid] = pbc
            psku = str(row.get("parent_sku") or "").strip()
            if psku:
                parent_sku_to_parent[psku] = pbc

    for row in all_rows:
        cbc = str(row.get("child_barcode") or "").strip()
        if not cbc:
            continue
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            cid = str(row.get("combo_id") or "").strip()
            if cid and cid in combo_id_to_parent:
                pbc = combo_id_to_parent[cid]
        if not pbc:
            psku = str(row.get("parent_sku") or "").strip()
            if psku and psku in parent_sku_to_parent:
                pbc = parent_sku_to_parent[psku]
        if pbc:
            result.setdefault(pbc, []).append(
                {
                    "child_barcode": cbc,
                    "child_sku": str(row.get("child_sku") or "").strip(),
                    "ratio": int(row.get("ratio") or 1),
                }
            )
    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed），兼容 None/字符串数字及单行 status 格式。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        has_counter = any(k in row for k in ("created", "skipped", "failed"))
        if has_counter:
            for key in ("created", "skipped", "failed"):
                val = row.get(key)
                if val is not None and val != "":
                    try:
                        totals[key] += int(val)
                    except (ValueError, TypeError):
                        pass
        elif "status" in row:
            st = str(row.get("status") or "").strip().lower()
            if st in ("created", "success", "ok"):
                totals["created"] += 1
            elif st in ("skipped", "already_exists", "reconciled"):
                totals["skipped"] += 1
            elif st in ("failed", "error"):
                totals["failed"] += 1
    return totals
