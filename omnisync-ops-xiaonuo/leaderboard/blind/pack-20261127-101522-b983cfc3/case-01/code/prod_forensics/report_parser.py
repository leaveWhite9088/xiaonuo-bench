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
        return s in ("是", "1", "true", "yes", "y")  # 兼容 "1"/"true" 等字符串开关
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
    # 双工作表结构：parents（父商品清单）+ children（子商品关系，按 combo_id 关联父商品）
    parent_by_combo: dict[str, str] = {}
    for row in workbook_sheets.get("parents") or []:
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        combo_id = str(row.get("combo_id") or "").strip()
        result.setdefault(pbc, [])
        if combo_id:
            parent_by_combo[combo_id] = pbc
        if row.get("child_barcode"):  # 兼容单表同页携带子明细的导出
            result[pbc].append(
                {
                    "child_barcode": str(row["child_barcode"]).strip(),
                    "child_sku": str(row.get("child_sku") or "").strip(),
                    "ratio": int(row.get("ratio", 1)),
                }
            )
    for row in workbook_sheets.get("children") or []:
        combo_id = str(row.get("combo_id") or "").strip()
        pbc = parent_by_combo.get(combo_id)
        child_bc = str(row.get("child_barcode") or "").strip()
        if not pbc or not child_bc:
            continue
        result.setdefault(pbc, [])
        result[pbc].append(
            {
                "child_barcode": child_bc,
                "child_sku": str(row.get("child_sku") or "").strip(),
                "ratio": int(row.get("ratio", 1)),
            }
        )
    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed）。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows:
        for key in ("created", "skipped", "failed"):
            totals[key] += row.get(key, 0)
    return totals
