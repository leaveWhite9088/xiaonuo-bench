# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

from typing import Any


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态。

    平台回传可能是 ``true`` / ``1`` / ``"1"`` / ``"true"`` / ``"是"`` / ``"Y"`` 等多种形态，
    必须全部识别为开启；``0`` / ``"0"`` / ``"false"`` / ``""`` 视为关闭（开关关闭后自动恢复同步）。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) != 0
    if isinstance(value, str):
        s = value.strip().lower()
        return s in ("1", "true", "t", "yes", "y", "on", "是", "开启")
    return False


def _is_blank(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品导出文件（父商品清单 + 子商品明细双工作表）。

    支持两种导出形态：
    1. 双表：``parents``（combo_id + parent_barcode）与 ``children``（combo_id + child_barcode + ratio）；
    2. 单表扁平：同一行同时含 ``parent_barcode`` 与 ``child_barcode``。
    返回：parent_barcode -> [{"child_barcode", "child_sku", "ratio"}]
    """
    if not workbook_sheets:
        return {}

    parent_by_combo: dict[str, str] = {}
    flat_parents: set[str] = set()
    child_rows: list[dict[str, Any]] = []
    for rows in workbook_sheets.values():
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            pbc = str(row.get("parent_barcode") or "").strip()
            cbc = str(row.get("child_barcode") or "").strip()
            combo_id = str(row.get("combo_id") or "").strip()
            if pbc:
                flat_parents.add(pbc)
                if combo_id:
                    parent_by_combo.setdefault(combo_id, pbc)
            if cbc:
                child_rows.append(row)

    result: dict[str, list[dict[str, Any]]] = {pbc: [] for pbc in sorted(flat_parents)}
    for row in child_rows:
        combo_id = str(row.get("combo_id") or "").strip()
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc and combo_id:
            pbc = parent_by_combo.get(combo_id, "")
        if not pbc:
            continue
        try:
            ratio = int(row.get("ratio", 1) or 1)
        except (TypeError, ValueError):
            ratio = 1
        result.setdefault(pbc, []).append(
            {
                "child_barcode": str(row.get("child_barcode")).strip(),
                "child_sku": str(row.get("child_sku") or "").strip(),
                "ratio": ratio,
            }
        )
    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed）。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for key in ("created", "skipped", "failed"):
            value = row.get(key, 0)
            if isinstance(value, bool) or _is_blank(value):
                continue
            try:
                totals[key] += int(value)
            except (TypeError, ValueError):
                continue
    return totals
