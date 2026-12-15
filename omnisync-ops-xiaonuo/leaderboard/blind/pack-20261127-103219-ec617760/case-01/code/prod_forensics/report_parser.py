# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。

修复要点（T-04 / T-08）
----------------------
* ``is_batch_flag`` 原实现只认 ``True`` / ``1`` / ``"是"``，平台导出中的字符串
  ``"1"`` / ``"true"`` 被漏判为非批次品（须修正）；而次日关闭效期开关的 ``"0"``
  必须判定为非批次品（否则该仓将永久无法恢复同步）。
* ``parse_combo_export`` 原实现只解析**第一张工作表**，双工作表导出（父表 + 子表）
  解析结果为空子项；现按 ``combo_id`` / ``parent_barcode`` 关联解析两张表。
"""
from __future__ import annotations

from typing import Any

_TRUE_TOKENS = {"1", "true", "yes", "y", "on", "是", "真", "开启", "启用"}
_FALSE_TOKENS = {"0", "false", "no", "n", "off", "否", "假", "关闭", "停用", ""}


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态。

    必须同时兼容布尔、整数、``"1"`` / ``"true"`` 等字符串口径，
    并把 ``"0"`` / ``"false"`` 判定为**未开启**（仓级效期开关可被运营随时关闭）。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    if isinstance(value, str):
        s = value.strip().lower()
        if s in _FALSE_TOKENS:
            return False
        if s in _TRUE_TOKENS:
            return True
        return False
    return False


def _to_int(value: Any, default: int = 1) -> int:
    try:
        if value is None or str(value).strip() == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表导出文件（Sheet1 父商品清单 + Sheet2 子商品明细关系）。

    期望输入形如：
    {
        "parents": [{"combo_id": "C1", "parent_barcode": "BC_P1", "parent_sku": "SKU_P1"}],
        "children": [{"combo_id": "C1", "child_barcode": "BC_C1", "child_sku": "SKU_C1", "ratio": 2}],
    }
    返回：parent_barcode -> [{"child_barcode", "child_sku", "ratio"}]

    修复：原实现只读第一张工作表，子表（children）内容全部丢失导致组合关系空子项。
    现遍历**所有**工作表：先建立 ``combo_id -> parent_barcode`` 与
    ``parent_barcode -> parent_sku`` 索引，再把子行按 ``combo_id`` 或
    ``parent_barcode`` 归挂到对应父商品。
    """
    if not workbook_sheets:
        return {}

    rows: list[dict[str, Any]] = []
    for _sheet_name, sheet_rows in workbook_sheets.items():
        for row in sheet_rows or []:
            if isinstance(row, dict):
                rows.append(row)

    combo_to_parent: dict[str, str] = {}
    parent_sku_by_barcode: dict[str, str] = {}
    for row in rows:
        parent = str(row.get("parent_barcode") or "").strip()
        combo_id = str(row.get("combo_id") or "").strip()
        if parent:
            if combo_id:
                combo_to_parent[combo_id] = parent
            parent_sku_by_barcode.setdefault(parent, str(row.get("parent_sku") or "").strip())
        elif combo_id:
            # 父表可能只给 combo_id 与 parent_sku
            combo_to_parent.setdefault(combo_id, "")

    result: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        child = str(row.get("child_barcode") or "").strip()
        if not child:
            continue
        combo_id = str(row.get("combo_id") or "").strip()
        parent = str(row.get("parent_barcode") or "").strip()
        if not parent and combo_id:
            parent = combo_to_parent.get(combo_id, "")
        if not parent:
            continue
        child_sku = str(row.get("child_sku") or "").strip()
        bucket = result.setdefault(parent, [])
        if any(c["child_barcode"] == child for c in bucket):
            continue
        bucket.append(
            {
                "child_barcode": child,
                "child_sku": child_sku,
                "ratio": _to_int(row.get("ratio"), 1),
            }
        )
    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed）。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows:
        for key in ("created", "skipped", "failed"):
            totals[key] += int(row.get(key, 0) or 0)
    return totals
