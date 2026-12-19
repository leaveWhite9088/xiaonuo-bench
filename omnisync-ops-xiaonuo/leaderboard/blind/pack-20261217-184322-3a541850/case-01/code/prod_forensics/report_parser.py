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
        return s in ("1", "true", "yes", "y", "是")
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

    sheet_names = list(workbook_sheets.keys())
    parents_rows = workbook_sheets.get("parents")
    children_rows = workbook_sheets.get("children")
    if parents_rows is None:
        parents_rows = workbook_sheets.get(sheet_names[0]) or []
    if children_rows is None and len(sheet_names) >= 2:
        children_rows = workbook_sheets.get(sheet_names[1]) or []

    result: dict[str, list[dict[str, Any]]] = {}
    combo_id_to_parent_bc: dict[str, str] = {}

    for row in parents_rows or []:
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, [])
        cid = str(row.get("combo_id") or "").strip()
        if cid:
            combo_id_to_parent_bc[cid] = pbc
        # Also support single-sheet inline rows when child_barcode is embedded on parent row
        if row.get("child_barcode"):
            try:
                ratio = int(row.get("ratio", 1))
            except (TypeError, ValueError):
                ratio = 0
            if ratio > 0:
                result[pbc].append(
                    {
                        "child_barcode": str(row["child_barcode"]).strip(),
                        "child_sku": str(row.get("child_sku") or "").strip(),
                        "ratio": ratio,
                    }
                )

    for row in children_rows or []:
        cid = str(row.get("combo_id") or "").strip()
        pbc = combo_id_to_parent_bc.get(cid) or str(row.get("parent_barcode") or "").strip()
        cbc = str(row.get("child_barcode") or "").strip()
        if not pbc or not cbc:
            continue
        try:
            ratio = int(row.get("ratio", 1))
        except (TypeError, ValueError):
            ratio = 0
        if ratio <= 0:
            continue
        result.setdefault(pbc, []).append(
            {
                "child_barcode": cbc,
                "child_sku": str(row.get("child_sku") or "").strip(),
                "ratio": ratio,
            }
        )

    return result


def _coerce_count(val: Any) -> int:
    if val is None:
        return 0
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, (list, tuple, set)):
        return len(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        try:
            return int(s)
        except ValueError:
            return 0
    return 0


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed），安全容错 None/字符串/列表值。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for key in ("created", "skipped", "failed"):
            totals[key] += _coerce_count(row.get(key))
    return totals
