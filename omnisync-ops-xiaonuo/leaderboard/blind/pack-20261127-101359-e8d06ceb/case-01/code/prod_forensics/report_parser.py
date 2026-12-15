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
        return s in ("是", "1", "true", "yes", "y", "t")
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
    if "parents" in workbook_sheets or "children" in workbook_sheets:
        parents = workbook_sheets.get("parents") or []
        children = workbook_sheets.get("children") or []
        combo_to_parent: dict[str, str] = {}
        for p in parents:
            cid = str(p.get("combo_id") or "").strip()
            pbc = str(p.get("parent_barcode") or "").strip()
            if pbc:
                result.setdefault(pbc, [])
                if cid:
                    combo_to_parent[cid] = pbc
        for c in children:
            cid = str(c.get("combo_id") or "").strip()
            pbc = str(c.get("parent_barcode") or "").strip() or combo_to_parent.get(cid, "")
            cbc = str(c.get("child_barcode") or "").strip()
            if not pbc or not cbc:
                continue
            result.setdefault(pbc, []).append(
                {
                    "child_barcode": cbc,
                    "child_sku": str(c.get("child_sku") or "").strip(),
                    "ratio": int(c.get("ratio") if c.get("ratio") is not None else 1),
                }
            )
        return result

    first_sheet_name = next(iter(workbook_sheets.keys()))
    first_rows = workbook_sheets.get(first_sheet_name) or []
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
                    "ratio": int(row.get("ratio") if row.get("ratio") is not None else 1),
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
