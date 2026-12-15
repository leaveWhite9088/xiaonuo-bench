# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

from typing import Any

_TRUE_STRINGS = frozenset({"1", "true", "yes", "y", "是", "on", "t"})


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态。

    平台导出的标志可能是 bool、数字 1/0，也可能是字符串 "1"/"true"/"是" 等，
    统一按语义判定，避免 "1"/"true" 被漏判导致批次品被错误写入。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        try:
            return float(value) == 1.0
        except (TypeError, ValueError):
            return False
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表导出文件（父商品清单 + 子商品明细关系）。

    期望输入形如：
    {
        "parents": [{"combo_id": "C1", "parent_barcode": "BC_P1", "parent_sku": "SKU_P1"}],
        "children": [{"combo_id": "C1", "child_barcode": "BC_C1", "child_sku": "SKU_C1", "ratio": 2}],
    }
    返回：parent_barcode -> [{"child_barcode", "child_sku", "ratio"}]

    早期实现只读取第一个工作表，导致子商品明细整段丢失；此处同时解析父表与子表，
    按 combo_id 关联，并兼容子行直接携带 parent_barcode 或单表内联的导出格式。
    """
    if not workbook_sheets:
        return {}

    result: dict[str, list[dict[str, Any]]] = {}
    id_to_parent: dict[str, str] = {}

    parents = workbook_sheets.get("parents") or []
    children = workbook_sheets.get("children") or []

    def _append_child(pbc: str, row: dict[str, Any]) -> None:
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

    # 1) 父商品清单：登记 parent_barcode / combo_id，兼容父行内联子商品的情况
    for row in parents:
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, [])
        cid = str(row.get("combo_id") or "").strip()
        if cid:
            id_to_parent[cid] = pbc
        if row.get("child_barcode"):
            _append_child(pbc, row)

    # 2) 子商品明细：按 combo_id 或父条码挂载到父商品
    for row in children:
        if not row.get("child_barcode"):
            continue
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            cid = str(row.get("combo_id") or "").strip()
            pbc = id_to_parent.get(cid, "")
        if not pbc:
            continue
        _append_child(pbc, row)

    # 3) 兜底：没有显式 parents/children 键时，按单表（内联父子）解析
    if not parents and not children:
        first_rows: list[dict[str, Any]] = []
        for rows in workbook_sheets.values():
            if rows:
                first_rows = rows
                break
        for row in first_rows:
            pbc = str(row.get("parent_barcode") or "").strip()
            if not pbc:
                continue
            result.setdefault(pbc, [])
            if row.get("child_barcode"):
                _append_child(pbc, row)

    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed）。"""
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows:
        for key in ("created", "skipped", "failed"):
            try:
                totals[key] += int(row.get(key, 0) or 0)
            except (TypeError, ValueError):
                continue
    return totals
