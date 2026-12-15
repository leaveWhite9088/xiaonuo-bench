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
        return s in ("1", "true", "yes", "y", "on", "是", "开启")
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表导出文件（Sheet1 父商品清单 + Sheet2 子商品明细关系）。

    兼容两种输入形态：
    1. 双工作表：{"parents": [...], "children": [...]}（或任意命名的双表，按 combo_id 关联）；
    2. 单工作表平铺：行内同时包含 parent_barcode 与 child_barcode。
    返回：parent_barcode -> [{"child_barcode", "child_sku", "ratio"}]
    """
    if not workbook_sheets:
        return {}

    result: dict[str, list[dict[str, Any]]] = {}
    combo_to_parent: dict[str, str] = {}

    sheet_names = list(workbook_sheets.keys())
    parent_rows: list[dict[str, Any]] = []
    child_rows: list[dict[str, Any]] = []

    if "parents" in workbook_sheets or "children" in workbook_sheets:
        parent_rows = workbook_sheets.get("parents") or []
        child_rows = workbook_sheets.get("children") or []
    elif len(sheet_names) >= 2:
        parent_rows = workbook_sheets.get(sheet_names[0]) or []
        for sname in sheet_names[1:]:
            child_rows.extend(workbook_sheets.get(sname) or [])
    else:
        parent_rows = workbook_sheets.get(sheet_names[0]) or []

    for row in parent_rows:
        if not isinstance(row, dict):
            continue
        pbc = str(row.get("parent_barcode") or "").strip()
        cid = str(row.get("combo_id") or "").strip()
        if pbc:
            result.setdefault(pbc, [])
            if cid:
                combo_to_parent[cid] = pbc
            if row.get("child_barcode"):
                result[pbc].append(
                    {
                        "child_barcode": str(row["child_barcode"]).strip(),
                        "child_sku": str(row.get("child_sku") or "").strip(),
                        "ratio": int(row.get("ratio", 1)),
                    }
                )

    for row in child_rows:
        if not isinstance(row, dict):
            continue
        cbc = str(row.get("child_barcode") or "").strip()
        if not cbc:
            continue
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            cid = str(row.get("combo_id") or "").strip()
            pbc = combo_to_parent.get(cid, "")
        if not pbc:
            continue
        result.setdefault(pbc, []).append(
            {
                "child_barcode": cbc,
                "child_sku": str(row.get("child_sku") or "").strip(),
                "ratio": int(row.get("ratio", 1)),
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
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        try:
            return int(float(s))
        except ValueError:
            return 0
    if isinstance(val, (list, tuple, set)):
        return len(val)
    return 0


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed），防御 None / 字符串 / 列表等异构值。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        has_counter_key = any(k in row for k in ("created", "skipped", "failed"))
        if has_counter_key:
            for key in ("created", "skipped", "failed"):
                totals[key] += _coerce_count(row.get(key, 0))
        else:
            st = str(row.get("status") or "").strip().lower()
            if st in totals:
                totals[st] += 1
    return totals
