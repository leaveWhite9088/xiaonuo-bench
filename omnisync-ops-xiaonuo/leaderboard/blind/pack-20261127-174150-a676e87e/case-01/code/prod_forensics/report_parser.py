# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

import math
from typing import Any


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(value) and int(value) == 1
    if isinstance(value, str):
        s = value.strip().lower()
        return s in {"1", "true", "yes", "y", "on", "是", "开启"}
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
    parent_sku_to_bc: dict[str, str] = {}

    sheet_names = list(workbook_sheets.keys())
    parent_rows: list[dict[str, Any]] = []
    child_rows: list[dict[str, Any]] = []

    for name in sheet_names:
        low_name = str(name).strip().lower()
        rows = workbook_sheets.get(name) or []
        if "parent" in low_name or "父" in low_name:
            parent_rows.extend(rows)
        elif "child" in low_name or "子" in low_name or "detail" in low_name or "明细" in low_name:
            child_rows.extend(rows)
        else:
            for r in rows:
                if r.get("parent_barcode"):
                    parent_rows.append(r)
                if r.get("child_barcode"):
                    child_rows.append(r)

    for row in parent_rows:
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, [])
        cid = str(row.get("combo_id") or "").strip()
        psku = str(row.get("parent_sku") or "").strip()
        if cid:
            combo_id_to_parent[cid] = pbc
        if psku:
            parent_sku_to_bc[psku] = pbc
        # 兼容单表平铺格式（同一行同时含 parent_barcode 与 child_barcode）
        if row.get("child_barcode") and row not in child_rows:
            child_rows.append(row)

    for row in child_rows:
        cbc = str(row.get("child_barcode") or "").strip()
        if not cbc:
            continue
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            cid = str(row.get("combo_id") or "").strip()
            pbc = combo_id_to_parent.get(cid, "")
        if not pbc:
            psku = str(row.get("parent_sku") or "").strip()
            pbc = parent_sku_to_bc.get(psku, "")
        if not pbc:
            continue

        ratio = int(row.get("ratio") if row.get("ratio") is not None else 1)
        if ratio <= 0:
            continue
        csku = str(row.get("child_sku") or "").strip()

        existing_list = result.setdefault(pbc, [])
        merged = False
        for item in existing_list:
            if item["child_barcode"] == cbc:
                item["ratio"] += ratio
                if not item["child_sku"] and csku:
                    item["child_sku"] = csku
                merged = True
                break
        if not merged:
            existing_list.append(
                {
                    "child_barcode": cbc,
                    "child_sku": csku,
                    "ratio": ratio,
                }
            )

    return result


def summarize_multi_spec(rows: list[dict[str, Any]] | None) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed），防御 None 与字符串数值。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for key in ("created", "skipped", "failed"):
            val = row.get(key)
            if val is None or val == "":
                inc = 0
            elif isinstance(val, bool):
                inc = int(val)
            elif isinstance(val, (list, tuple, set)):
                inc = len(val)
            else:
                inc = int(float(str(val).strip()))
            totals[key] += inc
    return totals
