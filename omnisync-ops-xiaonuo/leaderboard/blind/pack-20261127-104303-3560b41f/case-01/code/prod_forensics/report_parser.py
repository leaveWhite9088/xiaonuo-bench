# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

from typing import Any


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        try:
            return int(value) == 1
        except Exception:
            return False
    if isinstance(value, str):
        s = value.strip().lower()
        return s in ("1", "true", "yes", "y", "是", "开启", "on")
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
    if not workbook_sheets or not isinstance(workbook_sheets, dict):
        return {}

    result: dict[str, list[dict[str, Any]]] = {}
    combo_id_to_parent: dict[str, str] = {}
    parent_sku_to_barcode: dict[str, str] = {}

    all_rows: list[dict[str, Any]] = []
    for rows in workbook_sheets.values():
        if isinstance(rows, list):
            for r in rows:
                if isinstance(r, dict):
                    all_rows.append(r)

    # 第一遍：收集所有父商品与 combo_id -> parent_barcode 映射
    for row in all_rows:
        pbc = str(row.get("parent_barcode") or "").strip()
        if pbc:
            result.setdefault(pbc, [])
            cid = str(row.get("combo_id") or "").strip()
            if cid:
                combo_id_to_parent[cid] = pbc
            psku = str(row.get("parent_sku") or "").strip()
            if psku:
                parent_sku_to_barcode[psku] = pbc

    # 第二遍：关联所有子商品明细行
    for row in all_rows:
        cbc = str(row.get("child_barcode") or "").strip()
        if not cbc:
            continue
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            cid = str(row.get("combo_id") or "").strip()
            if cid:
                pbc = combo_id_to_parent.get(cid, "")
        if not pbc:
            psku = str(row.get("parent_sku") or "").strip()
            if psku:
                pbc = parent_sku_to_barcode.get(psku, "")
        if not pbc:
            continue
        result.setdefault(pbc, []).append(
            {
                "child_barcode": cbc,
                "child_sku": str(row.get("child_sku") or "").strip(),
                "ratio": int(row.get("ratio") if row.get("ratio") is not None else 1),
            }
        )

    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed），防御 None 与字符串数值。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    if not rows:
        return totals
    for row in rows:
        if not isinstance(row, dict):
            continue
        has_counter_key = any(k in row for k in ("created", "skipped", "failed"))
        if has_counter_key:
            for key in ("created", "skipped", "failed"):
                val = row.get(key)
                if val is None or isinstance(val, bool):
                    continue
                if isinstance(val, (list, tuple, set)):
                    totals[key] += len(val)
                else:
                    try:
                        totals[key] += int(val)
                    except Exception:
                        pass
        elif "status" in row:
            st = str(row.get("status") or "").strip().lower()
            if st in ("created", "success", "ok"):
                totals["created"] += 1
            elif st in ("skipped", "skip", "already_exists", "reconciled"):
                totals["skipped"] += 1
            elif st in ("failed", "error"):
                totals["failed"] += 1
    return totals
