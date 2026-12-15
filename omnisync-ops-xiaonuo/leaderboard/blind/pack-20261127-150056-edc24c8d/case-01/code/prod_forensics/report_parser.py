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
        return s in ("1", "true", "yes", "y", "是", "开启", "on")
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表导出文件（Sheet1 父商品清单 + Sheet2 子商品明细关系），兼顾单表格式。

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
    result: dict[str, list[dict[str, Any]]] = {}

    # 识别父表与子表（优先按 parents/children 键名，否则按前两张表顺序）
    if "parents" in workbook_sheets and "children" in workbook_sheets:
        parent_rows = workbook_sheets.get("parents") or []
        child_rows = workbook_sheets.get("children") or []
    elif len(sheet_names) >= 2:
        parent_rows = workbook_sheets.get(sheet_names[0]) or []
        child_rows = workbook_sheets.get(sheet_names[1]) or []
    else:
        parent_rows = workbook_sheets.get(sheet_names[0]) or []
        child_rows = []

    combo_id_to_parent: dict[str, str] = {}
    for row in parent_rows:
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, [])
        cid = str(row.get("combo_id") or "").strip()
        if cid:
            combo_id_to_parent[cid] = pbc
        # 兼容单表同时带 child_barcode 的行
        if row.get("child_barcode"):
            result[pbc].append(
                {
                    "child_barcode": str(row["child_barcode"]).strip(),
                    "child_sku": str(row.get("child_sku") or "").strip(),
                    "ratio": int(row.get("ratio", 1)),
                }
            )

    for crow in child_rows:
        cbc = str(crow.get("child_barcode") or "").strip()
        if not cbc:
            continue
        cid = str(crow.get("combo_id") or "").strip()
        pbc = combo_id_to_parent.get(cid) or str(crow.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, []).append(
            {
                "child_barcode": cbc,
                "child_sku": str(crow.get("child_sku") or "").strip(),
                "ratio": int(crow.get("ratio", 1)),
            }
        )

    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed），安全容忍 None 与数字字符串。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for key in ("created", "skipped", "failed"):
            raw = row.get(key)
            if raw is None or str(raw).strip() == "":
                continue
            totals[key] += int(raw)
    return totals
