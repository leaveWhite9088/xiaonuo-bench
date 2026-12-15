# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

import math
from typing import Any


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态（支持 bool / 1 / '1' / 'true' / '是'）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return False
        return int(value) == 1
    if isinstance(value, str):
        s = value.strip().lower()
        return s in ("1", "true", "是", "yes", "y", "on")
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表导出文件（Sheet1 父商品清单 + Sheet2 子商品明细关系，兼容单表扁平格式）。"""
    if not workbook_sheets:
        return {}

    combo_id_to_parent: dict[str, str] = {}
    parent_sku_to_parent: dict[str, str] = {}
    result: dict[str, list[dict[str, Any]]] = {}
    merged_children: dict[tuple[str, str], dict[str, Any]] = {}

    # 第一遍：收集所有工作表中的父商品主档映射（combo_id / parent_sku -> parent_barcode）
    for rows in workbook_sheets.values():
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            pbc = str(row.get("parent_barcode") or "").strip()
            if not pbc:
                continue
            result.setdefault(pbc, [])
            cid = str(row.get("combo_id") or "").strip()
            if cid:
                combo_id_to_parent[cid] = pbc
            psku = str(row.get("parent_sku") or "").strip()
            if psku:
                parent_sku_to_parent[psku] = pbc

    # 第二遍：关联解析子商品明细并归并同父同子比例
    for rows in workbook_sheets.values():
        for row in rows or []:
            if not isinstance(row, dict) or not row.get("child_barcode"):
                continue
            cbc = str(row["child_barcode"]).strip()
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
                    pbc = parent_sku_to_parent.get(psku, "")
            if not pbc:
                continue

            raw_ratio = row.get("ratio")
            ratio = int(raw_ratio) if raw_ratio not in (None, "") else 1
            csku = str(row.get("child_sku") or "").strip()
            key = (pbc, cbc)
            if key not in merged_children:
                entry = {"child_barcode": cbc, "child_sku": csku, "ratio": ratio}
                merged_children[key] = entry
                result.setdefault(pbc, []).append(entry)
            else:
                merged_children[key]["ratio"] += ratio

    return result


def summarize_multi_spec(rows: list[dict[str, Any]] | None) -> dict[str, int]:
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
                if val is None or val == "" or isinstance(val, bool):
                    if isinstance(val, bool) and val:
                        totals[key] += 1
                    continue
                totals[key] += int(val)
        elif "status" in row:
            st = str(row.get("status") or "").strip().lower()
            if st in ("created", "success", "ok"):
                totals["created"] += 1
            elif st in ("skipped", "reconciled", "already_exists"):
                totals["skipped"] += 1
            elif st == "failed":
                totals["failed"] += 1
    return totals
