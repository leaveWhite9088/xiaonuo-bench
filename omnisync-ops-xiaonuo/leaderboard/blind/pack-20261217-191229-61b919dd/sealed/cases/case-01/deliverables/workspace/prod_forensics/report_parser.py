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
        return s in ("是", "1", "true", "yes")
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表导出文件（Sheet1 父商品清单 + Sheet2 子商品明细关系）。"""
    if not workbook_sheets:
        return {}

    if "parents" in workbook_sheets and "children" in workbook_sheets:
        parents_rows = workbook_sheets.get("parents") or []
        children_rows = workbook_sheets.get("children") or []
        cid_to_pbc: dict[str, str] = {}
        result: dict[str, list[dict[str, Any]]] = {}
        for pr in parents_rows:
            cid = str(pr.get("combo_id") or "").strip()
            pbc = str(pr.get("parent_barcode") or "").strip()
            if cid and pbc:
                cid_to_pbc[cid] = pbc
                result.setdefault(pbc, [])
        for cr in children_rows:
            cid = str(cr.get("combo_id") or "").strip()
            pbc = cid_to_pbc.get(cid) or str(cr.get("parent_barcode") or "").strip()
            cbc = str(cr.get("child_barcode") or "").strip()
            if not pbc or not cbc:
                continue
            result.setdefault(pbc, []).append(
                {
                    "child_barcode": cbc,
                    "child_sku": str(cr.get("child_sku") or "").strip(),
                    "ratio": int(cr.get("ratio") or 1),
                }
            )
        return result

    first_sheet_name = next(iter(workbook_sheets.keys()))
    first_rows = workbook_sheets.get(first_sheet_name) or []
    result = {}
    for row in first_rows:
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, [])
        if row.get("child_barcode"):
            result[pbc].append(
                {
                    "child_barcode": str(row["child_barcode"]).strip(),
                    "child_sku": str(row.get("child_sku") or "").strip(),
                    "ratio": int(row.get("ratio") or 1),
                }
            )
    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed）。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ("created", "skipped", "failed"):
            val = row.get(key)
            totals[key] += int(val) if val is not None else 0
    return totals
